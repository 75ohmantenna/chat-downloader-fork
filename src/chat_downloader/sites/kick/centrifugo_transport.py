# SPDX-License-Identifier: MIT

"""Anonymous Centrifugo protocol with bounded acknowledgements and token refresh."""

from __future__ import annotations

import io
import json
import time
from collections import deque
from typing import TYPE_CHECKING, cast

from chat_downloader.utils.json_types import (
    get_bool,
    get_dict,
    get_int,
    get_str,
)
from chat_downloader.utils.retrieval_policy import (
    active_policy,
    charge,
    report_loss,
)

from .constants import (
    PUSHER_CONNECTION_ESTABLISHED,
    PUSHER_ERROR,
    PUSHER_PING,
    PUSHER_SUBSCRIPTION_SUCCEEDED,
)
from .errors import (
    KickRealtimeRejected,
    KickResourceLimit,
    KickServerError,
    resource_limit,
)
from .resource_limits import (
    MAX_CENTRIFUGO_BATCH_ENTRIES,
    MAX_CENTRIFUGO_QUEUED_FRAMES,
)
from .websocket_transport import KickPusherTransport, SubscriptionAck, _wire_size

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from chat_downloader.utils.json_types import JSONDict

    from .realtime_connection import KickRealtimeClient
    from .websocket_transport import _PusherConnector


def _batch_lines(raw: str | bytes) -> Iterator[str | bytes]:
    """Iterate a bounded batch without materializing a per-line list."""
    stream: Iterator[str | bytes] = (
        io.StringIO(raw) if isinstance(raw, str) else io.BytesIO(raw)
    )
    for count, line in enumerate(stream, 1):
        if count > MAX_CENTRIFUGO_BATCH_ENTRIES:
            msg = "Kick realtime batch resource limit exceeded; capture is incomplete."
            raise resource_limit(msg)
        yield line


def _batch_size(raw: str | bytes) -> int:
    """Count all entries of a batch, also beyond the limit of the iterator."""
    if isinstance(raw, str):
        return raw.count("\n") + (not raw.endswith("\n"))
    return raw.count(b"\n") + (not raw.endswith(b"\n"))


class KickCentrifugoTransport(KickPusherTransport):
    """Translate the website's JSON protocol to provider-independent event frames."""

    protocol = "centrifugo"

    def __init__(
        self,
        *,
        client: KickRealtimeClient,
        url: str | None = None,
        proxy_url: str | None = None,
        connector: _PusherConnector | None = None,
        diagnostic_callback: Callable[[str], None] | None = None,
    ) -> None:
        """Initialize the anonymous protocol state and its owning client."""
        super().__init__(
            url=url,
            proxy_url=proxy_url,
            connector=connector,
            diagnostic_callback=diagnostic_callback,
        )
        self.client = client
        self._commands: dict[int, tuple[str, str, float]] = {}
        self._next_id = 0
        self._frames: deque[tuple[JSONDict, int]] = deque()
        self._pending_error: ConnectionError | KickRealtimeRejected | None = None
        self._error_received = False
        self._resource_error: KickResourceLimit | None = None
        self._refresh_at = float("inf")
        self._heartbeat_at = float("inf")
        self._heartbeat_seconds = 180.0
        self._pong_required = False
        self._ack_timeout = 10.0

    def _command(self, kind: str, data: JSONDict, channel: str = "") -> None:
        self._next_id += 1
        self._commands[self._next_id] = (
            kind,
            channel,
            time.monotonic() + self._ack_timeout,
        )
        self._send({"id": self._next_id, kind: data})

    def connect(self, timeout: float | None, *, force_discover: bool = False) -> None:
        """Open the socket and authenticate only its anonymous connection."""
        self._commands.clear()
        self._frames.clear()
        self._pending_error = None
        self._error_received = False
        self._resource_error = None
        self._next_id = 0
        self._refresh_at = float("inf")
        self._heartbeat_seconds = 180.0
        self._pong_required = False
        super().connect(timeout, force_discover=force_discover)
        self._ack_timeout = max(timeout or 10.0, 1.0)
        self._heartbeat_at = time.monotonic() + self._heartbeat_seconds
        self._command(
            "connect",
            {
                "token": self.client.connection_token(),
                "name": "chat-downloader",
                "version": "1",
            },
        )

    def subscribe_channels(self, channels: list[str]) -> None:
        """Send one public subscription command per feed."""
        for channel in channels:
            self._command("subscribe", {"channel": channel}, channel)

    def send_pong(self) -> None:
        """Centrifugo ping is an empty JSON object, answered when requested."""
        if self._pong_required and self._pending_error is None:
            try:
                self._send({})
            except ConnectionError as error:
                # A failed pong must not overtake decoded publications.
                if not self._frames:
                    raise
                self._pending_error = error

    def has_buffered_input(self) -> bool:
        """Report queued frames or a deferred error, whether transient or terminal."""
        return bool(self._frames or self._pending_error is not None)

    def buffered_frames(self) -> Iterator[JSONDict]:
        """Iterate over the decoded rest of a batch."""
        return (frame for frame, _wire_bytes in self._frames)

    def ends_with(self, frame: JSONDict) -> bool:
        """Include an error that waits in or behind the decoded rest of a batch."""
        known = self._error_received or self._pending_error is not None
        return known or super().ends_with(frame)

    def _lease(self, result: JSONDict) -> None:
        if get_bool(result, "expires"):
            ttl = get_int(result, "ttl")
            if ttl < 1:
                msg = "Kick anonymous connection token has expired."
                raise ConnectionError(msg)
            self._refresh_at = time.monotonic() + max(ttl * 0.8, 0.1)

    def _reply(self, reply: JSONDict) -> JSONDict | None:
        command = self._commands.pop(get_int(reply, "id"), None)
        if command is None:
            msg = "Kick realtime returned an unexpected acknowledgement."
            raise ConnectionError(msg)
        kind, channel, _deadline = command
        error = get_dict(reply, "error")
        if error:
            if get_bool(error, "temporary"):
                msg = "Kick realtime returned a temporary command error."
                raise ConnectionError(msg)
            msg = "Kick realtime rejected a public connection command."
            raise KickRealtimeRejected(msg)
        result = reply.get(kind)
        if not isinstance(result, dict):
            msg = "Kick realtime acknowledgement omitted its result."
            raise ConnectionError(msg)
        if kind == "connect":
            self._lease(result)
            self._pong_required = get_bool(result, "pong")
            ping = get_int(result, "ping")
            self._heartbeat_seconds = ping + 10.0 if ping > 0 else 180.0
            self._heartbeat_at = time.monotonic() + self._heartbeat_seconds
            return {"event": PUSHER_CONNECTION_ESTABLISHED, "data": {}}
        if kind == "subscribe":
            frame: JSONDict = {
                "event": PUSHER_SUBSCRIPTION_SUCCEEDED,
                "channel": channel,
                "data": {},
            }
            # Only a policy tells replies to own commands from other frames.
            return frame if active_policy() is None else SubscriptionAck(frame)
        self._lease(result)
        return None

    def _publication(self, push: JSONDict) -> JSONDict | None:
        if "disconnect" in push or "unsubscribe" in push:
            advice = get_dict(push, "disconnect") or get_dict(push, "unsubscribe")
            code = get_int(advice, "code")
            if 3500 <= code < 4000 or 4500 <= code < 5000:
                msg = "Kick realtime permanently closed a public feed."
                raise KickRealtimeRejected(msg)
            msg = "Kick realtime closed a public feed."
            raise ConnectionError(msg)
        publication = get_dict(push, "pub")
        if not publication:
            self._record_diagnostic("invalid_websocket_frame_count")
            return None
        data = publication.get("data")
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict) or not get_str(data, "event"):
            self._record_diagnostic("invalid_websocket_frame_count")
            return None
        return {
            "event": get_str(data, "event"),
            "data": data.get("data"),
            "channel": get_str(push, "channel"),
        }

    def _queue_frame(self, frame: JSONDict, wire_bytes: int) -> None:
        if len(self._frames) >= MAX_CENTRIFUGO_QUEUED_FRAMES:
            msg = "Kick realtime queue resource limit exceeded; capture is incomplete."
            raise resource_limit(msg)
        self._frames.append((frame, wire_bytes))
        if frame["event"] == PUSHER_ERROR:
            self._error_received = True

    def _decode(self, raw: str | bytes) -> None:
        entries = 0
        if active_policy() is not None:
            # Count first: an entry of the batch can end its decoding.
            entries = _batch_size(raw)
            charge(records=entries)
        for position, line in enumerate(_batch_lines(raw), 1):
            try:
                item = json.loads(line)
                if not isinstance(item, dict):
                    self._record_diagnostic("invalid_websocket_frame_count")
                    continue
                if not item:
                    frame: JSONDict | None = {"event": PUSHER_PING, "data": {}}
                elif get_int(item, "id") > 0:
                    frame = self._reply(cast("JSONDict", item))
                else:
                    frame = self._publication(get_dict(item, "push"))
                if frame is not None:
                    self._queue_frame(frame, _wire_size(line))
            except (ConnectionError, KickRealtimeRejected) as error:
                self._pending_error = error
                if position < entries:
                    report_loss()
                return
            except (ValueError, TypeError):
                # Do not sample wire frames: connect/refresh replies can contain tokens.
                self._record_diagnostic("invalid_websocket_frame_count")

    def _receive_batch(self) -> None:
        try:
            raw = self.recv_raw()
            if raw is not None:
                self._heartbeat_at = time.monotonic() + self._heartbeat_seconds
                self._decode(raw)
        except KickResourceLimit as error:
            self._resource_error = error
            self._frames.clear()
            self.close()
            raise

    def recv(self) -> JSONDict | None:
        """Read batches, enforce command/heartbeat deadlines, and renew the lease."""
        if self._resource_error is not None:
            raise self._resource_error
        if self.has_buffered_input():
            return self._next_frame()
        # The reader has passed on the whole batch. Renewal below can block.
        self.settle_input()
        try:
            self._keep_alive()
        except Exception:
            self.delivery.take_end()
            raise
        self._receive_batch()
        return self._next_frame()

    def _keep_alive(self) -> None:
        """Fail if the server missed a deadline, and renew an expiring lease."""
        now = time.monotonic()
        if now >= self._heartbeat_at or any(
            now >= deadline for _kind, _channel, deadline in self._commands.values()
        ):
            msg = "Kick realtime heartbeat or acknowledgement timed out."
            raise ConnectionError(msg)
        if now >= self._refresh_at:
            self._refresh_at = float("inf")
            try:
                token = self.client.connection_token()
            except KickServerError as error:
                msg = "Kick anonymous token renewal failed temporarily."
                raise ConnectionError(msg) from error
            self._command("refresh", {"token": token})

    def _next_frame(self) -> JSONDict | None:
        if self._frames:
            frame, self.received_wire_bytes = self._frames.popleft()
            return frame
        if self._pending_error is not None:
            raise self._pending_error
        return None
