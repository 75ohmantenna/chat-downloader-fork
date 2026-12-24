# SPDX-License-Identifier: MIT

"""Low-level Twitch IRC transport helpers."""

from __future__ import annotations

import socket
import time
from contextlib import suppress
from threading import Lock
from typing import TYPE_CHECKING, Any, cast

from urllib3.util.ssltransport import SSLTransport

from chat_downloader.debugging import debug_log, log
from chat_downloader.redaction import IrcDebugFrame, capture_debug_sample
from chat_downloader.sites.proxy import _ProxySocket, open_proxied_tls_socket
from chat_downloader.utils.retrieval_policy import (
    DeliveryHold,
    charge,
    report_loss,
)

from .constants import (
    IRC_ANONYMOUS_NICK,
    IRC_ANONYMOUS_PASSWORD,
    IRC_CAP_REQUEST,
    IRC_HOST,
    IRC_PORT,
    MESSAGE_REGEX,
    PONG_TEXT,
    TWITCH_DEBUG_SAMPLE_LIMIT,
)
from .irc_diagnostics import _is_benign_unmatched_irc_frame
from .irc_framing import _IrcFramer, _ObservationStart, is_reconnect
from .parsing.messages import _parse_irc_item

if TYPE_CHECKING:
    import re
    from collections.abc import Generator, Iterable

    from chat_downloader.models import ChatRequest
    from chat_downloader.redaction import BoundedSampleCapture

    from .irc_diagnostics import (
        _EventDiverseIrcFrameCapture,
        _TwitchLiveDiagnostics,
    )
    from .types import BadgeSet

_PROGRESS_LOG_INTERVAL_MESSAGES = 250
_MAX_IRC_FRAME_BYTES = 1024 * 1024  # 1 MiB, excluding CRLF
_PING_INTERVAL_SECONDS = 60
_LIVE_SNAPSHOT_INTERVAL_SECONDS = 60
_IDLE_WATCHDOG_SECONDS = 180
_MIN_RECEIVE_TIMEOUT_SECONDS = 1.0


def _create_irc_socket(
    connect_timeout: float = 10.0,
    proxy_url: str | None = None,
) -> _ProxySocket:
    """Create and return the Twitch IRC TLS socket."""
    return open_proxied_tls_socket(
        IRC_HOST,
        IRC_PORT,
        timeout=connect_timeout,
        proxy_url=proxy_url,
    )


def _match_irc_frames(
    frames: Iterable[str | None],
    diagnostics: _TwitchLiveDiagnostics,
) -> tuple[list[re.Match[str]], int]:
    """Observe completed lines, selecting parser matches and keepalive replies."""
    matches = []
    unmatched = []
    completed_ping_count = 0
    for frame in frames:
        charge(records=1)
        completed_ping_count += diagnostics.record_received_frame(frame)
        if frame is None:
            continue
        if (match := MESSAGE_REGEX.fullmatch(frame)) is not None:
            matches.append(match)
        else:
            unmatched.append(frame)

    if any(not _is_benign_unmatched_irc_frame(frame) for frame in unmatched):
        report_loss()
        raw = "\r\n".join(unmatched) + "\r\n"
        capture_debug_sample(
            "twitch-unknown-irc-shape",
            {"raw": IrcDebugFrame(raw)},
            sample_limit=TWITCH_DEBUG_SAMPLE_LIMIT,
        )
        # Save the sample first: debug_log() can raise under exit-on-debug modes.
        debug_log(f'No matches found in "\n{raw.strip()}\n"')
    return matches, completed_ping_count


def _parse_irc_matches(
    matches: list[re.Match[str]],
    badge_set: BadgeSet | None,
    message_count: int,
    successful_frame_capture: BoundedSampleCapture | None = None,
    event_frame_capture: _EventDiverseIrcFrameCapture | None = None,
    diagnostics: _TwitchLiveDiagnostics | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Parse IRC matches and update the running message count."""
    items: list[dict[str, Any]] = []
    reconnect = None
    for match in matches:
        item = _parse_irc_item(match, badge_set)
        raw_frame = f"{match.group(0)}\r\n"
        if successful_frame_capture is not None and successful_frame_capture.enabled:
            successful_frame_capture.capture(
                "twitch-irc-frame", {"raw": IrcDebugFrame(raw_frame)}
            )
        if event_frame_capture is not None:
            event_frame_capture.capture(
                raw_frame, item, match[2] or "RECONNECT", match[1] or ""
            )
        if item["action_type"] == "reconnect":
            # Deliver chat already read in this batch before reopening the socket.
            reconnect = item
        else:
            items.append(item)
        message_count += 1
        if diagnostics is not None:
            diagnostics.increment("parsed_irc_message_count")
            if item.get("message_type") == "room_state":
                diagnostics.increment("parsed_room_state_count")
            elif item.get("message_type") == "text_message":
                diagnostics.increment("parsed_text_message_count")
    if reconnect is not None:
        items.append(reconnect)
    return items, message_count


class TwitchChatIRC:
    """IRC socket connection manager for Twitch chat."""

    def __init__(
        self,
        *,
        connect_timeout: float = 10.0,
        proxy_url: str | None = None,
    ) -> None:
        """Open a socket and perform anonymous Twitch IRC setup."""
        self.socket = _create_irc_socket(connect_timeout, proxy_url)
        self.current_channel: str | None = None
        self._shutdown_lock = Lock()
        self._closed = False
        self._stop_requested = False

        try:
            # Registration precedes live cancellation ownership; keep it bounded.
            self.socket.settimeout(connect_timeout)
            self.send_raw(IRC_CAP_REQUEST)
            self.send_raw(f"PASS {IRC_ANONYMOUS_PASSWORD}")
            self.send_raw(f"NICK {IRC_ANONYMOUS_NICK}")
        except BaseException:
            with suppress(OSError):
                self.socket.close()
            raise

    def send_raw(self, string: str) -> None:
        """Send a raw IRC command without trailing CRLF, appending CRLF."""
        self.socket.sendall((string + "\r\n").encode("utf-8"))

    def recv(self, buffer_size: int) -> bytes | None:
        """Receive socket bytes, returning None at EOF."""
        return self.socket.recv(buffer_size) or None

    def join_channel(self, channel_name: str) -> None:
        """Send JOIN for a bare channel login unless already requested."""
        channel_lower = channel_name.lower()
        if self.current_channel != channel_lower:
            self.send_raw(f"JOIN #{channel_lower}")
            self.current_channel = channel_lower
            log("debug", "Sent Twitch IRC JOIN request.")

    def set_timeout(self, message_receive_timeout: float) -> None:
        """Set the socket timeout. The live service applies the minimum."""
        self.socket.settimeout(message_receive_timeout)

    def close_connection(self) -> None:
        """Close the IRC socket, sending QUIT on a normal close."""
        with self._shutdown_lock:
            if self._closed:
                return
            self._closed = True
            send_quit = not self._stop_requested
        try:
            if send_quit:
                self.send_raw("QUIT")
                shutdown = getattr(self.socket, "shutdown", None)
                if shutdown is not None:
                    shutdown(socket.SHUT_WR)
        except OSError:
            pass
        finally:
            with suppress(OSError):
                self.socket.close()

    def request_stop(self) -> None:
        """Interrupt a blocked receive without writing or racing final close."""
        with self._shutdown_lock:
            if self._closed or self._stop_requested:
                return
            self._stop_requested = True
            # HTTPS CONNECT wraps both TLS layers without exposing shutdown.
            transport = cast("SSLTransport | socket.socket | _ProxySocket", self.socket)
            while isinstance(transport, SSLTransport):
                transport = transport.socket
            with suppress(OSError):
                transport.shutdown(socket.SHUT_RDWR)


def _handle_ping(
    irc: TwitchChatIRC,
    completed_ping_count: int,
    diagnostics: _TwitchLiveDiagnostics | None = None,
) -> None:
    """Reply once per newly completed server PING frame."""
    for _ in range(completed_ping_count):
        try:
            irc.send_raw(PONG_TEXT)
        except OSError as e:
            msg = "Lost connection while sending PONG."
            raise ConnectionError(msg) from e
        if diagnostics is not None:
            diagnostics.increment("keepalive_pong_sent_count")


def _recv_irc(
    irc: TwitchChatIRC, buffer_size: int, delivery: DeliveryHold
) -> bytes | None:
    """Receive one chunk, mapping socket failures into reconnect errors."""
    try:
        data = irc.recv(buffer_size)
    except TimeoutError:
        raise
    except OSError as error:
        delivery.take_end()
        msg = "Twitch IRC receive failed; reconnecting."
        raise ConnectionError(msg) from error
    if data is None:
        delivery.take_end()
    else:
        delivery.take()
    return data


class _IrcConnectionHealth:
    """Track idle time and outgoing PINGs for one connection."""

    def __init__(
        self,
        irc: TwitchChatIRC,
        diagnostics: _TwitchLiveDiagnostics,
        delivery: DeliveryHold,
    ) -> None:
        self._irc = irc
        self._diagnostics = diagnostics
        self._delivery = delivery
        self._last_receive = time.monotonic()
        self._last_ping = self._last_receive
        self._ping_interval = _PING_INTERVAL_SECONDS
        diagnostics.start_snapshot_clock(self._last_receive)

    def received_chunk(self) -> None:
        """Reset idle time even when a chunk contains only a partial frame."""
        self._last_receive = time.monotonic()
        self._tick(self._last_receive)

    def receive_timed_out(self) -> None:
        """Service the connection before checking the idle deadline."""
        self._diagnostics.increment("receive_timeout_count")
        now = time.monotonic()
        expired = now - self._last_receive >= _IDLE_WATCHDOG_SECONDS
        if expired:
            # The service below can block, but the connection is already lost.
            self._delivery.take_end()
        self._tick(now)
        if expired:
            self._diagnostics.increment("idle_watchdog_expiration_count")
            log(
                "debug",
                "Twitch IRC idle watchdog expired after "
                f"{_IDLE_WATCHDOG_SECONDS}s; reconnecting.",
            )
            msg = "Twitch IRC connection became idle."
            raise ConnectionError(msg) from None

    def _tick(self, now: float) -> None:
        if now - self._last_ping > self._ping_interval:
            try:
                self._irc.send_raw("PING")
            except OSError as error:
                self._delivery.take_end()
                msg = "Lost connection while sending PING."
                raise ConnectionError(msg) from error
            self._diagnostics.increment("keepalive_ping_sent_count")
            self._last_ping = now

        snapshot = self._diagnostics.due_snapshot(now, _LIVE_SNAPSHOT_INTERVAL_SECONDS)
        if snapshot is not None:
            log("debug", snapshot)


def get_chat_messages_by_stream_id(
    irc: TwitchChatIRC,
    channel: str,
    params: ChatRequest | dict[str, Any],
    badge_set: BadgeSet | None = None,
    *,
    successful_frame_capture: BoundedSampleCapture | None = None,
    event_frame_capture: _EventDiverseIrcFrameCapture | None = None,
    diagnostics: _TwitchLiveDiagnostics | None = None,
    delivery: DeliveryHold | None = None,
) -> Generator[dict[str, Any], None, None]:
    """Yield live chat messages for a stream via IRC.

    ``delivery`` holds input until the consumer comes back for more. The caller
    abandons it together with a lost connection.
    """
    from chat_downloader.models import ChatRequest

    request = (
        params if isinstance(params, ChatRequest) else ChatRequest.from_kwargs(**params)
    )
    if diagnostics is None:
        from .irc_diagnostics import _TwitchLiveDiagnostics

        diagnostics = _TwitchLiveDiagnostics()
    buffer_size = request.buffer_size

    delivery = delivery or DeliveryHold()
    health = _IrcConnectionHealth(irc, diagnostics, delivery)
    diagnostics.expect_join_reply(channel)

    framer = _IrcFramer(_MAX_IRC_FRAME_BYTES)
    observation = _ObservationStart(framer, channel)
    message_count = 0
    while True:
        try:
            new_info = _recv_irc(irc, buffer_size, delivery)

            if new_info is None:
                msg = "Lost connection, reconnecting."
                raise ConnectionError(msg)
            charge(received=len(new_info))
            diagnostics.increment("received_irc_chunk_count")
            matches, completed_ping_count = _match_irc_frames(
                observation.lines(framer.feed(new_info)), diagnostics
            )
            delivery.take(unfinished=framer.inside_line())

            pong_error = None
            if completed_ping_count and not any(
                is_reconnect(match) for match in matches
            ):
                try:
                    _handle_ping(irc, completed_ping_count, diagnostics)
                except ConnectionError as error:
                    # Deliver accepted frames from this read before reconnecting.
                    pong_error = error

            if matches:
                items, message_count = _parse_irc_matches(
                    matches,
                    badge_set,
                    message_count,
                    successful_frame_capture,
                    event_frame_capture,
                    diagnostics,
                )
                yield from observation.deliver(items, matches)
            if pong_error is not None:
                # The caller reports the lost connection before it releases this.
                raise pong_error
            observation.require_channel()
            delivery.settle()

            observation.read_delivered(confirmed=diagnostics.join_confirmed)
            health.received_chunk()
        except TimeoutError:
            health.receive_timed_out()
