# SPDX-License-Identifier: MIT

"""Select and refresh Kick's public Pusher key for anonymous read-only chat.

The standalone Pusher transport uses a cached key or the compiled-in default.
A forced refresh scans homepage-linked scripts for ``NEXT_PUBLIC_PUSHER_KEY``
and caches the discovered key or the default. Negotiated public connections
receive their endpoint from Kick's realtime service.
"""

from __future__ import annotations

import contextlib
import re
import time
from itertools import islice
from typing import Protocol, cast
from urllib.parse import urljoin, urlsplit

import requests

from chat_downloader.errors import ParsingError
from chat_downloader.sites.http_policy import configure_bounded_session

#: Default public Pusher application key used by Kick chat.
#: This is not a secret; it grants only anonymous, read-only subscription to
#: public chatroom channels.
_PUSHER_DEFAULT_KEY = "32cbd69e4b950bf97679"
_DISCOVERY_REQUEST_TIMEOUT_SECONDS = 3.0
_DISCOVERY_TOTAL_TIMEOUT_SECONDS = 10.0
# Require a complete tag before searching its attributes for the bundle URL.
_SCRIPT = re.compile(r'<script\b(?=[^<>]*+>)[^<>]*\ssrc="([^"<>\s]+\.js)"')
_KEY_DEFAULT = re.compile(r'default\("([a-f0-9]{1,128})"\)')

#: Pusher WebSocket URL template, formatted with the resolved app key.
_PUSHER_WS_TEMPLATE = (
    "wss://ws-us2.pusher.com/app/{key}?protocol=7&client=js&version=7.6.0&flash=false"
)


class PusherKeyCache:
    """Injectable discovered-key cache; ``key`` is ``None`` until resolved.

    Tests can inject isolated instances instead of mutating shared module state.
    """

    def __init__(self) -> None:
        """Initialize an empty cache with no resolved key."""
        self.key: str | None = None


#: Process-wide cache used by :func:`resolve_pusher_key` when no cache is passed.
_pusher_key_cache = PusherKeyCache()


class _HttpResponse(Protocol):
    """Minimal response shape required by Pusher-key discovery."""

    status_code: int
    text: str


class _HttpClient(Protocol):
    """Minimal HTTP client shape required by Pusher-key discovery."""

    def get(
        self, url: str, *, timeout: float, allow_redirects: bool = False
    ) -> _HttpResponse: ...
    def close(self) -> None: ...


class _RequestsHttpClient:
    """Thin ``requests`` adapter used by default discovery."""

    def __init__(
        self,
        session: requests.Session | None = None,
        configured_timeout: tuple[float, float] | None = None,
    ) -> None:
        self._owns_session = session is None
        self._session = session or requests.Session()
        self._configured_timeout = configured_timeout
        if self._owns_session:
            if isinstance(self._session, requests.sessions.Session):
                configure_bounded_session(self._session)
                self._session.headers["Accept-Encoding"] = "gzip, deflate"
            self._session.headers.update(
                {
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html",
                }
            )

    def get(
        self, url: str, *, timeout: float, allow_redirects: bool = False
    ) -> _HttpResponse:
        effective_timeout: float | tuple[float, float] = timeout
        if self._configured_timeout is not None:
            effective_timeout = (
                min(self._configured_timeout[0], timeout),
                min(self._configured_timeout[1], timeout),
            )
        response = self._session.get(
            url,
            timeout=effective_timeout,
            allow_redirects=allow_redirects,
        )
        return cast("_HttpResponse", cast("object", response))

    def close(self) -> None:
        if self._owns_session:
            with contextlib.suppress(OSError, RuntimeError):
                self._session.close()


def _is_kick_origin(url: str) -> bool:
    """Require an unambiguous Kick HTTPS authority on the standard port."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(
        re.fullmatch(
            r"(?:[a-z0-9-]+\.)*kick\.com(?::443)?",
            parsed.netloc,
            re.IGNORECASE | re.ASCII,
        )
    )


def _bundle_key(text: str) -> str | None:
    # Scan disjoint sections so repeated markers cannot rescan the same suffix.
    for section in re.finditer(r"NEXT_PUBLIC_PUSHER_KEY[^}]*", text):
        match = _KEY_DEFAULT.search(text, section.start(), section.end())
        if match:
            return match[1]
    return None


def _discover_pusher_key(http_client: _HttpClient) -> str | None:
    """Scan Kick's homepage and JS bundles for a Pusher key.

    Returns ``None`` when no key can be found.
    """
    deadline = time.monotonic() + _DISCOVERY_TOTAL_TIMEOUT_SECONDS
    try:
        homepage = http_client.get(
            "https://kick.com/",
            timeout=_DISCOVERY_REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except (OSError, ParsingError, ValueError):
        return None
    if not 200 <= homepage.status_code < 300:
        return None

    for script in islice(_SCRIPT.finditer(homepage.text), 15):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            abs_url = urljoin("https://kick.com/", script[1])
        except ValueError:
            continue
        if not _is_kick_origin(abs_url):
            continue
        try:
            js_resp = http_client.get(
                abs_url,
                timeout=min(_DISCOVERY_REQUEST_TIMEOUT_SECONDS, remaining),
                allow_redirects=False,
            )
        except (OSError, ParsingError, ValueError):
            continue
        if not 200 <= js_resp.status_code < 300:
            continue
        key = _bundle_key(js_resp.text)
        if key is not None:
            return key

    return None


def resolve_pusher_key(
    *,
    force_discover: bool = False,
    http_client: _HttpClient | None = None,
    cache: PusherKeyCache | None = None,
) -> str:
    """Return the cached/compiled-in key without I/O, or discover on forced calls.

    Discovery considers up to 15 scripts and checks the remaining ten-second
    budget before each script request. A failed lookup stores the default key.

    Args:
        force_discover: Bypass cache and scan the live page, e.g. after a
            ``pusher:error`` indicating key rotation.
        http_client: Injectable client; defaults to a browser-like requests session.
        cache: Cache to read/populate; defaults to the shared process-wide cache.
    """
    key_cache = cache if cache is not None else _pusher_key_cache

    if not force_discover:
        if key_cache.key is None:
            key_cache.key = _PUSHER_DEFAULT_KEY
        return key_cache.key

    client = http_client or _RequestsHttpClient()
    try:
        key = _discover_pusher_key(client)
    finally:
        client.close()

    if key is None:
        key = _PUSHER_DEFAULT_KEY

    key_cache.key = key
    return key


def get_pusher_ws_url(
    *,
    force_discover: bool = False,
    http_client: _HttpClient | None = None,
) -> str:
    """Build the Pusher WebSocket URL from the current app key.

    Args:
        force_discover: Refresh from Kick's live JS; otherwise use cached/default
            key without I/O.
        http_client: HTTP client carrying downloader session settings.
    """
    key = resolve_pusher_key(
        force_discover=force_discover,
        http_client=http_client,
    )
    return _PUSHER_WS_TEMPLATE.format(key=key)
