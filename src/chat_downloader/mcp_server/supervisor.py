# SPDX-License-Identifier: MIT

"""Run each call in its own child process and never wait for one too long.

A slot stays taken until its child has been reaped, so cancelled and timed-out
calls count towards the limit until their cleanup is complete. A result waits a
moment for that, because a client may send its next call right after the reply.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Self, cast

import anyio

from . import limits
from .errors import Failure, ToolFailure
from .worker import BOOTSTRAP, EXIT_MEMORY

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import TracebackType

    from anyio.abc import ByteReceiveStream, ByteSendStream, Process


def _until(moment: float) -> anyio.CancelScope:
    """Limit a block to a moment on the monotonic clock."""
    return anyio.CancelScope(deadline=anyio.current_time() + moment - time.monotonic())


def _decode(output: bytes) -> dict[str, object] | None:
    """Accept exactly one complete JSON object on one line."""
    if len(output) > limits.CHILD_RESULT_BYTES or output.find(b"\n") != len(output) - 1:
        return None
    try:
        result = json.loads(output)
    except (ValueError, RecursionError):
        return None
    return result if isinstance(result, dict) else None


def _kill(process: Process) -> None:
    """End a child, which can also have ended by itself in this moment."""
    with suppress(ProcessLookupError):
        process.kill()


class _Call:
    """What the handler and the supervising task of one call share."""

    def __init__(self, deadline: float, descriptors: tuple[int, ...]) -> None:
        self.stop_at = deadline - limits.STOP_RESERVE_SECONDS
        self.reply_at = deadline - limits.REPLY_RESERVE_SECONDS
        self.descriptors = descriptors
        self.answered = anyio.Event()
        # Set by an answer, a client cancel, the deadline or a shutdown.
        self.ending = anyio.Event()
        self.ended = anyio.Event()
        self.result: dict[str, object] | None = None
        self.failure = Failure.DEADLINE

    def answer(self, result: dict[str, object] | None, failure: Failure) -> None:
        """Take what the child said, unless the time for a reply is over.

        A busy event loop can read a late answer before it ends the wait for it.
        """
        if time.monotonic() < self.reply_at:
            self.result, self.failure = result, failure
        self.answered.set()


class Supervisor:
    """Own the child processes of a session."""

    def __init__(
        self,
        *,
        bootstrap: str = BOOTSTRAP,
        cleanup_seconds: float = limits.CLEANUP_SECONDS,
    ) -> None:
        """Create a supervisor; tests replace the child program and its bound."""
        self._bootstrap = bootstrap
        self._cleanup_seconds = cleanup_seconds
        self._network_slots = anyio.CapacityLimiter(limits.NETWORK_SLOTS)
        self._archive_slots = anyio.CapacityLimiter(limits.ARCHIVE_SLOTS)
        self._tasks = anyio.create_task_group()
        self._calls: set[_Call] = set()

    async def __aenter__(self) -> Self:
        """Start accepting calls."""
        await self._tasks.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop every child, kill the ones that do not end, and reap them."""
        for call in self._calls:
            call.ending.set()
        # Cleanup has the same bounded time after an error in the session.
        scope = self._tasks.cancel_scope
        scope.shield = True
        scope.deadline = (
            anyio.current_time() + self._cleanup_seconds + limits.REAP_SECONDS
        )
        await self._tasks.__aexit__(None, None, None)

    async def call(
        self, request: Mapping[str, object], started: float, timeout: float
    ) -> dict[str, object]:
        """Return the child's result before the deadline, or raise a failure."""
        descriptor = request.get("descriptor")
        archive = isinstance(descriptor, int)
        slots = self._archive_slots if archive else self._network_slots
        call = _Call(started + timeout, (descriptor,) if archive else ())
        try:
            slots.acquire_on_behalf_of_nowait(call)
        except anyio.WouldBlock:
            raise ToolFailure(Failure.BUSY) from None
        self._calls.add(call)
        line = json.dumps({**request, "deadline": started + timeout}) + "\n"
        self._tasks.start_soon(self._supervise, call, slots, line.encode())
        try:
            with _until(call.reply_at):
                await call.answered.wait()
                call.ending.set()
                with anyio.move_on_after(limits.SETTLE_SECONDS):
                    await call.ended.wait()
        finally:
            call.ending.set()
        if call.result is None:
            raise ToolFailure(call.failure)
        return call.result

    async def _supervise(
        self, call: _Call, slots: anyio.CapacityLimiter, line: bytes
    ) -> None:
        try:
            if call.ending.is_set() or time.monotonic() >= call.stop_at:
                call.answer(None, Failure.DEADLINE)
                return
            process = await anyio.open_process(
                [sys.executable, "-P", "-c", self._bootstrap],
                stderr=subprocess.DEVNULL,
                env={**os.environ, "MALLOC_ARENA_MAX": "2"},
                start_new_session=True,
                pass_fds=call.descriptors,
            )
        except OSError:
            call.answer(None, Failure.WORKER_FAILED)
        else:
            await self._attend(call, process, line)
        finally:
            self._calls.discard(call)
            slots.release_on_behalf_of(call)
            call.ended.set()

    async def _attend(self, call: _Call, process: Process, line: bytes) -> None:
        """Feed, stop and reap one child while its output is read separately."""
        async with anyio.create_task_group() as reading:
            reading.start_soon(self._read_result, call, process)
            stdin = cast("ByteSendStream", process.stdin)
            asked = False
            with _until(call.stop_at) as work, suppress(anyio.BrokenResourceError):
                # A call that ended meanwhile must not reach its provider.
                if not (call.ending.is_set() or work.cancel_called):
                    asked = True
                    await stdin.send(line)
                    await call.ending.wait()
            if not asked:
                # This child has nothing to clean up.
                call.answer(None, Failure.DEADLINE)
                _kill(process)
            # The child stops when its input ends.
            await stdin.aclose()
            with anyio.move_on_after(self._cleanup_seconds):
                await process.wait()
            if process.returncode is None:
                _kill(process)
                await process.wait()
            # What the child wrote before its end can still be in the pipe.
            reading.cancel_scope.deadline = anyio.current_time() + limits.REAP_SECONDS
        if not call.answered.is_set():
            exhausted = process.returncode == EXIT_MEMORY
            call.answer(
                None, Failure.RESOURCE_LIMIT if exhausted else Failure.WORKER_FAILED
            )

    async def _read_result(self, call: _Call, process: Process) -> None:
        """Take the output once the child has closed it, or has sent too much.

        Without any output, only the exit status can tell what went wrong.
        """
        stdout = cast("ByteReceiveStream", process.stdout)
        output = bytearray()
        with suppress(anyio.EndOfStream):
            while len(output) <= limits.CHILD_RESULT_BYTES:
                output += await stdout.receive()
        call.ending.set()
        if output:
            call.answer(_decode(bytes(output)), Failure.WORKER_FAILED)
        # Output that nobody read would keep the pipe open in this process.
        with suppress(anyio.EndOfStream):
            while True:
                await stdout.receive()
