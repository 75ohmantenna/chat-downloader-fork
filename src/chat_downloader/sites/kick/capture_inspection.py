# SPDX-License-Identifier: MIT

"""Content-free inspection of Kick live or replay JSONL captures and counters."""

from __future__ import annotations

import re
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from chat_downloader.sites.kick.constants import MESSAGE_GROUPS
from chat_downloader.utils.capture_reader import read_capture_lines, read_debug_summary
from chat_downloader.utils.json_types import get_dict, get_str

from .history import _epoch_microseconds
from .live_counters import (
    DELIVERY_COUNTERS,
    LIVE_COUNTER_DEFAULTS,
    LIVE_OUTCOMES,
    PARTIAL_LIVE_STOPS,
    REPLAY_COUNTERS,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

_KNOWN_TYPES = frozenset(t for group in MESSAGE_GROUPS.values() for t in group)
_LOCATION = re.compile(r"([0-9]+)-([0-9]+)")
_INVALID_SUMMARY = "invalid_run_summary"
_ANOMALIES = (
    "history_recovery_failure_count",
    "unsupported_event_count",
    "unknown_message_type_count",
    "malformed_event_count",
    "invalid_websocket_frame_count",
    "pusher_error_count",
    "public_state_poll_failure_count",
    "reconnect_backfill_truncated_count",
    "reconnect_backfill_truncated_microseconds",
    "deadline_accounting_incomplete",
)
_DEADLINE_TOTALS = frozenset(
    ("prefetched_after_deadline_count", "deadline_accounting_incomplete")
)
_GAPS = (
    "unaccounted_frames",
    "unaccounted_live_events",
    "emitted_minus_records",
    "summary_minus_records",
    "malformed_type_count_gap",
    "message_type_count_mismatches",
)


def _emote_texts(emote: Mapping[str, object]) -> set[str]:
    """Return permitted renderings for an ID, including mixed unnamed markers."""
    name = emote.get("name")
    if name is not None and (not isinstance(name, str) or not name):
        return set()
    expected = {f":emote_{emote['id']}:"}
    if name:
        expected.add(f":{name}:")
    return expected


def _emotes_valid(record: Mapping[str, object]) -> bool:
    """Validate every inclusive code-point range against its named emote."""
    emotes = record.get("emotes", [])
    if not isinstance(emotes, list):
        return False
    message = get_str(record, "message")
    for emote in emotes:
        if not isinstance(emote, dict) or not get_str(emote, "id"):
            return False
        expected = _emote_texts(emote)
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
            # One ID may mix named and unnamed markers; metadata stores one name.
            if message[start : end + 1] not in expected:
                return False
    return True


def _counter(
    values: Mapping[str, object], key: str, *, default: int | None = None
) -> int:
    value = values.get(key, default)
    if type(value) is not int or value < 0:
        raise ValueError(_INVALID_SUMMARY)
    return value


def _type_counts(value: object) -> dict[str, int]:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise ValueError(_INVALID_SUMMARY)
    return {key: _counter(value, key) for key in value}


def _deadline_prefetch(summary: Mapping[str, object]) -> tuple[int, bool]:
    """Return deadline-excluded records and finality; older logs omit both."""
    count = _counter(
        {"prefetched_after_deadline_count": 0, **summary},
        "prefetched_after_deadline_count",
    )
    return count, summary.get("deadline_prefetch_count_complete", True) is True


def _frame_accounting(
    summary: dict[str, object], inspection: _Inspection
) -> dict[str, int]:
    """Reconcile decoded frames and emitted records; expose only fixed keys."""
    counters = dict(get_dict(summary, "provider_diagnostics"))
    result = {
        key: _counter(counters, key, default=default)
        for key, default in LIVE_COUNTER_DEFAULTS.items()
    }
    if counters.keys() & DELIVERY_COUNTERS:
        result.update({key: _counter(counters, key) for key in DELIVERY_COUNTERS})
        if result["live_pending_count"] > 1:
            raise ValueError(_INVALID_SUMMARY)
        result["unaccounted_live_events"] = (
            result["parsed_event_count"]
            - sum(result[key] for key in LIVE_OUTCOMES)
            - result["live_pending_count"]
        )
    if type(summary.get("success")) is not bool:
        raise ValueError(_INVALID_SUMMARY)
    result["run_failed"] = int(not summary["success"])
    result["deadline_accounting_incomplete"] = int(not _deadline_prefetch(summary)[1])
    result["unaccounted_frames"] = (
        result["websocket_frame_count"]
        + result["synthetic_frame_count"]
        - sum(
            result[key]
            for key in (
                "control_frame_count",
                "parsed_event_count",
                "unsupported_event_count",
                "malformed_event_count",
                "pusher_error_count",
            )
        )
    )
    result["emitted_minus_records"] = (
        sum(
            result[key]
            for key in (
                "preloaded_emitted_count",
                "startup_backfill_emitted_count",
                "live_emitted_count",
                "reconnect_backfill_emitted_count",
            )
        )
        - inspection.records
        - _deadline_prefetch(summary)[0]
    )
    result["summary_minus_records"] = (
        _counter(summary, "message_count") - inspection.records
    )
    malformed = _type_counts(counters.get("malformed_event_type_counts"))
    for message_type in sorted(_KNOWN_TYPES):
        if count := malformed.get(message_type, 0):
            result[f"malformed_{message_type}"] = count
    result["malformed_type_count_gap"] = result["malformed_event_count"] - sum(
        malformed.values()
    )
    reported = _type_counts(summary.get("message_type_counts"))
    actual = {key: count for key, count in inspection.types.items() if count}
    result["message_type_count_mismatches"] = sum(
        reported.get(key, 0) != actual.get(key, 0)
        for key in reported.keys() | actual.keys()
    )
    return result


def _replay_accounting(  # noqa: C901 - validate and reconcile one replay ledger
    summaries: list[dict[str, object]], inspection: _Inspection
) -> dict[str, object]:
    """Reconcile replay runs without interpreting file parity as completeness."""
    totals = dict.fromkeys(
        (
            "pages",
            "raw_records",
            "emitted_records",
            "skipped_records",
            "filtered_records",
            "duplicate_records",
            "checkpoint_overlap_suppressed",
            "message_count",
            "prefetched_after_deadline_count",
            "deadline_accounting_incomplete",
        ),
        0,
    )
    reported: dict[str, int] = {}
    reasons: list[str] = []
    parities: list[str] = []
    statuses: dict[str, int] = {}
    bounds: list[tuple[int, int]] = []
    needs_review = bool(inspection.backsteps or inspection.missing_timestamps)
    raw_gap = 0
    for index, summary in enumerate(summaries):
        state = get_dict(summary, "provider_diagnostics")
        if (
            state.get("protocol") != "reverse"
            or type(summary.get("success")) is not bool
        ):
            raise ValueError(_INVALID_SUMMARY)
        reason, parity = summary.get("termination_reason"), summary.get("parity_status")
        if reason not in {
            "completed",
            "empty_window",
            "message_limit",
            "timeout",
            "inactivity_timeout",
            "interrupted",
            "error",
        } or parity not in {"passed", "failed", "not_run", "not_requested"}:
            raise ValueError(_INVALID_SUMMARY)
        reasons.append(str(reason))
        parities.append(str(parity))
        needs_review |= (
            not summary["success"]
            or (
                index == len(summaries) - 1
                and reason not in {"completed", "empty_window"}
            )
            or reason == "error"
            or parity in {"failed", "not_run"}
        )
        if "history_complete" in state and type(state["history_complete"]) is not bool:
            raise ValueError(_INVALID_SUMMARY)
        # Allow an omitted flag only for an empty window with no activity.
        empty = reason == "empty_window"
        needs_review |= state.get("history_complete", empty) is not True
        if empty:
            needs_review |= any(
                _counter(state, key, default=0) for key in REPLAY_COUNTERS
            )
        prefetched, prefetch_complete = _deadline_prefetch(summary)
        totals["prefetched_after_deadline_count"] += prefetched
        totals["deadline_accounting_incomplete"] += int(not prefetch_complete)
        # A count frozen before the worker stopped is only a lower bound, and
        # only a deadline stop can exclude already-emitted records.
        needs_review |= not prefetch_complete or (
            prefetched > 0 and reason not in {"timeout", "inactivity_timeout"}
        )
        for key in totals.keys() - _DEADLINE_TOTALS:
            source = summary if key == "message_count" else state
            required = key in {
                "pages",
                "raw_records",
                "emitted_records",
                "message_count",
            }
            totals[key] += _counter(
                source if required or key in source else {key: 0}, key
            )
        for key, count in _type_counts(summary.get("message_type_counts")).items():
            reported[key] = reported.get(key, 0) + count
        for key in ("malformed_timestamp", "malformed_object", "parse_error"):
            needs_review |= _counter(state, key) > 0 if key in state else False
        selected = (
            _counter(state, "selected_records")
            if "selected_records" in state
            else _counter(state, "emitted_records")
        )
        if reason == "completed" or "selected_records" in state:
            page_gap = (
                _counter(state, "raw_records")
                - selected
                - sum(
                    _counter(state, key) if key in state else 0
                    for key in (
                        "skipped_records",
                        "filtered_records",
                        "duplicate_records",
                    )
                )
            )
            raw_gap += page_gap
            needs_review |= page_gap != 0
        needs_review |= sum(
            _type_counts(summary.get("message_type_counts")).values()
        ) != _counter(summary, "message_count")
        prior_loss = state.get("prior_record_loss", False)
        if type(prior_loss) is not bool:
            raise ValueError(_INVALID_SUMMARY)
        needs_review |= prior_loss
        needs_review |= _counter(state, "emitted_records") - (
            _counter(state, "checkpoint_overlap_suppressed")
            if "checkpoint_overlap_suppressed" in state
            else 0
        ) - prefetched != _counter(summary, "message_count")
        start, end = state.get("requested_start"), state.get("requested_end")
        if not isinstance(start, str) or not isinstance(end, str):
            raise TypeError(_INVALID_SUMMARY)
        dates = [datetime.fromisoformat(value) for value in (start, end)]
        if any(value.tzinfo is None for value in dates):
            raise ValueError(_INVALID_SUMMARY)
        bounds.append((_epoch_microseconds(dates[0]), _epoch_microseconds(dates[1])))
        transport = get_dict(state, "transport")
        for key, count in _type_counts(transport.get("http_status_counts", {})).items():
            if key != "transport_error" and (
                len(key) != 3 or not key.isascii() or not key.isdigit()
            ):
                raise ValueError(_INVALID_SUMMARY)
            statuses[key] = statuses.get(key, 0) + count
    observed = (inspection.minimum_timestamp, inspection.maximum_timestamp)
    outside = any(
        value is not None
        and not min(a for a, _ in bounds) <= value <= max(b for _, b in bounds)
        for value in observed
    )
    actual = {key: count for key, count in inspection.types.items() if count}
    type_gap = sum(
        reported.get(key, 0) != actual.get(key, 0)
        for key in reported.keys() | actual.keys()
    )
    count_gap = totals["message_count"] - inspection.records
    emitted_gap = (
        totals["emitted_records"]
        - totals["checkpoint_overlap_suppressed"]
        - totals["prefetched_after_deadline_count"]
        - totals["message_count"]
    )
    return {
        **totals,
        "termination_reasons": reasons,
        "parity_statuses": parities,
        "http_status_counts": statuses,
        "requested_bounds_microseconds": bounds,
        "observed_bounds_microseconds": observed,
        "raw_accounting_gap": raw_gap,
        "summary_minus_records": count_gap,
        "emitted_minus_written": emitted_gap,
        "message_type_count_mismatches": type_gap,
        "outside_requested_bounds": outside,
        "needs_review": bool(
            needs_review or raw_gap or count_gap or emitted_gap or type_gap or outside
        ),
    }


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
        self.minimum_timestamp: int | None = None
        self.maximum_timestamp: int | None = None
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
        reply = record.get("in_reply_to")
        if reply is not None and (
            not isinstance(reply, dict) or not _emotes_valid(reply)
        ):
            self.issue("invalid_reply_emote_locations")
        if message_type == "text_message" and not get_str(record, "message"):
            self.issue("missing_text_content")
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
        else:
            self.issue("missing_message_id")
        if message_type == "text_message" and not get_str(
            get_dict(record, "author"), "id"
        ):
            self.issue("missing_text_author_id")

    def _timestamp(self, record: Mapping[str, object], message_type: str) -> None:
        received = record.get("received_timestamp")
        if received is not None and (type(received) is not int or received < 0):
            self.issue("invalid_received_timestamp")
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


def _review_reasons(
    record_issues: Mapping[str, object],
    replay_accounting: dict[str, object] | None,
    accounting: dict[str, int] | None,
    summary: dict[str, object],
) -> list[str]:
    """Explain review status using fixed codes without echoing summary values."""
    reasons = []
    if record_issues:
        reasons.append("record_issues")
    if replay_accounting and replay_accounting["needs_review"]:
        reasons.append("replay_incomplete_or_inconsistent")
    if accounting:
        if accounting["run_failed"]:
            reasons.append(
                "run_interrupted"
                if summary.get("termination_reason") == "interrupted"
                else "run_failed"
            )
        if accounting["deadline_accounting_incomplete"]:
            reasons.append("deadline_accounting_incomplete")
        if accounting.get("live_pending_count"):
            counters = get_dict(summary, "provider_diagnostics")
            reason = summary.get(
                "termination_reason", counters.get("termination_reason")
            )
            if reason not in PARTIAL_LIVE_STOPS:
                reasons.append("unexpected_pending_event")
        if any(accounting.get(key, 0) != 0 for key in _GAPS):
            reasons.append("accounting_gaps")
        if any(
            accounting[key] != 0
            for key in _ANOMALIES
            if key != "deadline_accounting_incomplete"
        ):
            reasons.append("provider_anomalies")
    return reasons


def inspect_capture(
    path: Path | None,
    debug_log: Path | list[Path] | None = None,
    *,
    run_summary: dict[str, object] | None = None,
) -> dict[str, object]:
    """Inspect closed artifacts with offline logs or an in-memory run summary."""
    if debug_log is not None and run_summary is not None:
        msg = "Use either debug logs or a run summary, not both."
        raise ValueError(msg)
    with (
        tempfile.TemporaryDirectory(prefix="kick-inspection-") as directory,
        closing(sqlite3.connect(Path(directory) / "ids.sqlite")) as database,
    ):
        inspection = _Inspection(database)
        if path is not None:
            inspection.read(path)
        report = inspection.report()
    paths = (
        debug_log if isinstance(debug_log, list) else [debug_log] if debug_log else []
    )
    summaries = (
        [run_summary]
        if run_summary is not None
        else [read_debug_summary(path) for path in paths]
    )
    replay = bool(
        summaries
        and get_dict(summaries[0], "provider_diagnostics").get("protocol") == "reverse"
    )
    if len(summaries) > 1 and not replay:
        raise ValueError(_INVALID_SUMMARY)
    accounting = (
        _frame_accounting(summaries[0], inspection)
        if summaries and not replay
        else None
    )
    replay_accounting = _replay_accounting(summaries, inspection) if replay else None
    report["replay_accounting"] = replay_accounting
    report["frame_accounting"] = accounting
    reasons = _review_reasons(
        inspection.issues,
        replay_accounting,
        accounting,
        summaries[0] if summaries else {},
    )
    report["review_reasons"] = reasons
    report["status"] = "review" if reasons else "ok"
    return report
