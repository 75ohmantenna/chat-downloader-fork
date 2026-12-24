# SPDX-License-Identifier: MIT

"""Shared fakes for the MCP server tests."""

from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chat_downloader.mcp_server import limits

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

# Text that must never leave the server.
MARKER = "private-marker"
VIDEO_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
CHANNEL_URL = "https://www.twitch.tv/somechannel"
KICK_URL = "https://kick.com/somechannel"

type Record = dict[str, Any]


class Streams:
    """Three pipes in place of the client's standard streams."""

    def __init__(self) -> None:
        self.ends = [os.pipe() for _ in range(3)]
        self.stdin = self.ends[0][0]
        self.stdout, self.stderr = self.ends[1][1], self.ends[2][1]

    def read(self) -> tuple[str, str]:
        """Return everything written so far."""
        texts = []
        for source, target in self.ends[1:]:
            os.write(target, b"\0")
            text = b""
            while not text.endswith(b"\0"):
                text += os.read(source, 65536)
            texts.append(text[:-1].decode())
        return texts[0], texts[1]

    def close(self) -> None:
        for pair in self.ends:
            for descriptor in pair:
                os.close(descriptor)


def chat_record(number: int = 0, **changes: object) -> Record:
    """Build one valid capture record."""
    return {
        "message_type": "text_message",
        "message": f"message {number}",
        "time_in_seconds": float(number),
        "timestamp": 1_700_000_000_000_000 + number * 1_000_000,
        "author": {"id": f"id-{number % 5}", "name": f"name-{number % 5}"},
        **changes,
    }


def widest_records() -> list[Record]:
    """Build messages whose every shown field and statistic is as large as possible.

    Their times fill exactly the listed number of intervals of 1,024 seconds.
    """
    smile, quote = "\N{GRINNING FACE}", '"'
    seconds = range(0, limits.MAX_LISTED_BUCKETS * 1024, 64)
    return [
        chat_record(
            number,
            message=(quote + smile + "\\") * 300,
            message_type=f"{number % 100:03}" + quote * (limits.MAX_NAME_CHARS - 3),
            time_in_seconds=1_024_000.123 + second,
            timestamp=(1_767_225_344 + second) * 1_000_000 + 123_000,
            author={"id": str(number), "display_name": smile * 100},
        )
        for number, second in enumerate(seconds)
    ]


def archive_job(descriptor: int, **changes: object) -> Record:
    """Build the request that the server sends to an archive child."""
    return {
        "descriptor": descriptor,
        "position": {
            "offset": 0,
            "records": 0,
            "state": "record",
            "record_loss": False,
        },
        "max_records": 1_000_000,
        "keyword": None,
        "author": None,
        "message_types": None,
        "offsets": [None, None],
        "timestamps": [None, None],
        "bucket_seconds": 60,
        "peak_count": 3,
        "max_messages": 20,
        **changes,
    }


def lines(records: Sequence[Mapping[str, object]]) -> bytes:
    """Encode records as JSONL."""
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


def eventually(condition: Any, seconds: float = 10.0) -> None:
    """Wait for a condition that another thread or process makes true."""
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        time.sleep(0.01)


def alive(pid: int) -> bool:
    """Whether a process exists and is not a zombie."""
    with suppress(FileNotFoundError, ProcessLookupError):
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return stat.rsplit(")", 1)[1].split()[0] != "Z"
    return False


def children(pid: int | None = None) -> set[int]:
    """Return the living direct children of a process, by default this one."""
    parent = os.getpid() if pid is None else pid
    found: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        with suppress(OSError):
            stat = (entry / "stat").read_text(encoding="utf-8")
            fields = stat.rsplit(")", 1)[1].split()
            if fields[0] != "Z" and int(fields[1]) == parent:
                found.add(int(entry.name))
    return found
