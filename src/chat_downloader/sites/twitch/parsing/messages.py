# SPDX-License-Identifier: MIT

"""Parse GraphQL VOD/clip comments and IRC messages.

``_parse_item`` handles comments; ``_parse_irc_item`` handles IRC messages.
Delegates emote images/text to ``message_emotes`` and IRC action/message types
and room state to ``message_irc_resolve``.
"""

from __future__ import annotations

import math
from logging import DEBUG
from typing import TYPE_CHECKING, Any

from chat_downloader.debugging import debug_log, logger
from chat_downloader.errors import ParsingError
from chat_downloader.redaction import IrcDebugFrame, capture_debug_sample
from chat_downloader.sites.remap import (
    Remapper as r,  # noqa: N813 — compact table-construction alias; used as r("key", ...) throughout remapping tables
)
from chat_downloader.sites.twitch.constants import TWITCH_DEBUG_SAMPLE_LIMIT
from chat_downloader.sites.twitch.parsing.badges import _parse_badge_info
from chat_downloader.sites.twitch.parsing.message_emotes import (
    _generate_emote_image_list,
)
from chat_downloader.sites.twitch.parsing.message_irc_resolve import (
    _resolve_irc_action_and_message_type,
    _resolve_irc_badges,
    _resolve_irc_message_and_emotes,
    _resolve_irc_shared_chat_metadata,
    _set_message_type,
)
from chat_downloader.sites.twitch.remappings import (
    build_comment_remapping,
    build_game_remapping,
    build_irc_remapping,
    build_user_remapping,
)
from chat_downloader.utils.dict_utils import move_to_dict as _move_to_dict
from chat_downloader.utils.json_types import JSONDict, get_float, get_str
from chat_downloader.utils.time_utils import seconds_to_time

if TYPE_CHECKING:
    import re

    from chat_downloader.sites.twitch.types import BadgeSet


class _MalformedMessage(ParsingError):
    """A provider comment contains malformed message data or timing."""


def _parse_vod_emote(emote: object) -> tuple[str, int, int] | None:
    """Skip malformed enrichment without discarding otherwise valid text."""
    if not isinstance(emote, dict):
        debug_log(f"Skipping malformed VOD emote: expected an object, got {emote!r}")
        return None
    emote_id = emote.get("emoteID")
    if not isinstance(emote_id, str) or not emote_id:
        debug_log(f"Skipping malformed VOD emote: invalid emote ID {emote_id!r}")
        return None
    try:
        encoded_positions = emote.get("id")
        if isinstance(encoded_positions, str):
            _, begin_text, end_text = encoded_positions.split(";")
            begin, end = int(begin_text), int(end_text)
        else:
            begin, end = int(emote["from"]), int(emote["to"])
    except (TypeError, ValueError, KeyError, OverflowError) as emote_error:
        debug_log(f"Skipping malformed VOD emote ({emote!r}): {emote_error}")
        return None
    return emote_id, begin, end


def _parse_message_info(message: object) -> dict[str, Any]:
    """Parse GraphQL message fragments into text, emotes, and badge information."""
    if not isinstance(message, dict) or not isinstance(message.get("fragments"), list):
        msg = "Twitch comment message must contain a fragments list."
        raise _MalformedMessage(msg)
    message_info = {
        "author_colour": message.get("userColor"),
        "author_badges": message.get("userBadges") or [],
    }

    message_text = ""
    emotes = {}
    emote_locations: dict[str, list[str]] = {}

    for fragment in message["fragments"]:
        if not isinstance(fragment, dict) or not isinstance(fragment.get("text"), str):
            msg = "Twitch comment fragment must contain string text."
            raise _MalformedMessage(msg)
        message_text += fragment["text"]

        emote = fragment.get("emote")
        if emote:
            parsed_emote = _parse_vod_emote(emote)
            if parsed_emote is None:
                continue
            emote_id, begin, end = parsed_emote
            if emote_id not in emotes:
                emote_locations[emote_id] = []
                emotes[emote_id] = {
                    "id": emote_id,
                    "images": tuple(
                        image.copy() for image in _generate_emote_image_list(emote_id)
                    ),
                    "name": message_text[begin : end + 1],
                }

            emote_locations[emote_id].append(f"{begin}-{end}")

    message_info["message"] = message_text

    if emotes:
        for emote_id, emote_data in emotes.items():
            emote_data["locations"] = ",".join(emote_locations[emote_id])
        message_info["emotes"] = list(emotes.values())

    return message_info


def _parse_user(item: dict[str, Any] | None) -> dict[str, Any]:
    """Remap GraphQL user information, accepting None."""
    if isinstance(item, dict):
        return r.remap_dict(item, build_user_remapping())
    return {}


def _parse_game(item: dict[str, Any] | None) -> dict[str, Any] | None:
    """Remap GraphQL game information, returning None for absent data."""
    if isinstance(item, dict):
        return r.remap_dict(item, build_game_remapping())
    return None


def _parse_irc_tags(
    split_info: list[str],
    irc_remapping: dict[str, Any],
    *,
    raw_payload: str | None,
) -> dict[str, Any]:
    """Remap IRC tags to an info dictionary.

    Args:
        split_info: ``key=value`` or bare ``key`` tags split on ``;``.
        irc_remapping: Table from ``build_irc_remapping``.
        raw_payload: Original IRC line for debug-only unknown-tag capture.
    """
    info: dict[str, Any] = {}
    unknown_tags: set[str] | None = set() if raw_payload is not None else None
    for item in split_info:
        keys = item.split("=", 1)
        if len(keys) == 1:
            # If there's no equals, we assign the tag a value of true.
            keys.append("1")  # Use "1" string instead of True for type safety
        if unknown_tags is not None and keys[0] not in irc_remapping:
            unknown_tags.add(keys[0])
        r.remap(
            info,
            irc_remapping,
            keys[0],
            keys[1],
            keep_unknown_keys=True,
            replace_char_with_underscores="-",
        )
    if unknown_tags:
        capture_debug_sample(
            "twitch-unknown-irc-tag",
            {
                "raw": raw_payload,
                "unknown_tags": sorted(unknown_tags),
            },
            sample_limit=TWITCH_DEBUG_SAMPLE_LIMIT,
        )
    return info


def _parse_item(
    item: dict[str, Any],
    offset: float,
    channel_id: str | None = None,
    badge_set: BadgeSet | None = None,
) -> dict[str, Any]:
    """Parse a GraphQL VOD/clip comment node.

    Args:
        item: GraphQL comment node to normalize.
        offset: Clip time offset.
        channel_id: Channel ID for badge lookup.
        badge_set: Snapshot enriching normalized badge names/versions with
            channel or global metadata.
    """
    if "message" not in item:
        msg = "Twitch comment is missing its message."
        raise _MalformedMessage(msg)
    info = r.remap_dict(item, build_comment_remapping())

    try:
        comment_time = get_float(item, "contentOffsetSeconds", math.nan) - offset
    except OverflowError:
        comment_time = math.nan
    if not math.isfinite(comment_time):
        msg = "Twitch comment has an invalid contentOffsetSeconds."
        raise _MalformedMessage(msg)
    info["time_in_seconds"] = comment_time
    info["time_text"] = seconds_to_time(int(comment_time))

    badges = info.pop("author_badges", None)
    parsed_badges: list[JSONDict] = []
    for badge in badges if isinstance(badges, list) else []:
        if not isinstance(badge, dict):
            continue
        badge_name = get_str(badge, "setID")
        badge_version = get_str(badge, "version")
        if badge_name and badge_version:
            parsed_badges.append(
                _parse_badge_info(
                    badge_name,
                    badge_version,
                    channel_id,
                    badge_set,
                )
            )
    if parsed_badges:
        info.setdefault("author", {})["badges"] = parsed_badges

    _move_to_dict(info, "author")

    original_message_type = info.get("message_type")
    if original_message_type:
        _set_message_type(info, original_message_type, raw_payload=item)
    else:
        info["message_type"] = "text_message"

    return info


def _parse_irc_item(
    match: re.Match[str],
    badge_set: BadgeSet | None = None,
) -> dict[str, Any]:
    """Parse an IRC message from a match with tags, action, and message groups.

    Args:
        match: IRC regex match containing tags, action, and message groups.
        badge_set: Snapshot enriching normalized badge names/versions with
            channel or global metadata.
    """
    if match["reconnect"]:
        return {"action_type": "reconnect", "message_type": "reconnect"}

    irc_remapping = build_irc_remapping()
    # MESSAGE_REGEX excludes the IRC line terminator; retain it in captured
    # samples so they can be promoted directly into drift fixtures.
    raw_payload = (
        IrcDebugFrame(f"{match.group(0)}\r\n") if logger.isEnabledFor(DEBUG) else None
    )
    info = _parse_irc_tags(
        match.group(1).split(";"),
        irc_remapping,
        raw_payload=raw_payload,
    )

    message_match = match.group(3)
    _resolve_irc_message_and_emotes(info, match)

    channel_id = str(info.get("channel_id", ""))

    _resolve_irc_badges(info, channel_id, badge_set)

    _resolve_irc_shared_chat_metadata(info, channel_id)

    if not info.get("author_name"):
        prefix = match[0][len(match[1]) + 1 :].lstrip().split(" ", 1)[0]
        login, user_prefix, _ = prefix.removeprefix(":").partition("!")
        if user_prefix and login:
            info["author_name"] = login
        elif (
            (display_name := info.get("author_display_name"))
            and display_name.isascii()
            and display_name.replace("_", "").isalnum()
        ):
            # Server notices can omit both the login tag and a user prefix.
            info["author_name"] = display_name.lower()

    in_reply_to = _move_to_dict(info, "in_reply_to")

    _move_to_dict(in_reply_to, "author")
    _move_to_dict(info, "author")

    original_action_type = match.group(2)
    _resolve_irc_action_and_message_type(
        info,
        original_action_type,
        message_match,
        raw_payload=raw_payload,
    )

    return info
