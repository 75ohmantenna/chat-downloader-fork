# SPDX-License-Identifier: MIT

"""Unit tests for typed request flow through Twitch site entry methods."""

from __future__ import annotations

import contextlib
from unittest.mock import Mock, patch

import pytest
from requests.exceptions import RequestException

from chat_downloader.models import ChatRequest
from chat_downloader.sites.twitch.extractor import TwitchChatDownloader


def test_twitch_vod_entry_accepts_chat_request() -> None:
    request = ChatRequest(
        url="https://www.twitch.tv/videos/123", max_attempts=2, start_time=130
    )
    video = {
        "title": "Example VOD",
        "lengthSeconds": 120,
        "owner": {"login": "example"},
    }
    comments = {"edges": [], "pageInfo": {"hasNextPage": False}}
    with contextlib.closing(TwitchChatDownloader()) as downloader:
        downloader._download_gql = Mock(
            side_effect=[
                [{"data": {"video": video}}],
                RequestException("retry comments"),
                [{"data": {"video": {"comments": comments}}}],
            ]
        )
        downloader._update_badge_info = Mock()
        downloader.retry = Mock()

        with downloader.get_chat_by_vod_id("123", request) as chat:
            assert chat.title == "Example VOD"
            assert chat.duration == 120
            assert downloader._download_gql.call_count == 1
            assert list(chat) == []

        downloader.retry.assert_called_once()
        assert downloader.retry.call_args.kwargs["request"] is request
        assert downloader._download_gql.call_args.args[0][0]["variables"] == {
            "videoID": "123",
            "contentOffsetSeconds": 120,
        }


def test_twitch_clip_entry_accepts_chat_request() -> None:
    request = ChatRequest(
        url="https://clips.twitch.tv/example", max_attempts=2, end_time=60
    )
    clip = {
        "video": {"id": "vod123"},
        "videoOffsetSeconds": 15,
        "durationSeconds": 45,
        "title": "Example Clip",
        "broadcaster": {"login": "example"},
    }
    comments = {"edges": [], "pageInfo": {"hasNextPage": False}}
    with contextlib.closing(TwitchChatDownloader()) as downloader:
        downloader._download_base_gql = Mock(return_value={"data": {"clip": clip}})
        downloader._download_gql = Mock(
            side_effect=[
                RequestException("retry comments"),
                [{"data": {"video": {"comments": comments}}}],
            ]
        )
        downloader._update_badge_info = Mock()
        downloader.retry = Mock()

        with downloader.get_chat_by_clip_id("clip123", request) as chat:
            assert chat.title == "Example Clip (clip123)"
            assert chat.duration == 45
            assert chat._request_window == {
                "start_time": 0,
                "end_time": 45,
                "time_basis": "clip",
            }
            downloader._download_gql.assert_not_called()
            assert list(chat) == []

        downloader.retry.assert_called_once()
        assert downloader.retry.call_args.kwargs["request"] is request
        assert downloader._download_gql.call_args.args[0][0]["variables"] == {
            "videoID": "vod123",
            "contentOffsetSeconds": 15,
        }


@pytest.mark.parametrize("typed", [True, False])
@patch("chat_downloader.sites.twitch.live_service.get_chat_messages_by_stream_id")
@patch("chat_downloader.sites.twitch.live_service.TwitchChatIRC")
def test_twitch_stream_entry_shares_request_and_diagnostics_with_irc(
    connect, messages, typed
) -> None:
    request = ChatRequest(
        url="https://www.twitch.tv/example",
        max_attempts=1,
        message_receive_timeout=1.5,
        message_groups=["messages"],
        buffer_size=1234,
    )
    user = {"stream": {"type": "live"}, "lastBroadcast": {"title": "Live Title"}}
    messages.return_value = iter([{"message_type": "text_message", "message_id": "1"}])
    with contextlib.closing(TwitchChatDownloader()) as downloader:
        downloader._download_gql = Mock(return_value=[{"data": {"user": user}}])
        downloader._update_badge_info = Mock()
        params = request if typed else request.as_dict()
        with downloader.get_chat_by_stream_id("example", params) as chat:
            assert chat.title == "Live Title"
            connect.assert_not_called()
            assert [row["message_id"] for row in chat] == ["1"]
            assert chat.diagnostics["live_emitted_count"] == 1

    connect.assert_called_once()
    connect.return_value.close_connection.assert_called_once()
    messages.assert_called_once()
    irc, channel, received, _badges = messages.call_args.args
    assert irc is connect.return_value
    assert channel == "example"
    assert isinstance(received, ChatRequest)
    assert received == request
    if typed:
        assert received is request
    assert chat.diagnostics is messages.call_args.kwargs["diagnostics"].summary


def test_twitch_client_stream_generator_accepts_chat_request() -> None:
    from chat_downloader.sites.twitch.irc_transport import (
        get_chat_messages_by_stream_id,
    )

    class FakeIRC:
        def __init__(self) -> None:
            self.buffer_sizes = []

        def recv(self, buffer_size) -> None:
            self.buffer_sizes.append(buffer_size)
            return

        def send_raw(self, _message) -> None:
            return None

    irc = FakeIRC()
    request = ChatRequest(url="https://www.twitch.tv/example", buffer_size=1234)

    gen = get_chat_messages_by_stream_id(irc, "example", request)

    with contextlib.suppress(ConnectionError):
        next(gen)

    assert irc.buffer_sizes == [1234]
