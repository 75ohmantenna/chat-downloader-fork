# SPDX-License-Identifier: MIT

"""Base downloader implementation and shared low-level utilities."""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

from chat_downloader.debugging import log
from chat_downloader.models import (
    ChatRequest,
    SiteDefault,
    coerce_chat_request,
    get_field_default,
)

from ._manifest_fields import ManifestFields
from .retry import retry as perform_retry
from .session import ChatDownloaderSession, CookieSpec

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator, Mapping

    import requests

    from ._message_dedup import _ConsoleState


_handled_chat_request: ContextVar[ChatRequest | None] = ContextVar(
    "_handled_chat_request", default=None
)


class CaptureDiagnostics(NamedTuple):
    """A capture's counters and optional projection into its parent."""

    data: dict[str, object]
    on_update: Callable[[Mapping[str, object]], None] | None = None

    def publish(self) -> None:
        """Refresh the parent with this capture's current diagnostics."""
        if self.on_update is not None:
            self.on_update(self.data)


class _RequestDiagnosticsScope(NamedTuple):
    site: object
    request: ChatRequest
    capture: CaptureDiagnostics
    handoff: bool


_request_diagnostics_scope: ContextVar[_RequestDiagnosticsScope | None] = ContextVar(
    "_request_diagnostics_scope", default=None
)


def get_request_diagnostics(
    site: object, request: ChatRequest | None
) -> CaptureDiagnostics | None:
    """Return diagnostics bound to this provider and capture request."""
    scope = _request_diagnostics_scope.get()
    if scope is not None and scope.site is site and scope.request is request:
        return scope.capture
    return None


@contextmanager
def request_diagnostics_scope(
    site: object,
    request: ChatRequest,
    capture: CaptureDiagnostics | None = None,
    *,
    handoff: bool = False,
) -> Generator[CaptureDiagnostics]:
    """Bind synchronous setup and let dispatch delegate to a provider entry."""
    scope = _request_diagnostics_scope.get()
    if capture is None and scope is not None and scope.handoff:
        capture = get_request_diagnostics(site, request)
    if capture is None:
        capture = CaptureDiagnostics({})
    token = _request_diagnostics_scope.set(
        _RequestDiagnosticsScope(site, request, capture, handoff)
    )
    try:
        yield capture
    finally:
        _request_diagnostics_scope.reset(token)


@contextmanager
def handled_chat_request(request: ChatRequest) -> Generator[None]:
    """Identify a request whose generic options are handled by an outer call."""
    token = _handled_chat_request.set(request)
    try:
        yield
    finally:
        _handled_chat_request.reset(token)


def warn_unconfigured_chat_options(
    request: ChatRequest, *, supports_message_limit: bool = False
) -> None:
    """Warn about unused generic options without logging their values."""
    if _handled_chat_request.get() is request:
        return

    ignored = [
        item.name
        for item in fields(ChatRequest)
        if item.metadata.get("cli", {}).get("group")
        in {"termination", "format", "output"}
        and not (supports_message_limit and item.name == "max_messages")
        and getattr(request, item.name) != get_field_default(item)
    ]
    if ignored:
        log(
            "warning",
            f"Ignoring {', '.join(ignored)} in direct provider calls. "
            "Use ChatDownloader.get_chat() or ChatDownloader.get_chat_request() "
            "for these options.",
        )


class BaseChatDownloader:
    """Base class for site-specific chat downloaders."""

    _has_initial_auth_cookies: bool
    _cookie_rotation_warned: bool

    _NAME: str | None = None
    _MANIFEST_FIELDS = ManifestFields()

    # Buffer opening notices for providers that send negative offsets later.
    _REORDER_INITIAL_PREROLL: ClassVar[bool] = True

    # Status values that mark an ongoing or recently-ended live broadcast.
    # Sites that distinguish live from replay override this; the base default is
    # empty so the generic runtime never needs site-specific knowledge.
    _LIVE_STATUSES: ClassVar[frozenset[str]] = frozenset()

    # Status values that identify a stable, completed replay. Providers with
    # their own status vocabulary override this so generic capture policy does
    # not need provider-specific knowledge.
    _COMPLETED_REPLAY_STATUSES: ClassVar[frozenset[str]] = frozenset({"completed"})

    _SITE_DEFAULT_PARAMS: ClassVar[dict[str, Any]] = {
        "message_groups": ["messages"],
        "format": "default",
    }

    def __init__(self, **kwargs: Any) -> None:
        """Initialize session state for the downloader instance."""
        self._http = ChatDownloaderSession(**kwargs)
        self._has_initial_auth_cookies = self._has_auth_cookies
        self._cookie_rotation_warned = False
        self._request_diagnostics: dict[str, object] = {}

    @property
    def session(self) -> requests.Session:
        """Expose the underlying requests session for compatible site adapters."""
        return self._http.session

    @property
    def _http_timeout(self) -> tuple[float, float]:
        return self._http.timeout

    @property
    def _request_profile(self) -> str | None:
        return self._http.request_profile

    @property
    def _auto_profile_fallback(self) -> bool:
        return self._http.auto_profile_fallback

    @property
    def _twitch_client_id(self) -> str | None:
        return self._http.twitch_client_id

    @property
    def _session_closed(self) -> bool:
        return self._http.closed

    @property
    def _has_auth_cookies(self) -> bool:
        """Return whether authentication cookies are currently present."""
        return False

    def _check_cookie_rotation(self) -> None:
        """Warn once if the auth cookies have rotated away."""
        if (
            self._has_initial_auth_cookies
            and not self._has_auth_cookies
            and not self._cookie_rotation_warned
        ):
            log(
                "warning",
                "The provided authentication cookies are no longer valid. "
                "They may have been rotated by your browser as a security measure. "
                "Try exporting fresh cookies from your browser.",
            )
            self._cookie_rotation_warned = True

    def get_session_headers(self, key: str) -> str | None:
        """Return the current value of the named HTTP session header."""
        return self._http.get_header(key)

    def update_session_headers(self, new_headers: dict[str, str]) -> None:
        """Merge ``new_headers`` into the active HTTP session headers."""
        self._http.update_headers(new_headers)

    def replace_session_headers(
        self,
        new_headers: dict[str, str],
        managed_names: Iterable[str],
    ) -> None:
        """Replace generated session headers without losing user overrides."""
        self._http.replace_headers(new_headers, managed_names)

    def apply_request_profile(self, profile_name: str) -> bool:
        """Apply a named request profile to this session's headers."""
        return self._http.apply_request_profile(profile_name)

    def clear_cookies(self) -> None:
        """Remove all cookies from the active HTTP session."""
        self._http.clear_cookies()

    def set_cookie_value(
        self,
        domain: str,
        name: str,
        value: str,
        *,
        expire_time: int | None = None,
        port: str | None = None,
        path: str = "/",
        secure: bool = False,
        discard: bool = False,
        rest: dict[str, str] | None = None,
    ) -> None:
        """Set a cookie on the HTTP session.

        Args:
            domain: Cookie domain.
            name: Cookie name.
            value: Cookie value.
            expire_time: Unix timestamp for expiry, or None.
            port: Port restriction, or None.
            path: Cookie path scope.
            secure: Whether the cookie is secure-only.
            discard: Whether the cookie is a session cookie.
            rest: Additional cookie attributes.
        """
        self._http.set_cookie(
            CookieSpec(
                domain=domain,
                name=name,
                value=value,
                expire_time=expire_time,
                port=port,
                path=path,
                secure=secure,
                discard=discard,
                rest=rest,
            ),
        )

    def get_cookie_value(self, name: str, default: str | None = None) -> str | None:
        """Return the value of cookie ``name``, or ``default`` if absent."""
        return self._http.get_cookie(name, default)

    def close(self) -> None:
        """Close the HTTP session and release associated resources."""
        was_closed = self._http.closed
        self._http.close()
        if not was_closed:
            log("debug", "Session closed.")

    def _session_post(self, url: str, **kwargs: Any) -> requests.Response:
        response = self._http.post(url, **kwargs)
        self._check_cookie_rotation()
        return response

    def _session_get(self, url: str, **kwargs: Any) -> requests.Response:
        response = self._http.get(url, **kwargs)
        self._check_cookie_rotation()
        return response

    def get_site_value(self, value: Any) -> Any:
        """Resolve a ``SiteDefault`` to its site default; leave others unchanged."""
        if isinstance(value, SiteDefault):
            return self._SITE_DEFAULT_PARAMS.get(
                value.name,
                BaseChatDownloader._SITE_DEFAULT_PARAMS.get(value.name),
            )
        return value

    def is_live_status(self, status: str | None) -> bool:
        """Test ongoing/recent live status without exposing provider vocabularies.

        Sites distinguishing live from replay override ``_LIVE_STATUSES``;
        the generic runtime calls this hook.
        """
        return status in self._LIVE_STATUSES

    def is_completed_replay_status(self, status: str | None) -> bool:
        """Return whether ``status`` identifies a stable completed replay."""
        return status in self._COMPLETED_REPLAY_STATUSES

    def get_checkpoint_key(
        self, message: Mapping[str, object]
    ) -> tuple[str, str] | None:
        """Override a request-specific event ID for replay overlap matching only."""
        del message
        return None

    def resolve_live_format(self, format_name: str) -> str:
        """Map to a live-stream format variant; the base returns format_name unchanged.

        Generic runtime hook keeping site-specific live-format overrides with the site.
        """
        return format_name

    def get_console_state(self, message: Mapping[str, object]) -> _ConsoleState | None:
        """Identify optional state updates; the base never compacts messages."""
        del message
        return None

    @staticmethod
    def _coerce_chat_request(
        params_or_request: ChatRequest | dict[str, Any],
    ) -> ChatRequest:
        return coerce_chat_request(params_or_request)

    _VALID_URLS: ClassVar[dict[str, str]] = {}

    @classmethod
    def matches(cls, url: str) -> tuple[str, re.Match[str]] | None:
        """Return ``(handler_function_name, regex_match)`` or None if unmatched."""
        for function_name, regex in cls._VALID_URLS.items():
            if isinstance(regex, str):
                match = re.match(regex, url)
                if match and cls._has_valid_match_suffix(url, match.end()):
                    return function_name, match
        return None

    @staticmethod
    def _has_valid_match_suffix(url: str, match_end: int) -> bool:
        """Return whether unmatched text is only a URL suffix delimiter."""
        remainder = url[match_end:]
        if not remainder or remainder == "/":
            return True
        if remainder.startswith(("?", "#", "/?", "/#")):
            return True
        if remainder.startswith(("&", ";")):
            return "?" in url[:match_end]
        return False

    def generate_urls(self, **kwargs: Any) -> Iterator[str]:
        """Raise NotImplementedError by default for URL enumeration."""
        raise NotImplementedError

    @staticmethod
    def retry(
        attempt_number: int,
        *,
        max_attempts: int = 1,
        error: Exception | None = None,
        retry_timeout: float | None = None,
        text: Any = None,
        interruptible_retry: bool = True,
        request: ChatRequest | None = None,
    ) -> None:
        """Enforce the retry policy, sleeping or raising as appropriate.

        Args:
            attempt_number: Current 1-indexed attempt number.
            max_attempts: Total allowed attempts before giving up.
            error: The exception that triggered the retry, if any.
            retry_timeout: Sleep seconds; None uses exponential backoff.
            text: Extra context to include in log messages.
            interruptible_retry: Allow Enter to skip the sleep.
            request: The active ``ChatRequest``, used for per-request overrides.

        Raises:
            RetriesExceeded: When ``attempt_number >= max_attempts``.
        """
        perform_retry(
            attempt_number=attempt_number,
            max_attempts=max_attempts,
            error=error,
            retry_timeout=retry_timeout,
            text=text,
            interruptible_retry=interruptible_retry,
            request=request,
        )
