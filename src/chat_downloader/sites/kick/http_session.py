# SPDX-License-Identifier: MIT

"""Kick HTTP-session backend selection."""

from __future__ import annotations

from typing import Any, Protocol, cast

import requests

from chat_downloader.debugging import logger
from chat_downloader.utils.retrieval_policy import active_policy

from .errors import KickError


class _KickSession(Protocol):
    """Minimal session interface owned by :class:`KickApiClient`."""

    trust_env: bool

    def get(self, url: str, **kwargs: object) -> requests.Response: ...

    def post(self, url: str, **kwargs: object) -> requests.Response: ...

    def close(self) -> None: ...


def create_kick_session(
    *,
    proxy: dict[str, str] | None = None,
    extra_headers: dict[str, str] | None = None,
    trust_env: bool = True,
) -> _KickSession:
    """Create a dedicated Kick API session with the first available backend."""
    session = _try_curl_cffi()
    if session is None and active_policy() is not None:
        # The fallbacks follow their own redirects and keep provider cookies.
        msg = "Bounded Kick retrieval requires curl-cffi."
        raise KickError(msg)
    if session is None:
        session = _try_cloudscraper()
    if session is None:
        session = _make_plain_session()
    if isinstance(session, requests.sessions.Session):
        session.headers["Accept-Encoding"] = "gzip, deflate"
    session.trust_env = trust_env
    if proxy:
        session.proxies.update(proxy)
    if extra_headers:
        session.headers.update(extra_headers)
    return cast("_KickSession", session)


def _try_curl_cffi() -> Any | None:
    """Try a curl-cffi session with its current Chrome TLS fingerprint."""
    try:
        from curl_cffi import requests as curl_requests

        session: Any = curl_requests.Session(
            impersonate="chrome", discard_cookies=active_policy() is not None
        )
        session.headers.update(_api_headers())
    except ImportError:
        logger.debug("curl-cffi unavailable; skipping impersonated Kick session.")
        return None
    else:
        return session


def forget_cookies(response: requests.Response | None) -> None:
    """Under a policy, drop the cookies that the client copies to a response."""
    if response is not None and active_policy() is not None:
        response.cookies.clear()
        response.headers.pop("Set-Cookie", None)


def clear_native_cookies(session: _KickSession) -> None:
    """Under a policy, empty the list that libcurl keeps besides the session's."""
    if active_policy() is None:
        return
    from curl_cffi import CurlOpt
    from curl_cffi.requests import Session

    if isinstance(session, Session):
        session.curl.setopt(CurlOpt.COOKIELIST, b"ALL")


def _try_cloudscraper() -> Any | None:
    """Try a cloudscraper session for simpler JavaScript challenges."""
    try:
        import cloudscraper

        session = cloudscraper.create_scraper()
        session.headers.update(_api_headers())
    except ImportError:
        logger.debug("cloudscraper unavailable; skipping Kick scraper session.")
        return None
    else:
        return session


def _make_plain_session() -> requests.Session:
    """Create the final plain-requests fallback."""
    session = requests.Session()
    session.headers.update(_plain_browser_headers())
    return session


def _api_headers() -> dict[str, str]:
    """Return provider-specific headers without overriding backend identity."""
    return {
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://kick.com/",
        "DNT": "1",
    }


def _plain_browser_headers() -> dict[str, str]:
    """Return browser-like headers for the non-impersonating fallback."""
    return {
        **_api_headers(),
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/143.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
