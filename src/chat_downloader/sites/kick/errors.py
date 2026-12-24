# SPDX-License-Identifier: MIT

"""Kick-specific error types.

Defined in their own module so low-level helpers (``api_client``,
``websocket_transport``) can raise them without importing the extractor, which
would create an import cycle.
"""

from __future__ import annotations

from typing import Protocol

from chat_downloader.errors import SiteError
from chat_downloader.utils.retrieval_policy import stop_at_limit


class _AttributedConnection(Protocol):
    """Fixed metadata exposed by a Kick realtime transport."""

    scope: str | None
    protocol: str


class KickError(SiteError):
    """Raised when an error occurs with a Kick channel or its chat."""


class KickCountryBlocked(KickError):
    """Raised when Kick reports that the request's country is blocked."""


class KickRealtimeRejected(KickError):
    """A realtime rejection that stops the current retrieval without reconnecting."""


class KickResourceLimit(KickError):
    """A resource limit prevented the operation from completing."""


def resource_limit(message: str) -> KickResourceLimit:
    """Build the error of a resource limit, unless it ends a bounded retrieval."""
    stop_at_limit()
    return KickResourceLimit(message)


class KickServerError(KickError):
    """Raised for transient Kick server problems.

    These include HTTP 429/5xx, unexpected redirects, and malformed or
    non-object JSON responses.

    Callers in the retry loop catch this type to trigger a back-off and
    another attempt, distinguishing it from terminal :class:`KickError`
    conditions such as a missing chatroom id.
    """

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        """Retain only the parsed server delay needed by retry callers."""
        super().__init__(message)
        self.retry_after = retry_after


class KickForwardHistoryRejected(KickError):
    """Raised for a validated rejection of forward history's start field."""


class KickVideoNotFound(KickError):
    """The requested video ID was absent from a metadata endpoint."""


class KickVideoRestricted(KickError):
    """The requested source VOD requires a channel subscription."""


class KickRealtimeDisconnect(ConnectionError):
    """A recoverable disconnect with a message and optional connection details.

    ``attribute_disconnect`` can supply a missing ``scope`` (chat or global)
    or ``protocol`` (centrifugo or pusher). Built-in transports set ``close_code``
    from the peer's WebSocket close frame when a valid status is available.
    """

    def __init__(
        self,
        message: str,
        *,
        close_code: int | None = None,
        scope: str | None = None,
        protocol: str | None = None,
    ) -> None:
        """Store the supplied message and connection details."""
        super().__init__(message)
        self.close_code = close_code
        self.scope = scope
        self.protocol = protocol


def attribute_disconnect(
    error: Exception, connection: _AttributedConnection
) -> Exception:
    """Attach a connection's scope and protocol to a recoverable disconnect.

    Terminal errors, which are not ``ConnectionError`` instances, pass through.
    """
    if isinstance(error, KickRealtimeDisconnect):
        error.scope = error.scope or connection.scope
        error.protocol = error.protocol or connection.protocol
        return error
    if not isinstance(error, ConnectionError):
        return error
    attributed = KickRealtimeDisconnect(
        str(error), scope=connection.scope, protocol=connection.protocol
    )
    attributed.__cause__ = error
    return attributed


def disconnect_details(error: BaseException) -> str:
    """Describe a disconnect's scope, protocol, and close code for debug logs."""
    scope = getattr(error, "scope", None) or "unknown"
    protocol = getattr(error, "protocol", None) or "unknown"
    code = getattr(error, "close_code", None)
    close_code = str(code) if type(code) is int else "unavailable"
    return f"scope={scope}, protocol={protocol}, close_code={close_code}"
