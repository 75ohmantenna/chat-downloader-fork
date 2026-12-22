# SPDX-License-Identifier: MIT

"""Single-pass integrity checks for captures with one message ID namespace."""

from __future__ import annotations

import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from chat_downloader.utils.capture_reader import read_capture_lines
from chat_downloader.utils.json_types import get_dict, get_str

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

# Bound both indices before integer conversion.
_LOCATION = re.compile(r"([0-9]{1,12})-([0-9]{1,12})")


def emote_locations_valid(
    record: Mapping[str, object],
    emote_texts: Callable[[Mapping[str, object]], tuple[str, ...]],
) -> bool:
    """Match every inclusive code point range against the provider's emote text.

    Call emote_texts once per emote for the allowed nonempty strings.
    An empty tuple signals invalid metadata.
    """
    emotes = record.get("emotes", [])
    if not isinstance(emotes, list):
        return False
    message = get_str(record, "message")
    for emote in emotes:
        if not isinstance(emote, dict):
            return False
        expected = emote_texts(emote)
        locations = emote.get("locations")
        if not expected or not isinstance(locations, list) or not locations:
            return False
        for location in locations:
            match = _LOCATION.fullmatch(location) if isinstance(location, str) else None
            if match is None:
                return False
            start, end = map(int, match.groups())
            if not start <= end < len(message):
                return False
            if message[start : end + 1] not in expected:
                return False
    return True


class CaptureInspection:
    """Keep bounded counts and findings without retaining messages or IDs."""

    def __init__(self, known_types: frozenset[str]) -> None:
        self.lines = 0
        self.records = 0
        self.types = dict.fromkeys(sorted(known_types), 0)
        self.issues: dict[str, dict[str, int]] = {}
        self.previous_timestamp: int | None = None
        self.minimum_timestamp: int | None = None
        self.maximum_timestamp: int | None = None
        self.backsteps = 0
        self.max_backstep = 0
        self.first_backstep: int | None = None
        self.missing_timestamps = 0
        self.shapes = {"emotes": 0, "replies": 0, "badges": 0}

    def issue(self, kind: str) -> None:
        """Count a finding at the current physical line."""
        entry = self.issues.setdefault(kind, {"count": 0, "first_line": self.lines})
        entry["count"] += 1

    def count_record(self, record: Mapping[str, object]) -> str:
        """Count message types and shapes and return the type for validation."""
        self.records += 1
        message_type = get_str(record, "message_type")
        if message_type in self.types:
            self.types[message_type] += 1
        else:
            self.issue("unknown_message_type")
        self.shapes["emotes"] += bool(record.get("emotes"))
        self.shapes["replies"] += bool(record.get("in_reply_to"))
        self.shapes["badges"] += bool(get_dict(record, "author").get("badges"))
        return message_type

    def check_text_author(
        self, record: Mapping[str, object], message_type: str
    ) -> None:
        """Require an author ID on text messages."""
        if message_type == "text_message" and not get_str(
            get_dict(record, "author"), "id"
        ):
            self.issue("missing_text_author_id")

    def check_timestamp(self, record: Mapping[str, object], message_type: str) -> None:
        """Compare consecutive valid source times in integer microseconds."""
        timestamp = record.get("timestamp")
        if timestamp is None:
            self.missing_timestamps += 1
            if message_type == "text_message":
                self.issue("missing_text_timestamp")
            return
        if type(timestamp) is not int or timestamp < 0:
            self.issue("invalid_timestamp")
            return
        self.minimum_timestamp = (
            min(self.minimum_timestamp, timestamp)
            if self.minimum_timestamp is not None
            else timestamp
        )
        self.maximum_timestamp = (
            max(self.maximum_timestamp, timestamp)
            if self.maximum_timestamp is not None
            else timestamp
        )
        if self.previous_timestamp is not None and timestamp < self.previous_timestamp:
            self.backsteps += 1
            self.max_backstep = max(
                self.max_backstep, self.previous_timestamp - timestamp
            )
            if self.first_backstep is None:
                self.first_backstep = self.lines
        self.previous_timestamp = timestamp

    def report(self) -> dict[str, object]:
        """Return the shared content-free fields before ledger reconciliation."""
        return {
            "jsonl_lines": self.lines,
            "records": self.records,
            "message_types": {key: value for key, value in self.types.items() if value},
            "issues": self.issues,
            "shape_counts": self.shapes,
            "missing_timestamps": self.missing_timestamps,
            "timestamp_backsteps": self.backsteps,
            "first_timestamp_backstep_line": self.first_backstep,
            "max_timestamp_backstep_microseconds": self.max_backstep,
        }


def inspect_records(
    path: Path | None,
    *,
    prefix: str,
    known_types: frozenset[str],
    check_record: Callable[[CaptureInspection, Mapping[str, object], str], None],
) -> CaptureInspection:
    """Scan one capture, keeping exact ID membership on disk during the scan."""
    with (
        tempfile.TemporaryDirectory(prefix=prefix) as directory,
        closing(sqlite3.connect(Path(directory) / "ids.sqlite")) as database,
    ):
        database.execute("CREATE TABLE ids (id TEXT PRIMARY KEY) WITHOUT ROWID")
        inspection = CaptureInspection(known_types)
        if path is None:
            return inspection
        for line in read_capture_lines(path):
            inspection.lines = line.line_number
            if line.issue is not None:
                inspection.issue(line.issue)
            elif line.record is not None:
                message_type = inspection.count_record(line.record)
                message_id = get_str(line.record, "message_id")
                if message_id:
                    cursor = database.execute(
                        "INSERT OR IGNORE INTO ids VALUES (?)", (message_id,)
                    )
                    if cursor.rowcount == 0:
                        inspection.issue("duplicate_message_id")
                check_record(inspection, line.record, message_type)
    return inspection
