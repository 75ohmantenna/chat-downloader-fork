# SPDX-License-Identifier: MIT

"""Content-free inspection of YouTube JSONL records and run provenance."""

from __future__ import annotations

import math
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from chat_downloader.request_profiles import REQUEST_PROFILES
from chat_downloader.sites._manifest_fields import ManifestFields
from chat_downloader.utils.capture_reader import read_capture_lines
from chat_downloader.utils.json_types import get_dict, get_str

from .constants_message import _MESSAGE_TYPES, REPLAY_NOTICE_TIMESTAMP_SOURCE
from .live_timing import (
    COMPARABLE_FIELDS,
    LIVE_TIMING_FIELDS,
    LIVE_TIMING_KEY,
    SourceTimingCounter,
)
from .message_pipeline import NonEmissionReason

if TYPE_CHECKING:
    from collections.abc import Mapping

# Known UI controls are emitted by the all-types filter but are deliberately
# excluded from selectable message groups.
_KNOWN_TYPES = frozenset(_MESSAGE_TYPES) - {"all"} | {"tooltip", "remove_banner"}
_PROFILES = set(REQUEST_PROFILES)
_VIEWS = {"Top chat", "Live chat", "Top chat replay", "Live chat replay"}
_INVALID_SUMMARY = "invalid_run_summary"
_COUNTERS = (
    "bootstrap_request_count",
    "bootstrap_http_error_count",
    "bootstrap_network_error_count",
    "bootstrap_fallback_count",
    "bootstrap_profile_switch_count",
    "continuation_request_count",
    "continuation_retry_count",
    "continuation_profile_switch_count",
    "http_error_count",
    "network_error_count",
    "json_error_count",
    "parse_error",
)

MANIFEST_FIELDS = ManifestFields(
    counters=(
        *_COUNTERS,
        "poll_count",
        "processed_action_count",
        "emitted_message_count",
        "channel_overlap_suppressed_count",
        "replay_timestamp_missing_count",
        "replay_zero_offset_without_timestamp_count",
        "replay_repeated_page_count",
        "initial_replay_recovery_attempt_count",
        "initial_replay_recovery_success_count",
        "initial_live_recovery_attempt_count",
        "initial_live_recovery_success_count",
    ),
    labels={
        "initial_request_profile": _PROFILES,
        "active_request_profile": _PROFILES,
        "chat_view": _VIEWS,
    },
    grouped_counters={
        "non_emission_counts": tuple(reason.value for reason in NonEmissionReason),
        LIVE_TIMING_KEY: LIVE_TIMING_FIELDS,
    },
)


def _offset(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except OverflowError:
        return None
    return numeric if math.isfinite(numeric) else None


def _choice(value: object, choices: set[str]) -> str | None:
    return value if isinstance(value, str) and value in choices else None


class _Inspection:
    """Keep aggregate counts in memory and text-message IDs in temporary storage."""

    def __init__(
        self, database: sqlite3.Connection, capture_start: int | None, prior: int
    ) -> None:
        self.database = database
        self.source_timing = SourceTimingCounter(capture_start)
        database.execute("CREATE TABLE ids (id TEXT PRIMARY KEY) WITHOUT ROWID")
        self.lines = 0
        self.records = 0
        self.prior = prior
        self.appended_types: dict[str, int] = {}
        self.types = dict.fromkeys(sorted(_KNOWN_TYPES), 0)
        self.issues: dict[str, dict[str, int]] = {}
        self.missing_timestamps = 0
        self.request_time_notice_timestamps = 0
        self.receive_fallbacks = 0
        self.missing_all_timestamps = 0
        self.zero_without_timestamp = 0
        self.minimum_offset: float | None = None
        self.maximum_offset: float | None = None
        self.previous_offset: float | None = None
        self.offset_backsteps = 0

    def issue(self, key: str) -> None:
        entry = self.issues.setdefault(key, {"count": 0, "first_line": self.lines})
        entry["count"] += 1

    def record(self, record: Mapping[str, object]) -> None:
        self.records += 1
        kind = get_str(record, "message_type")
        if kind in self.types:
            self.types[kind] += 1
            if self.prior and self.records > self.prior:
                self.appended_types[kind] = self.appended_types.get(kind, 0) + 1
        else:
            self.issue("unknown_message_type")
        if kind == "text_message" and get_str(record, "action_type") in {
            "",
            "add_chat_item",
        }:
            identity = get_str(record, "message_id")
            if not identity:
                self.issue("missing_text_message_id")
            elif (
                self.database.execute(
                    "INSERT OR IGNORE INTO ids VALUES (?)", (identity,)
                ).rowcount
                == 0
            ):
                self.issue("duplicate_text_message_id")
        self._timing(record, kind)

    def _timing(self, record: Mapping[str, object], kind: str) -> None:
        if kind == "chat_ended":
            return
        self.source_timing.observe(record)
        timestamp = record.get("timestamp")
        if timestamp is None:
            self.missing_timestamps += 1
        elif type(timestamp) is not int or timestamp < 0:
            self.issue("invalid_timestamp")
        elif (
            kind == "viewer_engagement_message"
            and record.get("timestamp_source") == REPLAY_NOTICE_TIMESTAMP_SOURCE
        ):
            self.request_time_notice_timestamps += 1
        received = record.get("received_timestamp")
        if received is not None and (type(received) is not int or received < 0):
            self.issue("invalid_received_timestamp")
        elif timestamp is None:
            if received is None:
                self.missing_all_timestamps += 1
            else:
                self.receive_fallbacks += 1
        offset = record.get("time_in_seconds")
        if offset is None:
            return
        value = _offset(offset)
        if value is None:
            self.issue("invalid_replay_offset")
            return
        self.zero_without_timestamp += int(value == 0 and timestamp is None)
        self.minimum_offset = (
            min(self.minimum_offset, value)
            if self.minimum_offset is not None
            else value
        )
        self.maximum_offset = (
            max(self.maximum_offset, value)
            if self.maximum_offset is not None
            else value
        )
        self.offset_backsteps += int(
            self.previous_offset is not None and value < self.previous_offset
        )
        self.previous_offset = value

    def read(self, path: Path) -> None:
        for line in read_capture_lines(path):
            self.lines = line.line_number
            if line.issue is not None:
                self.issue(line.issue)
            elif line.record is not None:
                self.record(line.record)


def _accounting(
    summary: Mapping[str, object], inspection: _Inspection
) -> dict[str, object]:
    """Validate the fixed summary fields without exposing arbitrary source strings."""
    diagnostics = get_dict(summary, "provider_diagnostics")
    counters = {}
    for key in _COUNTERS:
        value = diagnostics.get(key, 0)
        if type(value) is not int or value < 0:
            raise ValueError(_INVALID_SUMMARY)
        counters[key] = value
    count = summary.get("message_count")
    prior = inspection.prior
    prior_loss = diagnostics.get("prior_record_loss", False)
    types = get_dict(summary, "message_type_counts")
    if (
        type(count) is not int
        or count < 0
        or type(prior_loss) is not bool
        or type(summary.get("success")) is not bool
        or not isinstance(summary.get("message_type_counts"), dict)
        or any(type(v) is not int or v < 0 for v in types.values())
    ):
        raise ValueError(_INVALID_SUMMARY)
    # A resumed manifest's type counts describe just the appended records.
    observed = inspection.appended_types if prior else inspection.types
    mismatches = sum(
        types.get(key, 0) != observed.get(key, 0)
        for key in types.keys() | observed.keys()
    )
    return {
        "counters": counters,
        "initial_request_profile": _choice(
            diagnostics.get("initial_request_profile"), _PROFILES
        ),
        "active_request_profile": _choice(
            diagnostics.get("active_request_profile"), _PROFILES
        ),
        "chat_view": _choice(diagnostics.get("chat_view"), _VIEWS),
        "summary_minus_records": count + prior - inspection.records,
        "type_counts_comparable": prior == 0,
        "prior_record_loss": prior_loss,
        "message_type_count_mismatches": mismatches if prior == 0 else None,
        # Trust the boundary only if every line parsed and the totals match.
        "resumed_type_count_mismatches": (
            mismatches
            if prior and inspection.lines == inspection.records == prior + count
            else None
        ),
        "run_failed": summary.get("success") is not True,
        "parity_failed": summary.get("parity_status") == "failed",
        "live_timing_mismatches": _live_timing_mismatches(
            diagnostics, inspection, prior
        ),
    }


def _live_timing(diagnostics: Mapping[str, object]) -> dict[str, int] | None:
    """Validate a supplied live timing group; absence means a replay or old run."""
    group = diagnostics.get(LIVE_TIMING_KEY)
    if group is None:
        return None
    if not isinstance(group, dict) or any(
        type(group.get(key, 0)) is not int or group.get(key, 0) < 0
        for key in LIVE_TIMING_FIELDS
    ):
        raise ValueError(_INVALID_SUMMARY)
    return {key: group[key] for key in LIVE_TIMING_FIELDS if key in group}


def _live_timing_mismatches(
    diagnostics: Mapping[str, object], inspection: _Inspection, prior: int
) -> list[str] | None:
    """Compare provider timing with the file only when both hold the same records.

    Provider counts cover emitted records. Deadline prefetch, a message limit,
    channel overlap suppression, or resumed prior records can make the file
    differ, so those runs return None instead of a comparison. Each channel
    stream counts against its own start, so only single-stream runs compare.
    """
    group = _live_timing(diagnostics)
    emitted = diagnostics.get("emitted_message_count")
    if (
        group is None
        or group.get("stream_count") != 1
        or prior
        or type(emitted) is not int
        or emitted != inspection.records - inspection.types.get("chat_ended", 0)
        or diagnostics.get("channel_overlap_suppressed_count", 0)
    ):
        return None
    observed = inspection.source_timing.counts
    return sorted(key for key in COMPARABLE_FIELDS if group.get(key) != observed[key])


def inspect_capture(
    path: Path | None, *, run_summary: Mapping[str, object] | None = None
) -> dict[str, object]:
    """Inspect a single run; absent mobile timestamps remain an observation."""
    with (
        tempfile.TemporaryDirectory(prefix="youtube-inspection-") as directory,
        closing(sqlite3.connect(Path(directory) / "ids.sqlite")) as database,
    ):
        diagnostics = (
            get_dict(run_summary, "provider_diagnostics")
            if run_summary is not None
            else {}
        )
        group = diagnostics.get(LIVE_TIMING_KEY)
        start = (
            group.get("capture_start_timestamp") if isinstance(group, dict) else None
        )
        prior = run_summary.get("prior_message_count", 0) if run_summary else 0
        if type(prior) is not int or prior < 0:
            raise ValueError(_INVALID_SUMMARY)
        inspection = _Inspection(database, start if type(start) is int else None, prior)
        if path is not None:
            inspection.read(path)
        accounting = (
            _accounting(run_summary, inspection) if run_summary is not None else None
        )
        return {
            "jsonl_lines": inspection.lines,
            "records": inspection.records,
            "message_types": {k: v for k, v in inspection.types.items() if v},
            "issues": inspection.issues,
            "missing_source_timestamps": inspection.missing_timestamps,
            "request_time_notice_timestamps": inspection.request_time_notice_timestamps,
            "received_timestamp_fallbacks": inspection.receive_fallbacks,
            "missing_all_timestamps": inspection.missing_all_timestamps,
            "timing_status": "missing"
            if inspection.missing_all_timestamps
            else "receive_fallback"
            if inspection.receive_fallbacks
            else "source",
            "zero_offset_without_timestamp": inspection.zero_without_timestamp,
            "minimum_offset_seconds": inspection.minimum_offset,
            "maximum_offset_seconds": inspection.maximum_offset,
            "offset_backsteps": inspection.offset_backsteps,
            "source_timestamp_backsteps": inspection.source_timing.counts[
                "source_timestamp_backstep_count"
            ],
            "run_accounting": accounting,
            "status": "review"
            if inspection.issues
            or (
                accounting
                and (
                    accounting["summary_minus_records"]
                    or accounting["message_type_count_mismatches"]
                    or accounting["resumed_type_count_mismatches"]
                    or accounting["run_failed"]
                    or accounting["prior_record_loss"]
                    or accounting["parity_failed"]
                    or accounting["live_timing_mismatches"]
                    or get_dict(accounting, "counters")["parse_error"]
                )
            )
            else "ok",
        }
