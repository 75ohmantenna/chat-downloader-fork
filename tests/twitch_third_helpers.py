# SPDX-License-Identifier: MIT

"""Wire payloads and offline chat helpers shared by Twitch tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

from chat_downloader.models import ChatRequest
from chat_downloader.sites.twitch import irc_transport, live_service
from chat_downloader.sites.twitch.constants import MESSAGE_REGEX
from chat_downloader.sites.twitch.parsing.messages import _parse_irc_item
from chat_downloader.sites.twitch.replay_service import iter_vod_chat_messages
from chat_downloader.sites.twitch.types import BadgeCache, BadgeSet


def chat_request(**overrides):
    return ChatRequest(
        **{"max_attempts": 2, "message_groups": ["messages"], **overrides}
    )


class ScriptedIRC:
    """Read text, explicit EOF or exceptions and record outgoing commands."""

    def __init__(self, responses=(), *, send_error=None) -> None:
        self.responses = iter(responses)
        self.sent: list[str] = []
        self.sent_before_recv: list[list[str]] = []
        self.send_error = send_error

    def recv(self, _buffer_size: int) -> bytes | None:
        self.sent_before_recv.append(self.sent.copy())
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response.encode() if response is not None else None

    def send_raw(self, message: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(message)


class ScriptedLiveIRC(ScriptedIRC):
    """Support live setup and track closure across reconnects."""

    def __init__(self, responses: list[str | None]) -> None:
        super().__init__(responses)
        self.closed = False

    def set_timeout(self, _timeout: float) -> None:
        pass

    def join_channel(self, _channel: str) -> None:
        pass

    def close_connection(self) -> None:
        self.closed = True


def stream_messages(irc, diagnostics=None, **options):
    return irc_transport.get_chat_messages_by_stream_id(
        cast("Any", irc),
        "example",
        ChatRequest(url="https://www.twitch.tv/example"),
        diagnostics=diagnostics,
        **options,
    )


def live_downloader(**overrides):
    return SimpleNamespace(
        **{
            "badge_cache": BadgeCache(),
            "_update_badge_info": Mock(),
            "retry": Mock(),
            **overrides,
        }
    )


def live_request(**overrides):
    return chat_request(
        **{
            "url": "https://www.twitch.tv/example",
            "max_attempts": 1,
            "retry_timeout": 0,
            "interruptible_retry": False,
            **overrides,
        }
    )


def live_messages(downloader=None, request=None, **kwargs):
    return live_service.iter_stream_chat_messages(
        cast("Any", downloader or live_downloader()),
        "example",
        request or live_request(),
        **kwargs,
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
