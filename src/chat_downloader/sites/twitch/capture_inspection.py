# SPDX-License-Identifier: MIT

"""Content-free automatic and offline inspection of Twitch live JSONL captures."""

from __future__ import annotations

import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from chat_downloader.sites.twitch.constants import MESSAGE_GROUPS
from chat_downloader.utils.capture_reader import read_capture_lines, read_debug_summary
from chat_downloader.utils.json_types import get_dict, get_str

if TYPE_CHECKING:
    from collections.abc import Mapping

_KNOWN_TYPES = frozenset(t for group in MESSAGE_GROUPS.values() for t in group)
_LOCATION = re.compile(r"([0-9]+)-([0-9]+)")
_INVALID_SUMMARY = "invalid_run_summary"
_FRAME_KEYS = (
    "received_irc_frame_count",
    "benign_irc_control_frame_count",
    "parsed_irc_message_count",
)


def _emotes_valid(record: Mapping[str, object]) -> bool:
    """Validate every inclusive code-point range against its named emote."""
    emotes = record.get("emotes", [])
    if not isinstance(emotes, list):
        return False
    message = get_str(record, "message")
    for emote in emotes:
        if not isinstance(emote, dict) or not get_str(emote, "name"):
            return False
        locations = emote.get("locations")
        if not isinstance(locations, list) or not locations:
            return False
        for location in locations:
            match = _LOCATION.fullmatch(location) if isinstance(location, str) else None
            if match is None:
                return False
            # Reject oversized indices before int conversion (including its limit).
            if any(len(part) > 12 for part in match.groups()):
                return False
            start, end = map(int, match.groups())
            if not 0 <= start <= end < len(message):
                return False
            if message[start : end + 1] != emote["name"]:
                return False
    return True


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(_INVALID_SUMMARY)
    return value


def _account_frames(counters: Mapping[str, object]) -> dict[str, int]:
    """Validate the fixed counter schema and calculate unaccounted frames."""
    result = {key: _count(counters.get(key)) for key in _FRAME_KEYS}
    result["unaccounted_frames"] = result[_FRAME_KEYS[0]] - sum(
        result[key] for key in _FRAME_KEYS[1:]
    )
    return result


class _Inspection:
    """Retain bounded diagnostics; exact ID membership lives in temporary SQLite."""

    def __init__(self, database: sqlite3.Connection) -> None:
        self.database = database
        database.execute("CREATE TABLE ids (id TEXT PRIMARY KEY) WITHOUT ROWID")
        self.lines = 0
        self.records = 0
        self.types = dict.fromkeys(sorted(_KNOWN_TYPES), 0)
        self.issues: dict[str, dict[str, int]] = {}
        self.previous_timestamp: int | None = None
        self.backsteps = 0
        self.max_backstep = 0
        self.first_backstep: int | None = None
        self.missing_timestamps = 0
        self.shapes = {"emotes": 0, "replies": 0, "badges": 0}

    def issue(self, kind: str) -> None:
        entry = self.issues.setdefault(kind, {"count": 0, "first_line": self.lines})
        entry["count"] += 1

    def record(self, record: Mapping[str, object]) -> None:
        self.records += 1
        message_type = get_str(record, "message_type")
        if message_type in self.types:
            self.types[message_type] += 1
        else:
            self.issue("unknown_message_type")
        self._identity(record, message_type)
        self._timestamp(record, message_type)
        if not _emotes_valid(record):
            self.issue("invalid_emote_locations")
        self.shapes["emotes"] += bool(record.get("emotes"))
        self.shapes["replies"] += bool(record.get("in_reply_to"))
        self.shapes["badges"] += bool(get_dict(record, "author").get("badges"))

    def _identity(self, record: Mapping[str, object], message_type: str) -> None:
        message_id = get_str(record, "message_id")
        if message_id:
            cursor = self.database.execute(
                "INSERT OR IGNORE INTO ids VALUES (?)", (message_id,)
            )
            if cursor.rowcount == 0:
                self.issue("duplicate_message_id")
        elif message_type == "text_message":
            self.issue("missing_text_message_id")
        if message_type == "text_message" and not get_str(
            get_dict(record, "author"), "id"
        ):
            self.issue("missing_text_author_id")

    def _timestamp(self, record: Mapping[str, object], message_type: str) -> None:
        timestamp = record.get("timestamp")
        if timestamp is None:
            self.missing_timestamps += 1
            if message_type == "text_message":
                self.issue("missing_text_timestamp")
            return
        if type(timestamp) is not int or timestamp < 0:
            self.issue("invalid_timestamp")
            return
        if self.previous_timestamp is not None and timestamp < self.previous_timestamp:
            self.backsteps += 1
            self.max_backstep = max(
                self.max_backstep, self.previous_timestamp - timestamp
            )
            if self.first_backstep is None:
                self.first_backstep = self.lines
        self.previous_timestamp = timestamp

    def read(self, path: Path) -> None:
        for line in read_capture_lines(path):
            self.lines = line.line_number
            if line.issue is not None:
                self.issue(line.issue)
            elif line.record is not None:
                self.record(line.record)

    def report(self) -> dict[str, object]:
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


def _type_mismatches(value: object, actual: dict[str, int]) -> int:
    """Return a count only. Unknown keys may contain private text."""
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise ValueError(_INVALID_SUMMARY)
    return sum(
        _count(value.get(key, 0)) != actual.get(key, 0)
        for key in value.keys() | actual.keys()
    )


def _check_live_summary(summary: Mapping[str, object]) -> None:
    """Require the current runtime schema. Only replay supports prior rows."""
    required = {
        "success",
        "message_count",
        "message_type_counts",
        "prefetched_after_deadline_count",
        "deadline_prefetch_count_complete",
    }
    if (
        not required.issubset(summary)
        or "live_emitted_count" not in get_dict(summary, "provider_diagnostics")
        or _count(summary.get("prior_message_count", 0))
    ):
        raise ValueError(_INVALID_SUMMARY)


def _run_gaps(
    summary: Mapping[str, object],
    counters: Mapping[str, object],
    inspection: _Inspection,
) -> dict[str, int]:
    """Compare available run totals with JSONL. Older logs only report frames."""
    gaps = {}
    for key, field in (
        ("success", "run_failed"),
        ("deadline_prefetch_count_complete", "deadline_accounting_incomplete"),
    ):
        if key in summary:
            if type(summary[key]) is not bool:
                raise ValueError(_INVALID_SUMMARY)
            gaps[field] = int(not summary[key])
    if "message_count" in summary:
        gaps["summary_minus_records"] = (
            _count(summary["message_count"]) - inspection.records
        )
    if "message_type_counts" in summary:
        gaps["message_type_count_mismatches"] = _type_mismatches(
            summary["message_type_counts"], inspection.types
        )
    # IRC emissions already exclude filtered and duplicate messages. A timed
    # reader can fetch another emission without handing it to the writers.
    prefetch = _count(summary.get("prefetched_after_deadline_count", 0))
    if "live_emitted_count" in counters:
        emitted = _count(counters["live_emitted_count"])
        if "prefetched_after_deadline_count" in summary and not gaps.get(
            "deadline_accounting_incomplete"
        ):
            gaps["emitted_minus_records"] = emitted - prefetch - inspection.records
    return gaps


def inspect_capture(
    path: Path | None,
    debug_log: Path | None = None,
    *,
    diagnostics: Mapping[str, object] | None = None,
    run_summary: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Inspect one run without retaining message bodies or printing identifiers."""
    if sum(arg is not None for arg in (debug_log, diagnostics, run_summary)) > 1:
        msg = "Supply only one of debug_log, diagnostics, or run_summary."
        raise ValueError(msg)
    if run_summary is not None:
        _check_live_summary(run_summary)
    with (
        tempfile.TemporaryDirectory(prefix="twitch-inspection-") as directory,
        closing(sqlite3.connect(Path(directory) / "ids.sqlite")) as database,
    ):
        inspection = _Inspection(database)
        if path is not None:
            inspection.read(path)
        report = inspection.report()
    if debug_log is not None:
        run_summary = read_debug_summary(debug_log)
    gaps = {}
    if run_summary is not None:
        diagnostics = get_dict(run_summary, "provider_diagnostics")
        gaps = _run_gaps(run_summary, diagnostics, inspection)
    accounting = _account_frames(diagnostics) if diagnostics is not None else None
    report["frame_accounting"] = accounting
    report["run_accounting"] = gaps or None
    report["status"] = (
        "review"
        if inspection.issues
        or (accounting and accounting["unaccounted_frames"])
        or any(gaps.values())
        else "ok"
    )
    return report
