# SPDX-License-Identifier: MIT

"""Child processes: replies on time, bounded cleanup, slots and shutdown."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import anyio
import pytest

from chat_downloader.mcp_server import limits, supervisor
from chat_downloader.mcp_server.errors import Failure, ToolFailure
from chat_downloader.mcp_server.supervisor import Supervisor
from tests.mcp_children import before_import, contacted, program, with_setup
from tests.mcp_helpers import (
    MARKER,
    VIDEO_URL,
    Record,
    alive,
    archive_job,
    chat_record,
    children,
    eventually,
    lines,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

REPLY = 1.0
READ = "import sys, time, os; request = sys.stdin.readline()\n"
SLEEP = "time.sleep(3600)\n"

type Scenario = Callable[[Supervisor], Awaitable[Any]]


@pytest.fixture(autouse=True)
def no_leftovers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Use short reserves, and require that every test reaps its children."""
    monkeypatch.setattr(limits, "STOP_RESERVE_SECONDS", 0.4)
    monkeypatch.setattr(limits, "REPLY_RESERVE_SECONDS", 0.1)
    monkeypatch.setattr(limits, "SETTLE_SECONDS", 0.1)
    before = children()
    yield
    assert children() == before


def supervise(bootstrap: str, scenario: Scenario, cleanup: float = 1.0) -> Any:
    """Run a scenario against a supervisor and then shut it down."""

    async def main() -> Any:
        with anyio.fail_after(60):
            async with Supervisor(
                bootstrap=bootstrap, cleanup_seconds=cleanup
            ) as session:
                return await scenario(session)

    return anyio.run(main)


async def ask(session: Supervisor, timeout: float = 30.0, **request: object) -> Any:
    """Return the result of one call, or its failure."""
    try:
        return await session.call(request, time.monotonic(), timeout)
    except ToolFailure as failure:
        return failure.failure


def network_job(**changes: object) -> Record:
    return {
        "tool": "get_chat",
        "site": "youtube.com",
        "url": VIDEO_URL,
        "kind": "video",
        "timeout_seconds": 30,
        "max_messages": 50,
        "max_scan": 100_000,
        **changes,
    }


# --- What a child may answer ------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("print('{\"a\": [1]}')", {"a": [1]}),
        ("print('[1]')", Failure.WORKER_FAILED),
        ("print('junk')", Failure.WORKER_FAILED),
        ("print('{}', end='')", Failure.WORKER_FAILED),
        ("print('{}\\n{}')", Failure.WORKER_FAILED),
        ("print('{}', flush=True); time.sleep(0.2); print()", Failure.WORKER_FAILED),
        ("print('[' * 100_000)", Failure.WORKER_FAILED),
        ("print('\"' + 'x' * 2_000_000 + '\"')", Failure.WORKER_FAILED),
        ("while True: print('x' * 1000, end='')", Failure.WORKER_FAILED),
        ("pass", Failure.WORKER_FAILED),
        ("os._exit(3)", Failure.WORKER_FAILED),
        # The end of the output starts the cleanup, long before the deadline.
        ("os.close(1); time.sleep(3600)", Failure.WORKER_FAILED),
        ("os.close(1); time.sleep(0.2); os._exit(75)", Failure.RESOURCE_LIMIT),
        ("os._exit(75)", Failure.RESOURCE_LIMIT),
        ("os.abort()", Failure.WORKER_FAILED),
    ],
)
def test_only_one_complete_object_is_a_result(answer: str, expected: object) -> None:
    started = time.monotonic()
    descriptors = len(os.listdir("/proc/self/fd"))

    async def scenario(session: Supervisor) -> object:
        idle = len(os.listdir("/proc/self/fd"))
        result = await ask(session)
        while session._network_slots.borrowed_tokens:
            await anyio.sleep(0.01)
        await anyio.sleep(0)
        assert len(os.listdir("/proc/self/fd")) == idle
        return result

    result = supervise(READ + answer + "\n", scenario)
    assert len(os.listdir("/proc/self/fd")) == descriptors
    assert result == expected
    assert time.monotonic() - started < 15


@pytest.mark.parametrize("late", [False, True])
def test_a_busy_event_loop_accepts_no_late_result(
    monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    """The end of the output is read before the handler can see its timeout."""

    async def supervise_stream(
        self: Supervisor, call: Any, slots: Any, _line: bytes
    ) -> None:
        parts = [b'{"a": 1}\n']

        async def receive() -> bytes:
            if parts:
                return parts.pop()
            if late:
                time.sleep(max(0, call.reply_at + 0.03 - time.monotonic()))
            raise anyio.EndOfStream

        process: Any = SimpleNamespace(stdout=SimpleNamespace(receive=receive))
        await self._read_result(call, process)
        slots.release_on_behalf_of(call)
        call.ended.set()

    monkeypatch.setattr(Supervisor, "_supervise", supervise_stream)
    timeout = limits.REPLY_RESERVE_SECONDS + 0.3
    result = supervise("", lambda session: ask(session, timeout=timeout))
    assert result == (Failure.DEADLINE if late else {"a": 1})


def test_the_largest_result_arrives_just_before_the_cut_off() -> None:
    size = limits.CHILD_RESULT_BYTES - len('{"a":""}\n')
    answer = f"sys.stdin.read(); print('{{\"a\":\"' + 'x' * {size} + '\"}}')\n"
    result = supervise(READ + answer, lambda session: ask(session, timeout=REPLY))
    assert result == {"a": "x" * size}


def test_a_child_that_never_reads_its_request_is_harmless() -> None:
    async def scenario(session: Supervisor) -> Any:
        return await ask(session, padding="x" * 1_000_000)

    assert supervise("print('{}')\n", scenario) == {}


def test_a_child_that_cannot_start_frees_its_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(session: Supervisor) -> list[object]:
        missing = SimpleNamespace(executable="/nonexistent/python")
        monkeypatch.setattr(supervisor, "sys", missing)
        failures = [await ask(session) for _ in range(limits.NETWORK_SLOTS + 1)]
        monkeypatch.setattr(supervisor, "sys", sys)
        return [*failures, await ask(session)]

    results = supervise(READ + "print('{}')\n", scenario)
    assert results == [Failure.WORKER_FAILED] * (limits.NETWORK_SLOTS + 1) + [{}]


def test_the_child_receives_its_deadline_and_descriptor(tmp_path: Path) -> None:
    path = tmp_path / "a"
    path.write_text("content", encoding="utf-8")
    answer = (
        "import json; request = json.loads(request)\n"
        "request['read'] = os.pread(request['descriptor'], 100, 0).decode()\n"
        "print(json.dumps(request))\n"
    )

    async def scenario(session: Supervisor) -> Any:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            started = time.monotonic()
            request: Record = {"descriptor": descriptor, "a": 1}
            result = await session.call(request, started, 30)
            assert result["deadline"] == started + 30
            assert result["descriptor"] == descriptor
        finally:
            os.close(descriptor)
        return result

    assert supervise(READ + answer, scenario)["read"] == "content"


# --- Deadlines, cancellation and slots --------------------------------------

CLOSED = "print('{}', flush=True); os.close(1)\n"


def test_the_next_call_finds_the_slot_of_the_last_one_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(limits, "SETTLE_SECONDS", 10)

    async def scenario(session: Supervisor) -> None:
        descriptor = os.open(os.devnull, os.O_RDONLY)
        try:
            for _ in range(3):
                assert await ask(session, descriptor=descriptor) == {}
        finally:
            os.close(descriptor)

    supervise(READ + CLOSED + "time.sleep(0.2)\n", scenario)


def test_a_slow_cleanup_holds_a_result_back_only_briefly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(limits, "SETTLE_SECONDS", 0.3)

    async def scenario(session: Supervisor) -> None:
        descriptor = os.open(os.devnull, os.O_RDONLY)
        try:
            started = time.monotonic()
            assert await ask(session, descriptor=descriptor) == {}
            assert 0.3 <= time.monotonic() - started < 3
            assert await ask(session, descriptor=descriptor) is Failure.BUSY
        finally:
            os.close(descriptor)

    supervise(READ + CLOSED + SLEEP, scenario, cleanup=4.0)


@pytest.mark.parametrize(
    "child",
    [
        SLEEP,
        "import signal; signal.pthread_sigmask(signal.SIG_BLOCK, range(1, 32))\n"
        + SLEEP,
        "print('{}', flush=True)\n" + SLEEP,
    ],
)
def test_a_stuck_child_is_killed_after_the_reply(child: str) -> None:
    async def scenario(session: Supervisor) -> None:
        started = time.monotonic()
        replies: list[object] = []

        async def collect() -> None:
            replies.append(await ask(session, timeout=REPLY))

        async with anyio.create_task_group() as calls:
            for _ in range(limits.NETWORK_SLOTS):
                calls.start_soon(collect)
        assert replies == [Failure.DEADLINE] * limits.NETWORK_SLOTS
        assert time.monotonic() - started < REPLY
        # The slots stay taken until the children are gone.
        assert len(children()) == limits.NETWORK_SLOTS
        assert await ask(session) is Failure.BUSY
        while children():
            await anyio.sleep(0.02)
        # A kill is only needed after the time for cleanup.
        assert time.monotonic() - started < REPLY + 5
        while session._network_slots.borrowed_tokens:
            await anyio.sleep(0.01)
        session._bootstrap = READ + "print('{}')\n"
        assert await ask(session) == {}

    supervise(READ + child, scenario)


def test_a_result_is_delivered_while_the_child_still_cleans_up() -> None:
    """With a long timeout the child is killed after its cleanup time."""

    async def scenario(session: Supervisor) -> None:
        started = time.monotonic()
        assert await ask(session, timeout=300) == {}
        assert time.monotonic() - started < 10
        answered = time.monotonic()
        assert len(children()) == 1
        while children():
            await anyio.sleep(0.02)
        assert 0.2 < time.monotonic() - answered < 10

    child = READ + "print('{}', flush=True); os.close(1)\n" + SLEEP
    supervise(child, scenario, cleanup=0.5)


def test_a_child_can_answer_when_it_is_asked_to_stop() -> None:
    child = READ + "sys.stdin.read(); print('{\"late\": true}')\n"
    result = supervise(child, lambda session: ask(session, timeout=REPLY))
    assert result == {"late": True}


def test_a_client_cancel_stops_a_running_provider(tmp_path: Path) -> None:
    log = tmp_path / "log"

    async def scenario(session: Supervisor) -> None:
        await cancel_when(session, lambda: contacted(log))
        assert log.read_text(encoding="utf-8") == "chat closed\ndownloader closed\n"

    supervise(program("idle", log), scenario, cleanup=20)


@pytest.mark.parametrize("moment", ["call", "process", "request"])
def test_a_cancel_during_the_start_contacts_no_provider(
    tmp_path: Path, moment: str
) -> None:
    """The child needs much longer to import its providers than the cancel."""
    log = tmp_path / "log"

    async def scenario(session: Supervisor) -> None:
        started = time.monotonic()
        moments = {
            "call": lambda: True,
            "process": children,
            "request": lambda: children() and time.monotonic() - started > 0.1,
        }
        await cancel_when(session, moments[moment])

    supervise(program("finite", log), scenario, cleanup=20)
    assert not contacted(log)
    assert not log.exists()


async def cancel_when(session: Supervisor, condition: Callable[[], object]) -> None:
    """Cancel a call like its client does, then wait until its slot is free."""
    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as calls:
            calls.start_soon(lambda: ask(session, **network_job()))
            await anyio.sleep(0)
            while not condition():
                await anyio.sleep(0.01)
            scope.cancel()
    assert scope.cancelled_caught
    assert session._network_slots.borrowed_tokens == 1
    while session._network_slots.borrowed_tokens:
        await anyio.sleep(0.01)


@pytest.mark.parametrize(("left", "cancelled"), [(30, True), (0.3, False)])
def test_a_call_that_ended_before_its_child_starts_none(
    monkeypatch: pytest.MonkeyPatch, left: float, cancelled: bool
) -> None:
    async def scenario(session: Supervisor) -> None:
        monkeypatch.setattr(supervisor.anyio, "open_process", None)
        call = supervisor._Call(time.monotonic() + left, ())
        session._network_slots.acquire_on_behalf_of_nowait(call)
        if cancelled:
            call.ending.set()
        await session._supervise(call, session._network_slots, b"")
        assert call.answered.is_set()
        assert (call.result, call.failure) == (None, Failure.DEADLINE)
        assert session._network_slots.borrowed_tokens == 0

    supervise("", scenario)


@pytest.mark.parametrize("cancelled", [False, True])
def test_a_call_that_ends_while_its_child_starts_asks_for_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cancelled: bool
) -> None:
    """The child has nothing to clean up, so it gets no time for that either."""
    log = tmp_path / "log"
    opened: list[float] = []
    real = anyio.open_process

    async def slow(*arguments: Any, **options: Any) -> Any:
        process = await real(*arguments, **options)
        with anyio.CancelScope(shield=True):
            await anyio.sleep(0.8)
        opened.append(time.monotonic())
        return process

    async def scenario(session: Supervisor) -> None:
        monkeypatch.setattr(supervisor.anyio, "open_process", slow)
        if cancelled:
            await cancel_when(session, children)
        else:
            # Work has to stop after 0.6 seconds, and the reply is due after 0.9.
            result = await ask(session, timeout=1.0, **network_job())
            assert result is Failure.DEADLINE
            while session._network_slots.borrowed_tokens:
                await anyio.sleep(0.01)
        assert time.monotonic() - opened[0] < 5

    supervise(program("stuck", log), scenario, cleanup=20)
    assert not contacted(log)


def test_a_child_that_ended_during_a_slow_start_ends_only_its_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = anyio.open_process

    async def slow(*arguments: Any, **options: Any) -> Any:
        process = await real(*arguments, **options)
        await anyio.sleep(0.8)
        assert process.returncode is not None
        return process

    async def scenario(session: Supervisor) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(supervisor.anyio, "open_process", slow)
            # Work has to stop after 0.6 seconds, and the reply is due after 0.9.
            assert await ask(session, timeout=1.0) is Failure.DEADLINE
        while session._network_slots.borrowed_tokens:
            await anyio.sleep(0.01)
        session._bootstrap = READ + "print('{}')\n"
        assert await ask(session) == {}

    supervise("raise SystemExit(1)\n", scenario)


def test_archive_calls_have_their_own_slot() -> None:
    async def scenario(session: Supervisor) -> None:
        read, write = os.pipe()
        try:
            async with anyio.create_task_group() as calls:
                for _ in range(limits.NETWORK_SLOTS):
                    calls.start_soon(ask, session)
                calls.start_soon(lambda: ask(session, descriptor=read))
                while len(session._calls) < limits.NETWORK_SLOTS + 1:
                    await anyio.sleep(0.01)
                assert await ask(session) is Failure.BUSY
                assert await ask(session, descriptor=read) is Failure.BUSY
                calls.cancel_scope.cancel()
        finally:
            os.close(read)
            os.close(write)

    supervise(READ + "sys.stdin.read()\n", scenario, cleanup=20)


# --- The real worker with scripted providers --------------------------------


def test_the_bootstrap_protects_the_child_first() -> None:
    result = supervise(
        program("echo_limits"),
        lambda session: ask(session, **network_job()),
    )
    state = json.loads(result["messages"][0]["text"])
    assert state["address_space"] == [limits.CHILD_ADDRESS_SPACE_BYTES] * 2
    assert state["arenas"] == "2"
    assert state["session"]
    assert state["sigint"]
    # Its three streams, the result pipe, and what the listing itself opened.
    assert state["descriptors"][:4] == [0, 1, 2, 3]
    assert len(state["descriptors"]) == 5


def test_the_limits_exist_before_the_package_is_imported() -> None:
    report = (
        "import json, sys\n"
        "sys.stdin.readline()\n"
        "state = {'limit': resource.getrlimit(resource.RLIMIT_AS),\n"
        "    'sigint': signal.getsignal(signal.SIGINT) == signal.SIG_IGN,\n"
        "    'imported': 'chat_downloader' in sys.modules}\n"
        "os.write(output, json.dumps(state).encode() + b'\\n')\n"
        "os._exit(0)\n"
    )
    result = supervise(
        before_import(report), lambda session: ask(session, **network_job())
    )
    limit = [limits.CHILD_ADDRESS_SPACE_BYTES] * 2
    assert result == {"limit": limit, "sigint": True, "imported": False}


CHAT_CLOSED = "chat closed\ndownloader closed\n"
OUTCOMES: dict[str, tuple[object, str | None]] = {
    "finite": ("completed", CHAT_CLOSED),
    "slow_setup": ("deadline", "downloader closed\n"),
    "stuck_setup": ("deadline", None),
    "idle": ("deadline", CHAT_CLOSED),
    "stuck": ("deadline", None),
    "stuck_close": ("message_limit", None),
    "crash": (Failure.WORKER_FAILED, None),
    "noisy": ("provider_error", CHAT_CLOSED),
}


def test_a_child_answers_whatever_its_provider_does(tmp_path: Path) -> None:
    """Run all scripted providers at once, because most need the whole timeout."""
    results: dict[str, Any] = {}

    async def observe(mode: str) -> None:
        bootstrap = program(mode, tmp_path / mode)
        async with Supervisor(bootstrap=bootstrap, cleanup_seconds=1) as session:
            # Long enough to import the providers on a busy machine.
            job = network_job(max_messages=5, full_reason="message_limit")
            results[mode] = await ask(session, timeout=10, **job)
            while session._network_slots.borrowed_tokens:
                await anyio.sleep(0.01)

    async def main() -> None:
        with anyio.fail_after(60):
            async with anyio.create_task_group() as observers:
                for mode in OUTCOMES:
                    observers.start_soon(observe, mode)

    anyio.run(main)
    for mode, (outcome, closed) in OUTCOMES.items():
        result = results[mode]
        if isinstance(result, dict):
            assert MARKER not in json.dumps(result)
            result = result["stop_reason"]
        assert (mode, result) == (mode, outcome)
        log = tmp_path / mode
        found = log.read_text(encoding="utf-8") if log.exists() else None
        assert (mode, found) == (mode, closed)


@pytest.mark.parametrize(
    ("mode", "changes"),
    [
        ("grow", {}),
        ("burst", {}),
        ("threads", {}),
        # Without its own check, only the kernel's limit stops the child.
        ("grow", {"CHILD_RESIDENT_BYTES": 1 << 40}),
    ],
)
def test_a_child_out_of_memory_reports_a_limit(
    mode: str, changes: dict[str, float]
) -> None:
    peaks: list[int] = []

    async def watch() -> None:
        while True:
            for pid in children():
                try:
                    status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
                except OSError:
                    continue
                values = [
                    int(line.split()[1])
                    for line in status.splitlines()
                    if line.startswith("VmPeak")
                ]
                peaks.extend(values)
            await anyio.sleep(0.005)

    async def scenario(session: Supervisor) -> object:
        async with anyio.create_task_group() as watching:
            watching.start_soon(watch)
            result = await ask(session, timeout=30, **network_job())
            watching.cancel_scope.cancel()
        return result

    result = supervise(program(mode, **changes), scenario)
    if isinstance(result, dict):
        assert result["stop_reason"] == "resource_limit"
        assert result["scanned"] > 0
    else:
        # The child had no memory left for a result.
        assert result in {Failure.RESOURCE_LIMIT, Failure.WORKER_FAILED}
    assert max(peaks) * 1024 <= limits.CHILD_ADDRESS_SPACE_BYTES


def test_a_child_that_can_start_no_thread_still_cleans_up(tmp_path: Path) -> None:
    """The timer for the cleanup must not depend on what has run out."""
    log = tmp_path / "log"
    result = supervise(
        program("no_thread", log), lambda session: ask(session, **network_job())
    )
    assert result == Failure.RESOURCE_LIMIT
    assert log.read_text(encoding="utf-8") == CHAT_CLOSED


@pytest.mark.parametrize(
    ("place", "expected"),
    [
        ("query.ChatQuery.matches", Failure.RESOURCE_LIMIT),
        ("stats.ChatStatistics.add", Failure.RESOURCE_LIMIT),
        # Nothing of the record counts yet, so a position before it is right.
        ("archive_scan.decode_capture_line", 1),
    ],
)
def test_a_scan_out_of_memory_never_skips_a_record(
    tmp_path: Path, place: str, expected: object
) -> None:
    path = tmp_path / "a.jsonl"
    path.write_bytes(lines([chat_record(number) for number in range(3)]))
    owner, name = f"{place}".rsplit(".", 1)
    bootstrap = with_setup(
        "from chat_downloader.mcp_server import archive_scan, query, stats\n"
        "from tests.test_mcp_archive_scan_unit import exhausted_at\n"
        f"setattr({owner}, {name!r}, exhausted_at(2, {place}))\n"
    )

    async def scenario(session: Supervisor) -> Any:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            return await ask(session, **archive_job(descriptor))
        finally:
            os.close(descriptor)

    result = supervise(bootstrap, scenario)
    if isinstance(result, dict):
        assert result["stop_reason"] == "resource_limit"
        result = result["position"]["records"]
    assert result == expected


# --- Shutdown ---------------------------------------------------------------


def test_a_shutdown_waits_for_cleanup_and_kills_the_rest(tmp_path: Path) -> None:
    log = tmp_path / "log"

    async def scenario(session: Supervisor) -> None:
        async def call(mode: str) -> None:
            session._bootstrap = program(mode, log)
            await ask(session, timeout=300, **network_job())

        async with anyio.create_task_group() as calls:
            calls.start_soon(call, "idle")
            await anyio.sleep(0.05)
            calls.start_soon(call, "stuck")
            # Both children must have reached their provider.
            while len(children()) < 2:
                await anyio.sleep(0.01)
            await anyio.sleep(3)
            calls.cancel_scope.cancel()

    started = time.monotonic()
    supervise("", scenario, cleanup=2)
    assert time.monotonic() - started < 20
    assert log.read_text(encoding="utf-8") == "chat closed\ndownloader closed\n"


def test_a_shutdown_is_bounded_when_a_session_fails() -> None:
    async def scenario(session: Supervisor) -> None:
        async with anyio.create_task_group() as calls:
            calls.start_soon(ask, session)
            while not children():
                await anyio.sleep(0.01)
            raise RuntimeError

    started = time.monotonic()
    with pytest.raises(BaseExceptionGroup):
        supervise(READ + SLEEP, scenario, cleanup=0.3)
    assert time.monotonic() - started < 10


SERVER = """\
import signal, sys, time
sys.path.insert(0, {root!r})
import anyio
from chat_downloader.mcp_server import supervisor

# A child inherits both, and its timers have to end it all the same.
signal.signal(signal.SIGALRM, signal.SIG_IGN)
signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGALRM])

async def main():
    async with supervisor.Supervisor(bootstrap={bootstrap!r}) as session:
        await session.call({job!r}, time.monotonic(), 300)

anyio.run(main)
"""


@pytest.mark.parametrize(
    ("mode", "closed", "seconds"),
    [
        ("idle", CHAT_CLOSED, 8),
        ("stuck", None, 12),
        ("stuck_stop", None, 12),
        # Blocked before the worker is imported: only the startup timer is left.
        (None, None, 8),
    ],
)
def test_no_child_outlives_a_killed_server(
    tmp_path: Path, mode: str | None, closed: str | None, seconds: float
) -> None:
    root = str(Path(__file__).resolve().parent.parent)
    log = tmp_path / "log"
    bootstrap = before_import("import time\n" + SLEEP, startup=2)
    if mode is not None:
        bootstrap = program(mode, log, CLEANUP_SECONDS=1.0)
    code = SERVER.format(root=root, bootstrap=bootstrap, job=network_job())
    server = subprocess.Popen([sys.executable, "-c", code])  # noqa: S603 — fixed program
    try:
        eventually(lambda: children(server.pid))
        (child,) = children(server.pid)
        eventually(lambda: mode is None or contacted(log))
        assert alive(child)
    finally:
        server.send_signal(signal.SIGKILL)
        server.wait(5)
    eventually(lambda: not alive(child), seconds + 10)
    # A provider that reacts is closed in order, although nobody takes the result.
    assert (log.read_text(encoding="utf-8") if log.exists() else None) == closed


def blocked_reader(log: Path) -> str:
    """Let a child's reader hang in the kernel's place, as on a dead mount."""
    return with_setup(
        "import pathlib, time; from chat_downloader.mcp_server import archive_scan\n"
        "def fstat(_descriptor):\n"
        f"    pathlib.Path({str(log)!r}).touch()\n"
        "    time.sleep(3600)\n"
        "archive_scan.os.fstat = fstat\n"
    )


@pytest.fixture
def archive_request(tmp_path: Path) -> Iterator[Record]:
    path = tmp_path / "a.jsonl"
    path.write_bytes(lines([chat_record()]))
    descriptor = os.open(path, os.O_RDONLY)
    yield archive_job(descriptor)
    os.close(descriptor)


@pytest.mark.parametrize("end", ["deadline", "cancel"])
def test_a_blocked_archive_read_never_blocks_the_server(
    tmp_path: Path, archive_request: Record, end: str
) -> None:
    log = tmp_path / "log"

    async def scenario(session: Supervisor) -> None:
        if end == "deadline":
            result = await ask(session, timeout=6, **archive_request)
            assert result["stop_reason"] == "deadline"
            assert (result["records"], result["size"]) == (0, None)
        else:
            async with anyio.create_task_group() as calls:
                calls.start_soon(lambda: ask(session, **archive_request))
                while not log.exists():
                    await anyio.sleep(0.01)
                calls.cancel_scope.cancel()
        ended = time.monotonic()
        assert await ask(session, **archive_request) is Failure.BUSY
        while session._archive_slots.borrowed_tokens:
            await anyio.sleep(0.01)
        # The child cannot react, so it is killed after its time for cleanup.
        assert 0.5 < time.monotonic() - ended < 5
        assert not children()
        session._bootstrap = supervisor.BOOTSTRAP
        result = await ask(session, **archive_request)
        assert result["stop_reason"] == "completed"

    supervise(blocked_reader(log), scenario)


def test_a_blocked_archive_read_does_not_delay_a_shutdown(
    tmp_path: Path, archive_request: Record
) -> None:
    log = tmp_path / "log"

    async def main() -> tuple[object, float]:
        replies: list[object] = []

        async def collect(session: Supervisor) -> None:
            replies.append(await ask(session, timeout=300, **archive_request))

        with anyio.fail_after(60):
            async with anyio.create_task_group() as calls:
                async with Supervisor(
                    bootstrap=blocked_reader(log), cleanup_seconds=1
                ) as session:
                    calls.start_soon(collect, session)
                    while not log.exists():
                        await anyio.sleep(0.01)
                    started = time.monotonic()
                seconds = time.monotonic() - started
                assert not children()
        return replies[0], seconds

    reply, seconds = anyio.run(main)
    assert isinstance(reply, dict)
    assert (reply["stop_reason"], reply["records"]) == ("deadline", 0)
    # One second for the cleanup, and at most two to collect the ended child.
    assert 0.5 < seconds < 4
