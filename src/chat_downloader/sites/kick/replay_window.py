# SPDX-License-Identifier: MIT

"""Replay window selection, record parsing, and skip-diagnostic updates."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from chat_downloader.errors import ParsingError
from chat_downloader.utils.time_utils import ensure_seconds

from .history import _epoch_microseconds, _message_timestamp
from .parsing.messages import _parse_timestamped_message

if TYPE_CHECKING:
    from chat_downloader.models import ChatRequest
    from chat_downloader.utils.json_types import JSONDict


def _bump(state: dict[str, object], key: str, count: int = 1) -> None:
    """Increment a replay diagnostics counter."""
    state[key] = cast("int", state.get(key, 0)) + count


def _clamp_request_offsets(
    request: ChatRequest, duration: float
) -> tuple[float, float]:
    """Clamp relative offsets to a clip or recording before converting to UTC."""
    start_offset = cast("float", ensure_seconds(request.start_time, 0.0))
    end_offset = cast("float", ensure_seconds(request.end_time, duration))
    return (
        min(max(start_offset, 0.0), duration),
        min(max(end_offset, 0.0), duration),
    )


def _apply_request_window(
    vod_start_dt: datetime,
    vod_end_dt: datetime,
    request: ChatRequest,
) -> tuple[datetime, datetime]:
    """Apply request-relative offsets to a VOD's absolute time window."""
    duration = max(0.0, (vod_end_dt - vod_start_dt).total_seconds())
    bounded_start, bounded_end = _clamp_request_offsets(request, duration)
    return (
        vod_start_dt + timedelta(seconds=bounded_start),
        vod_start_dt + timedelta(seconds=bounded_end),
    )


def _classify_message(
    raw: JSONDict,
    start_dt: datetime,
    end_dt: datetime,
    diagnostics: dict[str, object] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Classify one newest-first record against the selected replay window."""
    state = diagnostics if diagnostics is not None else {}
    msg_dt = _message_timestamp(raw)
    if msg_dt is None:
        _bump(state, "malformed_timestamp")
        return None, False

    if msg_dt < start_dt:
        _bump(state, "before_start")
        return None, True
    if msg_dt > end_dt:
        _bump(state, "after_end")
        return None, False

    try:
        parsed = _parse_timestamped_message(raw, _epoch_microseconds(msg_dt))
    except ParsingError:
        _bump(state, "parse_error")
        return None, False
    return parsed, False
