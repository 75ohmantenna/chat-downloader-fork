# SPDX-License-Identifier: MIT

"""Text-related message content parsing implementation."""

from __future__ import annotations

import re
from typing import Any

from chat_downloader.sites.models import Image
from chat_downloader.utils.dict_utils import multi_get
from chat_downloader.utils.json_types import (
    JSONDict,
    JSONList,
    get_dict,
    get_int,
    get_list,
    get_str,
)

from .message_links import _get_source_image_url, _parse_navigation_endpoint
from .modern_text import image_thumbnails

_TRAILING_HANDLE = re.compile(r"(@\S+)\s*$")


def _get_simple_text(item: JSONDict) -> str | None:
    """Extract simple text from a YouTube text object."""
    return get_str(item, "simpleText") or get_str(item, "content") or None


def _parse_text(info: JSONDict) -> str | None:
    """Parse text from YouTube data, supporting both runs and simple text."""
    return _parse_runs(info)["message"] or _get_simple_text(info)


def _emoji_name(emoji: JSONDict, emoji_id: str | None) -> str:
    """Return the text that stands in for one emoji run.

    A shortcut such as ``:red_heart:`` wins. Unicode emoji that YouTube sends
    without shortcuts, such as skin-tone variants and flags, use their own
    non-ASCII ``emojiId`` character sequence. Custom emoji IDs are ASCII and keep
    the colon-wrapped ID form.
    """
    raw_name = multi_get(emoji, "shortcuts", 0)
    if isinstance(raw_name, str) and raw_name:
        return raw_name
    if not emoji_id:
        return ":emoji:"
    if emoji.get("isCustomEmoji") is not True and not emoji_id.isascii():
        return emoji_id
    return f":{emoji_id}:"


def _append_run(
    fragments: list[str],
    run: JSONDict,
    message_emotes: dict[str, dict[str, Any]],
    *,
    parse_links: bool,
) -> None:
    """Append one run's text and record any emoji metadata."""
    if "text" in run:
        if parse_links and "navigationEndpoint" in run:
            fragments.append(
                _parse_navigation_endpoint(
                    get_dict(run, "navigationEndpoint"),
                    get_str(run, "text"),
                )
            )
        else:
            fragments.append(get_str(run, "text"))
    elif "emoji" in run:
        emoji = get_dict(run, "emoji")
        emoji_id = get_str(emoji, "emojiId") or None
        name = _emoji_name(emoji, emoji_id)
        if emoji_id and emoji_id not in message_emotes:
            message_emotes[emoji_id] = {
                "id": emoji_id,
                "name": name,
                "shortcuts": emoji.get("shortcuts"),
                "search_terms": emoji.get("searchTerms"),
                "images": _parse_thumbnails(get_dict(emoji, "image")),
                "is_custom_emoji": emoji.get("isCustomEmoji", False),
            }
        fragments.append(name)
    else:
        fragments.append(str(run))


def _parse_runs(run_info: object, *, parse_links: bool = True) -> dict[str, Any]:
    """Parse YouTube formatted messages (runs) with text, links, and emojis."""
    message_info: dict[str, Any] = {"message": ""}

    if not isinstance(run_info, dict):
        return message_info

    runs = get_list(run_info, "runs")
    if "content" in run_info and not runs:
        message_info["message"] = get_str(run_info, "content")
        return message_info

    fragments: list[str] = []
    message_emotes: dict[str, dict[str, Any]] = {}
    for run in runs:
        if isinstance(run, dict):
            _append_run(fragments, run, message_emotes, parse_links=parse_links)

    message_info["message"] = "".join(fragments)
    if message_emotes:
        message_info["emotes"] = list(message_emotes.values())

    return message_info


def _parse_thumbnails(item: JSONList | JSONDict) -> list[JSONDict]:
    """Parse thumbnail/image data from YouTube objects."""
    # sometimes thumbnails come as a list
    if isinstance(item, list):
        if not item:
            return []
        thumbnails = item[0]
    else:
        thumbnails = item

    if not isinstance(thumbnails, dict):
        return []

    final: list[JSONDict] = []
    for thumbnail in get_list(thumbnails, "thumbnails"):
        if not isinstance(thumbnail, dict):
            continue
        url = get_str(thumbnail, "url")
        if not url.strip():
            continue
        final.append(
            Image(
                url,
                width=get_int(thumbnail, "width") or None,
                height=get_int(thumbnail, "height") or None,
            ).json()
        )

    if final:
        source_url = _get_source_image_url(get_str(final[0], "url"))
        # A size-less entry at the source URL would only repeat the source image.
        final = [image for image in final if image != {"url": source_url}]
        final.insert(0, Image(source_url, image_id="source").json())

    return final


def _parse_action_button(item: JSONDict) -> dict[str, str]:
    """Parse action button data from YouTube objects."""
    endpoint = multi_get(item, "buttonRenderer", "navigationEndpoint")

    return {
        "url": _parse_navigation_endpoint(endpoint) if endpoint else "",
        "text": multi_get(item, "buttonRenderer", "text", "simpleText") or "",
    }


def _parse_creator_heart_button(item: object) -> JSONDict:
    """Keep the channel identity from a creator-heart button view model.

    The view model also carries UI icons, accessibility labels, and an
    engagement-state key. Whether the creator hearted the message lives in a
    separate framework entity, so the parsed button does not report heart state.
    """
    if not isinstance(item, dict):
        return {}
    model = get_dict(item, "creatorHeartViewModel")
    button: JSONDict = {}
    match = _TRAILING_HANDLE.search(get_str(model, "heartedHoverText"))
    if match:
        button["creator_name"] = match.group(1)
    images = _parse_thumbnails(image_thumbnails(get_dict(model, "creatorThumbnail")))
    if images:
        button["creator_images"] = [*images]
    return {"creator_heart_button": button} if button else {}
