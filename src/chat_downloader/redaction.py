# SPDX-License-Identifier: MIT

"""Token redaction and opt-in debug-sample capture."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
from itertools import pairwise
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from .debug_sample_utils import describe_debug_sample, slugify_debug_label
from .utils.atomic_files import PublishedFileError, atomic_text_file, sync_directory
from .utils.interrupts import defer_interrupts

REDACTED = "<redacted>"
_DEBUG_SAMPLE_CAPTURE_ENV = "CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES"
_DEBUG_SAMPLE_DIR_ENV = "CHAT_DOWNLOADER_DEBUG_SAMPLE_DIR"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_DEBUG_SAMPLE_DIGESTS: dict[tuple[str, str], dict[str, int]] = {}
_DEBUG_SAMPLE_LIMIT_WARNED: set[tuple[str, str]] = set()
_DEBUG_SAMPLE_LIMIT_LOCK = Lock()
_SENSITIVE_KEY_COMPONENTS = frozenset(
    {
        "auth",
        "authentication",
        "authorization",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "password",
        "passwords",
        "proxy",
        "secret",
        "token",
    }
)
_COMPACT_SENSITIVE_KEYS = frozenset(
    {
        "apikey",
        "authuser",
        "clicktrackingparams",
        "continuation",
        "trackingparams",
        "visitordata",
    }
)
_KEY_COMPONENT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|[0-9]+")
_AUTH_HEADER_VALUE_RE = re.compile(r"(?i)^\s*(?:basic|bearer|oauth|sapisidhash)\s+\S+")
_URL_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")
_APPARENT_USERINFO_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+:[^@\s/'\"<>]+@"
)
_QUERY_PAIR_RE = re.compile(r"([?&])([^=\s&#]+)(=)([^&#\s'\"<>]*)")
_GOOGLE_API_KEY_RE = re.compile(r"AIza[A-Za-z0-9_-]{20,}")
_LABELED_VALUE_RE = re.compile(
    r"(?i)\b([A-Za-z][A-Za-z0-9_-]*)\s*([:=])\s*"
    r"((?:bearer\s+)?[^\s,;]+)"
)
_QUOTED_FIELD_RE = re.compile(
    r"""(?ix)
    (?P<prefix>
        (?P<key_quote>["'])
        (?P<key>[A-Za-z][A-Za-z0-9_-]*)
        (?P=key_quote)
        \s*:\s*
    )
    (?P<value_quote>["'])
    (?:\\.|(?!(?P=value_quote)).)*
    (?P=value_quote)
    """,
)
_CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x1f\x7f]")

# Defense-in-depth: even after key-based redaction, raw token-like strings
# embedded in serialized payload values (e.g. an Authorization header
# concatenated into a log message, or a SAPISIDHASH copied into a string
# body) should be scrubbed before the sample lands on disk.
_TOKEN_REDACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Tokens carried as JSON string values for any of the named keys.
    re.compile(
        r'(?i)("(?:authorization|sapisid(?:hash)?|set-cookie|cookie|'
        r'bearer|token|x-api-key|x-goog-authuser)"\s*:\s*")[^"]+',
    ),
    # Bare "Authorization: Bearer …" / "SAPISIDHASH …" style strings.
    re.compile(
        r"(?i)(authorization\s*[:=]\s*bearer\s+)[A-Za-z0-9._\-+/=]{8,}",
    ),
    re.compile(r"(?i)(sapisidhash\s+)[A-Za-z0-9_]{16,}"),
    # JWT-shaped payloads: header.payload.signature.
    re.compile(
        r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
    ),
)


def _scrub_token_like_strings(serialized: str) -> str:
    """Redact token-like substrings from a JSON-serialized payload."""
    for pattern in _TOKEN_REDACTION_PATTERNS:
        if pattern.groups:
            serialized = pattern.sub(rf"\1{REDACTED}", serialized)
        else:
            serialized = pattern.sub(REDACTED, serialized)
    return serialized


def _key_components(key: str) -> tuple[str, ...]:
    """Split a key on case transitions and non-alphanumeric separators."""
    return tuple(part.lower() for part in _KEY_COMPONENT_RE.findall(key))


def _is_sensitive_key(key: str) -> bool:
    """Return whether a structured, header, or query key carries a secret."""
    components = _key_components(key)
    if components == ("visitor",) or set(components) & _SENSITIVE_KEY_COMPONENTS:
        return True
    compact = "".join(components)
    if compact in _COMPACT_SENSITIVE_KEYS:
        return True
    pairs = set(pairwise(components))
    return bool(pairs & {("api", "key"), ("visitor", "data"), ("visitor", "id")})


def _is_sensitive_query_value(key: str, value: str) -> bool:
    """Return whether a query value is credential-shaped or token-bearing."""
    # A URL in prose can absorb punctuation or other text after the key. A
    # credential-shaped prefix is enough to redact the entire query value.
    return _is_sensitive_key(key) or (
        key.lower() == "key" and _GOOGLE_API_KEY_RE.match(value) is not None
    )


def _redact_query_pair(match: re.Match[str]) -> str:
    """Redact sensitive query fields and Google API key patterns under ``key``."""
    key = unquote_plus(match.group(2))
    value = unquote_plus(match.group(4))
    if not _is_sensitive_query_value(key, value):
        return match.group()
    return f"{match.group(1)}{match.group(2)}={REDACTED}"


def _redact_malformed_url(url: str) -> str:
    """Conservatively redact a URL that cannot be parsed structurally."""
    url = _APPARENT_USERINFO_RE.sub(f"{REDACTED}@", url)
    return _QUERY_PAIR_RE.sub(_redact_query_pair, url)


def _redact_url(match: re.Match[str]) -> str:
    """Redact URL credentials and sensitive query values in a log message."""
    url = match.group()
    try:
        parsed = urlsplit(url)
        netloc = parsed.netloc.rsplit("@", 1)[-1]
        if "@" in parsed.netloc:
            netloc = f"{REDACTED}@{netloc}"
        query = urlencode(
            [
                (
                    key,
                    REDACTED if _is_sensitive_query_value(key, value) else value,
                )
                for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            ],
            doseq=True,
        )
        return urlunsplit((parsed.scheme, netloc, parsed.path, query, parsed.fragment))
    except ValueError:
        return _redact_malformed_url(url)


def _escape_control_character(match: re.Match[str]) -> str:
    """Render a matched ASCII control character as a visible escape."""
    character = match.group()
    names = {"\n": r"\n", "\r": r"\r", "\t": r"\t"}
    return names.get(character, f"\\x{ord(character):02x}")


def _redact_labeled_values(value: str) -> str:
    """Redact sensitive scalars even when a non-sensitive label precedes them."""
    offset = 0
    while match := _LABELED_VALUE_RE.search(value, offset):
        if not _is_sensitive_key(match.group(1)):
            offset = match.start() + 1
            continue
        replacement = f"{match.group(1)}{match.group(2)}{REDACTED}"
        value = f"{value[: match.start()]}{replacement}{value[match.end() :]}"
        offset = match.start() + len(replacement)
    return value


def _redact_quoted_field(match: re.Match[str]) -> str:
    """Redact a sensitive value in serialized JSON or Python mapping syntax."""
    if not _is_sensitive_key(match.group("key")):
        return match.group()
    quote = match.group("value_quote")
    return f"{match.group('prefix')}{quote}{REDACTED}{quote}"


def _sanitize_secret_string(value: str) -> str:
    """Redact recognized patterns, which can also normalize URLs and labels."""
    value = _QUOTED_FIELD_RE.sub(_redact_quoted_field, value)
    value = _URL_RE.sub(_redact_url, value)
    # urllib3 logs the request target separately from the origin, so a query
    # can appear in a quoted ``"POST /path?..."`` fragment rather than in the
    # absolute URL handled above.
    value = _QUERY_PAIR_RE.sub(_redact_query_pair, value)
    value = _APPARENT_USERINFO_RE.sub(f"{REDACTED}@", value)
    return _redact_labeled_values(value)


def is_sensitive_header(name: object, value: object) -> bool:
    """Return whether a header name or authentication value carries a secret."""
    return (isinstance(name, str) and _is_sensitive_key(name)) or (
        isinstance(value, str) and _AUTH_HEADER_VALUE_RE.match(value) is not None
    )


class IrcDebugFrame(str):
    """Mark sample text whose IRC tag and frame boundaries must survive redaction."""


def _sanitize_irc_frame(frame: str) -> str:
    if not frame.startswith("@"):
        return _sanitize_secret_string(frame)
    tags, separator, body = frame.partition(" ")
    sanitized_tags = []
    for tag in tags[1:].split(";"):
        key, equals, value = tag.partition("=")
        if equals and _is_sensitive_key(key):
            value = REDACTED
        else:
            value = _sanitize_secret_string(value)
        sanitized_tags.append(f"{_sanitize_secret_string(key)}{equals}{value}")
    return f"@{';'.join(sanitized_tags)}{separator}{_sanitize_secret_string(body)}"


def sanitize_for_log(value: Any) -> Any:
    """Redact recognized fields and strings while rebuilding dicts, lists and tuples.

    Keep dictionary keys intact and pass other object types through unchanged.
    """
    if isinstance(value, dict):
        sensitive_value = any(
            isinstance(label, str) and _is_sensitive_key(label)
            for label in (value.get("key"), value.get("name"))
        )
        sanitized: dict[Any, Any] = {}
        for key, item in value.items():
            if (
                isinstance(key, str)
                and key.lower() == "headers"
                and isinstance(item, dict)
            ):
                sanitized[key] = {
                    k: REDACTED if is_sensitive_header(k, v) else sanitize_for_log(v)
                    for k, v in item.items()
                }
            elif isinstance(key, str) and (
                _is_sensitive_key(key) or (key == "value" and sensitive_value)
            ):
                sanitized[key] = REDACTED if item is not None else None
            else:
                sanitized[key] = sanitize_for_log(item)
        return sanitized

    if isinstance(value, list):
        return [sanitize_for_log(item) for item in value]

    if isinstance(value, tuple):
        return tuple(sanitize_for_log(item) for item in value)

    if isinstance(value, IrcDebugFrame):
        return "\r\n".join(_sanitize_irc_frame(frame) for frame in value.split("\r\n"))

    if isinstance(value, str):
        return _sanitize_secret_string(value)

    return value


def render_for_log(value: object) -> str:
    """Sanitize the value, convert it to text and escape ASCII control characters."""
    rendered = str(sanitize_for_log(value))
    return _CONTROL_CHARACTER_RE.sub(_escape_control_character, rendered)


def _get_logger() -> logging.Logger:
    """Import the configured logger lazily to avoid a module import cycle."""
    from .debugging import logger

    return logger


def _debug_sample_capture_enabled() -> bool:
    """Return ``True`` when debug sample capture is explicitly enabled."""
    env_value = os.environ.get(_DEBUG_SAMPLE_CAPTURE_ENV, "")
    return (
        _get_logger().isEnabledFor(logging.DEBUG)
        and env_value.lower() in _TRUTHY_ENV_VALUES
    )


def _is_private_sample_entry(
    entry: os.stat_result,
    *,
    directory: bool,
) -> bool:
    """Return whether a sample entry has the expected kind, owner, and mode."""
    expected_kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_kind(entry.st_mode):
        return False
    if os.name != "nt":
        if hasattr(os, "getuid") and entry.st_uid != os.getuid():
            return False
        expected_mode = 0o700 if directory else 0o600
        if stat.S_IMODE(entry.st_mode) != expected_mode:
            return False
    return True


def _require_private_sample_entry(
    entry: os.stat_result,
    path: Path,
    *,
    directory: bool,
) -> None:
    """Reject sample entries that could expose or redirect captured data."""
    if not _is_private_sample_entry(entry, directory=directory):
        kind = "directory" if directory else "file"
        mode = "0700" if directory else "0600"
        message = (
            f"Unsafe debug sample {kind}: {path}. "
            f"Use an owned, non-symlink {kind} with permissions {mode}."
        )
        raise OSError(message)


def _sample_directory() -> Path:
    """Resolve the configured diagnostic directory consistently."""
    default = Path(tempfile.gettempdir()) / "chat_downloader_debug_samples"
    return Path(os.environ.get(_DEBUG_SAMPLE_DIR_ENV) or default)


def preflight_debug_samples() -> None:
    """Preflight explicitly enabled sampling before retrieval.

    Per-write descriptor checks still guard against directory replacement.
    """
    if _debug_sample_capture_enabled():
        os.close(_prepare_sample_directory(_sample_directory()))


def _prepare_sample_directory(sample_dir: Path) -> int:
    """Create and validate the sample directory, returning a secure POSIX fd."""
    sample_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _require_private_sample_entry(sample_dir.lstat(), sample_dir, directory=True)

    secure_dir_fd = (
        os.name != "nt"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
        and os.link in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
    )
    if not secure_dir_fd:
        message = "Secure debug sample creation is unavailable on this platform"
        raise OSError(message)

    descriptor = os.open(
        sample_dir,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    try:
        _require_private_sample_entry(
            os.fstat(descriptor),
            sample_dir,
            directory=True,
        )
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _validate_sample_content(path: Path, serialized: str, directory_fd: int) -> None:
    """Require the private existing entry to contain exactly the expected bytes."""
    descriptor = os.open(
        path.name,
        os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
        dir_fd=directory_fd,
    )
    try:
        _require_private_sample_entry(os.fstat(descriptor), path, directory=False)
        expected = (serialized + "\n").encode("utf-8")
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            if source.read(len(expected) + 1) != expected:
                msg = f"Existing debug sample content does not match: {path}"
                raise OSError(msg)
            try:
                os.fsync(descriptor)
            except OSError as error:
                raise PublishedFileError(*error.args) from error
    finally:
        os.close(descriptor)
    sync_directory(path.parent, directory_fd)


def _write_or_validate_sample(
    path: Path,
    serialized: str,
    directory_fd: int,
) -> None:
    """Publish a complete private sample or verify an identical existing one."""
    try:
        with atomic_text_file(path, directory_fd=directory_fd) as sample_file:
            _require_private_sample_entry(
                os.fstat(sample_file.fileno()), path, directory=False
            )
            sample_file.write(serialized + "\n")
    except FileExistsError:
        _validate_sample_content(path, serialized, directory_fd)


def _sample_key(sample_dir: Path, label: str) -> tuple[str, str]:
    """Return the reservation-map key for a bounded sample label."""
    return str(sample_dir.absolute()), slugify_debug_label(label)


def _warn_debug_sample_limit(sample_dir: Path, label: str, limit: int) -> None:
    """Log a quota rejection once per label and directory, with the lock held."""
    key = _sample_key(sample_dir, label)
    if key not in _DEBUG_SAMPLE_LIMIT_WARNED:
        _DEBUG_SAMPLE_LIMIT_WARNED.add(key)
        _get_logger().debug(
            "Debug sample limit reached: label=%s limit=%d directory=%s",
            label,
            limit,
            sample_dir,
        )


def _debug_sample_quota_full(sample_dir: Path, label: str, limit: int | None) -> bool:
    """Check whether published samples have exhausted a quota."""
    if limit is None or limit < 0:
        return False
    with _DEBUG_SAMPLE_LIMIT_LOCK:
        digests = _DEBUG_SAMPLE_DIGESTS.get(_sample_key(sample_dir, label), {})
        if sum(pending == 0 for pending in digests.values()) >= limit:
            _warn_debug_sample_limit(sample_dir, label, limit)
            return True
    return False


def _reserve_debug_sample(
    sample_dir: Path,
    label: str,
    digest: str,
    sample_limit: int | None,
) -> tuple[bool, bool]:
    """Reserve a bounded sample; positive counts track concurrent attempts."""
    if sample_limit is None:
        return True, False
    if sample_limit < 0:
        msg = "sample_limit must be greater than or equal to zero"
        raise ValueError(msg)

    key = _sample_key(sample_dir, label)
    with _DEBUG_SAMPLE_LIMIT_LOCK:
        digests = _DEBUG_SAMPLE_DIGESTS.setdefault(key, {})
        if digest in digests:
            if digests[digest]:
                digests[digest] += 1
                return True, True
            return True, False
        if len(digests) >= sample_limit:
            _warn_debug_sample_limit(sample_dir, label, sample_limit)
            return False, False
        digests[digest] = 1
        return True, True


def _finish_debug_samples(
    sample_dir: Path,
    reservations: list[tuple[str, str]],
    *,
    succeeded: bool = False,
) -> None:
    """Finalize this attempt's label/group claims without releasing other owners."""
    with _DEBUG_SAMPLE_LIMIT_LOCK:
        for label, digest in reservations:
            digests = _DEBUG_SAMPLE_DIGESTS[_sample_key(sample_dir, label)]
            pending = digests[digest]
            if succeeded:
                digests[digest] = 0
            elif pending == 1:
                del digests[digest]
            elif pending:
                digests[digest] -= 1
            if not digests:
                del _DEBUG_SAMPLE_DIGESTS[_sample_key(sample_dir, label)]


def _validate_debug_sample_group(
    sample_group: str | None,
    group_limit: int | None,
) -> None:
    """Require aggregate capture bounds to be configured as a pair."""
    if (sample_group is None) != (group_limit is None):
        msg = "sample_group and group_limit must be provided together"
        raise ValueError(msg)


def _claim_debug_sample(
    sample_dir: Path,
    label: str,
    digest: str,
    sample_limit: int | None,
    sample_group: str | None,
    group_limit: int | None,
    reservations: list[tuple[str, str]],
    *,
    skip_redundant: bool,
) -> bool:
    """Claim aggregate and label quotas before publishing a sample."""
    bounds: list[tuple[str, str, int | None]] = []
    if sample_group is not None and group_limit is not None:
        group_digest = hashlib.sha1(
            f"{slugify_debug_label(label)}:{digest}".encode(),
            usedforsecurity=False,
        ).hexdigest()[:12]
        bounds.append((sample_group, group_digest, group_limit))
    bounds.append((label, digest, sample_limit))
    with defer_interrupts():
        for bound_label, bound_digest, limit in bounds:
            allowed, reserved = _reserve_debug_sample(
                sample_dir, bound_label, bound_digest, limit
            )
            if reserved:
                reservations.append((bound_label, bound_digest))
            if not allowed or (skip_redundant and limit is not None and not reserved):
                return False
    return True


def capture_debug_sample(
    label: str,
    payload: Any,
    *,
    sample_limit: int | None = None,
    sample_group: str | None = None,
    group_limit: int | None = None,
    skip_redundant: bool = False,
) -> str | None:
    """Write sanitized payloads to deterministic JSON files with explicit opt-in.

    Capture requires debug logging and a truthy
    ``CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES`` environment variable.

    ``sample_limit`` bounds unique payloads per normalized label and absolute
    directory path in this process. Use ``sample_group`` and ``group_limit``
    for an aggregate limit. Labels and groups share the same normalized keys.
    With ``skip_redundant``, a full quota or a previously published payload
    under a bounded key can return None without rechecking the file.
    """
    if not _debug_sample_capture_enabled():
        return None

    logger = _get_logger()
    reservations: list[tuple[str, str]] = []
    sample_dir: Path | None = None
    published = False
    try:
        sample_dir = _sample_directory()
        _validate_debug_sample_group(sample_group, group_limit)
        if skip_redundant and (
            _debug_sample_quota_full(sample_dir, sample_group or "", group_limit)
            or _debug_sample_quota_full(sample_dir, label, sample_limit)
        ):
            return None
        sanitized = sanitize_for_log(payload)
        serialized = json.dumps(
            sanitized,
            ensure_ascii=True,
            sort_keys=True,
            indent=2,
            default=str,
        )
        # Belt-and-braces scrub: tokens embedded in serialized string values
        # bypass the key-based redaction above.
        serialized = _scrub_token_like_strings(serialized)
        # Stable short digest for fixture names; not used for security
        # decisions.
        digest = hashlib.sha1(
            serialized.encode("utf-8"), usedforsecurity=False
        ).hexdigest()[:12]
        if not _claim_debug_sample(
            sample_dir,
            label,
            digest,
            sample_limit,
            sample_group,
            group_limit,
            reservations,
            skip_redundant=skip_redundant,
        ):
            return None
        path = sample_dir / f"{slugify_debug_label(label)}-{digest}.json"
        directory_fd = _prepare_sample_directory(sample_dir)
        try:
            _write_or_validate_sample(path, serialized, directory_fd)
            published = True
        finally:
            os.close(directory_fd)
        hint = describe_debug_sample(path)
        logger.debug(
            "Captured debug sample: path=%s suggested_fixture_site=%s "
            "suggested_fixture_group=%s suggested_fixture_name=%s",
            path,
            hint.site,
            hint.group,
            hint.fixture_name,
        )
        return str(path)
    except (OSError, TypeError, ValueError) as exc:
        published |= isinstance(exc, PublishedFileError)
        logger.warning("Unable to capture debug sample for %r: %s", label, exc)
        return None
    finally:
        if sample_dir is not None:
            _finish_debug_samples(sample_dir, reservations, succeeded=published)


def sampling_enabled(env_name: str) -> bool:
    """Return whether the operator turned on the sampling that ``env_name`` names."""
    return os.environ.get(env_name, "").strip().lower() in _TRUTHY_ENV_VALUES


class BoundedSampleCapture:
    """Bind explicit env opt-in to per-label, per-run attempt quotas.

    Attempts are consumed before the sink, even when it declines to write.
    """

    def __init__(self, env_name: str, limit: int) -> None:
        """Resolve the opt-in once for this run."""
        self.enabled = sampling_enabled(env_name)
        self._limit = limit
        self._attempts: dict[str, int] = {}

    def capture(self, label: str, payload: object) -> str | None:
        """Attempt one bounded capture of a successful payload."""
        if not self.enabled:
            return None
        attempts = self._attempts.get(label, 0)
        if attempts >= self._limit:
            return None
        self._attempts[label] = attempts + 1
        return capture_debug_sample(
            label,
            payload,
            sample_limit=self._limit,
        )


__all__ = [
    "REDACTED",
    "BoundedSampleCapture",
    "capture_debug_sample",
    "render_for_log",
    "sampling_enabled",
    "sanitize_for_log",
]
