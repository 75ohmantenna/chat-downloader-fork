# SPDX-License-Identifier: MIT

"""Check the connection details and exception text in Kick disconnect logs."""

from __future__ import annotations

import struct
from threading import Event
from unittest.mock import MagicMock

import pytest
from websocket import ABNF, WebSocketConnectionClosedException

from chat_downloader.sites.kick import live_service
from chat_downloader.sites.kick import public_transport as pt
from chat_downloader.sites.kick import websocket_transport as wt
from chat_downloader.sites.kick.constants import CHAT_MESSAGE_EVENT
from chat_downloader.sites.kick.errors import (
    KickRealtimeDisconnect,
    KickResourceLimit,
    disconnect_details,
)
from tests.kick_helpers import (
    FakeDownloader,
    FakeTransport,
    FakeWebSocket,
    build_live_chat,
    fixture_frame,
    live_session,
    session_patch,
    stub_startup_history,
)

_REASON = b"PRIVATE_SENTINEL reason"


def _close_frame(payload: bytes) -> bytes:
    return bytes([0x80 | ABNF.OPCODE_CLOSE, len(payload)]) + payload


def _wire_websocket(wire: bytes) -> wt._BoundedWebSocket:
    received = bytearray(wire)

    def recv(size):
        result = bytes(received[:size])
        del received[:size]
        return result

    socket = MagicMock()
    socket.recv.side_effect = recv
    socket.gettimeout.return_value = 1
    connection = wt._BoundedWebSocket()
    connection.sock = socket
    connection.send = MagicMock()
    return connection


def _transport(connection, scope=None) -> wt.KickPusherTransport:
    transport = wt.KickPusherTransport(
        url="wss://example.test/", connector=lambda *_args, **_kwargs: connection
    )
    transport.scope = scope
    transport.connect(1)
    return transport


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (struct.pack("!H", 1001) + _REASON, 1001),
        (struct.pack("!H", 3000), 3000),
        (b"", None),
        # websocket-client rejects local-only and out-of-range statuses.
        (struct.pack("!H", 1006), None),
        (struct.pack("!H", 999), None),
    ],
)
def test_close_frame_status_is_retained_without_reason(payload, code) -> None:
    transport = _transport(_wire_websocket(_close_frame(payload)))

    with pytest.raises(KickRealtimeDisconnect) as raised:
        transport.recv()

    error = raised.value
    assert (error.close_code, error.protocol) == (code, "pusher")
    details = disconnect_details(error)
    assert details == (
        f"scope=unknown, protocol=pusher, close_code={code or 'unavailable'}"
    )
    assert "PRIVATE_SENTINEL" not in f"{error} {details}"


def test_close_status_survives_failed_close_reply() -> None:
    connection = _wire_websocket(_close_frame(struct.pack("!H", 4200) + _REASON))
    connection.send.side_effect = WebSocketConnectionClosedException("gone")
    transport = _transport(connection, scope="global")

    with pytest.raises(KickRealtimeDisconnect) as raised:
        transport.recv()

    assert disconnect_details(raised.value) == (
        "scope=global, protocol=pusher, close_code=4200"
    )


@pytest.mark.parametrize(
    "failure", [WebSocketConnectionClosedException("lost"), OSError("reset")]
)
def test_transport_failure_without_close_frame_reports_unavailable_code(
    failure,
) -> None:
    transport = _transport(FakeWebSocket([failure]))

    with pytest.raises(KickRealtimeDisconnect) as raised:
        transport.recv()

    assert raised.value.close_code is None
    assert raised.value.__cause__ is failure
    assert disconnect_details(raised.value).endswith("close_code=unavailable")


class _ReaderTransport:
    """Socket reader fake that fails once, or waits until it is stopped."""

    def __init__(
        self, scope: str, protocol: str, failure: Exception | None = None
    ) -> None:
        self.scope = scope
        self.protocol = protocol
        self.failure = failure
        self.stopped = Event()
        self.received_wire_bytes = 0

    def set_timeout(self, _timeout) -> None:
        pass

    def recv(self) -> dict[str, object] | None:
        if self.failure is not None:
            raise self.failure
        if self.stopped.wait(0.01):
            msg = "Kick WebSocket connection closed."
            raise KickRealtimeDisconnect(msg)
        return None

    def send_pong(self) -> None:
        pass

    def settle_input(self, _error=None, *, ended: bool = False) -> None:
        pass

    def request_stop(self) -> None:
        self.stopped.set()

    def close(self) -> None:
        pass


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    ("failure", "failed_index", "expected"),
    [
        (
            KickRealtimeDisconnect(
                "Kick WebSocket connection closed.", close_code=1000
            ),
            0,
            "scope=chat, protocol=centrifugo, close_code=1000",
        ),
        (
            ConnectionError("Kick realtime heartbeat or acknowledgement timed out."),
            1,
            "scope=global, protocol=pusher, close_code=unavailable",
        ),
    ],
)
def test_public_reader_attributes_disconnect_scope_and_protocol(
    failure, failed_index, expected
) -> None:
    public = pt.KickPublicTransport(
        username="slug", channel_id="123", public_events=False
    )
    readers = [
        _ReaderTransport("chat", "centrifugo"),
        _ReaderTransport("global", "pusher"),
    ]
    failed = readers[failed_index]
    readers[failed_index] = _ReaderTransport(failed.scope, failed.protocol, failure)
    public._transports = readers
    public._clients = [None, None]
    try:
        public.set_timeout(0.01)
        with pytest.raises(KickRealtimeDisconnect) as raised:
            while public.recv() is None:
                pass
    finally:
        public.close()

    error = raised.value
    assert disconnect_details(error) == expected
    assert str(error) == str(failure)


def test_reader_wraps_plain_disconnects_and_keeps_terminal_errors() -> None:
    public = pt.KickPublicTransport(username="slug", channel_id="123")
    plain = ConnectionError("Kick realtime closed a public feed.")
    terminal = KickResourceLimit("limit")
    for failure in (plain, terminal):
        public._read(_ReaderTransport("global", "centrifugo", failure), None)
    wrapped = public._reader_errors.get_nowait()
    assert isinstance(wrapped, KickRealtimeDisconnect)
    assert wrapped.__cause__ is plain
    assert disconnect_details(wrapped) == (
        "scope=global, protocol=centrifugo, close_code=unavailable"
    )
    assert public._reader_errors.get_nowait() is terminal


def _chat_frame():
    return fixture_frame(CHAT_MESSAGE_EVENT, "chat_message_event_data.json")


def _run_live(caplog, frame_iterator):
    caplog.set_level("DEBUG", logger=live_service.logger.name)
    with session_patch(live_session()), stub_startup_history():
        chat = build_live_chat(
            FakeDownloader(),
            transport_factory=FakeTransport,
            frame_iterator=lambda transport: frame_iterator(chat, transport),
        )
        return list(chat.chat)


def test_unexpected_disconnect_logs_metadata_and_reconnects(caplog) -> None:
    batches = iter(
        [
            [
                _chat_frame(),
                KickRealtimeDisconnect(
                    "Kick WebSocket connection closed.",
                    close_code=1001,
                    scope="global",
                    protocol="centrifugo",
                ),
            ],
            [],
        ]
    )

    def frames(_chat, _transport):
        for item in next(batches):
            if isinstance(item, Exception):
                raise item
            yield item

    messages = _run_live(caplog, frames)

    assert len(messages) == 1
    assert (
        "Kick WebSocket disconnected unexpectedly (scope=global, "
        "protocol=centrifugo, close_code=1001); reconnecting: "
        "Kick WebSocket connection closed."
    ) in caplog.text


def test_shutdown_disconnect_is_not_logged_as_unexpected(caplog) -> None:
    def frames(chat, _transport):
        yield _chat_frame()
        # Deadline and user shutdown request a stop before aborting sockets.
        chat.chat.request_stop()
        msg = "Kick WebSocket connection closed."
        raise KickRealtimeDisconnect(msg, scope="chat", protocol="centrifugo")

    messages = _run_live(caplog, frames)

    assert len(messages) == 1
    assert "disconnected unexpectedly" not in caplog.text
    assert "reconnect" not in caplog.text
