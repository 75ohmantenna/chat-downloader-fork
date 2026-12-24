# SPDX-License-Identifier: MIT

"""Chat stream retrieval mixin for YouTube video/clip chat fetching."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from chat_downloader.debugging import log
from chat_downloader.errors import ParsingError
from chat_downloader.models import coerce_chat_request
from chat_downloader.sites.base import (
    request_diagnostics_scope,
    warn_unconfigured_chat_options,
)
from chat_downloader.sites.models import Chat
from chat_downloader.utils.time_utils import ensure_seconds

from .capture_inspection import inspect_capture
from .continuation import _ContinuationLoop
from .video_initialization import bootstrap_video
from .video_status_models import REPLAY_STATUSES

if TYPE_CHECKING:
    import re
    from collections.abc import Generator

    from chat_downloader.models import ChatRequest
    from chat_downloader.utils.json_types import JSONDict

    from ._protocols import YouTubeDownloaderProto


def ignore_live_time_bounds(chat: Chat, request: ChatRequest) -> bool:
    """Warn about replay bounds on live chat and report an unbounded window."""
    if request.start_time is None and request.end_time is None:
        return False
    log(
        "warning",
        "--start_time and --end_time apply only to YouTube replay. "
        "Use --timeout to limit live capture duration.",
    )
    chat._request_window = {
        "start_time": None,
        "end_time": None,
        "time_basis": "recording",
    }
    return True


class YouTubeChatStreamsMixin:
    """Methods for fetching chat streams from videos and clips."""

    def _get_chat_messages(
        self,
        initial_info: dict[str, Any],
        ytcfg: JSONDict,
        params: ChatRequest,
        diagnostics: dict[str, object] | None = None,
    ) -> Generator[JSONDict, None, None]:
        """Return the chat message generator for the YouTube continuation loop."""
        return _ContinuationLoop(
            cast("YouTubeDownloaderProto", self),
            initial_info,
            ytcfg,
            params,
            diagnostics=diagnostics,
        ).run()

    def _get_chat_by_clip_id(self, match: re.Match[str], params: ChatRequest) -> Chat:
        """Get chat by clip ID from regex match."""
        return self.get_chat_by_clip_id(match.group("id"), params)

    def get_chat_by_clip_id(
        self, clip_id: str, params: ChatRequest | dict[str, Any]
    ) -> Chat:
        """Get chat messages for a YouTube clip."""
        proto = cast("YouTubeDownloaderProto", self)
        request = coerce_chat_request(params)
        with request_diagnostics_scope(self, request) as capture:
            warn_unconfigured_chat_options(request)
            initial_info, ytcfg = bootstrap_video(
                proto, clip_id, request, capture, video_type="clip"
            )

        initial_info["offset"] = clip_start_time = initial_info.get("clip_start_time")
        clip_end_time = initial_info.get("clip_end_time")

        if (
            clip_start_time is None
            or clip_end_time is None
            or clip_end_time < clip_start_time
        ):
            msg = f"Could not determine clip time range for clip {clip_id!r}"
            raise ParsingError(msg)

        max_duration = clip_end_time - clip_start_time

        requested_start = ensure_seconds(request.start_time, 0)
        requested_end = ensure_seconds(request.end_time, max_duration)
        request = request.with_updates(
            start_time=clip_start_time + min(max(requested_start, 0), max_duration),
            end_time=clip_start_time + min(max(requested_end, 0), max_duration),
        )

        with request_diagnostics_scope(self, request, capture):
            messages = (
                iter(())
                if requested_start > max_duration or requested_end < 0
                else self._get_chat_messages(initial_info, ytcfg, request, capture.data)
            )
        chat = Chat(
            messages,
            id=clip_id,
            diagnostics=capture.data,
            **initial_info,
        )
        chat._owns_capture_diagnostics = True
        chat._recording_duration = max_duration
        chat._request_window = {
            "start_time": request.start_time,
            "end_time": request.end_time,
            "time_basis": "recording",
        }
        chat._capture_inspector = lambda path, summary: inspect_capture(
            path, run_summary=summary
        )
        return chat

    def get_chat_by_video_id(
        self, video_id: str, params: ChatRequest | dict[str, Any]
    ) -> Chat:
        """Get chat messages for a YouTube video, given its ID."""
        proto = cast("YouTubeDownloaderProto", self)
        request = coerce_chat_request(params)
        with request_diagnostics_scope(self, request) as capture:
            warn_unconfigured_chat_options(request)
            initial_info, ytcfg = bootstrap_video(proto, video_id, request, capture)
            messages = self._get_chat_messages(
                initial_info, ytcfg, request, capture.data
            )
        chat = Chat(messages, id=video_id, diagnostics=capture.data, **initial_info)
        if chat.status not in REPLAY_STATUSES:
            ignore_live_time_bounds(chat, request)
        chat._owns_capture_diagnostics = True
        chat._capture_inspector = lambda path, summary: inspect_capture(
            path, run_summary=summary
        )
        return chat

    def _get_chat_by_video_id(self, match: re.Match[str], params: ChatRequest) -> Chat:
        """Get chat by video ID from regex match."""
        return self.get_chat_by_video_id(match.group("id"), params)
