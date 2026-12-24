# SPDX-License-Identifier: MIT

"""The child's main loop in this process, with pipes instead of a server."""

from __future__ import annotations

import json
import logging
import os
import select
import sys
import threading
import time
import warnings
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import pytest

from chat_downloader.mcp_server import diagnostics, limits, worker
from chat_downloader.mcp_server.collector import Collector
from chat_downloader.mcp_server.query import ChatQuery
from tests.mcp_helpers import Record, chat_record, eventually, lines

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


class Job:
    """A job whose work is one function of the test."""

    def __init__(
        self,
        work: Callable[[Job], None],
        describe: Callable[[str], Record] = lambda _reason: {},
    ) -> None:
        self.collector = Collector(ChatQuery(), max_messages=1, describe=describe)
        self.work = work
        self.ticks = 0
        self.cancelled = threading.Event()
        self.finished = threading.Event()

    def run(self) -> None:
        self.work(self)
        self.finished.set()

    def tick(self) -> None:
        self.ticks += 1

    def cancel(self) -> None:
        self.cancelled.set()


class Child:
    """Run the worker on a thread and speak its protocol over two pipes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stdin, self._server_out = os.pipe()
        self._server_in, self.stdout = os.pipe()
        self.timers: list[float] = []
        self.status: int | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self._open = {self.stdin, self._server_out, self._server_in}
        # The real timer would end the test process.
        monkeypatch.setattr(worker, "_exit_after", self.timers.append)
        # The test process can be larger than a child may become.
        monkeypatch.setattr(worker, "_resident_bytes", lambda: 0)
        monkeypatch.setattr(worker, "silence", lambda: None)
        monkeypatch.setattr(worker, "_TICK_SECONDS", 0.01)

    def _run(self) -> None:
        self.status = worker.main(self.stdin, self.stdout)

    def start(self, request: Record) -> None:
        self.thread.start()
        self.send(request)

    def send(self, request: Record) -> None:
        job = {**request, "deadline": time.monotonic() + 60}
        os.write(self._server_out, json.dumps(job).encode() + b"\n")

    def stop(self) -> None:
        self._close(self._server_out)

    def result(self) -> Any:
        output = self.output()
        assert output.count(b"\n") == 1
        return json.loads(output)

    def output(self) -> bytes:
        output = b""
        while select.select([self._server_in], [], [], 10)[0]:
            chunk = os.read(self._server_in, 65536)
            if not chunk:
                break
            output += chunk
        return output

    def join(self) -> int | None:
        self.thread.join(5)
        assert not self.thread.is_alive()
        return self.status

    def _close(self, descriptor: int) -> None:
        self._open.discard(descriptor)
        os.close(descriptor)

    def close(self) -> None:
        if self._server_out in self._open:
            self.stop()
        self.thread.join(5)
        for descriptor in list(self._open):
            self._close(descriptor)


@pytest.fixture
def child(monkeypatch: pytest.MonkeyPatch) -> Iterator[Child]:
    program = Child(monkeypatch)
    yield program
    program.close()


def use(monkeypatch: pytest.MonkeyPatch, work: Callable[[Job], None]) -> Job:
    job = Job(work)
    monkeypatch.setattr(worker, "Retrieval", lambda _request: job)
    return job


REQUEST: Record = {"tool": "get_chat"}


def test_a_result_is_sent_before_the_cleanup(
    monkeypatch: pytest.MonkeyPatch, child: Child
) -> None:
    def work(job: Job) -> None:
        job.collector.finish("completed")
        assert job.cancelled.wait(5)
        assert cleanup.wait(5)

    cleanup = threading.Event()
    job = use(monkeypatch, work)
    child.start(REQUEST)
    # The output ends with the result, although the job is still busy.
    assert child.result()["stop_reason"] == "completed"
    assert not job.finished.is_set()
    # Whether or not the server is still there, the cleanup has a limit.
    eventually(lambda: len(child.timers) == 2)
    assert child.timers[0] > 60
    assert child.timers[1] == limits.CLEANUP_SECONDS
    child.stop()
    cleanup.set()
    assert child.join() == 0
    assert len(child.timers) == 2
    assert job.finished.is_set()


@pytest.mark.parametrize("stopped", [False, True])
def test_the_exit_timer_runs_before_the_provider_is_asked_to_stop(
    monkeypatch: pytest.MonkeyPatch, child: Child, *, stopped: bool
) -> None:
    def work(job: Job) -> None:
        if not stopped:
            job.collector.finish("completed")
        assert job.cancelled.wait(5)

    timers: list[list[float]] = []
    job = use(monkeypatch, work)
    cancel = job.cancel

    def stop() -> None:
        timers.append(list(child.timers))
        cancel()

    monkeypatch.setattr(job, "cancel", stop)
    child.start(REQUEST)
    if stopped:
        eventually(lambda: job.ticks > 2)
        child.stop()
    child.result()
    assert child.join() == 0
    (before,) = timers
    assert before[1:] == child.timers[1:] == [limits.CLEANUP_SECONDS]


def test_the_exit_time_can_only_become_earlier(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[float] = []
    monkeypatch.setattr(worker, "_exit_after", started.append)
    last_exit = worker._LastExit(5)
    for seconds in (10, 3, 4):
        last_exit.within(seconds)
    assert started == [5, 3]


def test_a_finished_job_ends_the_child_without_a_stop(
    monkeypatch: pytest.MonkeyPatch, child: Child
) -> None:
    use(monkeypatch, lambda job: job.collector.finish("completed"))
    child.start(REQUEST)
    assert child.result()["stop_reason"] == "completed"
    assert child.join() == 0


def test_the_end_of_the_input_asks_for_a_result(
    monkeypatch: pytest.MonkeyPatch, child: Child
) -> None:
    job = use(monkeypatch, lambda job: assert_wait(job.cancelled))
    child.start(REQUEST)
    eventually(lambda: job.ticks > 2)
    child.stop()
    assert child.result()["stop_reason"] == "deadline"
    assert child.join() == 0
    assert job.finished.is_set()


def assert_wait(event: threading.Event) -> None:
    assert event.wait(5)


def exhaust(_job: object) -> None:
    raise MemoryError


@pytest.mark.parametrize(
    ("work", "resident", "reason"),
    [
        (lambda _job: None, 1, "provider_error"),
        (exhaust, 1, "resource_limit"),
        (
            lambda job: assert_wait(job.cancelled),
            limits.CHILD_RESIDENT_BYTES + 1,
            "resource_limit",
        ),
    ],
)
def test_a_job_without_a_result_gets_a_reason(
    monkeypatch: pytest.MonkeyPatch,
    child: Child,
    work: Callable[[Job], None],
    resident: int,
    reason: str,
) -> None:
    use(monkeypatch, work)
    monkeypatch.setattr(worker, "_resident_bytes", lambda: resident)
    child.start(REQUEST)
    assert child.result()["stop_reason"] == reason
    child.stop()
    assert child.join() == 0


def test_a_job_that_was_cancelled_during_the_start_does_not_run(
    monkeypatch: pytest.MonkeyPatch, child: Child
) -> None:
    job = use(monkeypatch, lambda _job: None)
    child.send(REQUEST)
    child.stop()
    child.thread.start()
    assert child.result()["stop_reason"] == "deadline"
    assert child.join() == 0
    assert not job.finished.is_set()


def test_a_broken_result_is_not_sent_but_cleaned_up(
    monkeypatch: pytest.MonkeyPatch, child: Child
) -> None:
    def work(job: Job) -> None:
        with suppress(MemoryError), job.collector.changing():
            raise MemoryError
        assert job.cancelled.wait(5)
        assert cleanup.wait(5)

    cleanup = threading.Event()
    job = use(monkeypatch, work)
    child.start(REQUEST)
    eventually(lambda: job.ticks > 2)
    child.stop()
    # The output ends without a result, although the job is still busy.
    assert child.output() == b""
    assert not job.finished.is_set()
    cleanup.set()
    assert child.join() == worker.EXIT_MEMORY
    assert job.finished.is_set()


@pytest.mark.parametrize("size", [10, 1_000_000])
def test_a_server_that_is_gone_does_not_prevent_the_cleanup(
    monkeypatch: pytest.MonkeyPatch, child: Child, size: int
) -> None:
    """A small result fails when the output is closed, a large one before that."""
    job = Job(
        lambda job: assert_wait(job.cancelled), lambda _reason: {"extra": "x" * size}
    )
    monkeypatch.setattr(worker, "Retrieval", lambda _request: job)
    child.start(REQUEST)
    eventually(lambda: job.ticks > 2)
    child._close(child._server_in)
    child.stop()
    assert child.join() == 0
    assert job.finished.is_set()
    assert child.timers[-1] == limits.CLEANUP_SECONDS


@pytest.mark.parametrize("resident", [0, limits.CHILD_RESIDENT_BYTES + 1])
def test_what_the_job_finds_comes_first(
    monkeypatch: pytest.MonkeyPatch, child: Child, resident: int
) -> None:
    """A sample is over, and its thread has ended or the process is too large."""
    job = use(monkeypatch, lambda _job: None)
    finish = job.collector.finish
    monkeypatch.setattr(job, "tick", lambda: finish("duration_reached"))
    monkeypatch.setattr(worker, "_resident_bytes", lambda: resident)
    child.start(REQUEST)
    assert child.result()["stop_reason"] == "duration_reached"


@pytest.mark.parametrize("failures", [1, 2])
def test_memory_may_end_while_a_result_is_built(
    monkeypatch: pytest.MonkeyPatch, child: Child, failures: int
) -> None:
    """The next attempt still knows the first reason."""
    attempts: list[str] = []

    def describe(reason: str) -> Record:
        attempts.append(reason)
        if len(attempts) <= failures:
            raise MemoryError
        return {}

    job = Job(lambda job: job.collector.finish("completed"), describe)
    monkeypatch.setattr(worker, "Retrieval", lambda _request: job)
    child.start(REQUEST)
    assert child.result()["stop_reason"] == "completed"
    assert child.join() == 0
    assert attempts == ["completed"] * (failures + 1)


def test_exhausted_memory_has_its_own_exit_status(
    monkeypatch: pytest.MonkeyPatch, child: Child
) -> None:
    monkeypatch.setattr(worker, "Retrieval", exhaust)
    child.start(REQUEST)
    assert child.join() == worker.EXIT_MEMORY
    # Such a child has not opened its output yet. Its exit closes it.
    os.close(child.stdout)


def test_an_archive_job_reads_its_descriptor(child: Child, tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    path.write_bytes(lines([chat_record(number) for number in range(3)]))
    with path.open("rb") as archive:
        child.start(
            {
                "descriptor": archive.fileno(),
                "position": {
                    "offset": 0,
                    "records": 0,
                    "state": "record",
                    "record_loss": False,
                },
                "keyword": None,
                "author": None,
                "message_types": None,
                "max_records": 100,
                "max_messages": 1,
                "offsets": [None, None],
                "timestamps": [None, None],
                "bucket_seconds": 60,
                "peak_count": 1,
                "deadline": 0.0,
            }
        )
        result = child.result()
        assert child.join() == 0
    assert (result["stop_reason"], result["matched"]) == ("completed", 3)
    assert len(result["messages"]) == 1


def test_the_exit_timer_has_a_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[float, bool]] = []

    def start(seconds: float, *, exit: bool) -> None:  # noqa: A002 — the real name
        started.append((seconds, exit))

    monkeypatch.setattr(worker.faulthandler, "dump_traceback_later", start)
    worker._exit_after(-5)
    worker._exit_after(3)
    assert started == [(1.0, True), (3, True)]


def test_the_resident_size_is_measured_in_bytes() -> None:
    before = worker._resident_bytes()
    kept = b"x" * (64 * limits.MIB)
    assert worker._resident_bytes() - before > 48 * limits.MIB
    del kept


def test_silence_drops_records_and_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    try:
        with warnings.catch_warnings(record=True) as caught:
            diagnostics.silence()
            logging.getLogger("chat_downloader").critical("private")
            warnings.warn("private", stacklevel=1)
    finally:
        logging.disable(logging.NOTSET)
    assert caught == caplog.records == []


def test_an_unhandled_error_is_reported_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, target = os.pipe()
    for owner, name in (
        (sys, "excepthook"),
        (sys, "unraisablehook"),
        (threading, "excepthook"),
    ):
        monkeypatch.setattr(owner, name, None)
    diagnostics.Diagnostics(target).install_hooks()

    def fail() -> None:
        raise RuntimeError("private")

    thread = threading.Thread(target=fail)
    thread.start()
    thread.join()
    sys.excepthook(RuntimeError, RuntimeError("private"), None)
    os.close(target)
    with os.fdopen(source, "rb") as stream:
        assert stream.read() == b"chat_downloader_mcp: internal error\n" * 2


def test_a_client_that_does_not_read_events_blocks_nothing() -> None:
    source, target = os.pipe()
    os.set_blocking(target, False)
    with suppress(BlockingIOError):
        while True:
            os.write(target, b"x" * 4096)
    os.set_blocking(target, True)
    events = diagnostics.Diagnostics(target, events=2)
    writer = threading.Thread(target=lambda: events.event("dropped"), daemon=True)
    writer.start()
    writer.join(5)
    blocked = writer.is_alive()
    # Later events arrive again. A dropped one does not count.
    while select.select([source], [], [], 0.1)[0]:
        os.read(source, 1 << 20)
    assert not blocked
    for _ in range(3):
        events.event("text")
    assert os.read(source, 1000) == b"chat_downloader_mcp: text\n" * 2
    os.close(source)
    os.close(target)


def test_diagnostics_are_bounded_and_survive_a_closed_stream() -> None:
    source, target = os.pipe()
    events = diagnostics.Diagnostics(target, events=2)
    for _ in range(3):
        events.event("text")
    os.close(target)
    assert os.read(source, 1000) == b"chat_downloader_mcp: text\n" * 2
    os.close(source)
    with suppress(OSError):
        os.close(target)
    diagnostics.Diagnostics(target).event("text")
