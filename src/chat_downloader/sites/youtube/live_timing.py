# SPDX-License-Identifier: MIT

"""Live record timing: receipt fallback, capture offsets, and timing diagnostics.

The diagnostics are content-free bounded integers published under
``live_timing`` in the capture diagnostics. They describe the capture window and
the provider's source timestamps without changing either: records keep provider
order, source ``timestamp`` values, and the per-batch ``received_timestamp``
fallback.
"""

from __future__ import annotations

from time import time_ns
from typing import TYPE_CHECKING

from .continuation_helpers import (
    derive_live_offset_milliseconds,
    enrich_live_message_timing,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from chat_downloader.utils.json_types import JSONDict

    from .continuation_helpers import ContinuationLoopState

LIVE_TIMING_KEY = "live_timing"
_RESPONSE_TIME_NOTICE = "viewer_engagement_message"
# A reordering beyond this is rarer than YouTube's ordinary sub-second interleaving.
LARGE_BACKSTEP_MICROSECONDS = 1_000_000
# Fields the capture inspector can recompute from closed JSONL output.
COMPARABLE_FIELDS = (
    "pre_start_source_timestamp_count",
    "max_pre_start_age_microseconds",
    "received_timestamp_fallback_count",
    "source_timestamp_backstep_count",
    "source_timestamp_backstep_over_1s_count",
    "max_source_timestamp_backstep_microseconds",
)
# Running totals summed across channel-discovered streams.
_SUMMED_FIELDS = (
    "stream_count",
    "batch_count",
    "pre_start_source_timestamp_count",
    "received_timestamp_fallback_count",
    "source_timestamp_backstep_count",
    "source_timestamp_backstep_over_1s_count",
)
_MAXIMUM_FIELDS = (
    "max_pre_start_age_microseconds",
    "max_later_pre_start_age_microseconds",
    "max_source_timestamp_backstep_microseconds",
)
_INITIAL_BATCH_FIELDS = (
    "initial_batch_emitted_count",
    "initial_batch_pre_start_source_timestamp_count",
    "initial_batch_received_timestamp_fallback_count",
)
# Startup observations belong to one stream; receipt to the latest.
_FIRST_FIELDS = (
    "capture_start_timestamp",
    "first_batch_received_timestamp",
    *_INITIAL_BATCH_FIELDS,
)
_LATEST_FIELDS = ("last_batch_received_timestamp",)
LIVE_TIMING_FIELDS = _FIRST_FIELDS + _LATEST_FIELDS + _SUMMED_FIELDS + _MAXIMUM_FIELDS


def begin_live_batch(observer: LiveTimingDiagnostics | None) -> int:
    """Return one batch's UTC-microsecond receipt time and record the batch."""
    received_timestamp = time_ns() // 1000
    if observer is not None:
        observer.begin_batch(received_timestamp)
    return received_timestamp


def apply_live_timing(
    message: JSONDict,
    loop_state: ContinuationLoopState,
    live_start_time_ms: int,
    received_timestamp: int,
    observer: LiveTimingDiagnostics | None = None,
) -> None:
    """Add signed presentation timing and advance nonnegative polling state."""
    if message.get("timestamp") is None:
        message["received_timestamp"] = received_timestamp
    if observer is not None:
        observer.record(message)
    live_offset = derive_live_offset_milliseconds(message, live_start_time_ms)
    if live_offset is not None:
        enrich_live_message_timing(message, live_offset)
        current_poll_offset = loop_state.offset_milliseconds or 0
        loop_state.offset_milliseconds = max(current_poll_offset, live_offset, 0)


class SourceTimingCounter:
    """Apply the shared source-timing rules to records in emission order.

    Records without an integer source ``timestamp`` never affect backsteps. A
    record counts as a receipt fallback only when its source timestamp is absent
    and it carries an integer ``received_timestamp``. Viewer engagement notices
    carry the response-generation time rather than a chat event time, so they
    count toward pre-start totals but never toward backsteps.
    """

    def __init__(self, capture_start: int | None) -> None:
        """Count pre-start records only when a capture start is known."""
        self.capture_start = capture_start
        self.counts = dict.fromkeys(COMPARABLE_FIELDS, 0)
        self._previous: int | None = None

    def observe(self, record: Mapping[str, object]) -> int | None:
        """Count one record and return its pre-start age, if any."""
        counts = self.counts
        timestamp = record.get("timestamp")
        if type(timestamp) is not int:
            if timestamp is None and type(record.get("received_timestamp")) is int:
                counts["received_timestamp_fallback_count"] += 1
            return None
        previous = self._previous
        if record.get("message_type") == _RESPONSE_TIME_NOTICE:
            previous = None
        else:
            self._previous = timestamp
        if previous is not None and timestamp < previous:
            step = previous - timestamp
            counts["source_timestamp_backstep_count"] += 1
            counts["source_timestamp_backstep_over_1s_count"] += int(
                step > LARGE_BACKSTEP_MICROSECONDS
            )
            _raise(counts, "max_source_timestamp_backstep_microseconds", step)
        if self.capture_start is None or timestamp >= self.capture_start:
            return None
        age = self.capture_start - timestamp
        counts["pre_start_source_timestamp_count"] += 1
        _raise(counts, "max_pre_start_age_microseconds", age)
        return age


class LiveTimingDiagnostics:
    """Count timing observations for accepted live continuation batches.

    A batch is one structurally accepted continuation response, including an
    empty one. Retried requests, rejected initial requests, and incomplete
    responses that trigger profile fallback are not batches. The first batch
    defines the ``initial_batch_*`` counts, which stay zero when that batch
    emits nothing; records from later batches never count as initial.

    Each change publishes a fresh copy of the group, so a concurrent reader sees
    one consistent set of values and never a dictionary that is changing size.
    """

    def __init__(self, diagnostics: dict[str, object], live_start_time_ms: int) -> None:
        """Publish a fresh group anchored at the capture's live timing baseline."""
        self._diagnostics = diagnostics
        self._source = SourceTimingCounter(live_start_time_ms * 1000)
        self._state: dict[str, int] = {
            "capture_start_timestamp": live_start_time_ms * 1000,
            **dict.fromkeys(_SUMMED_FIELDS + _MAXIMUM_FIELDS, 0),
            "stream_count": 1,
        }
        self._publish()

    def begin_batch(self, received_timestamp: int) -> None:
        """Record the receipt time shared by every fallback record in a batch."""
        state = self._state
        state["batch_count"] += 1
        if state["batch_count"] == 1:
            state["first_batch_received_timestamp"] = received_timestamp
            state.update(dict.fromkeys(_INITIAL_BATCH_FIELDS, 0))
        state["last_batch_received_timestamp"] = received_timestamp
        self._publish()

    def record(self, message: JSONDict) -> None:
        """Observe one emitted record's timing fields, never its content."""
        state = self._state
        age = self._source.observe(message)
        state.update(self._source.counts)
        if state["batch_count"] == 1:
            state["initial_batch_emitted_count"] += 1
            state["initial_batch_pre_start_source_timestamp_count"] += int(
                age is not None
            )
            state["initial_batch_received_timestamp_fallback_count"] += int(
                message.get("timestamp") is None
                and type(message.get("received_timestamp")) is int
            )
        elif age is not None:
            _raise(state, "max_later_pre_start_age_microseconds", age)
        self._publish()

    def _publish(self) -> None:
        self._diagnostics[LIVE_TIMING_KEY] = dict(self._state)


def _raise(state: dict[str, int], key: str, value: int) -> None:
    state[key] = max(state[key], value)


def merge_live_timing(
    baseline: Mapping[str, object], current: Mapping[str, object]
) -> dict[str, int]:
    """Combine finalized prior-stream totals with the active stream's group."""

    def value(source: Mapping[str, object], key: str) -> int | None:
        item = source.get(key)
        return item if type(item) is int else None

    # Keep one stream's startup fields together: the first that received a batch.
    startup = (
        baseline
        if value(baseline, "first_batch_received_timestamp") is not None
        or value(current, "capture_start_timestamp") is None
        else current
    )
    merged: dict[str, int] = {}
    for key in LIVE_TIMING_FIELDS:
        prior, active = value(baseline, key), value(current, key)
        if key in _SUMMED_FIELDS:
            result = (prior or 0) + (active or 0)
        elif key in _MAXIMUM_FIELDS:
            result = max(prior or 0, active or 0)
        elif key in _FIRST_FIELDS:
            result = value(startup, key)
        else:
            result = active if active is not None else prior
        if result is not None:
            merged[key] = result
    return merged
