# SPDX-License-Identifier: MIT

"""Channel discovery and fixture URL generation for YouTube."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from chat_downloader.debugging import debug_log, log
from chat_downloader.errors import InvalidParameter, NoVideos, UserNotFound
from chat_downloader.models import coerce_chat_request
from chat_downloader.redaction import capture_debug_sample
from chat_downloader.utils.dict_utils import multi_get
from chat_downloader.utils.json_types import dig, get_dict, get_list, get_str

from .client_requests_initial import _get_initial_info
from .constants_patterns import (
    _LIVE_PLAYLIST_URL,
    _VIDEO_TYPE_REMAPPING,
    _YT_HOME,
)
from .helpers import (
    _extract_browse_continuation_token_from_item,
    _iter_browse_videos,
)
from .parsing.message_items_video import _parse_video

if TYPE_CHECKING:
    from collections.abc import Iterator

    from chat_downloader.models import ChatRequest
    from chat_downloader.utils.json_types import JSONAny, JSONDict, JSONList

    from ._protocols import YouTubeDownloaderProto


def _iter_playlist_urls(content: JSONAny) -> Iterator[str]:
    """Yield playlist URLs from a rendered discovery content tree."""
    if isinstance(content, dict):
        shelf = get_dict(content, "shelfRenderer")
        url = dig(shelf, "endpoint", "commandMetadata", "webCommandMetadata", "url")
        if isinstance(url, str) and url.startswith("/playlist?"):
            yield _YT_HOME + url

        for value in content.values():
            yield from _iter_playlist_urls(value)
        return

    if isinstance(content, list):
        for item in content:
            yield from _iter_playlist_urls(item)


def _iter_video_ids(content: JSONAny) -> Iterator[str]:
    """Yield video IDs from a rendered discovery content tree."""
    if isinstance(content, dict):
        video = get_dict(content, "videoRenderer")
        video_id = video.get("videoId")
        if isinstance(video_id, str) and video_id:
            yield video_id

        for value in content.values():
            yield from _iter_video_ids(value)
        return

    if isinstance(content, list):
        for item in content:
            yield from _iter_video_ids(item)


def _build_channel_url(
    channel_id: str | None,
    user_id: str | None,
    custom_username: str | None,
    handle: str | None,
    video_path: str,
) -> tuple[str, str]:
    """Return the channel root and requested discovery-tab URLs."""
    if channel_id:
        route, identifier = "channel/", channel_id
    elif user_id:
        route, identifier = "user/", user_id
    elif custom_username:
        route, identifier = "c/", custom_username
    elif handle:
        identifier = handle.lstrip("@")
        if not identifier:
            msg = "Invalid YouTube handle."
            raise InvalidParameter(msg)
        route = "@"
    else:
        msg = "No user type specified."
        raise InvalidParameter(msg)
    user_url = f"{_YT_HOME}/{route}{identifier}"
    return user_url, f"{user_url}/{video_path}"


def _select_videos_tab(
    yt_info: JSONDict,
    user_url: str,
    video_type: str,
) -> JSONAny:
    """Read the selected tab, returning None if no tab is selected.

    Raise UserNotFound unless tabs is a nonempty list and NoVideos if the
    first selected title fails the case-insensitive video type check.
    """
    tabs = multi_get(yt_info, "contents", "twoColumnBrowseResultsRenderer", "tabs")
    if not isinstance(tabs, list) or not tabs:
        msg = f'Unable to find user: "{user_url}"'
        raise UserNotFound(msg)

    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        tab_data = get_dict(tab, "tabRenderer")
        if not tab_data.get("selected"):
            continue
        raw_title = tab_data.get("title")
        tab_title = raw_title.lower() if isinstance(raw_title, str) else ""
        if tab_title != video_type.lower():
            log(
                "debug",
                f'YouTube tab title "{tab_title}" does not match "{video_type}".',
            )
            msg = f"This channel has no videos of the requested type ({video_type})."
            raise NoVideos(msg)
        return tab_data.get("content")
    return None


def _process_page_items(
    items: JSONList,
) -> tuple[list[JSONDict], str | None]:
    """Return parsed videos and the next token from a browse page."""
    videos: list[JSONDict] = []
    token: str | None = None
    for item in items:
        if not isinstance(item, dict):
            continue
        rich = get_dict(get_dict(item, "richItemRenderer"), "content")
        grid_video = get_dict(item, "gridVideoRenderer")
        video = get_dict(rich, "videoRenderer") or (
            grid_video if get_str(grid_video, "videoId") else {}
        )
        lockup = get_dict(rich, "lockupViewModel")
        shorts = get_dict(rich, "shortsLockupViewModel")
        continuation = _extract_browse_continuation_token_from_item(item)
        if video:
            videos.append(_parse_video(video))
        elif lockup and get_str(lockup, "contentType") in {
            "",
            "LOCKUP_CONTENT_TYPE_VIDEO",
        }:
            parsed = _parse_video({"lockupViewModel": lockup})
            if isinstance(parsed.get("video_id"), str) and parsed["video_id"]:
                videos.append(parsed)
        elif shorts:
            parsed = _parse_video({"shortsLockupViewModel": shorts})
            if parsed.get("video_id"):
                videos.append(parsed)
        elif continuation:
            token = continuation
    _report_discovery_drift(items)
    return videos, token


def _report_discovery_drift(items: JSONList) -> None:
    """Report populated unknown models without confusing pagination with emptiness."""
    known = {
        "videoRenderer",
        "gridVideoRenderer",
        "playlistVideoRenderer",
        "lockupViewModel",
        "shortsLockupViewModel",
        "continuationItemRenderer",
        "continuationItemViewModel",
    }
    unsupported: JSONList = []
    for item in items:
        if not isinstance(item, dict):
            continue
        content = get_dict(get_dict(item, "richItemRenderer"), "content") or item
        if known.isdisjoint(content) and any(
            key.endswith(("Renderer", "ViewModel")) for key in content
        ):
            unsupported.append(content)
    if unsupported:
        capture_debug_sample(
            "youtube-unsupported-discovery-items",
            {"count": len(unsupported), "items": unsupported[:10]},
            sample_limit=10,
        )
        debug_log(f"Skipped {len(unsupported)} unsupported YouTube discovery items")


class YouTubeDiscoveryMixin:
    """Enumerate channel videos and generate provider test URLs."""

    def generate_urls(self, **kwargs: Any) -> Iterator[str]:  # noqa: ARG002 — base class contract
        """Generate URLs for provider integration tests, skipping unusable IDs."""
        for item in self._get_testing_items():
            video_id = item.get("video_id")
            if isinstance(video_id, str) and video_id:
                yield f"{_YT_HOME}/watch?v={video_id}"

    def _get_testing_items(self) -> Iterator[dict[str, Any]]:
        """Get test items from YouTube's live discovery channel."""
        params = {"max_attempts": 10}
        proto = cast("YouTubeDownloaderProto", self)
        yt_initial_data, _, _ = _get_initial_info(
            _LIVE_PLAYLIST_URL,
            proto._session_get,
            params,
        )
        two_column = multi_get(
            yt_initial_data,
            "contents",
            "twoColumnBrowseResultsRenderer",
        )
        tabs = multi_get(two_column or {}, "tabs") or []
        first_tab = tabs[0] if isinstance(tabs, list) and tabs else {}
        tab_content = multi_get(first_tab, "tabRenderer", "content") or {}

        yielded_video_ids: set[str] = set()
        for video_id in _iter_video_ids(tab_content):
            if video_id in yielded_video_ids:
                continue
            yielded_video_ids.add(video_id)
            yield {"video_id": video_id}

        for playlist_url in _iter_playlist_urls(tab_content):
            yield from proto.get_playlist_items(playlist_url)

    def get_user_videos(
        self,
        channel_id: str | None = None,
        user_id: str | None = None,
        custom_username: str | None = None,
        handle: str | None = None,
        video_type: str = "videos",
        params: ChatRequest | dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield parsed videos from the requested tab and bounded follow-up pages."""
        if not isinstance(video_type, str) or not video_type:
            msg = "Invalid argument passed for video_type. Must be a non-empty string."
            raise InvalidParameter(msg)

        proto = cast("YouTubeDownloaderProto", self)
        request = coerce_chat_request({} if params is None else params)
        video_path = _VIDEO_TYPE_REMAPPING.get(video_type.lower())
        if not video_path:
            allowed = set(_VIDEO_TYPE_REMAPPING)
            msg = f"Invalid argument passed for video_type. Must be one of {allowed}"
            raise InvalidParameter(msg)

        user_url, browse_url = _build_channel_url(
            channel_id,
            user_id,
            custom_username,
            handle,
            video_path,
        )
        yt_info, ytcfg, _ = _get_initial_info(
            browse_url,
            proto._session_get,
            request,
        )
        page_contents = _select_videos_tab(yt_info, user_url, video_type)
        page_container = page_contents if isinstance(page_contents, dict) else {}
        yield from _iter_browse_videos(
            proto,
            ytcfg,
            request,
            initial_items=lambda: get_list(
                get_dict(page_container, "richGridRenderer"), "contents"
            ),
            parse_items=_process_page_items,
        )
