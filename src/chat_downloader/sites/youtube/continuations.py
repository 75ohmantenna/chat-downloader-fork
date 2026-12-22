# SPDX-License-Identifier: MIT

"""YouTube live-chat continuation models and response parser."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

from chat_downloader.debugging import log
from chat_downloader.errors import IncompleteContinuationError
from chat_downloader.utils.dict_utils import multi_get, try_get_first_key
from chat_downloader.utils.json_types import (
    JSONAny,
    JSONDict,
    get_list,
    get_str,
)

_KNOWN_SEEK_CONTINUATIONS: frozenset[str] = frozenset({"playerSeekContinuationData"})
_KNOWN_CHAT_CONTINUATIONS: frozenset[str] = frozenset(
    {
        "invalidationContinuationData",
        "liveChatReplayContinuationData",
        "reloadContinuationData",
        "timedContinuationData",
    }
)
_KNOWN_CONTINUATIONS = _KNOWN_SEEK_CONTINUATIONS | _KNOWN_CHAT_CONTINUATIONS


@dataclass(slots=True)
class ContinuationParseResult:
    """Parsed result from a single YouTube live-chat continuation response.

    Attributes:
        actions: Raw action entries extracted from the payload. Empty for
            responses such as live heartbeat ticks with no new messages.
        next_continuation: Opaque token for the next request, or ``None`` when
            no further pages are available.
        timeout_ms: Hint converted to integer milliseconds before polling
            policy, or ``None`` if missing or invalid.
        is_end: Whether no continuation token was found.
        debug_info: The parser includes the raw entry and a payload summary
            when it selects a token. Otherwise the mapping is empty. Its size
            is unbounded and it can contain tokens or tracking values. Do not
            log the whole object. The routine continuation log uses the key,
            converted hint and tracking flag.
        click_tracking_params: Keyword-only click-tracking value for the next
            request, or ``None`` when absent.
    """

    actions: list[JSONAny] = field(default_factory=list)
    next_continuation: str | None = None
    timeout_ms: int | None = None
    is_end: bool = False
    debug_info: dict[str, object] = field(default_factory=dict)
    click_tracking_params: str | None = field(default=None, kw_only=True)


def summarize_continuation_payload(payload: JSONDict) -> dict[str, object]:
    """Return a compact, fixture-friendly summary of a continuation payload."""
    summary: dict[str, object] = {
        "top_level_keys": list(payload.keys()),
    }

    if "error" in payload:
        error = payload.get("error") or {}
        if isinstance(error, dict):
            summary["error"] = {
                "code": error.get("code"),
                "message": error.get("message"),
            }

    continuation_contents = payload.get("continuationContents")
    if isinstance(continuation_contents, dict):
        summary["continuation_contents_keys"] = list(continuation_contents.keys())

    info = multi_get(payload, "continuationContents", "liveChatContinuation")
    if isinstance(info, dict):
        summary["live_chat_keys"] = list(info.keys())
        actions = info.get("actions")
        if isinstance(actions, list):
            summary["actions_count"] = len(actions)
        continuations = info.get("continuations")
        if isinstance(continuations, list):
            summary["continuation_keys"] = [
                try_get_first_key(item)
                for item in continuations
                if isinstance(item, dict) and try_get_first_key(item) is not None
            ]

    return summary


_POLL_DELAY_FIELDS = (
    "timeoutMs",
    "timeout_ms",
    "pollingIntervalMillis",
    "polling_interval_millis",
)


@dataclass(frozen=True, slots=True)
class UnknownContinuation:
    """One unfamiliar continuation entry found in a response.

    Attributes:
        key: The entry's renderer key, such as ``heartbeat``.
        entry: The raw entry value; sanitize before logging or saving it.
        index: Position of the entry in ``liveChatContinuation.continuations``.
        usable: Whether the entry carries a nonblank continuation value.
        selected: Whether the parser selects this entry's token.
    """

    key: str
    entry: JSONAny
    index: int
    usable: bool
    selected: bool


def _entry_key(cont: JSONAny) -> str | None:
    """Return a continuation entry's renderer key, or None when malformed."""
    if not isinstance(cont, dict):
        return None
    return next(iter(cont), None)


def _usable_chat_entry(cont: JSONAny) -> tuple[str, JSONDict, str] | None:
    """Return ``(key, info, token)`` when an entry carries a usable chat token."""
    continuation_key = _entry_key(cont)
    if continuation_key is None or continuation_key in _KNOWN_SEEK_CONTINUATIONS:
        return None
    continuation_info = cast("JSONDict", cont)[continuation_key]
    if not isinstance(continuation_info, dict):
        return None
    token = get_str(continuation_info, "continuation")
    if not token.strip():
        return None
    return continuation_key, continuation_info, token


def find_unknown_continuations(payload: JSONDict) -> list[UnknownContinuation]:
    """Return one entry for each unfamiliar continuation key in a response.

    The scan covers every entry, including entries after the selected token and
    pages whose entries contain no usable token. Each key reports its first
    entry, or the selected entry when a later duplicate supplies the token.
    Token selection is unchanged.
    """
    info = multi_get(payload, "continuationContents", "liveChatContinuation")
    if not isinstance(info, dict):
        return []
    continuations = info.get("continuations")
    if not isinstance(continuations, list):
        return []
    found: dict[str, UnknownContinuation] = {}
    selection_pending = True
    for index, cont in enumerate(continuations):
        usable = _usable_chat_entry(cont) is not None
        selected = usable and selection_pending
        selection_pending = selection_pending and not usable
        key = _entry_key(cont)
        if key is None or key in _KNOWN_CONTINUATIONS:
            continue
        if key in found and not selected:
            continue
        found[key] = UnknownContinuation(
            key=key,
            entry=cast("JSONDict", cont)[key],
            index=index,
            usable=usable,
            selected=selected,
        )
    return list(found.values())


def _extract_next_continuation(
    info: JSONDict,
) -> tuple[str | None, str | None, object, dict[str, object]]:
    """Return the first usable chat continuation and reject malformed exhaustion.

    Seek-only continuations are intentionally skipped.
    """
    invalid_entry = False
    for cont in get_list(info, "continuations"):
        usable = _usable_chat_entry(cont)
        if usable is None:
            if _entry_key(cont) not in _KNOWN_SEEK_CONTINUATIONS:
                invalid_entry = True
            continue
        continuation_key, continuation_info, token = usable

        debug: dict[str, object] = {
            "continuation_key": continuation_key,
            "continuation_entry": continuation_info,
        }
        if continuation_key not in _KNOWN_CHAT_CONTINUATIONS:
            debug["unknown"] = True
        return (
            token,
            get_str(continuation_info, "clickTrackingParams")
            or get_str(continuation_info, "trackingParams")
            or None,
            _extract_raw_poll_delay_ms(continuation_info),
            debug,
        )

    if invalid_entry:
        msg = "YouTube chat continuation entries contain no usable token."
        raise IncompleteContinuationError(msg)
    return None, None, None, {}


def _extract_raw_poll_delay_ms(
    continuation_info: JSONDict,
) -> object:
    """Return YouTube's raw poll-delay hint from known field names."""
    for delay_field in _POLL_DELAY_FIELDS:
        if delay_field in continuation_info:
            return continuation_info[delay_field]
    return None


def _extract_timeout_ms(raw_timeout: object) -> int | None:
    """Convert a hint to integer milliseconds and log invalid inputs at debug."""
    if raw_timeout is None:
        return None
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (str, int, float)):
        log("debug", f"Ignoring invalid continuation timeout: {raw_timeout}")
        return None
    try:
        return int(raw_timeout)
    except (TypeError, ValueError, OverflowError):
        log("debug", f"Ignoring invalid continuation timeout: {raw_timeout}")
        return None


def parse_continuation_response(
    payload: JSONDict,
) -> ContinuationParseResult:
    """Parse a raw YouTube live-chat continuation API response."""
    if "error" in payload:
        summary = summarize_continuation_payload(payload)
        msg = (
            "YouTube continuation response contains an API error payload. "
            f"Summary: {summary}"
        )
        raise IncompleteContinuationError(
            msg,
        )

    info = multi_get(payload, "continuationContents", "liveChatContinuation")
    if not isinstance(info, dict) or not info:
        summary = summarize_continuation_payload(payload)
        msg = (
            "Unrecognized YouTube continuation response shape. "
            f"Summary: {summary}. "
            "Expected 'continuationContents.liveChatContinuation'."
        )
        raise IncompleteContinuationError(
            msg,
        )
    for key in ("actions", "continuations"):
        if key in info and not isinstance(info[key], list):
            msg = f"Expected a list for YouTube liveChatContinuation.{key}."
            raise IncompleteContinuationError(msg)
    token, click_tracking, raw_timeout, debug_info = _extract_next_continuation(info)
    if debug_info:
        debug_info = {
            **debug_info,
            "payload_summary": summarize_continuation_payload(payload),
        }

    return ContinuationParseResult(
        actions=get_list(info, "actions"),
        next_continuation=token,
        timeout_ms=_extract_timeout_ms(raw_timeout),
        is_end=token is None,
        click_tracking_params=click_tracking,
        debug_info=debug_info,
    )


__all__ = [
    "ContinuationParseResult",
    "UnknownContinuation",
    "find_unknown_continuations",
    "parse_continuation_response",
    "summarize_continuation_payload",
]
