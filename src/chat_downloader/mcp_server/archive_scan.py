# SPDX-License-Identifier: MIT

"""Stream one pinned archive inside a child process.

A call reads up to the file size that it saw at its start. Counts, statistics
and the continuation position change together for each physical record, so a
result that is frozen at any moment always agrees with its position.
"""

from __future__ import annotations

import os
from io import BufferedReader, FileIO
from typing import TYPE_CHECKING, Any

from chat_downloader.utils._bounded_records import record_payload_size
from chat_downloader.utils.capture_reader import decode_capture_line

from . import limits
from .collector import Collector
from .cursors import Position, ScanState
from .query import ChatQuery, Window, read_row
from .stats import ChatStatistics

if TYPE_CHECKING:
    from collections.abc import Mapping


class ArchiveScan:
    """Count, match and collect records from one position onwards."""

    def __init__(self, job: Mapping[str, Any]) -> None:
        """Prepare a scan of the handle that this process inherited."""
        self._descriptor: int = job["descriptor"]
        # Unknown until the file was read; the call can end before that.
        self._size: int | None = None
        self._end = 0
        self._position = Position(**job["position"])
        self._max_records: int = job["max_records"]
        self._issues = {
            "invalid_jsonl": 0,
            "non_object_record": 0,
            "oversized_record": 0,
            "changed_record": 0,
        }
        self._records = 0
        self._bytes = 0
        types = job["message_types"]
        self.collector = Collector(
            ChatQuery(
                keyword=job["keyword"],
                author=job["author"],
                types=None if types is None else frozenset(types),
                offsets=Window(*job["offsets"]),
                timestamps=Window(*job["timestamps"]),
            ),
            max_messages=job["max_messages"],
            statistics=ChatStatistics(job["bucket_seconds"], job["peak_count"]),
            describe=self._describe,
        )

    def _describe(self, reason: str) -> dict[str, object]:
        """Add the position and the record accounting to a frozen result."""
        position = self._position
        return {
            "record_loss": position.record_loss,
            "partial": reason != "completed" or position.record_loss,
            "position": {
                "offset": position.offset,
                "records": position.records,
                "state": position.state,
                "record_loss": position.record_loss,
            },
            "size": self._size,
            "records": self._records,
            "issues": self._issues,
        }

    def tick(self) -> None:
        """Do nothing: a scan has no conditions beyond those of every call."""

    def cancel(self) -> None:
        """Do nothing: the scan sees the frozen result after its current read."""

    def run(self) -> None:
        """Read records until the end, a budget or another cause stops the call."""
        try:
            reason = self._scan()
        except OSError:
            reason = "read_error"
        if reason is not None:
            self.collector.finish(reason)

    def _scan(self) -> str | None:
        self._size = self._end = os.fstat(self._descriptor).st_size
        source = FileIO(self._descriptor, closefd=False)
        with BufferedReader(source, limits.ARCHIVE_SKIP_BYTES) as stream:
            stream.seek(self._position.offset)
            while (reason := self._step(stream)) is None:
                if self.collector.done.is_set():
                    return None
        return reason

    def _step(self, stream: BufferedReader[FileIO]) -> str | None:
        """Handle one piece of input, or return why there is no more."""
        remaining = self._end - self._position.offset
        if remaining <= 0:
            skipping = self._position.state == "skip"
            return "unfinished_record" if skipping else "completed"
        if self._records >= self._max_records:
            return "scan_limit"
        if self._bytes >= limits.MAX_ARCHIVE_CALL_BYTES:
            return "byte_limit"
        match self._position.state:
            case "record":
                return self._read_record(stream, remaining)
            case "open":
                return self._resolve_open_record(stream, remaining)
            case _:
                return self._skip(stream, remaining)

    def _commit(
        self,
        size: int,
        *,
        state: ScanState = "record",
        issue: str | None = None,
        record: Mapping[str, object] | None = None,
        ends_record: bool = True,
    ) -> None:
        """Apply one piece of input to position, counts and statistics at once."""
        row = None if record is None else read_row(record)
        with self.collector.changing():
            if self.collector.done.is_set():
                return
            self._bytes += size
            self._records += ends_record
            previous = self._position
            self._position = Position(
                previous.offset + size,
                previous.records + ends_record,
                state,
                previous.record_loss or issue is not None,
            )
            if issue is not None:
                self._issues[issue] += 1
            if row is not None:
                self.collector.add(row)

    def _read_record(
        self, stream: BufferedReader[FileIO], remaining: int
    ) -> str | None:
        """Read one physical record, or the start of an oversized one."""
        # Two bytes beyond the limit tell a CRLF from more payload.
        limit = limits.MAX_ARCHIVE_RECORD_BYTES + 2
        expected = min(limit, remaining)
        line = stream.readline(expected)
        terminated = line.endswith(b"\n")
        oversized = record_payload_size(line) > limits.MAX_ARCHIVE_RECORD_BYTES
        if not terminated and len(line) < expected:
            # The file lost data that existed when this call started.
            return "archive_changed"
        if not terminated and len(line) < limit and line.endswith(b"\r"):
            # The CR at the end of the file may be half of a line ending.
            return "unfinished_record"
        if oversized and terminated:
            self._commit(len(line), issue="oversized_record")
        elif oversized:
            self._commit(len(line), state="skip", ends_record=False)
        else:
            decoded = decode_capture_line(self._position.records + 1, line)
            if not terminated and decoded.record is None:
                # A writer may still be adding to the last record.
                return "unfinished_record"
            self._commit(
                len(line),
                state="record" if terminated else "open",
                issue=decoded.issue,
                record=decoded.record,
            )
        return None

    def _resolve_open_record(
        self, stream: BufferedReader[FileIO], remaining: int
    ) -> str | None:
        """See whether a counted record has only gained its line ending."""
        ending = stream.read(min(2, remaining))
        if not ending:
            return "archive_changed"
        size = 1 if ending.startswith(b"\n") else 2 if ending == b"\r\n" else 0
        if size:
            stream.seek(self._position.offset + size)
            self._commit(size, ends_record=False)
        elif ending == b"\r":
            # Still half of a line ending. A second byte was there, but is gone.
            return "completed" if remaining == 1 else "archive_changed"
        else:
            stream.seek(self._position.offset)
            self._commit(0, state="drain", issue="changed_record", ends_record=False)
        return None

    def _skip(self, stream: BufferedReader[FileIO], remaining: int) -> str | None:
        """Drop input up to the next newline; an oversized record then counts."""
        chunk = stream.readline(min(limits.ARCHIVE_SKIP_BYTES, remaining))
        if not chunk:
            return "archive_changed"
        state = self._position.state
        if not chunk.endswith(b"\n"):
            self._commit(len(chunk), state=state, ends_record=False)
        elif state == "skip":
            self._commit(len(chunk), issue="oversized_record")
        else:
            self._commit(len(chunk), ends_record=False)
        return None
