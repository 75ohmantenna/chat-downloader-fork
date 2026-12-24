# SPDX-License-Identifier: MIT

"""Pathological provider and archive input in real child processes."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio
import pytest

from chat_downloader.mcp_server import limits
from chat_downloader.mcp_server.errors import Failure, ToolFailure
from chat_downloader.mcp_server.supervisor import Supervisor
from chat_downloader.mcp_server.worker import BOOTSTRAP
from tests.mcp_helpers import Record, archive_job, chat_record, children, lines
from tests.mcp_loads import LOADS, program

if TYPE_CHECKING:
    from collections.abc import Iterator

TIMEOUT = 10.0
# The scan has to finish, also while the other children keep every processor busy.
ARCHIVE_TIMEOUT = float(limits.DEFAULT_ARCHIVE_TIMEOUT_SECONDS)
SITES = {
    "www.youtube.com": "youtube.com",
    "www.twitch.tv": "twitch.tv",
    "kick.com": "kick.com",
}
NAMES = list(LOADS)
# As many network calls as the server admits, next to one archive call.
GROUPS = [
    NAMES[start : start + limits.NETWORK_SLOTS]
    for start in range(0, len(NAMES), limits.NETWORK_SLOTS)
]


@pytest.fixture(autouse=True)
def no_leftovers() -> Iterator[None]:
    before = children()
    yield
    assert children() == before


def network_job(url: str) -> Record:
    return {
        "tool": "get_chat_stats",
        "site": SITES[urlsplit(url).netloc],
        "url": url,
        "kind": "video",
        "timeout_seconds": TIMEOUT,
        "max_scan": limits.MAX_SCAN,
        "bucket_seconds": 60,
    }


class Watch:
    """Measure the children from outside, and the delays of this process."""

    def __init__(self) -> None:
        self.peak = 0
        self.delay = 0.0

    async def run(self) -> None:
        while True:
            for pid in children():
                self.peak = max(self.peak, self._address_space(pid))
            before = time.monotonic()
            await anyio.sleep(0.02)
            self.delay = max(self.delay, time.monotonic() - before - 0.02)

    @staticmethod
    def _address_space(pid: int) -> int:
        try:
            status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        except OSError:
            return 0
        peaks = [line for line in status.splitlines() if line.startswith("VmPeak")]
        return int(peaks[0].split()[1]) * limits.KIB if peaks else 0


async def ask(
    bootstrap: str, job: Record, outcomes: dict[str, Any], name: str, timeout: float
) -> None:
    """Run one call in a session of its own and keep its result and overtime."""
    async with Supervisor(bootstrap=bootstrap, cleanup_seconds=2) as session:
        started = time.monotonic()
        try:
            result: Any = await session.call(job, started, timeout)
        except ToolFailure as failure:
            result = failure.failure
        outcomes[name] = result, time.monotonic() - started - timeout


@pytest.mark.parametrize("group", GROUPS, ids="-".join)
def test_input_that_needs_much_memory_cannot_exceed_the_limits(
    group: list[str], tmp_path: Path
) -> None:
    """Four children at a time answer, whatever their providers send."""
    archive = tmp_path / "nested.jsonl"
    # The first record is as large as a record may be: lists nested 100 deep.
    nested = [("[" * 100 + "]" * 100) for _ in range(10_000)]
    payload = b'{"message":"x","extra":[' + ",".join(nested).encode() + b"]}\n"
    assert len(payload) < limits.MAX_ARCHIVE_RECORD_BYTES
    archive.write_bytes(payload + lines([chat_record()]))
    descriptor = os.open(archive, os.O_RDONLY)
    outcomes: dict[str, Any] = {}
    watch = Watch()

    async def main() -> None:
        async with anyio.create_task_group() as watching:
            watching.start_soon(watch.run)
            async with anyio.create_task_group() as calls:
                job = archive_job(descriptor)
                calls.start_soon(
                    ask, BOOTSTRAP, job, outcomes, "archive", ARCHIVE_TIMEOUT
                )
                for load in group:
                    job = network_job(LOADS[load][0])
                    calls.start_soon(ask, program(load), job, outcomes, load, TIMEOUT)
            watching.cancel_scope.cancel()

    try:
        anyio.run(main)
    finally:
        os.close(descriptor)
    assert set(outcomes) == {"archive", *group}
    for name, (result, overtime) in outcomes.items():
        # A busy machine can hold up this process itself, which the watch measures.
        assert overtime <= watch.delay, name
        # A child without memory cannot send a result, nor can one whose parser
        # is inside a single long step. The call then fails, but on time.
        if isinstance(result, dict):
            assert result["stop_reason"] != "provider_error", name
        else:
            assert result in {Failure.RESOURCE_LIMIT, Failure.DEADLINE}, name
    assert outcomes["archive"][0]["records"] == 2
    assert watch.peak > limits.CHILD_RESIDENT_BYTES / 4
    assert watch.peak <= limits.CHILD_ADDRESS_SPACE_BYTES
    # The server kept running its other tasks, such as the reply to a ping.
    assert watch.delay < 2
