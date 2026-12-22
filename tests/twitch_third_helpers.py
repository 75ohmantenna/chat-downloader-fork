# SPDX-License-Identifier: MIT

"""Wire payloads and offline parsing helpers shared by Twitch tests."""

from __future__ import annotations

from unittest.mock import Mock

from chat_downloader.models import ChatRequest
from chat_downloader.sites.twitch.constants import MESSAGE_REGEX
from chat_downloader.sites.twitch.parsing.messages import _parse_irc_item
from chat_downloader.sites.twitch.replay_service import iter_vod_chat_messages
from chat_downloader.sites.twitch.types import BadgeSet


def chat_request(**overrides):
    return ChatRequest(
        **{"max_attempts": 2, "message_groups": ["messages"], **overrides}
    )


def irc_control(command, prefix="tmi.twitch.tv"):
    return f":{prefix} {command}\r\n"


def irc_frame(
    tags="", action="PRIVMSG", text="hello", channel="channel", user="testuser"
):
    defaults = {
        "badge-info": "",
        "badges": "",
        "color": "",
        "display-name": "TestUser",
        "emotes": "",
        "flags": "",
        "id": "message-1",
        "mod": "0",
        "room-id": "999",
        "subscriber": "0",
        "tmi-sent-ts": "1",
        "turbo": "0",
        "user-id": "12345",
        "user-type": "",
    }
    defaults.update(item.split("=", 1) for item in tags.split(";") if item)
    tag_text = ";".join(f"{key}={value}" for key, value in defaults.items())
    sender = f"{user}!{user}@{user}.tmi.twitch.tv" if user else "tmi.twitch.tv"
    suffix = f" :{text}" if text is not None else ""
    return f"@{tag_text} :{sender} {action} #{channel}{suffix}\r\n"


def parse_irc(raw, **kwargs):
    match = MESSAGE_REGEX.search(raw)
    assert match is not None
    return _parse_irc_item(match, **kwargs)


def replay_edges(edges, *, creator_channel_id=None, diagnostics=None, end_time=None):
    """Run one terminal comment page through the normal Twitch replay loop."""
    page = {"edges": edges, "pageInfo": {"hasNextPage": False}}
    info = {"creator": {"id": "creator-1", "channel": {"id": creator_channel_id}}}
    return list(
        iter_vod_chat_messages(
            Mock(),
            "vod123",
            chat_request(message_groups=["all"], end_time=end_time),
            max_duration=None,
            fetch_messages=Mock(return_value=(page, info)),
            diagnostics=diagnostics,
            badge_set=BadgeSet(global_badges={}, channel_badges={}),
        )
    )


def gql_message(text="hello", **fields):
    return {"fragments": [{"text": text}], **fields}


def gql_comment(message=None, **fields):
    return {
        "id": "msg-1",
        "createdAt": "2024-01-01T00:00:01Z",
        "contentOffsetSeconds": 15,
        "message": gql_message() if message is None else message,
        **fields,
    }


def badge_record(title="Mod", prefix="g", **fields):
    return {
        "title": title,
        **{f"image{size}x": f"{prefix}{size}" for size in (1, 2, 4)},
        "clickAction": None,
        "clickURL": None,
        **fields,
    }
