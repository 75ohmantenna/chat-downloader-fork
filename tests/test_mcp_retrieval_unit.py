# SPDX-License-Identifier: MIT

"""One URL request with a fake provider: cleanup, stop reasons and metadata."""

from __future__ import annotations

import threading
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from chat_downloader.errors import RetriesExceeded
from chat_downloader.mcp_server import limits, retrieval
from chat_downloader.mcp_server.retrieval import LiveSample, Retrieval
from chat_downloader.sites.models import Chat
from chat_downloader.utils.retrieval_policy import (
    charge,
    counting,
    hold_delivery,
    install_policy,
    observe_live,
    release_delivery,
    report_loss,
    stop_at_limit,
    stream_resolved,
)
from chat_downloader.utils.timed_generator import (
    _POLLING_STOP_EVENT,
    _PollingCancelled,
    polling_sleep,
)
from tests.mcp_helpers import VIDEO_URL, Record, chat_record, eventually

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from chat_downloader.models import ChatRequest

RECORDING = SimpleNamespace(is_completed_replay_status=lambda status: status == "past")
START = 1_700_000_000_000_000


class Source:
    """Iterate scripted messages; call the functions between them."""

    def __init__(self, steps: Iterator[object], events: list[str]) -> None:
        self._steps = steps
        self._events = events
        self.stopped = threading.Event()
        self.close_error: Exception | None = None
        self.stop_error: Exception | None = None

    def __iter__(self) -> Source:
        return self

    def __next__(self) -> object:
        for step in self._steps:
            if isinstance(step, BaseException):
                raise step
            if not callable(step):
                return step
            step()
        raise StopIteration

    def request_stop(self) -> None:
        self.stopped.set()
        if self.stop_error is not None:
            raise self.stop_error

    def close(self) -> None:
        if "chat closed" not in self._events:
            self._events.append("chat closed")
        if self.close_error is not None:
            raise self.close_error


class Provider:
    """Stand in for the downloader facade and record how it is used."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.options: Record = {}
        self.request: Any = None
        self.steps: list[object] = [chat_record(0), chat_record(1), chat_record(2)]
        self.fields: Record = {"status": "past", "id": "x", "title": "T"}
        self.setup: Callable[[], object] = lambda: None
        self.source: Any = None
        self.chat: Any = None

    def __call__(self, **options: object) -> Provider:
        self.options = options
        return self

    def get_chat_request(self, request: ChatRequest) -> Chat:
        self.request = request
        self.setup()
        self.source = Source(iter(self.steps), self.events)
        self.chat = Chat(self.source, **self.fields)
        self.chat.site = RECORDING
        return self.chat

    def close(self) -> None:
        self.events.append("downloader closed")


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[Provider]:
    fake = Provider()
    monkeypatch.setattr(retrieval, "ChatDownloader", fake)
    # A child ends after its call. Here, later tests run on this thread.
    token = _POLLING_STOP_EVENT.set(None)
    yield fake
    _POLLING_STOP_EVENT.reset(token)
    install_policy(None)


def job(**changes: object) -> Record:
    return {
        "tool": "get_chat",
        "site": "youtube.com",
        "url": VIDEO_URL,
        "kind": "video",
        "timeout_seconds": 30,
        "start_time": None,
        "end_time": None,
        "message_types": None,
        "max_messages": 50,
        "max_scan": 100,
        "full_reason": "message_limit",
        **changes,
    }


def monitor(**changes: Any) -> Record:
    """Build a job that starts now; ``spent`` seconds of its setup are over."""
    spent = changes.pop("spent", 0)
    wanted = job(tool="monitor_chat", site="twitch.tv", duration_seconds=20, **changes)
    del wanted["max_scan"], wanted["start_time"], wanted["end_time"]
    started = retrieval.time.monotonic() - spent
    return {**wanted, "deadline": started + wanted["timeout_seconds"]}


def retrieve(**changes: object) -> Record:
    call = Retrieval(job(**changes))
    call.run()
    return call.collector.result


# --- Cleanup and stop reasons -----------------------------------------------


def exceed_records() -> None:
    charge(records=limits.MAX_UPSTREAM_RECORDS + 1)


@pytest.mark.parametrize(
    ("steps", "changes", "reason", "partial"),
    [
        ([chat_record()], {}, "completed", False),
        ([chat_record(), chat_record()], {"max_messages": 1}, "message_limit", True),
        ([chat_record(), chat_record()], {"max_scan": 1}, "scan_limit", True),
        ([chat_record(), RetriesExceeded("x")], {}, "provider_error", True),
        ([chat_record(), OSError("x")], {}, "provider_error", True),
        ([chat_record(), _PollingCancelled()], {}, "provider_error", True),
        ([chat_record(), MemoryError()], {}, "resource_limit", True),
        ([chat_record(), stop_at_limit], {}, "resource_limit", True),
        ([chat_record(), exceed_records], {}, "resource_limit", True),
    ],
)
def test_every_end_closes_the_chat_before_the_downloader(
    provider: Provider,
    steps: list[object],
    changes: Record,
    reason: str,
    partial: bool,
) -> None:
    provider.steps = steps
    result = retrieve(**changes)

    assert provider.events == ["chat closed", "downloader closed"]
    assert result["stop_reason"] == reason
    assert result["partial"] is partial
    assert result["scanned"] == result["matched"] == len(result["messages"]) == 1
    assert result["record_loss"] is False


def test_a_failure_without_memory_is_a_limit(
    provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread cannot start, for example, and the provider reports that."""
    provider.steps = [RuntimeError("can't start new thread")]
    for ceiling, reason in ((1, "resource_limit"), (1 << 60, "provider_error")):
        monkeypatch.setattr(
            retrieval.resource, "getrlimit", lambda _kind, limit=ceiling: (limit, limit)
        )
        assert retrieve()["stop_reason"] == reason


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (RetriesExceeded("x"), "provider_error"),
        (_PollingCancelled(), "provider_error"),
        (MemoryError(), "resource_limit"),
        (None, "resource_limit"),
    ],
)
def test_a_failed_setup_closes_the_downloader(
    provider: Provider, error: BaseException | None, reason: str
) -> None:
    def fail() -> None:
        if error is None:
            stop_at_limit()
        else:
            raise error

    provider.setup = fail
    result = retrieve()

    assert provider.events == ["downloader closed"]
    assert result["stop_reason"] == reason
    assert result["stream"] is result["window"] is None
    assert result["scanned"] == 0


@pytest.mark.parametrize("error", [OSError("private"), KeyError("private")])
def test_a_failing_close_neither_changes_the_result_nor_skips_the_downloader(
    provider: Provider, error: Exception
) -> None:
    def break_close() -> None:
        provider.source.close_error = error

    provider.steps = [break_close, chat_record()]
    call = Retrieval(job(max_messages=1))
    # The chat ignores ordinary close errors. Others end only the worker thread.
    expected = pytest.raises(KeyError) if isinstance(error, KeyError) else nullcontext()
    with expected:
        call.run()

    assert provider.events == ["chat closed", "downloader closed"]
    assert call.collector.result["stop_reason"] == "message_limit"


def test_the_downloader_gets_no_personal_settings(provider: Provider) -> None:
    retrieve(start_time=10, end_time=20.5, timeout_seconds=5)

    assert provider.options == {
        "proxy": "",
        "connect_timeout": 5,
        "read_timeout": 5,
    }
    request = provider.request
    assert request.url == VIDEO_URL
    assert (request.start_time, request.end_time) == (10, 20.5)
    assert request.max_attempts == limits.MAX_ATTEMPTS
    assert request.interruptible_retry is False
    assert request.message_groups == ["all"]
    changed = {
        name
        for name, value in request.as_dict().items()
        if value != type(request)(url=VIDEO_URL).as_dict()[name]
    }
    assert changed <= {
        "end_time",
        "interruptible_retry",
        "max_attempts",
        "message_groups",
        "retry_timeout",
        "start_time",
    }


def test_filters_count_what_they_leave_out(provider: Provider) -> None:
    provider.steps = [
        lambda: charge(records=9),
        *(chat_record(number) for number in range(6)),
        chat_record(6, message_type="paid_message", message=3, timestamp="x"),
    ]
    result = retrieve(keyword="MESSAGE 1", bucket_seconds=60, full_reason=None)
    assert [message["text"] for message in result["messages"]] == ["message 1"]
    assert (result["scanned"], result["matched"]) == (7, 1)
    assert result["upstream_records"] == 9
    assert result["malformed_fields"] == 2
    assert result["statistics"]["types"] == [("text_message", 1)]

    provider.steps = [chat_record(message_type="paid_message"), chat_record()]
    result = retrieve(message_types=["paid_message"], author="NAME-0")
    assert (result["scanned"], result["matched"]) == (2, 1)
    assert result["messages"][0]["type"] == "paid_message"


# --- Completion -------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "diagnostics", "reason", "partial"),
    [
        ("past", {}, "completed", False),
        ("past", {"termination_reason": "completed"}, "completed", False),
        ("past", {"termination_reason": "empty_window"}, "completed", False),
        ("past", {"parse_error": 1}, "completed", True),
        ("past", {"history_complete": False}, "incomplete_history", True),
        (
            "past",
            {"termination_reason": "pagination_stalled"},
            "pagination_stalled",
            True,
        ),
        ("past", {"termination_reason": "anything"}, "incomplete_history", True),
        ("live", {}, "stream_ended", True),
        ("upcoming", {}, "stream_ended", True),
        ("post_live", {}, "replay_not_final", True),
        (None, {}, "replay_not_final", True),
    ],
)
def test_the_end_of_the_messages_is_not_always_complete(
    provider: Provider,
    status: str | None,
    diagnostics: Record,
    reason: str,
    partial: bool,
) -> None:
    provider.fields |= {"status": status, "diagnostics": diagnostics}
    result = retrieve()
    assert (result["stop_reason"], result["partial"]) == (reason, partial)
    assert result["record_loss"] is ("parse_error" in diagnostics)


def test_known_loss_makes_a_complete_replay_partial(provider: Provider) -> None:
    provider.steps = [chat_record(), report_loss]
    result = retrieve()
    assert result["stop_reason"] == "completed"
    assert result["record_loss"]
    assert result["partial"]


def test_the_first_cause_wins(provider: Provider) -> None:
    provider.steps = [chat_record(), exceed_records]
    call = Retrieval(job(max_messages=1))
    call.run()
    call.collector.finish("deadline")
    assert call.collector.result["stop_reason"] == "message_limit"

    provider.steps = [
        chat_record(),
        lambda: call.collector.finish("deadline"),
        chat_record(),
    ]
    call = Retrieval(job())
    call.run()
    assert call.collector.result["stop_reason"] == "deadline"
    assert call.collector.result["scanned"] == 1


# --- Metadata ---------------------------------------------------------------


def test_stream_information_reads_no_messages(provider: Provider) -> None:
    provider.steps = [AssertionError("read")]
    provider.fields |= {
        "duration": 61.5,
        "video_type": "video",
        "title": "a\nb" + "c" * 300,
        "start_time": START,
        "diagnostics": {"parse_error": 1},
    }
    call = Retrieval(
        {
            "tool": "get_stream_info",
            "site": "youtube.com",
            "url": VIDEO_URL,
            "kind": "video",
            "timeout_seconds": 30,
        }
    )
    call.run()
    result = call.collector.result
    assert provider.events == ["chat closed", "downloader closed"]
    assert (result["stop_reason"], result["partial"]) == ("completed", False)
    assert result["stream"] == {
        "id": "x",
        "title": "a b" + "c" * (limits.MAX_TITLE_CHARS - 4) + "…",
        "status": "past",
        "video_type": "video",
        "duration_seconds": 61.5,
        "is_live": False,
        "is_completed_replay": True,
        "started_at": "2023-11-14T22:13:20.000Z",
    }
    assert result["window"] == {
        "start_time": None,
        "end_time": None,
        "time_basis": "recording",
    }


def test_an_id_is_complete_or_unknown(provider: Provider) -> None:
    longest = "x" * limits.MAX_ID_CHARS
    for identifier in ("a", longest):
        provider.fields["id"] = identifier
        assert retrieve()["stream"]["id"] == identifier
    for identifier in (None, "", 7, longest + "x", "a\nb", "a\u202eb"):
        provider.fields["id"] = identifier
        assert retrieve()["stream"]["id"] is None


@pytest.mark.parametrize("status", ["live", "upcoming", "not_live", "unknown", None])
def test_a_clip_without_a_recording_is_not_read(
    provider: Provider, status: str | None
) -> None:
    """The provider would send the chat of the running stream instead."""
    provider.fields["status"] = status
    provider.steps = [AssertionError("read")]
    result = retrieve(kind="clip", start_time=4, end_time=6)
    assert (result["stop_reason"], result["partial"]) == ("replay_unavailable", True)
    assert (result["scanned"], result["window"]) == (0, None)
    assert result["stream"]["status"] == status
    assert provider.events == ["chat closed", "downloader closed"]
    result = retrieve(tool="get_stream_info", kind="clip")
    assert (result["stop_reason"], result["partial"]) == ("completed", False)

    # Without a recording, the offset of a message does not mean anything.
    provider.steps = [chat_record(1)]
    (message,) = retrieve()["messages"]
    assert "timestamp" in message
    assert "offset" not in message


@pytest.mark.parametrize("status", ["past", "was_live", "post_live"])
def test_a_clip_of_a_recording_is_read(provider: Provider, status: str) -> None:
    provider.fields["status"] = status
    result = retrieve(kind="clip")
    assert [message["offset"] for message in result["messages"]] == [0, 1, 2]


@pytest.mark.parametrize(
    ("start", "recording", "expected"),
    [
        (None, None, None),
        (0, None, None),
        (125.0, None, None),
        (999_999 * 1_000_000, None, None),
        (START, None, "2023-11-14T22:13:20.000Z"),
        (12.5, START, "2023-11-14T22:13:20.000Z"),
        (float("inf"), None, None),
        (253_402_300_800_000_000, None, None),
    ],
)
def test_only_absolute_start_times_are_reported(
    provider: Provider,
    start: float | None,
    recording: int | None,
    expected: str | None,
) -> None:
    provider.fields["start_time"] = start
    provider.steps = [
        lambda: setattr(provider.chat, "_recording_start_time", recording)
    ]
    result = retrieve()
    assert result["stream"]["started_at"] == expected


@pytest.mark.parametrize(
    ("duration", "recording", "expected"),
    [
        (None, None, None),
        (0, None, 0),
        (12.5, None, 12.5),
        (0.5, 60.0, 60.0),
        (float("inf"), None, None),
        (float("nan"), None, None),
        (-1, None, None),
        (10**400, None, None),
    ],
)
def test_only_usable_durations_of_the_whole_recording_are_reported(
    provider: Provider,
    duration: float | None,
    recording: float | None,
    expected: float | None,
) -> None:
    provider.fields["duration"] = duration
    provider.steps = [lambda: setattr(provider.chat, "_recording_duration", recording)]
    assert retrieve()["stream"]["duration_seconds"] == expected


def test_messages_without_a_time_are_counted_whatever_is_returned(
    provider: Provider,
) -> None:
    timed, stamped = {"time_in_seconds": 1}, {"timestamp": START, "message": "a"}
    provider.steps = [timed, stamped, stamped, {}]
    for changes in ({}, {"max_messages": 1, "full_reason": None}):
        result = retrieve(**changes)
        # Most of them have a timestamp.
        assert (result["matched"], result["untimed"]) == (4, 2)
    result = retrieve(tool="get_chat_stats", bucket_seconds=60)
    assert result["statistics"]["time_basis"] == "timestamp"
    assert (result["matched"], result["untimed"]) == (4, 2)
    result = retrieve(tool="search_chat", keyword="a")
    assert (result["matched"], result["untimed"]) == (2, 0)


def test_an_unresolved_channel_has_no_known_fields(provider: Provider) -> None:
    provider.fields = {"status": "upcoming", "title": 7}
    provider.steps = [lambda: setattr(provider.chat, "_metadata_pending", True)]
    result = retrieve()
    assert result["stop_reason"] == "stream_ended"
    assert result["stream"] is None

    provider.steps = []
    assert retrieve()["stream"]["title"] is None


def test_the_applied_window_is_reported(provider: Provider) -> None:
    def clamp() -> None:
        provider.chat._request_window = {
            "start_time": 0,
            "end_time": "0:30",
            "time_basis": "clip",
        }

    assert retrieve(start_time=5)["window"]["start_time"] == 5
    provider.steps = [clamp]
    window = {"start_time": 0, "end_time": 30, "time_basis": "clip"}
    assert retrieve(start_time=5, end_time=900)["window"] == window


# --- Cancellation -----------------------------------------------------------


def start(call: Retrieval) -> threading.Thread:
    thread = threading.Thread(target=call.run, daemon=True)
    thread.start()
    return thread


def test_a_cancel_wakes_a_wait_during_setup(provider: Provider) -> None:
    waiting = threading.Event()

    def wait() -> None:
        waiting.set()
        polling_sleep(60)

    provider.setup = wait
    call = Retrieval(job())
    thread = start(call)
    assert waiting.wait(5)
    call.collector.finish("deadline")
    call.cancel()
    thread.join(5)
    assert not thread.is_alive()
    assert provider.events == ["downloader closed"]
    assert call.collector.result["stop_reason"] == "deadline"


def test_a_cancel_before_the_first_message_reads_none(provider: Provider) -> None:
    provider.steps = [AssertionError("read")]
    call = Retrieval(job())
    provider.setup = call.cancel
    call.run()
    assert not call.collector.done.is_set()
    assert provider.events == ["chat closed", "downloader closed"]


@pytest.mark.parametrize("error", [None, OSError("x"), RuntimeError("x")])
def test_a_cancel_stops_an_idle_source(
    provider: Provider, error: Exception | None
) -> None:
    provider.steps = [chat_record(), lambda: provider.source.stopped.wait(5)]
    call = Retrieval(job())
    thread = start(call)
    eventually(lambda: call.collector.scanned == 1)
    provider.source.stop_error = error
    call.collector.finish("deadline")
    call.cancel()
    thread.join(5)
    assert not thread.is_alive()
    assert provider.events == ["chat closed", "downloader closed"]
    assert call.collector.result["scanned"] == 1


# --- Live samples -----------------------------------------------------------


class Clock:
    """Replace the monotonic clock of the retrieval module."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(retrieval, "time", SimpleNamespace(monotonic=self.read))

    def read(self) -> float:
        return self.now

    def forward(self, seconds: float) -> Callable[[], None]:
        def advance() -> None:
            self.now += seconds

        return advance


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


def connect() -> None:
    observe_live(active=True)


def disconnect() -> None:
    observe_live(active=False)


def sample(**changes: object) -> Record:
    call = Retrieval(monitor(**changes))
    call.run()
    call.tick()
    return call.collector.result


def test_a_sample_counts_from_the_confirmed_connection(
    provider: Provider, clock: Clock
) -> None:
    provider.fields["status"] = "live"
    provider.steps = [
        clock.forward(29.9),
        chat_record(0),
        connect,
        clock.forward(19.9),
        chat_record(1),
        clock.forward(0.1),
        chat_record(2),
    ]
    result = sample()
    assert result["stop_reason"] == "duration_reached"
    assert result["partial"] is False
    assert result["observed_seconds"] == 20.0
    assert result["before_observation"] == 1
    assert [message["text"] for message in result["messages"]] == ["message 1"]
    assert result["scanned"] == 1


@pytest.mark.parametrize("cause", ["gap", "loss", "outstanding", "reconnect"])
def test_a_sample_with_missing_input_is_partial(
    provider: Provider, clock: Clock, cause: str
) -> None:
    diagnostics: Record = {"reconnect_count": 0}
    causes: dict[str, list[object]] = {
        "gap": [disconnect, clock.forward(5), connect, connect],
        "loss": [report_loss],
        "outstanding": [hold_delivery],
        "reconnect": [lambda: diagnostics.update(reconnect_count=1)],
    }
    provider.fields |= {"status": "live", "diagnostics": diagnostics}
    provider.steps = [
        connect,
        clock.forward(5),
        *causes[cause],
        clock.forward(15),
        chat_record(),
    ]
    result = sample()
    assert result["stop_reason"] == "duration_reached"
    assert result["partial"]
    assert result["record_loss"] is (cause in {"loss", "reconnect"})
    assert result["observed_seconds"] == (15.0 if cause == "gap" else 20.0)


def test_messages_before_a_new_confirmation_are_left_out(
    provider: Provider, clock: Clock
) -> None:
    """A provider can deliver early messages of a new connection or stream."""
    provider.fields["status"] = "live"
    provider.steps = [
        connect,
        chat_record(0),
        disconnect,
        clock.forward(1),
        chat_record(1),
        connect,
        chat_record(2),
        AssertionError("read"),
    ]
    result = sample(max_messages=2)
    assert result["stop_reason"] == "message_limit"
    assert [message["text"] for message in result["messages"]] == [
        "message 0",
        "message 2",
    ]
    assert result["before_observation"] == 1


def test_messages_that_waited_during_a_loss_belong_to_the_sample(
    provider: Provider,
) -> None:
    """A provider can know of a loss before it has delivered what came earlier."""

    def notice() -> None:
        observe_live(active=False, delivered=False)

    provider.fields["status"] = "live"
    waiting = [chat_record(0), chat_record(1)]
    provider.steps = [connect, notice, *waiting, disconnect, chat_record(2)]
    result = sample()
    assert (result["scanned"], result["before_observation"]) == (2, 1)
    assert result["partial"]


@pytest.mark.parametrize(
    ("spent", "wait", "connected"),
    [(0, 29.9, True), (0, 30, False), (12, 17.9, True), (12, 18, False)],
)
def test_a_connection_after_the_setup_time_is_no_sample(
    provider: Provider, clock: Clock, spent: float, wait: float, connected: bool
) -> None:
    """The start of the child counts, and no check may run in between."""
    provider.fields["status"] = "live"
    provider.steps = [clock.forward(wait), connect, chat_record(), chat_record()]
    result = sample(spent=spent, max_messages=1)
    assert result["stop_reason"] == ("message_limit" if connected else "not_connected")
    assert result["scanned"] == int(connected)
    clock.forward(5)()
    assert result["observed_seconds"] == 0


def test_nothing_counts_behind_the_end_of_a_sample(
    provider: Provider, clock: Clock
) -> None:
    provider.fields["status"] = "live"
    provider.steps = [
        connect,
        clock.forward(33),
        disconnect,
        clock.forward(5),
        connect,
        chat_record(),
    ]
    result = sample()
    assert (result["stop_reason"], result["partial"]) == ("duration_reached", False)
    assert (result["scanned"], result["observed_seconds"]) == (0, 20.0)


@pytest.mark.parametrize("end", ["exhausted", "failed", "limited"])
@pytest.mark.parametrize(
    ("steps", "reason", "observed"),
    [
        ([30.01, "connect"], "not_connected", 0.0),
        ([30.01, "pending"], "discovery_unresolved", 0.0),
        (["connect", 20], "duration_reached", 20.0),
        (["connect", 25], "duration_reached", 20.0),
        # The provider ended first.
        (["connect", 19.9], None, 19.9),
    ],
)
def test_a_provider_that_ends_later_does_not_change_why_a_sample_ended(
    provider: Provider,
    clock: Clock,
    end: str,
    steps: list[Any],
    reason: str | None,
    observed: float,
) -> None:
    ends: dict[str, tuple[list[object], str]] = {
        "exhausted": ([], "stream_ended"),
        "failed": ([OSError("x")], "provider_error"),
        "limited": ([stop_at_limit], "resource_limit"),
    }
    actions: dict[object, object] = {
        "connect": connect,
        "pending": lambda: setattr(provider.chat, "_metadata_pending", True),
    }
    provider.fields["status"] = "live"
    last, own_reason = ends[end]
    provider.steps = [actions.get(step) or clock.forward(step) for step in steps]
    provider.steps += last
    result = sample()
    assert result["stop_reason"] == (reason or own_reason)
    assert result["observed_seconds"] == observed
    # A ceiling behind the end drops only input that no longer belongs to the sample.
    assert result["partial"] is (reason != "duration_reached")
    assert provider.events == ["chat closed", "downloader closed"]


def test_only_the_state_at_the_end_of_a_sample_counts(
    provider: Provider, clock: Clock
) -> None:
    """The provider goes on until the supervising thread notices the end."""
    diagnostics: Record = {"reconnect_count": 0}

    def count() -> None:
        counting()
        diagnostics.update(reconnect_count=1)

    def reconnect() -> None:
        disconnect()
        count()

    def step(at: float, action: Callable[[], object]) -> list[object]:
        return [lambda: setattr(clock, "now", 1000 + at), action]

    def receive() -> None:
        charge(records=1)
        hold_delivery()

    late: dict[str, Callable[[], object]] = {
        "receive": receive,
        "release": release_delivery,
        "loss": report_loss,
        "reconnect": reconnect,
        "count": count,
        "limit": stop_at_limit,
    }
    early: dict[str, tuple[Callable[[], object], bool, bool]] = {
        "idle": (lambda: None, False, False),
        "receive": (receive, True, False),
        "loss": (report_loss, True, True),
        "disconnect": (disconnect, True, False),
    }
    for before, (action, partial, record_loss) in early.items():
        for after in late.values():
            diagnostics.update(reconnect_count=0)
            provider.fields |= {"status": "live", "diagnostics": diagnostics}
            provider.steps = [connect, *step(19.99, action), *step(20.01, after)]
            result = sample()
            assert result["stop_reason"] == "duration_reached"
            connected = 19.99 if before == "disconnect" else 20
            assert result["observed_seconds"] == round(connected, 1)
            assert (result["partial"], result["record_loss"]) == (partial, record_loss)
            assert result["upstream_records"] == int(before == "receive")
            clock.now = 1000


def test_a_loss_between_two_reads_of_the_state_counts(
    provider: Provider, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider reports lost input first and releases it afterwards.

    Its thread did both just before the end, while the result was being built.
    """

    def lose_and_release(policy: Any) -> bool:
        policy.record_loss = True
        return True

    monkeypatch.setattr(
        retrieval.RetrievalPolicy, "caught_up", property(lose_and_release)
    )
    provider.fields["status"] = "live"
    provider.steps = [connect, clock.forward(20), chat_record()]
    result = sample()
    assert result["stop_reason"] == "duration_reached"
    assert (result["partial"], result["record_loss"]) == (True, True)


def test_a_sample_keeps_input_that_was_delivered(
    provider: Provider, clock: Clock
) -> None:
    provider.fields["status"] = "live"
    provider.steps = [
        connect,
        hold_delivery,
        chat_record(),
        release_delivery,
        clock.forward(20),
        chat_record(),
    ]
    result = sample()
    assert (result["partial"], result["scanned"]) == (False, 1)


def test_an_idle_sample_ends_without_a_message(
    provider: Provider, clock: Clock
) -> None:
    provider.fields["status"] = "live"
    provider.steps = [connect, lambda: provider.source.stopped.wait(5)]
    call = Retrieval(monitor())
    thread = start(call)
    eventually(lambda: call._policy.delivering)
    call.tick()
    assert not call.collector.done.is_set()
    clock.forward(20)()
    call.tick()
    call.cancel()
    thread.join(5)
    result = call.collector.result
    assert (result["stop_reason"], result["partial"]) == ("duration_reached", False)
    assert result["scanned"] == 0


@pytest.mark.parametrize(
    ("pending", "reason"), [(False, "not_connected"), (True, "discovery_unresolved")]
)
def test_a_source_that_never_connects_ends_the_sample(
    provider: Provider, clock: Clock, pending: bool, reason: str
) -> None:
    provider.fields["status"] = "upcoming"
    provider.steps = [
        lambda: setattr(provider.chat, "_metadata_pending", pending),
        clock.forward(limits.MONITOR_SETUP_SECONDS),
        chat_record(),
    ]
    result = sample()
    assert (result["stop_reason"], result["partial"]) == (reason, True)
    assert (result["scanned"], result["observed_seconds"]) == (0, 0.0)


def test_a_setup_without_a_chat_ends_the_sample(
    provider: Provider, clock: Clock
) -> None:
    call = Retrieval(monitor())
    call.tick()
    assert not call.collector.done.is_set()
    clock.forward(limits.MONITOR_SETUP_SECONDS)()
    call.tick()
    assert call.collector.result["stop_reason"] == "not_connected"
    assert call.collector.result["stream"] is None
    assert provider.events == []


@pytest.mark.parametrize("status", ["past", "post_live", None])
def test_a_stream_that_is_not_live_is_not_sampled(
    provider: Provider, status: str | None
) -> None:
    provider.fields["status"] = status
    # It has no messages, or it fails, or it must not be asked for them at all.
    for steps in ([], [OSError("x")], [AssertionError("read")]):
        provider.steps = steps
        result = sample()
        assert (result["stop_reason"], result["scanned"]) == ("not_live", 0)

    provider.steps = [lambda: stream_resolved(status), AssertionError("read")]
    provider.fields["status"] = "live"
    assert sample()["stop_reason"] == "not_live"


@pytest.mark.parametrize(("spent", "reason"), [(29, "not_live"), (31, "not_connected")])
def test_a_replay_that_is_found_too_late_is_a_missed_setup(
    provider: Provider, clock: Clock, spent: float, reason: str
) -> None:
    provider.fields["status"] = "past"
    provider.setup = clock.forward(spent)
    provider.steps = [AssertionError("read")]
    result = sample()
    assert (result["stop_reason"], result["scanned"]) == (reason, 0)

    # The policy reports the same stream before there is a chat.
    provider.setup = lambda: (clock.forward(spent)(), stream_resolved("past"))
    assert sample()["stop_reason"] == reason


@pytest.mark.parametrize(
    ("seconds", "reason"), [(19, "not_live"), (20, "duration_reached")]
)
def test_a_stream_that_ends_after_its_sample_does_not_change_the_reason(
    provider: Provider, clock: Clock, seconds: float, reason: str
) -> None:
    provider.fields["status"] = "live"
    provider.steps = [
        connect,
        clock.forward(seconds),
        lambda: setattr(provider.chat, "status", "post_live"),
        chat_record(),
    ]
    result = sample()
    assert (result["stop_reason"], result["scanned"]) == (reason, 0)
    assert result["observed_seconds"] == seconds


def test_a_message_limit_ends_a_sample_early(provider: Provider) -> None:
    provider.fields["status"] = "live"
    provider.steps = [connect, chat_record(), chat_record()]
    result = sample(max_messages=1)
    assert (result["stop_reason"], result["partial"]) == ("message_limit", True)


def test_reports_of_a_finished_call_only_affect_samples(provider: Provider) -> None:
    call = Retrieval(job())
    call.tick()
    assert not call.collector.done.is_set()
    call.run()
    assert "observed_seconds" not in call.collector.result
    assert provider.events[-1] == "downloader closed"


def test_a_sample_adds_up_its_connected_time(clock: Clock) -> None:
    timing = LiveSample(clock.now + 30, 240)
    timing.observing(False)
    clock.forward(25)()
    assert timing.outcome() is None
    assert timing.observed_seconds() == 0
    timing.observing(True)
    timing.observing(True)
    clock.forward(100)()
    timing.observing(False)
    assert timing.interrupted
    clock.forward(30)()
    timing.observing(True)
    clock.forward(109)()
    assert timing.outcome() is None
    assert timing.observed_seconds() == 209.0
    clock.forward(1)()
    assert timing.outcome() == "duration_reached"
