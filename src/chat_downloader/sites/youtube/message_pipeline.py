# SPDX-License-Identifier: MIT

"""YouTube action parsing, validation, filtering, timing, and poll diagnostics.

Action processing returns a PipelineResult. Page iteration updates timing and
diagnostic state, logs aggregate outcomes, and warns about missing replay timing.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import TYPE_CHECKING, Any, Literal, cast

from chat_downloader.debugging import log
from chat_downloader.utils.retrieval_policy import report_loss

from .live_timing import apply_live_timing, begin_live_batch
from .parsing.actions_handlers_validation import (
    is_known_ignored_message_type,
    validate_and_finalize_message,
)
from .parsing.actions_router import (
    ProcessedAction,
    is_known_ignored_action,
    iter_action_occurrences,
    process_action,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from chat_downloader.sites.filters import MessageFilter, TimeRangeFilter
    from chat_downloader.utils.json_types import JSONAny, JSONDict

    from .continuation_helpers import ContinuationLoopState
    from .live_timing import LiveTimingDiagnostics
    from .paid_events import PaidEventCache

# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


class NonEmissionReason(StrEnum):
    """Bounded reasons why a processed action did not produce a message."""

    KNOWN_IGNORED_ACTION = "known ignored/control actions"
    KNOWN_IGNORED_MESSAGE = "known ignored renderers"
    UNPARSED_ACTION = "unparsed actions"
    INVALID_MESSAGE = "invalid messages"
    MESSAGE_FILTERED = "message type/group filtered"
    TIME_RANGE_FILTERED = "time-range filtered"
    TIME_RANGE_STOPPED = "time-range stop"


_SKIP_NON_EMISSION_REASONS = frozenset(
    {
        NonEmissionReason.KNOWN_IGNORED_ACTION,
        NonEmissionReason.KNOWN_IGNORED_MESSAGE,
        NonEmissionReason.UNPARSED_ACTION,
        NonEmissionReason.INVALID_MESSAGE,
        NonEmissionReason.MESSAGE_FILTERED,
        NonEmissionReason.TIME_RANGE_FILTERED,
    }
)


@dataclass(frozen=True, slots=True)
class PipelineResult:
    """Typed outcome of processing one raw action.

    Attributes:
        disposition: "yield" emits message; "skip" advances past a filtered action;
            "stop" ends iteration when the time-range filter signals end of stream.
        message: Fully parsed dict for "yield", otherwise None.
        non_emission_reason: Bounded diagnostic reason for a processed non-yield.
    """

    disposition: Literal["yield", "skip", "stop"]
    message: dict[str, Any] | None = None
    non_emission_reason: NonEmissionReason | None = None

    def __post_init__(self) -> None:
        """Enforce the message/reason contract for each disposition."""
        disposition = cast("str", self.disposition)
        if disposition == "yield":
            if self.message is None or self.non_emission_reason is not None:
                msg = "A yielding pipeline result requires a message and no reason"
                raise ValueError(msg)
            return
        if disposition == "skip":
            if (
                self.message is not None
                or not isinstance(self.non_emission_reason, NonEmissionReason)
                or self.non_emission_reason not in _SKIP_NON_EMISSION_REASONS
            ):
                msg = "A skipped pipeline result requires a skip reason and no message"
                raise ValueError(msg)
            return
        if disposition == "stop":
            if (
                self.message is not None
                or self.non_emission_reason is not NonEmissionReason.TIME_RANGE_STOPPED
            ):
                msg = "A stopped pipeline result requires only the stop reason"
                raise ValueError(msg)
            return
        msg = f"Unknown pipeline disposition: {disposition}"
        raise ValueError(msg)


def _check_time_filter(
    validated_data: dict[str, Any],
    time_filter: TimeRangeFilter | None,
    replay_offset: float | None,
) -> Literal["yield", "skip", "stop"]:
    """Evaluate the optional time filter for a validated message."""
    if time_filter is None:
        return "yield"

    time_result = time_filter.check(validated_data)
    end_time = time_filter.end_time
    if time_result == "stop" and end_time is not None and end_time < 0:
        offset = validated_data.get("time_in_seconds")
        # Zero-offset wrappers mark preroll even if their display time differs.
        if replay_offset == 0 or offset is None or offset + time_filter.offset <= 0:
            return "skip"
    return time_result


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def process_pipeline_action(
    action: JSONDict,
    offset: float,
    msg_filter: MessageFilter,
    time_filter: TimeRangeFilter | None,
    paid_events: PaidEventCache | None = None,
) -> PipelineResult:
    """Parse, finalize and filter one raw API action.

    Skip unparsed actions, known ignores and messages without a renderer type.
    Reports of unknown renderers or keys do not by themselves prevent output.
    Debug controls can interrupt processing.

    Paid-cache enrichment precedes both filters. The time filter also checks
    excluded types. A final stop takes priority over type or group exclusion,
    which takes priority over a time skip. For a negative end time, a stop
    becomes a skip if the wrapper offset is zero, the message time is absent
    or that time plus the filter offset is zero or less.

    Args:
        action: One raw action occurrence; expand multi-inner replay wrappers first.
        offset: Clip start in seconds passed to action handlers, zero otherwise.
            The replay wrapper supplies its own time separately.
        msg_filter: Message type/group inclusion filter.
        time_filter: Optional range filter; None for live streams.
        paid_events: Optional per-run cache enriching sparse paid tickers.

    Raises:
        ValueError: The replay wrapper contains multiple inner actions.
    """
    known_ignored_action = is_known_ignored_action(action)
    parsed_action: ProcessedAction | None = process_action(action, offset)
    if parsed_action is None:
        reason = (
            NonEmissionReason.KNOWN_IGNORED_ACTION
            if known_ignored_action
            else NonEmissionReason.UNPARSED_ACTION
        )
        return PipelineResult(disposition="skip", non_emission_reason=reason)

    validated_data = validate_and_finalize_message(
        parsed_action.parsed_data,
        parsed_action.original_item,
        parsed_action.message_type,
        parsed_action.action_type,
    )
    if validated_data is None:
        reason = (
            NonEmissionReason.KNOWN_IGNORED_MESSAGE
            if is_known_ignored_message_type(parsed_action.message_type)
            else NonEmissionReason.INVALID_MESSAGE
        )
        return PipelineResult(disposition="skip", non_emission_reason=reason)

    if paid_events is not None:
        paid_events.enrich(validated_data)

    accepted = msg_filter.should_add(validated_data)
    time_result = _check_time_filter(
        validated_data, time_filter, parsed_action.replay_offset
    )
    if time_result == "stop":
        return PipelineResult(
            disposition="stop",
            non_emission_reason=NonEmissionReason.TIME_RANGE_STOPPED,
        )

    if not accepted:
        return PipelineResult(
            disposition="skip",
            non_emission_reason=NonEmissionReason.MESSAGE_FILTERED,
        )

    if time_result == "skip":
        return PipelineResult(
            disposition="skip",
            non_emission_reason=NonEmissionReason.TIME_RANGE_FILTERED,
        )

    return PipelineResult(disposition="yield", message=validated_data)


def _record_action_diagnostics(
    result: PipelineResult, diagnostics: dict[str, object]
) -> None:
    """Retain aggregate outcomes even when iteration stops inside a poll."""
    diagnostics["processed_action_count"] = (
        cast("int", diagnostics.get("processed_action_count", 0)) + 1
    )
    diagnostics["emitted_message_count"] = cast(
        "int", diagnostics.get("emitted_message_count", 0)
    ) + int(result.disposition == "yield")
    reason = result.non_emission_reason
    if reason is not None:
        counts = cast(
            "dict[str, int]", diagnostics.setdefault("non_emission_counts", {})
        )
        counts[reason.value] = counts.get(reason.value, 0) + 1
        if reason in {
            NonEmissionReason.UNPARSED_ACTION,
            NonEmissionReason.INVALID_MESSAGE,
        }:
            report_loss()
            diagnostics["parse_error"] = (
                cast("int", diagnostics.get("parse_error", 0)) + 1
            )


def _observe_replay_timing(
    message: JSONDict, diagnostics: dict[str, object] | None
) -> None:
    """Expose supplied replay timing without inventing absent source timestamps."""
    value = message.get("time_in_seconds")
    if (
        message.get("timestamp") is not None
        or not isinstance(value, (int, float))
        or isinstance(value, bool)
        or (isinstance(value, float) and not isfinite(value))
    ):
        return
    message["timing"] = {
        "offset_source": "provider_replay",
        "absolute_timestamp_available": False,
        "zero_offset_ambiguous": value == 0,
    }
    if diagnostics is None:
        return
    count = cast("int", diagnostics.get("replay_timestamp_missing_count", 0))
    diagnostics["replay_timestamp_missing_count"] = count + 1
    diagnostics["replay_zero_offset_without_timestamp_count"] = cast(
        "int", diagnostics.get("replay_zero_offset_without_timestamp_count", 0)
    ) + int(value == 0)
    if count == 0:
        log(
            "warning",
            "YouTube replay records omit source timestamps; supplied replay offsets "
            "are retained, but zero offsets may include imprecisely timed preroll.",
        )


def _process_actions(
    actions: Sequence[JSONAny],
    offset: float | None,
    msg_filter: MessageFilter,
    time_filter: TimeRangeFilter | None,
    loop_state: ContinuationLoopState,
    live_start_time_ms: int,
    *,
    is_replay: bool,
    paid_events: PaidEventCache | None = None,
    diagnostics: dict[str, object] | None = None,
    live_timing: LiveTimingDiagnostics | None = None,
) -> Generator[JSONDict, None, bool]:
    """Filter raw ``liveChatContinuation`` actions and yield accepted messages.

    Advance the nonnegative polling position from emitted live timestamps.
    Signed presentation offsets can decrease in provider arrival order.

    Args:
        actions: Raw actions; replay siblings are processed and counted separately.
        offset: Clip/replay offset in seconds, passed to the pipeline.
        msg_filter: Message type/group inclusion filter.
        time_filter: Optional replay time-range filter.
        loop_state: Mutable continuation state updated with live offsets.
        live_start_time_ms: Epoch-ms baseline for live offsets.
        is_replay: Suppress live-timing enrichment for replay streams.
        paid_events: Per-run cache enriching sparse paid tickers.
        diagnostics: Mutable action and record-loss counters for live and replay.
        live_timing: Live batch receipt and source-timestamp observations.

    Returns:
        True on a "stop" disposition (terminate the outer loop).
    """
    processed_action_count = 0
    emitted_message_count = 0
    non_emission_counts: Counter[NonEmissionReason] = Counter()
    received_timestamp = begin_live_batch(live_timing)
    if diagnostics is not None:
        diagnostics["poll_count"] = cast("int", diagnostics.get("poll_count", 0)) + 1
    for action in iter_action_occurrences(actions):
        pipeline_result = process_pipeline_action(
            action,
            offset or 0.0,
            msg_filter,
            time_filter,
            paid_events,
        )
        processed_action_count += 1
        if diagnostics is not None:
            _record_action_diagnostics(pipeline_result, diagnostics)
        if pipeline_result.non_emission_reason is not None:
            non_emission_counts[pipeline_result.non_emission_reason] += 1
        if pipeline_result.disposition == "skip":
            continue
        if pipeline_result.disposition == "stop":
            _log_poll_action_diagnostics(
                processed_action_count,
                emitted_message_count,
                non_emission_counts,
            )
            return True
        if not is_replay and pipeline_result.message is not None:
            apply_live_timing(
                pipeline_result.message,
                loop_state,
                live_start_time_ms,
                received_timestamp,
                live_timing,
            )
        if pipeline_result.message is not None:
            if is_replay:
                _observe_replay_timing(pipeline_result.message, diagnostics)
            emitted_message_count += 1
            yield pipeline_result.message

    _log_poll_action_diagnostics(
        processed_action_count,
        emitted_message_count,
        non_emission_counts,
    )
    return False


def _log_poll_action_diagnostics(
    processed_count: int,
    emitted_count: int,
    non_emission_counts: Counter[NonEmissionReason],
) -> None:
    """Log bounded aggregate action outcomes for one continuation poll."""
    non_emitted_count = sum(non_emission_counts.values())
    message = (
        f"Processed actions in poll: {processed_count}; "
        f"emitted messages: {emitted_count}; "
        f"non-emitted actions: {non_emitted_count}"
    )
    reason_counts = ", ".join(
        f"{reason.value}: {non_emission_counts[reason]}"
        for reason in NonEmissionReason
        if non_emission_counts[reason]
    )
    if reason_counts:
        message += f" ({reason_counts})"
    log("debug", message)
