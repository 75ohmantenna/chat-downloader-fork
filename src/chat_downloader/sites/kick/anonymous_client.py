# SPDX-License-Identifier: MIT

"""Shared request rules for Kick clients that never send credentials."""

from __future__ import annotations

from contextlib import suppress
from time import monotonic
from typing import TYPE_CHECKING, ClassVar, Literal

from chat_downloader.debugging import logger

from .api_client import _classify_response, _decode_json
from .http_response import fetch_bounded_response

if TYPE_CHECKING:
    from chat_downloader.utils.json_types import JSONAny

    from .http_session import _KickSession


class AnonymousKickClient:
    """Own one login-free session and apply Kick's response policy to it.

    Requests have a body limit and refuse redirects. Debug lines name the
    resource and the outcome, never the URL or the payload.
    """

    _origin: ClassVar[str]
    _context: ClassVar[str]

    def __init__(self, session: _KickSession, timeout: tuple[float, float]) -> None:
        """Take over ``session`` until ``close``."""
        self._session = session
        self._timeout = timeout
        self._closed = False

    def _fetch(
        self,
        method: Literal["GET", "POST"],
        url: str,
        options: dict[str, object],
        *,
        resource: str,
    ) -> JSONAny:
        """Return decoded JSON; ``resource`` only labels the debug line."""
        if self._closed:
            msg = f"{type(self).__name__} is closed."
            raise RuntimeError(msg)
        started = monotonic()
        status = "transport_error"
        try:
            response, body_error = fetch_bounded_response(
                self._session,
                method,
                url,
                {**options, "timeout": self._timeout, "allow_redirects": False},
            )
            status = str(response.status_code)
        finally:
            logger.debug(
                "Kick HTTP resource=%s origin=%s status=%s elapsed=%.3fs",
                resource,
                self._origin,
                status,
                monotonic() - started,
            )
        _classify_response(
            response, context=self._context, resource="realtime", body_error=body_error
        )
        return _decode_json(response, context=self._context, resource="realtime")

    def close(self) -> None:
        """Release the session once, on the thread that owns its requests."""
        if not self._closed:
            self._closed = True
            with suppress(OSError, RuntimeError):
                self._session.close()
