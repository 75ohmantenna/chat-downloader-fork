# SPDX-License-Identifier: MIT

"""Kick web/mobile clip metadata resolution and bounded chat replay."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from chat_downloader.debugging import log
from chat_downloader.errors import (
    CaptchaChallengeRequired,
    NoChatReplay,
    RetriesExceeded,
)
from chat_downloader.sites.models import Chat
from chat_downloader.utils.json_types import (
    JSONDict,
    get_dict,
    get_float,
    get_int,
    get_str,
)
from chat_downloader.utils.time_utils import ensure_seconds

from .constants import (
    MOBILE_CLIP_MAX_DURATION_SECONDS,
    is_clip_id,
    is_numeric_id,
    is_video_id,
)
from .errors import KickCountryBlocked, KickError, KickVideoRestricted
from .history import _epoch_microseconds
from .replay_service import ReplaySource
from .replay_window import _apply_request_window
from .request_retry import fetch_with_retry
from .vod_metadata import (
    _reject_live_vod,
    _resolve_vod_window,
    fetch_vod_metadata,
    fetch_website_vod_metadata,
)

if TYPE_CHECKING:
    from chat_downloader.models import ChatRequest

    from .api_client import KickApiClient


@dataclass(frozen=True, slots=True)
class _ClipMetadata:
    """Validated fields needed to map a clip onto its source VOD."""

    video_id: str
    channel_id: str
    title: str
    start_offset: float
    duration: float


@dataclass(frozen=True, slots=True)
class _MobileClipMetadata:
    """Mobile clip identity, duration, and candidate replay origins."""

    channel_id: str
    title: str
    duration: float
    started_at: str
    video: JSONDict


class _WebClipMetadataUnavailable(KickError):
    """Signal that mobile metadata may replace an incomplete web contract."""


_INVALID_CLIP_STARTS = frozenset(
    {
        datetime.min.replace(tzinfo=UTC),
        datetime(1970, 1, 1, tzinfo=UTC),
    }
)


def _clip_number(
    clip: JSONDict,
    field: str,
    clip_id: str,
    *,
    positive: bool,
) -> float:
    """Return one finite clip number or raise an actionable provider error."""
    try:
        value = get_float(clip, field, math.nan)
    except OverflowError:
        value = math.nan
    if not math.isfinite(value) or (value <= 0 if positive else value < 0):
        qualifier = "positive" if positive else "non-negative"
        msg = f"Kick clip {clip_id!r} has no finite {qualifier} {field}."
        raise KickError(msg)
    return value


def _web_clip_channel_id(clip: JSONDict, clip_id: str) -> str | None:
    """Return a valid web channel id, preserving disagreement as terminal."""
    declared_channel_id = get_int(clip, "channel_id")
    nested_channel_id = get_int(get_dict(clip, "channel"), "id")
    if (
        declared_channel_id
        and nested_channel_id
        and declared_channel_id != nested_channel_id
    ):
        msg = f"Kick clip {clip_id!r} returned conflicting channel ids."
        raise KickError(msg)
    channel_id_value = declared_channel_id or nested_channel_id
    channel_id = str(channel_id_value)
    if channel_id_value <= 0 or not is_numeric_id(channel_id):
        return None
    return channel_id


def _optional_clip_number(
    clip: JSONDict, field: str, clip_id: str, *, positive: bool = False
) -> float | None:
    """Retain valid numeric evidence from optional or incomplete metadata."""
    try:
        return _clip_number(clip, field, clip_id, positive=positive)
    except KickError:
        return None


def _resolve_clip_metadata(data: JSONDict, clip_id: str) -> _ClipMetadata:
    """Validate and return the source-replay fields from clip metadata."""
    clip = get_dict(data, "clip")
    if not clip:
        msg = f"Kick clip {clip_id!r} metadata is missing its clip object."
        raise _WebClipMetadataUnavailable(msg)

    returned_id = get_str(clip, "id")
    if returned_id != clip_id:
        msg = f"Kick clip {clip_id!r} metadata returned id {returned_id!r}."
        raise KickError(msg)

    vod = get_dict(clip, "vod")
    video_id = get_str(vod, "id")
    if not video_id:
        msg = f"Kick clip {clip_id!r} source VOD is unavailable; no chat replay exists."
        raise NoChatReplay(msg)
    if not is_video_id(video_id):
        msg = f"Kick clip {clip_id!r} returned an invalid source VOD id."
        raise KickError(msg)

    channel_id = _web_clip_channel_id(clip, clip_id)
    if channel_id is None:
        msg = f"Kick clip {clip_id!r} is missing a valid channel id."
        raise _WebClipMetadataUnavailable(msg)

    try:
        duration = _clip_number(clip, "duration", clip_id, positive=True)
        start_offset = _clip_number(
            clip,
            "vod_starts_at",
            clip_id,
            positive=False,
        )
    except KickError as error:
        raise _WebClipMetadataUnavailable(str(error)) from error

    return _ClipMetadata(
        video_id=video_id,
        channel_id=channel_id,
        title=get_str(clip, "title"),
        start_offset=start_offset,
        duration=duration,
    )


def _resolve_mobile_clip_metadata(
    data: JSONDict,
    clip_id: str,
) -> _MobileClipMetadata:
    """Validate the mobile clip shape used when web metadata is unavailable."""
    clip = get_dict(data, "data")
    if not clip:
        msg = f"Kick mobile clip {clip_id!r} metadata is missing its data object."
        raise KickError(msg)

    returned_id = get_str(clip, "id")
    if returned_id != clip_id:
        msg = f"Kick mobile clip {clip_id!r} metadata returned id {returned_id!r}."
        raise KickError(msg)

    channel_id_value = get_int(get_dict(clip, "channel"), "id")
    channel_id = str(channel_id_value)
    if channel_id_value <= 0 or not is_numeric_id(channel_id):
        msg = f"Kick mobile clip {clip_id!r} is missing a valid channel id."
        raise KickError(msg)

    duration = _clip_number(clip, "duration", clip_id, positive=True)
    if duration > MOBILE_CLIP_MAX_DURATION_SECONDS:
        msg = (
            f"Kick mobile clip {clip_id!r} exceeds the provider's "
            f"{MOBILE_CLIP_MAX_DURATION_SECONDS}-second duration limit."
        )
        raise KickError(msg)
    return _MobileClipMetadata(
        channel_id=channel_id,
        title=get_str(clip, "title"),
        duration=duration,
        started_at=get_str(clip, "started_at"),
        video=get_dict(clip, "video"),
    )


def _mobile_clip_timestamp(metadata: _MobileClipMetadata, clip_id: str) -> datetime:
    """Validate the absolute timestamp used when source metadata cannot be used."""
    msg = f"Kick mobile clip {clip_id!r} has an invalid started_at."
    try:
        started_at = datetime.fromisoformat(metadata.started_at)
    except (ValueError, OverflowError) as error:
        raise KickError(msg) from error
    if started_at.tzinfo is None:
        raise KickError(msg)
    try:
        started_at = started_at.astimezone(UTC)
    except (ValueError, OverflowError) as error:
        raise KickError(msg) from error
    if started_at in _INVALID_CLIP_STARTS:
        msg = f"Kick mobile clip {clip_id!r} has an unusable started_at sentinel."
        raise KickError(msg)

    try:
        started_at + timedelta(seconds=metadata.duration)
    except OverflowError as error:
        msg = f"Kick mobile clip {clip_id!r} has an unusable time window."
        raise KickError(msg) from error

    return started_at


def _mobile_clip_vod_origin(
    api_client: KickApiClient,
    username: str,
    clip_id: str,
    request: ChatRequest,
    metadata: _MobileClipMetadata,
    expected_offset: float | None,
) -> datetime | None:
    """Use the linked website VOD only if its identity and clip window agree."""
    video_id = get_str(metadata.video, "id")
    offset = _optional_clip_number(metadata.video, "offset", clip_id)
    if not is_video_id(video_id) or offset is None:
        return None
    if expected_offset is not None and offset != expected_offset:
        log("debug", "Kick web and mobile clip VOD offsets differ.")
        return None
    try:
        clip_offset = timedelta(seconds=offset)
    except OverflowError:
        return None

    try:
        data = fetch_website_vod_metadata(
            api_client, username, metadata.channel_id, video_id, request
        )
        _, _, _, vod_start, vod_end = _resolve_vod_window(data, username)
    except KickCountryBlocked:
        raise
    except (KickError, RetriesExceeded) as error:
        log(
            "debug",
            f"Kick mobile clip source VOD is unusable ({type(error).__name__}).",
        )
        return None

    if vod_start in _INVALID_CLIP_STARTS:
        log("debug", "Kick mobile clip source VOD has an unusable start timestamp.")
        return None
    latest_start = vod_end - vod_start - timedelta(seconds=metadata.duration)
    if clip_offset > latest_start:
        log("debug", "Kick mobile clip window falls outside its source VOD.")
        return None
    return vod_start + clip_offset


def _fetch_mobile_clip_metadata(
    api_client: KickApiClient,
    username: str,
    clip_id: str,
    request: ChatRequest,
    *,
    primary_error: Exception,
    expected_channel_id: str | None,
    expected_duration: float | None,
    expected_offset: float | None = None,
) -> tuple[_MobileClipMetadata, datetime]:
    """Fetch mobile metadata, retaining and reconciling primary evidence."""
    log(
        "debug",
        "Kick web clip replay metadata was unavailable; trying the mobile "
        f"endpoint ({type(primary_error).__name__}).",
    )
    try:
        mobile_data = fetch_with_retry(
            lambda: api_client.fetch_mobile_clip_metadata(clip_id),
            request,
        )
        metadata = _resolve_mobile_clip_metadata(mobile_data, clip_id)
    except (CaptchaChallengeRequired, KickError, RetriesExceeded) as error:
        raise error from primary_error
    if expected_channel_id and metadata.channel_id != expected_channel_id:
        msg = (
            f"Kick clip {clip_id!r} web and mobile metadata returned "
            "different channel ids."
        )
        raise KickError(msg) from primary_error
    if expected_duration is not None and metadata.duration != expected_duration:
        msg = (
            f"Kick clip {clip_id!r} web and mobile metadata returned "
            "different durations."
        )
        raise KickError(msg) from primary_error
    try:
        origin = None
        if not isinstance(primary_error, KickVideoRestricted):
            origin = _mobile_clip_vod_origin(
                api_client, username, clip_id, request, metadata, expected_offset
            )
        return metadata, origin or _mobile_clip_timestamp(metadata, clip_id)
    except (CaptchaChallengeRequired, KickError) as error:
        raise error from primary_error


def _fetch_clip_metadata(
    api_client: KickApiClient,
    username: str,
    clip_id: str,
    request: ChatRequest,
) -> _ClipMetadata | tuple[_MobileClipMetadata, datetime]:
    """Prefer web metadata and fall back to the anonymous mobile contract."""
    try:
        clip_data = fetch_with_retry(
            lambda: api_client.fetch_clip_metadata(clip_id),
            request,
        )
    except KickCountryBlocked:
        raise
    except (KickError, RetriesExceeded) as error:
        return _fetch_mobile_clip_metadata(
            api_client,
            username,
            clip_id,
            request,
            primary_error=error,
            expected_channel_id=None,
            expected_duration=None,
        )

    try:
        return _resolve_clip_metadata(clip_data, clip_id)
    except (_WebClipMetadataUnavailable, NoChatReplay) as error:
        clip = get_dict(clip_data, "clip")
        return _fetch_mobile_clip_metadata(
            api_client,
            username,
            clip_id,
            request,
            primary_error=error,
            expected_channel_id=_web_clip_channel_id(clip, clip_id),
            expected_duration=_optional_clip_number(
                clip, "duration", clip_id, positive=True
            ),
            expected_offset=_optional_clip_number(clip, "vod_starts_at", clip_id),
        )


def _apply_clip_request_window(
    metadata: _ClipMetadata | _MobileClipMetadata,
    request: ChatRequest,
) -> tuple[float, float]:
    """Resolve caller bounds relative to the clip and clamp to its duration."""
    start = cast("float", ensure_seconds(request.start_time, 0.0))
    end = cast("float", ensure_seconds(request.end_time, metadata.duration))
    return (
        min(max(start, 0.0), metadata.duration),
        min(max(end, 0.0), metadata.duration),
    )


def _resolve_clip_source_vod_window(
    data: JSONDict,
    username: str,
) -> tuple[str, str, str, datetime, datetime]:
    """Validate the source duration needed to bound clip fallback decisions."""
    livestream = get_dict(data, "livestream")
    _reject_live_vod(data, username)
    _reject_live_vod(livestream, username)
    if livestream:
        duration_ms = livestream.get("duration")
        if (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, (int, float))
            or not 0 < duration_ms < math.inf
        ):
            msg = f"Kick video for {username!r} has no finite positive duration."
            raise KickError(msg)
    return _resolve_vod_window(data, username)


def get_clip_chat(
    username: str,
    clip_id: str,
    request: ChatRequest,
    *,
    api_client: KickApiClient,
) -> Chat:
    """Build a bounded chat replay for a Kick clip."""
    if not is_clip_id(clip_id):
        msg = f"Invalid Kick clip id: {clip_id!r}."
        raise KickError(msg)

    resolved = _fetch_clip_metadata(api_client, username, clip_id, request)
    vod_window: tuple[str, str, str, datetime, datetime] | None = None
    if isinstance(resolved, _ClipMetadata):
        try:
            video_data = fetch_vod_metadata(
                api_client, username, resolved.video_id, request
            )
            vod_window = _resolve_clip_source_vod_window(video_data, username)
        except KickCountryBlocked:
            raise
        except (KickError, RetriesExceeded) as error:
            resolved = _fetch_mobile_clip_metadata(
                api_client,
                username,
                clip_id,
                request,
                primary_error=error,
                expected_channel_id=resolved.channel_id,
                expected_duration=resolved.duration,
                expected_offset=resolved.start_offset,
            )

    diagnostics: dict[str, object] = {}
    transport = getattr(api_client, "diagnostics", {})
    if isinstance(transport, dict):
        diagnostics["transport"] = transport
    if isinstance(resolved, tuple):
        mobile, origin = resolved
        clip_start, clip_end = _apply_clip_request_window(mobile, request)
        start_dt = origin + timedelta(seconds=clip_start)
        end_dt = origin + timedelta(seconds=clip_end)
        log("info", f"Clip time window: {start_dt} to {end_dt}")
        chat = Chat(
            ReplaySource(
                mobile.channel_id,
                start_dt,
                end_dt,
                request,
                api_client=api_client,
                origin=origin,
                diagnostics=diagnostics,
            ),
            diagnostics=diagnostics,
            title=mobile.title or username,
            duration=max(0.0, (end_dt - start_dt).total_seconds()),
            status="completed",
            video_type="clip",
            start_time=clip_start,
            id=clip_id,
        )
        chat._recording_start_time = _epoch_microseconds(origin)
        chat._request_window = {
            "start_time": clip_start,
            "end_time": clip_end,
            "time_basis": "clip",
        }
        return chat

    metadata = resolved
    clip_start, clip_end = _apply_clip_request_window(metadata, request)
    channel_id, _chatroom_id, source_title, vod_start, vod_end = cast(
        "tuple[str, str, str, datetime, datetime]",
        vod_window,
    )
    if channel_id != metadata.channel_id:
        msg = f"Kick clip {clip_id!r} channel does not match its source VOD."
        raise KickError(msg)

    source_duration = max(0.0, (vod_end - vod_start).total_seconds())
    if metadata.start_offset > source_duration:
        msg = f"Kick clip {clip_id!r} starts outside its source VOD."
        raise KickError(msg)

    source_request = request.with_updates(
        start_time=metadata.start_offset + clip_start,
        end_time=metadata.start_offset + clip_end,
    )
    start_dt, end_dt = _apply_request_window(vod_start, vod_end, source_request)
    clip_origin = vod_start + timedelta(seconds=metadata.start_offset)
    relative_start = max(0.0, (start_dt - clip_origin).total_seconds())

    log("info", f"Clip time window: {start_dt} to {end_dt}")
    chat = Chat(
        ReplaySource(
            channel_id,
            start_dt,
            end_dt,
            source_request,
            api_client=api_client,
            origin=clip_origin,
            diagnostics=diagnostics,
        ),
        diagnostics=diagnostics,
        title=metadata.title or source_title,
        duration=max(0.0, (end_dt - start_dt).total_seconds()),
        status="completed",
        video_type="clip",
        start_time=relative_start,
        id=clip_id,
    )
    chat._recording_start_time = _epoch_microseconds(clip_origin)
    chat._request_window = {
        "start_time": relative_start,
        "end_time": max(0.0, (end_dt - clip_origin).total_seconds()),
        "time_basis": "clip",
    }
    return chat
