# SPDX-License-Identifier: MIT

"""Child programs for the MCP server tests: the real worker, fake providers.

``program`` returns the production bootstrap with one addition: before the worker
starts, the child replaces its downloader by a scripted one from this module.
"""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from chat_downloader.mcp_server import retrieval, worker
from chat_downloader.sites.models import Chat
from chat_downloader.sites.public_access import PublicAccess
from chat_downloader.utils.retrieval_policy import observe_live
from chat_downloader.utils.timed_generator import polling_sleep
from tests.mcp_helpers import MARKER, widest_records

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_ENTRY = "os._exit(main(0, output))\n"
_ROOT = str(Path(__file__).resolve().parent.parent)


def program(mode: str, log: Path | None = None, **changes: float) -> str:
    """Return the worker's bootstrap with a scripted provider.

    ``log`` receives the names of the closed objects, and ``contacted`` tells
    whether the provider was used at all. ``changes`` replaces limits inside the
    child.
    """
    return with_setup(
        "from tests.mcp_children import install\n"
        f"install({mode!r}, {None if log is None else str(log)!r}, {changes!r})\n"
    )


def contacted(log: Path, children: int = 1) -> bool:
    """Whether that many children of ``program`` with this log used a provider."""
    marks = _contact(str(log))
    return marks.exists() and marks.stat().st_size >= children


def _contact(log: str) -> Path:
    return Path(f"{log}.contacted")


def with_setup(code: str) -> str:
    """Return the worker's bootstrap with code that runs just before the worker."""
    before, entry, after = worker.BOOTSTRAP.partition(_ENTRY)
    assert (entry, after) == (_ENTRY, "")
    return f"{before}import sys; sys.path.insert(0, {_ROOT!r})\n{code}{entry}"


def before_import(code: str, *, startup: float | None = None) -> str:
    """Return the worker's bootstrap with code just before it imports the package.

    ``startup`` shortens its startup timer.
    """
    text = worker.BOOTSTRAP
    if startup is not None:
        timer = "setitimer(signal.ITIMER_REAL, {})"
        old = timer.format(worker.limits.CHILD_STARTUP_SECONDS)
        assert text.count(old) == 1
        text = text.replace(old, timer.format(startup))
    before, entry, after = text.partition("from chat_downloader")
    assert (entry, "chat_downloader" in before) == ("from chat_downloader", False)
    return f"{before}{code}{entry}{after}"


def install(mode: str, log: str | None, changes: dict[str, float]) -> None:
    """Replace the downloader of this child process."""
    for name, value in changes.items():
        setattr(worker.limits, name, value)
    if mode == "wide":
        # A result can list more types of the largest size than any provider has.
        kinds = frozenset(record["message_type"] for record in widest_records())
        setattr(PublicAccess, "message_types", property(lambda _access: kinds))  # noqa: B010 — read-only for the type checker
    fields = retrieval.__dict__
    fields["ChatDownloader"] = lambda **_options: _Downloader(_MODES[mode], log)


class _Downloader:
    def __init__(self, script: Callable[[_Stage], Iterator[Any]], log: str | None):
        self.stage = _Stage(log)
        self.script = script

    def get_chat_request(self, _request: object) -> Chat:
        source = self.script(self.stage)
        if (setup := next(source)) is not None:
            setup()
        chat = Chat(_Source(source, self.stage), **self.stage.fields)
        chat.site = SimpleNamespace(is_completed_replay_status=lambda _status: True)  # ty: ignore[invalid-assignment]
        if self.stage.log is not None:
            # Each child adds one byte, because several can share a log.
            with _contact(self.stage.log).open("ab") as marks:
                marks.write(b".")
        return chat

    def close(self) -> None:
        self.stage.note("downloader")


class _Stage:
    """What a script shares with its source."""

    def __init__(self, log: str | None) -> None:
        self.log = log
        self.fields: dict[str, Any] = {"status": "live", "id": "x", "title": "T"}
        self.stopped = threading.Event()
        self.on_stop: Callable[[], object] = lambda: None
        self.on_close: Callable[[], object] = lambda: None

    def note(self, text: str) -> None:
        if self.log is not None:
            with Path(self.log).open("a", encoding="utf-8") as stream:
                stream.write(f"{text} closed\n")


class _Source:
    def __init__(self, messages: Iterator[Any], stage: _Stage) -> None:
        self.messages, self.stage = messages, stage

    def __iter__(self) -> _Source:
        return self

    def __next__(self) -> Any:
        return next(self.messages)

    def request_stop(self) -> None:
        self.stage.on_stop()
        self.stage.stopped.set()

    def close(self) -> None:
        self.stage.on_close()
        self.stage.note("chat")


def message(number: int = 0, **changes: object) -> dict[str, object]:
    """Build one message of a fake provider."""
    return {
        "message_type": "text_message",
        "message": f"message {number}",
        "time_in_seconds": number,
        "author": {"id": "1", "name": "ann"},
        **changes,
    }


# Each script yields its setup action first, then messages.


def _finite(_stage: _Stage) -> Iterator[Any]:
    yield None
    yield from (message(number) for number in range(3))


def _slow_setup(_stage: _Stage) -> Iterator[Any]:
    yield lambda: polling_sleep(3600)


def _stuck_setup(_stage: _Stage) -> Iterator[Any]:
    yield lambda: time.sleep(3600)


def _idle(stage: _Stage) -> Iterator[Any]:
    yield None
    yield message()
    stage.stopped.wait()


def _stuck(_stage: _Stage) -> Iterator[Any]:
    yield None
    yield message()
    time.sleep(3600)


def _stuck_stop(stage: _Stage) -> Iterator[Any]:
    """Block the thread that asks the provider to stop."""
    stage.on_stop = lambda: time.sleep(3600)
    yield from _idle(stage)


def _stuck_close(stage: _Stage) -> Iterator[Any]:
    yield None
    stage.on_close = lambda: time.sleep(3600)
    while True:
        yield message()


def _wide(stage: _Stage) -> Iterator[Any]:
    """Fill every field of a result with as many bytes as it may have."""
    smile, quote = "\N{GRINNING FACE}", '"'
    stage.fields |= {"title": (smile + quote) * 500, "id": smile * 100}
    stage.fields |= {"duration": 1_234_567.891, "start_time": 1_767_225_600_000_000}
    yield None
    observe_live(active=True)
    yield from widest_records()


def _immeasurable(stage: _Stage) -> Iterator[Any]:
    """Report a number that JSON cannot express."""
    stage.fields |= {"status": "past", "duration": float("inf")}
    yield None


def _crash(_stage: _Stage) -> Iterator[Any]:
    yield None
    yield message()
    os.kill(os.getpid(), signal.SIGSEGV)
    # The signal can go to another thread, while this one runs on for a moment.
    time.sleep(3600)


def _noisy(_stage: _Stage) -> Iterator[Any]:
    """Print to every stream that a careless dependency could reach."""
    yield None
    print(MARKER, flush=True)
    for descriptor in (1, 2):
        os.write(descriptor, MARKER.encode())
    raise RuntimeError(MARKER)


def _grow(_stage: _Stage) -> Iterator[Any]:
    """Use more memory with each message, slowly enough to be noticed."""
    yield None
    kept = []
    for number in range(10_000):
        kept.append(b"x" * (4 << 20))
        time.sleep(0.01)
        yield message(number)


def _burst(_stage: _Stage) -> Iterator[Any]:
    """Allocate past the address-space limit in one step."""
    yield None
    yield message()
    yield message(1, extra=b"x" * (1 << 30))


def _no_thread(stage: _Stage) -> Iterator[Any]:
    """Run out of memory for a result while no other thread can start either."""
    import resource

    def exhausted() -> int:
        raise MemoryError

    yield None
    yield message()
    pages = int(Path("/proc/self/statm").read_text(encoding="ascii").split()[0])
    room = pages * os.sysconf("SC_PAGE_SIZE") + (64 << 20)
    _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    resource.setrlimit(resource.RLIMIT_AS, (room, hard))
    # The stack of a thread that has ended is too small to be used again.
    threading.stack_size(128 << 20)
    worker.__dict__["_resident_bytes"] = exhausted
    stage.stopped.wait()


def _threads(_stage: _Stage) -> Iterator[Any]:
    """Allocate in several threads at once, as fast as they can."""
    yield None
    kept: list[bytes] = []

    def fill() -> None:
        while True:
            kept.append(os.urandom(1 << 20))

    workers = [threading.Thread(target=fill, daemon=True) for _ in range(8)]
    for thread in workers:
        thread.start()
    for number in range(10_000):
        time.sleep(0.01)
        yield message(number)


def _echo_limits(_stage: _Stage) -> Iterator[Any]:
    """Report what the bootstrap did before anything was imported."""
    import resource

    yield None
    state = {
        "address_space": resource.getrlimit(resource.RLIMIT_AS),
        "arenas": os.environ.get("MALLOC_ARENA_MAX"),
        "session": os.getsid(0) == os.getpid(),
        "sigint": signal.getsignal(signal.SIGINT) == signal.SIG_IGN,
        "descriptors": sorted(int(name) for name in os.listdir("/proc/self/fd")),
    }
    yield message(message=json.dumps(state))


_MODES: dict[str, Callable[[_Stage], Iterator[Any]]] = {
    "finite": _finite,
    "slow_setup": _slow_setup,
    "stuck_setup": _stuck_setup,
    "idle": _idle,
    "stuck": _stuck,
    "stuck_stop": _stuck_stop,
    "stuck_close": _stuck_close,
    "wide": _wide,
    "immeasurable": _immeasurable,
    "crash": _crash,
    "noisy": _noisy,
    "grow": _grow,
    "burst": _burst,
    "no_thread": _no_thread,
    "threads": _threads,
    "echo_limits": _echo_limits,
}
