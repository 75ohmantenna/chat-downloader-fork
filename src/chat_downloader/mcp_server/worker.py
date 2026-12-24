# SPDX-License-Identifier: MIT

"""Entry point of the child process that runs exactly one call.

Protocol: one JSON line on stdin, one JSON line on stdout. Closing the child's
stdin asks it to stop. It sends its result at once and cleans up afterwards.
"""

from __future__ import annotations

import json
import math
import os
import select
import signal
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from . import limits
from .archive_scan import ArchiveScan
from .diagnostics import silence
from .retrieval import Retrieval

if TYPE_CHECKING:
    from .collector import Collector

EXIT_MEMORY = 75
_TICK_SECONDS = 0.05

# The startup timer and the address-space limit must exist before the package
# imports its providers. The kernel runs the timer and ends the process, so nothing
# in Python can delay it, and it needs neither a thread nor memory. A client can
# start the server with this signal ignored or blocked, which a child inherits.
# The result pipe moves away from descriptor 1, which then leads to the null
# device like descriptor 2, so that a stray print cannot corrupt the result.
BOOTSTRAP = f"""\
import os, resource, signal
signal.signal(signal.SIGALRM, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGALRM])
signal.setitimer(signal.ITIMER_REAL, {limits.CHILD_STARTUP_SECONDS})
resource.setrlimit(resource.RLIMIT_AS, ({limits.CHILD_ADDRESS_SPACE_BYTES},) * 2)
signal.signal(signal.SIGINT, signal.SIG_IGN)
output = os.dup(1)
os.dup2(2, 1)
from chat_downloader.mcp_server.worker import main
os._exit(main(0, output))
"""


class _Job(Protocol):
    """One call: ``run`` on a working thread, the rest on the main thread."""

    collector: Collector

    def run(self) -> None:
        """Do the work, then release every resource."""

    def tick(self) -> None:
        """Check conditions that do not depend on new input."""

    def cancel(self) -> None:
        """Wake a blocked ``run`` so that it can clean up."""


def _resident_bytes() -> int:
    pages = Path("/proc/self/statm").read_text(encoding="ascii").split()[1]
    return int(pages) * os.sysconf("SC_PAGE_SIZE")


def _is_closed(descriptor: int) -> bool:
    """Whether the server closed its end; it never sends a second line."""
    return bool(select.select([descriptor], [], [], 0)[0])


def _exit_after(seconds: float) -> None:
    """End this process even if Python code hangs or the server is gone."""
    # Zero would switch the timer off.
    signal.setitimer(signal.ITIMER_REAL, max(1.0, seconds))


class _LastExit:
    """End this process at the earliest time that was asked for."""

    def __init__(self, seconds: float) -> None:
        self._at = math.inf
        self.within(seconds)

    def within(self, seconds: float) -> None:
        at = time.monotonic() + seconds
        if at < self._at:
            self._at = at
            _exit_after(seconds)


def _work(job: _Job, stdin: int) -> None:
    try:
        if _is_closed(stdin):
            # The call was cancelled while this process started.
            job.collector.finish("deadline")
        else:
            job.run()
    except MemoryError:
        # The main thread reports it if there is no memory for a result either.
        with suppress(MemoryError):
            job.collector.finish("resource_limit")


def _watch(
    job: _Job, thread: threading.Thread, stdin: int, last_exit: _LastExit
) -> bytes:
    """Wait for the first cause that ends the call, and return its result."""
    collector = job.collector
    while not collector.done.wait(_TICK_SECONDS):
        # What the job itself finds came first, whatever else has happened since.
        job.tick()
        if _is_closed(stdin):
            last_exit.within(limits.CLEANUP_SECONDS)
            collector.finish("deadline")
        elif _resident_bytes() > limits.CHILD_RESIDENT_BYTES:
            collector.finish("resource_limit")
        elif not thread.is_alive():
            collector.finish("provider_error")
    line = json.dumps(
        collector.result, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    return line.encode() + b"\n"


def _serve(stdin: int, stdout: int) -> int:
    with os.fdopen(stdin, "rb", buffering=0, closefd=False) as source:
        request = json.loads(source.readline())
    remaining = request["deadline"] - time.monotonic()
    last_exit = _LastExit(remaining + limits.CLEANUP_SECONDS)
    job: _Job = ArchiveScan(request) if "descriptor" in request else Retrieval(request)
    thread = threading.Thread(target=_work, args=(job, stdin), daemon=True)
    thread.start()
    try:
        # A server that is gone cannot take the result.
        with suppress(BrokenPipeError), os.fdopen(stdout, "wb") as target:
            target.write(_watch(job, thread, stdin, last_exit))
    finally:
        # The end of the output starts the cleanup, with or without a result.
        # A provider can block already while it is asked to stop.
        last_exit.within(limits.CLEANUP_SECONDS)
        job.cancel()
        thread.join()
    return 0


def main(stdin: int, stdout: int) -> int:
    """Run one call and return the exit status once its cleanup is complete."""
    silence()
    try:
        return _serve(stdin, stdout)
    except MemoryError:
        return EXIT_MEMORY
