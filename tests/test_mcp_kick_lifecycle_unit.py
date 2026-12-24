# SPDX-License-Identifier: MIT

"""Kick requests that block for good: replies on time, and no child survives."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import anyio
import pytest

from chat_downloader.mcp_server import limits
from chat_downloader.mcp_server.supervisor import Supervisor
from tests.mcp_helpers import Record, children
from tests.mcp_kick import MODES, program
from tests.mcp_web import KICK_LIVE

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

CLEANUP = 1.5


@pytest.fixture(autouse=True)
def no_leftovers() -> Iterator[None]:
    before = children()
    yield
    assert children() == before


def job(duration: float) -> Record:
    """Build a request with the timeout that the server gives to such a sample."""
    return {
        "tool": "monitor_chat",
        "site": "kick.com",
        "url": KICK_LIVE,
        "kind": "channel",
        "timeout_seconds": (
            limits.MONITOR_SETUP_SECONDS + duration + limits.MONITOR_MARGIN_SECONDS
        ),
        "duration_seconds": duration,
        "message_types": None,
        "max_messages": 50,
        "full_reason": "message_limit",
    }


async def sample(session: Supervisor, duration: float) -> Any:
    request = job(duration)
    return await session.call(request, time.monotonic(), request["timeout_seconds"])


async def released(session: Supervisor) -> float:
    """Wait until the slot is free, and return how long that took."""
    started = time.monotonic()
    while session._network_slots.borrowed_tokens:
        await anyio.sleep(0.01)
    # A slot is only free once its child has been reaped.
    assert not children()
    return time.monotonic() - started


@pytest.mark.parametrize("mode", MODES)
def test_a_blocked_kick_request_does_not_survive_a_cancel(
    tmp_path: Path, mode: str
) -> None:
    log = tmp_path / "log"

    async def main() -> float:
        async with Supervisor(
            bootstrap=program(mode, log), cleanup_seconds=CLEANUP
        ) as session:
            with anyio.fail_after(60), anyio.CancelScope() as scope:
                async with anyio.create_task_group() as calls:
                    calls.start_soon(sample, session, 200)
                    while not log.exists():
                        await anyio.sleep(0.01)
                    scope.cancel()
            assert session._network_slots.borrowed_tokens == 1
            return await released(session)

    assert anyio.run(main) < CLEANUP + limits.REAP_SECONDS
    assert log.read_text(encoding="utf-8") == mode


@pytest.mark.parametrize("mode", MODES)
def test_a_blocked_kick_request_does_not_delay_a_sample(
    tmp_path: Path, mode: str
) -> None:
    log = tmp_path / "log"

    async def main() -> tuple[Any, float]:
        async with Supervisor(
            bootstrap=program(mode, log), cleanup_seconds=CLEANUP
        ) as session:
            started = time.monotonic()
            result = await sample(session, 3)
            # Far less than the timeout of the call: nothing waited for the request.
            assert time.monotonic() - started < 15
            return result, await released(session)

    result, seconds = anyio.run(main)
    assert log.read_text(encoding="utf-8") == mode
    assert result["stop_reason"] == "duration_reached"
    assert [message["text"] for message in result["messages"]] == ["hello"]
    # A lost connection leaves a gap. A request beside a working one does not.
    assert (result["observed_seconds"] < 3) is (mode == "reconnect")
    assert seconds < CLEANUP + limits.REAP_SECONDS
