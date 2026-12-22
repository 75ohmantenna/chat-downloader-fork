# SPDX-License-Identifier: MIT

"""Helper utilities shared by YouTube extractor modules."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from chat_downloader.debugging import log
from chat_downloader.errors import ParsingError
from chat_downloader.utils.dict_utils import multi_get
from chat_downloader.utils.json_types import get_dict, get_list, get_str

from .client_auth import _generate_sapisidhash_header
from .client_context import _generate_headers, _get_innertube_context
from .client_requests_continuation import _get_continuation_info
from .constants_patterns import _YT_HOME

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from chat_downloader.models import ChatRequest
    from chat_downloader.utils.json_types import JSONDict, JSONList

    from ._protocols import YouTubeDownloaderProto


def require_innertube_api_key(ytcfg: JSONDict) -> str:
    """Return the INNERTUBE_API_KEY from ytcfg or raise ParsingError."""
    api_key = ytcfg.get("INNERTUBE_API_KEY")
    if not isinstance(api_key, str) or not api_key:
        msg = (
            "YouTube INNERTUBE_API_KEY missing from ytcfg; "
            "cannot build an InnerTube request URL."
        )
        raise ParsingError(msg)
    return api_key


def _extract_browse_continuation_token_from_item(item: object) -> str | None:
    """Extract a token from legacy or view-model browse continuation items."""
    if not isinstance(item, dict):
        return None
    token_candidates = (
        multi_get(
            item,
            "continuationItemRenderer",
            "continuationEndpoint",
            "continuationCommand",
            "token",
        ),
        multi_get(
            item,
            "continuationItemViewModel",
            "continuationCommand",
            "innertubeCommand",
            "continuationCommand",
            "token",
        ),
    )
    for token in token_candidates:
        if isinstance(token, str) and token:
            return token
    return None


def _browse_api_headers(
    downloader: YouTubeDownloaderProto,
    ytcfg: JSONDict,
    continuation_params: JSONDict,
) -> dict[str, str]:
    """Generate API headers from the same context used in the request body."""
    request_ytcfg = copy.deepcopy(ytcfg)
    context = get_dict(continuation_params, "context")
    if context:
        request_ytcfg["INNERTUBE_CONTEXT"] = copy.deepcopy(context)
    return _generate_headers(
        request_ytcfg,
        downloader,
        _YT_HOME,
        _generate_sapisidhash_header,
    )


def _update_browse_visitor_data(
    continuation_params: JSONDict,
    yt_info: JSONDict,
) -> None:
    """Roll response visitor data into the next browse request context."""
    visitor_data = get_str(get_dict(yt_info, "responseContext"), "visitorData")
    if not visitor_data:
        return
    context = get_dict(continuation_params, "context")
    client = get_dict(context, "client")
    client["visitorData"] = visitor_data
    context["client"] = client
    continuation_params["context"] = context


def _extract_menu_continuation_token(item: object) -> str | None:
    """Extract a continuation token from a chat menu item.

    YouTube has used several shapes here over time, including direct
    ``reloadContinuationData`` and endpoint-style ``continuationCommand`` forms.
    """
    if not isinstance(item, dict):
        return None

    token_candidates: tuple[str | None, ...] = (
        multi_get(item, "continuation", "reloadContinuationData", "continuation"),
        multi_get(
            item,
            "continuation",
            "continuationEndpoint",
            "continuationCommand",
            "token",
        ),
        multi_get(
            item,
            "continuation",
            "continuationEndpoint",
            "getLiveChatEndpoint",
            "continuation",
        ),
        multi_get(item, "continuationEndpoint", "continuationCommand", "token"),
        multi_get(item, "continuationEndpoint", "getLiveChatEndpoint", "continuation"),
    )
    for token in token_candidates:
        if token:
            return token
    return None


def extract_chat_submenu_continuations(
    yt_data: JSONDict,
    fallback_labels: list[str] | None = None,
) -> dict[str, str]:
    """Extract chat-menu continuation tokens from a YouTube live-chat payload.

    Preferred behavior is to use the menu item ``title`` as the mapping key. If
    titles are absent but callers know the expected label order,
    ``fallback_labels`` can be supplied and will be assigned positionally.
    """
    sub_menu_items = (
        multi_get(
            yt_data,
            "contents",
            "twoColumnWatchNextResults",
            "conversationBar",
            "liveChatRenderer",
            "header",
            "liveChatHeaderRenderer",
            "viewSelector",
            "sortFilterSubMenuRenderer",
            "subMenuItems",
        )
        or multi_get(
            yt_data,
            "continuationContents",
            "liveChatContinuation",
            "header",
            "liveChatHeaderRenderer",
            "viewSelector",
            "sortFilterSubMenuRenderer",
            "subMenuItems",
        )
        or []
    )

    if not isinstance(sub_menu_items, list):
        return {}

    labeled: dict[str, str] = {}
    unlabeled_tokens: list[str] = []

    for item in sub_menu_items:
        if not isinstance(item, dict):
            continue
        token = _extract_menu_continuation_token(item)
        if not token:
            continue
        title = item.get("title")
        if isinstance(title, str) and title:
            labeled[title] = token
        else:
            unlabeled_tokens.append(token)

    if fallback_labels:
        for label, token in zip(fallback_labels, unlabeled_tokens, strict=False):
            labeled.setdefault(label, token)

    return labeled


def _browse_item_lists(payload: JSONDict) -> Iterator[JSONList]:
    """Yield nonempty item lists in browse envelope precedence order."""
    for name in ("appendContinuationItemsAction", "reloadContinuationItemsCommand"):
        for surface in ("onResponseReceivedActions", "onResponseReceivedEndpoints"):
            for command in get_list(payload, surface):
                if isinstance(command, dict):
                    items = get_list(get_dict(command, name), "continuationItems")
                    if items:
                        yield items
    continuation_contents = get_dict(payload, "continuationContents")
    for renderer, key in (
        ("playlistVideoListContinuation", "contents"),
        ("gridContinuation", "items"),
    ):
        items = get_list(get_dict(continuation_contents, renderer), key)
        if items:
            yield items


def _decode_browse_page[Video](
    payload: JSONDict,
    parse_items: Callable[[JSONList], tuple[list[Video], str | None]],
) -> tuple[list[Video], str | None]:
    """Keep the videos and token from the first usable list for this listing."""
    for items in _browse_item_lists(payload):
        videos, token = parse_items(items)
        if videos or token:
            return videos, token
    return [], None


_MAX_BROWSE_CONTINUATION_PAGES = 1000
_MAX_EMPTY_BROWSE_PAGES = 5


def _iter_browse_videos[Video](
    downloader: YouTubeDownloaderProto,
    ytcfg: JSONDict,
    request: ChatRequest,
    *,
    initial_items: Callable[[], JSONList],
    parse_items: Callable[[JSONList], tuple[list[Video], str | None]],
) -> Iterator[Video]:
    """Yield a listing from its first page, limiting only continuation pages."""
    # Validate the request before reading items, even for a single-page listing.
    api_key = require_innertube_api_key(ytcfg)
    continuation_url = f"{_YT_HOME}/youtubei/v1/browse?key={api_key}"
    continuation_params: JSONDict = {"context": _get_innertube_context(ytcfg)}

    videos, continuation = parse_items(initial_items())
    yield from videos
    if not continuation:
        return

    seen_continuations: set[str] = set()
    empty_pages = 0
    for _ in range(_MAX_BROWSE_CONTINUATION_PAGES):
        if continuation in seen_continuations:
            log(
                "debug",
                "Detected YouTube browse continuation loop; assuming end of results.",
            )
            return
        seen_continuations.add(continuation)
        continuation_params["continuation"] = continuation
        payload = _get_continuation_info(
            continuation_url,
            downloader._session_post,
            request,
            require_live_chat_continuation=False,
            headers=_browse_api_headers(downloader, ytcfg, continuation_params),
            json=continuation_params,
        )
        _update_browse_visitor_data(continuation_params, payload)
        videos, continuation = _decode_browse_page(payload, parse_items)
        yield from videos
        if not continuation:
            return
        empty_pages = 0 if videos else empty_pages + 1
        if empty_pages >= _MAX_EMPTY_BROWSE_PAGES:
            log("warning", "Stopped YouTube browse after consecutive empty pages.")
            return
    log("warning", "Stopped YouTube browse at the continuation page limit.")
