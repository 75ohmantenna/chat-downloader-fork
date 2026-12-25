# SPDX-License-Identifier: MIT

"""Shared fakes and fixture loaders for Kick site tests."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from chat_downloader.models import ChatRequest
from chat_downloader.sites.kick import (
    centrifugo_transport,
    live_service,
    websocket_transport,
)
from chat_downloader.sites.retry import retry as _perform_retry
from chat_downloader.utils.timed_generator import TimedGenerator

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from chat_downloader.sites.kick.websocket_transport import _KickTransport

_FIXTURES = Path(__file__).parent / "fixtures" / "kick"
# The chat feed of the chatroom in ``channel_live.json``.
PRIMARY_CHANNEL = "chatrooms.54321.v2"


@contextmanager
def deadlines_held_until(event: threading.Event) -> Generator[None]:
    """Keep TimedGenerator deadlines created here from firing before ``event``.

    TimedGenerator arms its timers when it is constructed, so on a loaded host a
    short deadline can expire before the worker reaches the code under test.
    """

    class _HeldTimer(threading.Timer):
        def run(self) -> None:
            event.wait(60)
            super().run()

    with patch("chat_downloader.utils.timed_generator.threading.Timer", _HeldTimer):
        yield


def load_fixture(name: str) -> Any:
    """Load and decode a JSON fixture from ``tests/fixtures/kick``."""
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def load_text_fixture(name: str) -> str:
    """Load a raw text fixture from ``tests/fixtures/kick``."""
    return (_FIXTURES / name).read_text(encoding="utf-8")


def assert_replay_contract(messages, expected):
    """Check independently recorded IDs, fields and chronological delivery.

    Recorded history timestamps have second precision. Messages at the same
    timestamp have no asserted relative order, but each ID must occur once.
    """
    assert expected, "A replay contract must contain independently known messages."
    assert len(messages) == len(expected)
    by_id = {message["message_id"]: message for message in messages}
    assert by_id.keys() == expected.keys()
    timestamps = [message["timestamp"] for message in messages]
    assert timestamps == sorted(timestamps)
    for message_id, fields in expected.items():
        assert {"timestamp", "time_in_seconds"} <= fields.keys()
        message = by_id[message_id]
        assert message["message_type"] == "text_message"
        assert {key: message[key] for key in fields} == fields


def assert_live_delivery(chat, *, timeout=20):
    """Receive a confirmed socket application record, not just setup or history."""
    received = 0
    stream = TimedGenerator(chat.chat, timeout=timeout)
    try:
        for message in stream:
            assert isinstance(message.get("message_type"), str)
            received += 1
            state = chat.diagnostics
            keys = (
                "preloaded_emitted_count",
                "startup_backfill_emitted_count",
                "reconnect_backfill_emitted_count",
                "synthetic_frame_count",
                "public_subscription_count",
            )
            assert all(type(state[key]) is int and state[key] >= 0 for key in keys)
            non_socket = sum(state[key] for key in keys[:-1])
            if state["public_subscription_count"] > 0 and received > non_socket:
                return
    finally:
        stream.close()
    subscriptions = chat.diagnostics["public_subscription_count"]
    assert type(subscriptions) is int, "Kick realtime subscription count was invalid."
    assert subscriptions > 0, "Kick realtime subscription was not confirmed."
    raise AssertionError("Kick socket application publication was not received.")


class FakeResponse:
    """Minimal stand-in for ``requests.Response``."""

    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        *,
        text: str | None = None,
        content_type: str = "application/json",
        malformed: bool = False,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = {"Content-Type": content_type}
        if text is None:
            text = json.dumps(payload) if payload is not None else ""
        self.text = text
        self._malformed = malformed

    def json(self) -> Any:
        if self._malformed:
            raise json.JSONDecodeError("bad json", self.text or "", 0)
        return self._payload

    def iter_content(self, chunk_size=16 * 1024):
        """Expose a real byte-stream contract for bounded HTTP consumers."""
        content = self.text.encode("utf-8") or b"bad JSON"
        for start in range(0, len(content), chunk_size):
            yield content[start : start + chunk_size]

    def close(self):
        self.closed = True


class FakeKickSession:
    """Stand-in for the session returned by ``create_kick_session``.

    Mimics ``requests.Session.get()`` by returning :class:`FakeResponse`
    objects and tracks requested URLs for test assertions.
    """

    def __init__(self, responses: list[Any] | None = None) -> None:
        self._responses = list(responses or [])
        self.trust_env = True
        self.requested_urls: list[str] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.close_calls = 0

    def get(self, url: str, **kwargs: Any) -> Any:
        self.requested_urls.append(url)
        self.calls.append((url, kwargs))
        result = self._responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def close(self) -> None:
        self.close_calls += 1


class FakeDownloader:
    """Downloader stub exposing only what the Kick helpers use."""

    retry = staticmethod(_perform_retry)

    def __init__(
        self,
        responses: list[Any] | None = None,
        *,
        connect_timeout: float = 10.0,
        read_timeout: float = 30.0,
    ) -> None:
        self._responses = list(responses or [])
        self.requested_urls: list[str] = []
        self._http_timeout = (connect_timeout, read_timeout)
        self._kick_api_client: Any | None = None

    @property
    def _kick_client(self) -> Any:
        """Lazily create the provider client so tests can patch its factory."""
        if self._kick_api_client is None:
            from chat_downloader.sites.kick.api_client import KickApiClient

            self._kick_api_client = KickApiClient(timeout=self._http_timeout)
        return self._kick_api_client

    def _session_get(self, url: str, **_kwargs: Any) -> Any:
        self.requested_urls.append(url)
        result = self._responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeWebSocket:
    """Fake ``websocket-client`` connection."""

    def __init__(
        self,
        recv_results: list[Any] | None = None,
        *,
        send_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self._recv_results = list(recv_results or [])
        self._send_error = send_error
        self._close_error = close_error
        self.sent: list[str] = []
        self.timeout: float | None = None
        self.closed = False

    def send(self, data: str) -> None:
        if self._send_error is not None:
            raise self._send_error
        self.sent.append(data)

    def recv(self) -> Any:
        result = self._recv_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def settimeout(self, timeout: float | None) -> None:
        self.timeout = timeout

    def close(self) -> None:
        if self._close_error is not None:
            raise self._close_error
        self.closed = True


class ClockedWebSocket(FakeWebSocket):
    """Move a fake transport clock to the scripted time of each receive."""

    def __init__(self, monkeypatch, receives):
        self._times = [seconds for seconds, _result in receives]
        super().__init__([result for _seconds, result in receives])
        self.now = self._times[0]
        clock = SimpleNamespace(monotonic=lambda: self.now)
        for module in (centrifugo_transport, websocket_transport):
            monkeypatch.setattr(module, "time", clock)

    def recv(self):
        self.now = self._times.pop(0)
        return super().recv()

    def read(self, transport):
        """Return each frame's time and event, and when and why reading ended."""
        frames = []
        try:
            for frame in websocket_transport.read_frames(transport):
                frames.append((self.now, frame["event"]))  # noqa: PERF401 — iteration raises
        except ConnectionError as error:
            return frames, (self.now, str(error))
        raise AssertionError("read_frames returned without an error.")


class FakeTransport:
    """Fake :class:`KickPusherTransport` for live-service orchestration tests."""

    def __init__(self, *, connect_errors: int = 0) -> None:
        self._connect_errors = connect_errors
        self.connected = False
        self.subscribed_to: str | None = None
        self.connect_timeout: float | None = None
        self.receive_timeout: float | None = None
        self.close_count = 0

    def connect(self, timeout: float | None) -> None:
        self.connect_timeout = timeout
        if self._connect_errors > 0:
            self._connect_errors -= 1
            msg = "fake connect failure"
            raise ConnectionError(msg)
        self.connected = True

    def set_timeout(self, timeout: float | None) -> None:
        self.receive_timeout = timeout

    def subscribe(self, chatroom_id: str) -> None:
        self.subscribed_to = chatroom_id

    def request_stop(self) -> None:
        self.connected = False

    def close(self) -> None:
        self.close_count += 1


def make_frame_iterator(
    batches: list[list[Any]],
) -> Callable[[_KickTransport], Generator[dict[str, Any], None, None]]:
    """Return a frame-iterator callable that yields successive ``batches``.

    Each batch is a list of frames; an :class:`Exception` instance within a
    batch is raised at that point (used to drive reconnect logic).
    """
    iterator = iter(batches)

    def frame_iterator(
        _transport: _KickTransport,
    ) -> Generator[dict[str, Any], None, None]:
        for item in next(iterator):
            if isinstance(item, Exception):
                raise item
            yield item

    return frame_iterator


def pusher_frame(event: str, data: Any) -> dict[str, Any]:
    """Build a Pusher frame whose ``data`` is a JSON-encoded string."""
    return {"event": event, "data": json.dumps(data)}


def primary_frame(event: str, data: Any) -> dict[str, Any]:
    """Build a frame from the primary chat feed, which can drive recovery."""
    return {**pusher_frame(event, data), "channel": PRIMARY_CHANNEL}


def raw_message(message_id, created_at=None, content="hi", **fields):
    message = {"id": message_id, "content": content, "type": "message"}
    if created_at is not None:
        message["created_at"] = created_at
    return {**message, **fields}


def message_page(messages, **pagination):
    return {"data": {"messages": messages, **pagination}}


def request(**overrides):
    return ChatRequest.from_kwargs(
        **{
            "url": "https://kick.com/examplechannel",
            "max_attempts": 2,
            "retry_timeout": 0,
            "interruptible_retry": False,
            **overrides,
        }
    )


def session_patch(session):
    return patch(
        "chat_downloader.sites.kick.api_client.create_kick_session",
        return_value=session,
    )


class WindowSession(FakeKickSession):
    """Serve subsequent empty five-second windows without consuming pin refresh."""

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        is_window = bool((kwargs.get("params") or {}).get("start_time"))
        if is_window and getattr(self, "_previous_window", False):
            self.calls.append((url, kwargs))
            self.requested_urls.append(url)
            return empty_response()
        result = super().get(url, **kwargs)
        self._previous_window = is_window
        return result


def empty_response():
    return FakeResponse(200, message_page([]))


def live_session(*responses):
    return WindowSession(
        [
            FakeResponse(200, load_fixture("channel_live.json")),
            *(responses or [empty_response()]),
        ]
    )


def build_live_chat(downloader: FakeDownloader, **kwargs: Any) -> Any:
    return live_service.get_chat_by_channel(
        downloader,
        "examplechannel",
        request(**kwargs.pop("request_kwargs", {})),
        **kwargs,
    )


def fake_live_chat(downloader, batches, *, transport_factory=FakeTransport, **kwargs):
    return build_live_chat(
        downloader,
        transport_factory=transport_factory,
        frame_iterator=make_frame_iterator(batches),
        **kwargs,
    )


@contextmanager
def stub_startup_history():
    """Isolate event/reconnect unit tests from initial HTTP history recovery.

    Startup composition tests opt into the real path with startup_history=True.
    """
    recover = live_service._iter_reconnect_backfill

    def recovery(downloader, channel_id, username, window, request, **kwargs):
        return (
            iter(())
            if window.startup
            else recover(downloader, channel_id, username, window, request, **kwargs)
        )

    with patch.object(live_service, "_iter_reconnect_backfill", side_effect=recovery):
        yield


@contextmanager
def live_chat(batches, *responses, session=None, startup_history=False, **kwargs):
    with (
        session_patch(session if session is not None else live_session(*responses)),
        nullcontext() if startup_history else stub_startup_history(),
    ):
        yield fake_live_chat(FakeDownloader(), batches, **kwargs)


def collect_live_chat(batches, *responses, **request_kwargs):
    with live_chat(batches, *responses, request_kwargs=request_kwargs) as chat:
        return chat, list(chat.chat)


@contextmanager
def live_clock(**kwargs):
    with (
        patch.object(live_service, "time", return_value=1_767_225_600),
        patch.object(live_service, "time_ns", **kwargs) as clock,
    ):
        yield clock


def fixture_frame(event, name):
    return pusher_frame(event, load_fixture(name))


def recovery_session(messages, *, pin_response=None):
    return live_session(
        empty_response(),
        FakeResponse(200, message_page(messages, cursor=None)),
        pin_response if pin_response is not None else empty_response(),
    )


def recovery_clock(times=(5.5, 12, 13.5)):
    return live_clock(
        side_effect=[
            1_767_225_600_000_000_000 + int(seconds * 1_000_000_000)
            for seconds in times
        ]
    )


def frame_series(event, count, payload):
    return [pusher_frame(event, payload(index)) for index in range(count)]


def successful_captures(captured, kind=""):
    label = f"kick-websocket-frame-{kind}"
    return [
        call
        for call in captured
        if (call[0][0] == label if kind else call[0][0].startswith(label))
    ]
