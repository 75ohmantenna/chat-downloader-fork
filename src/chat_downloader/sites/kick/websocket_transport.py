# SPDX-License-Identifier: MIT

"""Kick Pusher framing/IO: connect, subscribe, recv, pong, and close.

The Centrifugo transport subclasses ``KickPusherTransport`` to reuse its socket.

Only this module imports ``websocket-client``; isolation lets live_service use
fake connectors offline and swap dependencies without changing parsing or orchestration.
"""

from __future__ import annotations

import json
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Protocol, TypedDict, Unpack, cast
from urllib.parse import urlparse

from websocket import (
    ABNF,
    STATUS_NORMAL,
    WebSocket,
    WebSocketBadStatusException,
    WebSocketConnectionClosedException,
    WebSocketException,
    WebSocketPayloadException,
    WebSocketProtocolException,
    WebSocketTimeoutException,
    _handshake,
    create_connection,
)
from websocket._abnf import frame_buffer
from websocket._cookiejar import SimpleCookieJar

from chat_downloader.debugging import logger
from chat_downloader.redaction import capture_debug_sample
from chat_downloader.sites.proxy import open_proxied_tls_socket
from chat_downloader.utils.json_types import get_str
from chat_downloader.utils.retrieval_policy import (
    BodyMeter,
    DeliveryHold,
    active_policy,
    charge,
    report_loss,
)

from .constants import (
    CHATROOM_CHANNEL_TEMPLATE,
    KICK_DEBUG_SAMPLE_LIMIT,
    PUSHER_ERROR,
    PUSHER_PING,
    PUSHER_PONG,
    PUSHER_SUBSCRIBE,
)
from .errors import KickError, KickRealtimeDisconnect, resource_limit
from .pusher_discovery import _HttpClient, get_pusher_ws_url
from .resource_limits import (
    MAX_WEBSOCKET_MESSAGE_BYTES,
    MAX_WEBSOCKET_MESSAGE_FRAMES,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from websocket._dispatcher import DispatcherBase, WrappedDispatcher

    from chat_downloader.sites.proxy import _ProxySocket
    from chat_downloader.utils.json_types import JSONAny, JSONDict


class _ConnectionOptions(TypedDict, total=False):
    """Optional socket supplied to the WebSocket connection factory."""

    socket: _ProxySocket
    origin: str


class _WebSocketOptions(TypedDict, total=False):
    """Constructor options understood by websocket-client's socket wrapper."""

    get_mask_key: Callable[[int], bytes] | None
    sockopt: list[tuple[int, int, int | bytes]] | None
    sslopt: dict[str, object] | None
    fire_cont_frame: bool
    enable_multithread: bool
    skip_utf8_validation: bool
    dispatcher: DispatcherBase | WrappedDispatcher | None


class _WebSocketConnection(Protocol):
    """Minimal shape of a connected WebSocket object."""

    def settimeout(self, timeout: float | None) -> None: ...
    def send(self, data: str) -> None: ...
    def recv(self) -> str | bytes | None: ...
    def close(self) -> None: ...


class _PusherConnector(Protocol):
    """Callable that opens a WebSocket connection for the Kick transport."""

    def __call__(
        self,
        url: str,
        timeout: float | None,
        *,
        proxy_url: str | None = None,
    ) -> _WebSocketConnection | None: ...


class _KickTransport(Protocol):
    """Live feed lifecycle shared by legacy and negotiated transports."""

    # Input, or the end of the feed, that a retrieval policy counts as outstanding.
    delivery: DeliveryHold

    def connect(
        self, timeout: float | None, *, force_discover: bool = False
    ) -> None: ...
    def subscribe(self, chatroom_id: str) -> None: ...
    def set_timeout(self, timeout: float | None) -> float | None: ...
    def recv(self) -> JSONDict | None: ...
    def send_pong(self) -> None: ...
    def request_stop(self) -> None: ...
    def close(self) -> None: ...


_IDLE_WATCHDOG_SECONDS = 180.0
_MIN_RECEIVE_TIMEOUT_SECONDS = 1.0


_DATA_OPCODES = (ABNF.OPCODE_TEXT, ABNF.OPCODE_BINARY, ABNF.OPCODE_CONT)


def _is_control(first: int) -> bool:
    """Whether the first byte of a frame starts a PING or PONG for the library.

    It refuses reserved bits, and a PING that is fragmented or above 125 bytes.
    """
    opcode = first & 0x0F
    return not first & 0x70 and (
        opcode == ABNF.OPCODE_PONG or (opcode == ABNF.OPCODE_PING and first >= 0x80)
    )


class _BoundedFrameBuffer(frame_buffer):
    """Reserve wire lengths before websocket-client reads or joins payloads.

    websocket-client 1.x calls recv_length once per frame, before mask/payload
    reads, and retains that state across receive timeouts. Count control frames
    too: interleaved pings must not reset an unfinished message's budget.
    """

    def __init__(
        self, recv_fn: Callable[[int], bytes], *, skip_utf8_validation: bool
    ) -> None:
        """Initialize per-message reservations independently of frame resets."""
        super().__init__(recv_fn, skip_utf8_validation)
        self._message_bytes = 0
        self._message_frames = 0
        self._failed = False
        # The transport replaces this hold by its own.
        self.delivery = DeliveryHold()

    def arriving(self, data: bytes) -> None:
        """Hold a message, or the end of the connection, from its first byte on.

        The library never reads beyond one frame, so data without a header before
        it starts a frame. One that the library must refuse counts as a message.
        """
        if not data:
            self.delivery.take_end()
        elif self.header is None:
            first = b"".join((*self.recv_buffer, data))[0]
            if first & 0x0F == ABNF.OPCODE_CLOSE:
                self.delivery.take_end()
            elif not _is_control(first):
                self.delivery.take(unfinished=True)
        elif self.length is None and self.header[4] == ABNF.OPCODE_PING:
            # These bytes are the length. Zeros stand for the ones to come.
            size = 2 if self.header[6] == 126 else 8
            part = b"".join((*self.recv_buffer, data))
            if int.from_bytes(part.ljust(size, b"\0")) > 125:
                self.delivery.take(unfinished=True)

    def inside_close_frame(self) -> bool:
        """Whether the input so far ends before the end of a close frame."""
        if self.header is not None:
            return self.header[4] == ABNF.OPCODE_CLOSE
        part = b"".join(self.recv_buffer)
        return bool(part) and part[0] & 0x0F == ABNF.OPCODE_CLOSE

    def recv_frame(self) -> ABNF:
        """Keep a rejected socket terminal even if another receive is attempted."""
        if self._failed:
            self._limit()
        return super().recv_frame()

    def recv_length(self) -> None:
        """Reject excess declared length/fragments before reading any payload."""
        super().recv_length()
        # The base method guarantees these fields after decoding a wire header.
        header = cast("tuple[int, ...]", self.header)
        length = cast("int", self.length)
        self._message_bytes += length
        self._message_frames += 1
        if (
            self._message_bytes > MAX_WEBSOCKET_MESSAGE_BYTES
            or self._message_frames > MAX_WEBSOCKET_MESSAGE_FRAMES
        ):
            self._failed = True
            self._limit()
        if header[0] and header[4] in _DATA_OPCODES:
            self._message_bytes = 0
            self._message_frames = 0

    @staticmethod
    def _limit() -> None:
        msg = "Kick WebSocket resource limit exceeded; capture is incomplete."
        raise resource_limit(msg)


def _close_code(payload: object) -> int | None:
    """Return a close frame's numeric status; ignore its reason text.

    websocket-client rejects invalid statuses while reading the frame.
    """
    if not isinstance(payload, bytes) or len(payload) < 2:
        return None
    return int.from_bytes(payload[:2], "big")


class _BoundedWebSocket(WebSocket):
    """Use the library's real framing and IO with pre-allocation wire budgets."""

    def __init__(self, **options: Unpack[_WebSocketOptions]) -> None:
        """Replace the dependency's frame buffer before any socket reads."""
        super().__init__(**options)
        self.frame_buffer = _BoundedFrameBuffer(
            self._recv, skip_utf8_validation=options.get("skip_utf8_validation", False)
        )
        self.close_code: int | None = None

    def recv_frame(self) -> ABNF:
        """Retain the peer's close status, which ``recv()`` reports as empty.

        Record it before websocket-client sends its close reply, which can fail.
        Under a policy the connection ends here, because the reply can also block
        or time out like an idle read. ``close()`` then sends it.
        """
        frame = super().recv_frame()
        if frame.opcode == ABNF.OPCODE_CLOSE:
            self.close_code = _close_code(frame.data)
            if active_policy() is not None:
                msg = "The peer closed the connection."
                raise WebSocketConnectionClosedException(msg)
        return frame

    def pong(self, payload: str | bytes = "") -> None:
        """Under a policy, a reply that times out ends the connection.

        ``recv()`` sends it, so the timeout would look like an idle read, although
        it can leave an incomplete frame behind.
        """
        try:
            super().pong(payload)
        except (TimeoutError, WebSocketTimeoutException) as error:
            if active_policy() is None:
                raise
            msg = "Unable to answer a WebSocket ping in time."
            raise WebSocketConnectionClosedException(msg) from error

    def close(
        self,
        status: int = STATUS_NORMAL,
        reason: str | bytes = b"",
        timeout: float | None = 3,
    ) -> None:
        """Under a policy, do not wait for a reply: no reader is left for its input."""
        wait = timeout if active_policy() is None else 0
        super().close(status, reason, wait)


class _PolicyCookieJar(SimpleCookieJar):
    """Neither store nor send cookies while a retrieval policy is installed.

    websocket-client keeps one jar for the whole process. This one shares the
    content of the jar it replaces, so ordinary use continues with it unchanged.
    """

    def __init__(self, replaced: SimpleCookieJar) -> None:
        super().__init__()
        self.jar = replaced.jar

    def add(self, set_cookie: str | None) -> None:
        """Store a cookie from an upgrade response unless a policy forbids it."""
        if active_policy() is None:
            super().add(set_cookie)

    def get(self, host: str) -> str:
        """Return the cookies for an upgrade request, or none under a policy."""
        return super().get(host) if active_policy() is None else ""


class _ChargedSocket:
    """Charge every byte read from a socket, including the upgrade handshake."""

    def __init__(self, transport: _ProxySocket) -> None:
        self._transport = transport
        # The library keeps a refused upgrade with its body in memory.
        self._handshake = BodyMeter()
        # Once the handshake is over, the frame buffer holds input here.
        self.arriving: Callable[[bytes], None] | None = None

    def recv(self, buffer_size: int, /) -> bytes:
        data = self._transport.recv(buffer_size)
        if self.arriving is None:
            self._handshake.add(received=len(data))
        else:
            self.arriving(data)
            charge(received=len(data))
        return data

    def __getattr__(self, name: str) -> object:
        return getattr(self._transport, name)


def _forget_cookies(headers: dict[str, str] | None) -> None:
    """Under a policy, no handshake response keeps the cookies it brought."""
    if headers is not None and active_policy() is not None:
        headers.pop("set-cookie", None)


def _forget_rejection(error: BaseException) -> None:
    """Under a policy, keep only the status of a rejected handshake."""
    if isinstance(error, WebSocketBadStatusException) and active_policy() is not None:
        # The library formats all response headers into its message.
        error.args = (f"Handshake status {error.status_code}",)
        error.status_message = error.resp_headers = error.resp_body = None


def _connect_error_message(error: WebSocketException | OSError) -> str:
    """Return an actionable, credential-free WebSocket connection error."""
    if isinstance(error, WebSocketBadStatusException):
        status = error.status_code
        hint = ""
        if status == 403:
            hint = " The endpoint may be blocking this IP; try --proxy."
        return f"Kick WebSocket handshake returned HTTP {status}.{hint}"
    return f"Unable to open Kick WebSocket connection ({type(error).__name__})."


def _default_connector(
    url: str,
    timeout: float | None,
    *,
    proxy_url: str | None = None,
    origin: str | None = None,
) -> _WebSocketConnection:
    """Open a real ``websocket.WebSocket`` connection.

    Args:
        url: WebSocket endpoint URL to connect to.
        timeout: Socket timeout in seconds, or ``None`` to block.
        proxy_url: Optional HTTP, HTTPS, or SOCKS proxy URL.
        origin: Optional browser origin required by the negotiated provider.
    """
    socket_timeout = 10.0 if timeout is None else timeout
    parsed = urlparse(url)
    if parsed.scheme != "wss" or parsed.hostname is None:
        msg = f"Unsupported WebSocket URL: {url!r}"
        raise OSError(msg)
    proxy_socket = open_proxied_tls_socket(
        parsed.hostname,
        parsed.port or 443,
        timeout=socket_timeout,
        proxy_url=proxy_url,
    )
    charged = None if active_policy() is None else _ChargedSocket(proxy_socket)
    if charged is not None:
        proxy_socket = cast("_ProxySocket", charged)
        if not isinstance(_handshake.CookieJar, _PolicyCookieJar):
            _handshake.CookieJar = _PolicyCookieJar(_handshake.CookieJar)
    try:
        connection_options: _ConnectionOptions = {"socket": proxy_socket}
        if origin is not None:
            connection_options["origin"] = origin
        connection = create_connection(
            url,
            class_=_BoundedWebSocket,
            timeout=timeout,
            redirect_limit=0,
            **connection_options,
        )
    except BaseException as error:
        _forget_rejection(error)
        with suppress(OSError):
            proxy_socket.close()
        raise
    _forget_cookies(connection.getheaders())
    if connection.getstatus() != 101:
        with suppress(OSError):
            proxy_socket.close()
        msg = "Kick WebSocket handshake did not switch protocols."
        raise WebSocketException(msg)
    if charged is not None:
        frames = cast("_BoundedFrameBuffer", connection.frame_buffer)
        charged.arriving = frames.arriving
    return cast("_WebSocketConnection", connection)


def _wire_size(raw: str | bytes) -> int:
    return len(raw.encode("utf-8")) if isinstance(raw, str) else len(raw)


class SubscriptionAck(dict[str, "JSONAny"]):
    """A frame that acknowledges a subscription requested on its own socket.

    The type is assigned locally, so no received frame can claim it.
    """


class KickPusherTransport:
    """Manage a Kick Pusher WebSocket connection (framing/IO only)."""

    protocol = "pusher"
    scope: str | None = None

    def __init__(
        self,
        *,
        connector: _PusherConnector | None = None,
        url: str | None = None,
        proxy_url: str | None = None,
        pusher_http_client: _HttpClient | None = None,
        diagnostic_callback: Callable[[str], None] | None = None,
    ) -> None:
        """Initialize the transport.

        Args:
            connector: Opens ``(url, timeout, proxy_url=...)``; defaults to
                ``websocket-client``. Tests may inject a fake.
            url: Defaults to the cached or compiled-in Pusher URL.
            proxy_url: Optional HTTP, HTTPS, or SOCKS proxy URL.
            pusher_http_client: HTTP client used to discover the Pusher key.
            diagnostic_callback: Optional counter callback for malformed frames.
        """
        self._connector = connector or _default_connector
        self._url = url
        self._proxy_url = proxy_url
        self._pusher_http_client = pusher_http_client
        self._diagnostic_callback = diagnostic_callback
        self._ws: _WebSocketConnection | None = None
        # Under a policy, the input of the connection until its reader settles it.
        # Another thread can close the transport before that.
        self._frames_read: _BoundedFrameBuffer | None = None
        self.received_wire_bytes = 0
        self.delivery = DeliveryHold()

    def _record_diagnostic(self, name: str) -> None:
        """Record a transport diagnostic when a callback is configured."""
        if self._diagnostic_callback is not None:
            self._diagnostic_callback(name)

    def connect(
        self,
        timeout: float | None,
        *,
        force_discover: bool = False,
    ) -> None:
        """Open the WebSocket connection.

        Args:
            timeout: Initial socket timeout in seconds, or ``None`` to block.
            force_discover: Refresh the Pusher key if no endpoint URL was supplied.

        Raises:
            ConnectionError: If the underlying connection attempt fails.
        """
        self.close()
        try:
            url = self._url or get_pusher_ws_url(
                force_discover=force_discover,
                http_client=self._pusher_http_client,
            )
            websocket = self._connector(
                url,
                timeout,
                proxy_url=self._proxy_url,
            )
        except (WebSocketException, OSError) as error:
            msg = _connect_error_message(error)
            raise ConnectionError(msg) from error
        if websocket is None:
            msg = "Kick WebSocket connector returned no connection."
            raise ConnectionError(msg)
        self._ws = websocket
        if active_policy() is not None and isinstance(websocket, _BoundedWebSocket):
            # An unfinished message is outstanding from its first frame on.
            websocket.frame_buffer.delivery = self.delivery
            self._frames_read = websocket.frame_buffer

    def set_timeout(self, timeout: float | None) -> None:
        """Set the open socket's receive timeout in seconds; ``None`` blocks."""
        if self._ws is not None:
            try:
                self._ws.settimeout(timeout)
            except (WebSocketException, OSError) as error:
                msg = "Unable to configure Kick WebSocket timeout."
                raise ConnectionError(msg) from error

    def _send(self, payload: JSONDict) -> None:
        """JSON-encode and send a Pusher frame.

        Raises:
            ConnectionError: If the send fails.
        """
        if self._ws is None:
            msg = "Kick WebSocket is not connected."
            raise ConnectionError(msg)
        try:
            self._ws.send(json.dumps(payload))
        except (WebSocketException, OSError) as error:
            msg = "Lost connection while sending to Kick WebSocket."
            raise ConnectionError(msg) from error

    def subscribe(self, chatroom_id: str) -> None:
        """Subscribe to a public channel by numeric chatroom ID."""
        channel = CHATROOM_CHANNEL_TEMPLATE.format(chatroom_id=chatroom_id)
        self.subscribe_channels([channel])

    def subscribe_channels(self, channels: list[str]) -> None:
        """Subscribe to an explicit list of public feeds."""
        for channel in channels:
            self._send(
                {"event": PUSHER_SUBSCRIBE, "data": {"auth": "", "channel": channel}}
            )

    def send_pong(self) -> None:
        """Reply to a Pusher ping to keep the connection alive."""
        self._send({"event": PUSHER_PONG, "data": {}})

    def recv_raw(self) -> str | bytes | None:
        """Read one wire frame with shared, credential-free IO errors."""
        self.settle_input()
        if self._ws is None:
            msg = "Kick WebSocket is not connected."
            raise ConnectionError(msg)
        try:
            raw = self._ws.recv()
        except (TimeoutError, WebSocketTimeoutException):
            return None
        except (
            WebSocketConnectionClosedException,
            WebSocketException,
            OSError,
        ) as error:
            if isinstance(
                error, (WebSocketProtocolException, WebSocketPayloadException)
            ):
                report_loss()
            # A received close frame keeps its status if the close reply fails.
            msg = "Kick WebSocket connection closed."
            raise self._disconnect(msg) from error

        if not raw:
            if self._frames_read is not None:
                # Under a policy a close frame raises an error, so this is an
                # empty message.
                charge(records=1)
                report_loss()
            msg = "Kick WebSocket connection closed."
            raise self._disconnect(msg)
        # Hold the wire message until its reader has passed on every frame.
        self.delivery.take()
        return raw

    def settle_input(self, error: Exception | None = None) -> None:
        """Release the last wire message, but not the beginning of the next one.

        Only the thread that reads calls this, after it passed on every frame or
        after an error.
        """
        if error is None:
            self.delivery.settle()
        else:
            expected = isinstance(error, (ConnectionError, KickError))
            frames, self._frames_read = self._frames_read, None
            if frames is not None and frames.inside_close_frame():
                report_loss()
            self.delivery.abandon(failed=not expected)

    def _disconnect(self, message: str) -> KickRealtimeDisconnect:
        """Attach this connection's metadata and any recorded peer close status."""
        self.delivery.take_end()
        code = getattr(self._ws, "close_code", None)
        return KickRealtimeDisconnect(
            message,
            close_code=code if type(code) is int else None,
            scope=self.scope,
            protocol=self.protocol,
        )

    def recv(self) -> JSONDict | None:
        """Decode the next Pusher frame; skip timeouts and malformed input."""
        raw = self.recv_raw()
        if raw is None:
            return None
        charge(records=1)

        try:
            frame = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            self._record_diagnostic("invalid_websocket_frame_count")
            capture_debug_sample(
                "kick-unknown-websocket-shape",
                {"raw": raw, "reason": "invalid JSON"},
                sample_limit=KICK_DEBUG_SAMPLE_LIMIT,
            )
            logger.debug("Discarding malformed Kick WebSocket frame.")
            return None
        if not isinstance(frame, dict):
            self._record_diagnostic("invalid_websocket_frame_count")
            capture_debug_sample(
                "kick-unknown-websocket-shape",
                {"raw": frame, "reason": "decoded frame was not an object"},
                sample_limit=KICK_DEBUG_SAMPLE_LIMIT,
            )
            logger.debug("Discarding non-object Kick WebSocket frame.")
            return None
        # Envelope provenance is assigned locally. A wire field cannot mark
        # this frame as a synthetic REST snapshot.
        frame.pop("source", None)
        if not get_str(frame, "event"):
            report_loss()
        self.received_wire_bytes = _wire_size(raw)
        return cast("JSONDict", frame)

    def buffered_frames(self) -> Iterator[JSONDict]:
        """Iterate over decoded frames that no reader has taken yet."""
        return iter(())

    def ends_with(self, frame: JSONDict) -> bool:
        """Report that this frame, or an error behind it, ends the connection."""
        return frame.get("event") == PUSHER_ERROR

    def request_stop(self) -> None:
        """Wake a blocking receive before the owner closes the connection."""
        abort = getattr(self._ws, "abort", None)
        if callable(abort):
            with suppress(OSError, WebSocketException):
                abort()

    def close(self) -> None:
        """Close the WebSocket connection, ignoring errors."""
        if self._ws is None:
            return
        try:
            self._ws.close()
        except (WebSocketException, OSError) as error:
            logger.debug("Error closing Kick WebSocket: %s", error)
        finally:
            self._ws = None


def read_frames(
    transport: _KickTransport,
    *,
    idle_timeout: float = _IDLE_WATCHDOG_SECONDS,
) -> Generator[JSONDict, None, None]:
    """Yield frames from a connected transport, answering pings before yielding.

    This open-ended live loop is separate from orchestration for finite test fakes.
    Keepalive frames reach diagnostics; timed-out and malformed reads are skipped.

    Args:
        transport: Connected Pusher transport supplying frames and sending pongs.
        idle_timeout: Maximum seconds without a decoded frame before staleness.

    Raises:
        ConnectionError: If closed or stale (drives reconnect).
    """
    last_activity = time.monotonic()
    while True:
        frame = transport.recv()
        if frame is None:
            if time.monotonic() - last_activity >= idle_timeout:
                transport.delivery.take_end()
                logger.debug(
                    "Kick WebSocket idle watchdog expired after %ss; reconnecting.",
                    idle_timeout,
                )
                msg = "Kick WebSocket connection became idle."
                raise ConnectionError(msg)
            continue
        last_activity = time.monotonic()
        if frame.get("event") == PUSHER_PING:
            transport.send_pong()
        yield frame
