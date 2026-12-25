# SPDX-License-Identifier: MIT

"""Twitch extractor response handling and request configuration."""

from __future__ import annotations

from contextlib import closing
from unittest.mock import MagicMock, Mock

import pytest

from chat_downloader.errors import ParsingError, UserNotFound, VideoNotFound
from chat_downloader.models import ChatRequest
from chat_downloader.sites.twitch import graphql_client as gql
from chat_downloader.sites.twitch.constants import CLIENT_ID, OPERATION_HASHES
from chat_downloader.sites.twitch.discovery import get_user_clips
from chat_downloader.sites.twitch.extractor import TwitchChatDownloader
from chat_downloader.sites.twitch.irc_transport import TwitchChatIRC
from chat_downloader.sites.twitch.parsing.message_irc_resolve import _parse_irc_int_flag
from chat_downloader.sites.twitch.replay_service import (
    get_chat_by_clip_id,
    iter_vod_chat_messages,
)


def _post(payload):
    response = Mock(status_code=200, text="")
    response.json.return_value = payload
    return Mock(return_value=response)


def _operations():
    return [{"operationName": next(iter(OPERATION_HASHES)), "variables": {}}]


def _comment_edge(edge_type="VideoCommentEdge", node_type="Comment"):
    edge = {
        "cursor": "cursor1",
        "node": {
            "id": "msg1",
            "contentOffsetSeconds": 0,
            "message": {"fragments": [{"text": "Valid message"}]},
            "commenter": {"login": "user1"},
        },
    }
    if edge_type is not None:
        edge["__typename"] = edge_type
    if node_type is not None:
        edge["node"]["__typename"] = node_type
    return edge


@pytest.fixture
def vod_page(monkeypatch):
    fetch = Mock(
        return_value=(
            {"edges": [], "pageInfo": {"hasNextPage": False}},
            {"creator": {"id": "channel123", "channel": {"id": "ch123"}}},
        )
    )
    monkeypatch.setattr(
        "chat_downloader.sites.twitch.replay_service.get_chat_messages_by_vod_id", fetch
    )
    return fetch


def _vod_messages():
    with closing(TwitchChatDownloader()) as provider:
        provider._download_gql = Mock(
            return_value=[{"data": {"video": {"lengthSeconds": 100}}}]
        )
        with provider.get_chat_by_vod_id(
            "vod123", {"max_attempts": 1, "message_groups": ["messages"]}
        ) as chat:
            return list(chat)


@pytest.mark.parametrize(
    ("edge_type", "node_type"),
    [
        ("VideoCommentEdge", "Comment"),
        (None, None),
        ("UnexpectedEdgeType", "Comment"),
        ("VideoCommentEdge", "UnexpectedNodeType"),
    ],
)
def test_vod_typenames(vod_page, edge_type, node_type, monkeypatch):
    logger = Mock()
    monkeypatch.setattr("chat_downloader.sites.twitch.replay_service.logger", logger)
    edge = _comment_edge(edge_type, node_type)
    unexpected = {edge_type, node_type} & {"UnexpectedEdgeType", "UnexpectedNodeType"}
    if unexpected:
        edge["node"]["id"] = "invalid"
        edge["node"]["message"]["fragments"][0]["text"] = "Should be skipped"
    vod_page.return_value[0]["edges"] = [edge] + (
        [_comment_edge()] if unexpected else []
    )
    assert [message["message"] for message in _vod_messages()] == ["Valid message"]
    if unexpected:
        assert any(
            value in str(call)
            for value in unexpected
            for call in logger.debug.call_args_list
        )


def test_vod_channel_not_found(vod_page):
    vod_page.return_value[1]["creator"]["id"] = ""
    with pytest.raises(UserNotFound, match="vod123"):
        _vod_messages()


@pytest.mark.parametrize(
    ("method", "degraded"),
    [("_download_base_gql", False), ("_download_gql", False), ("_download_gql", True)],
)
@pytest.mark.parametrize("client_id", [None, "client-123"])
def test_extractor_gql_headers_and_degradation(
    monkeypatch, method, degraded, client_id
):
    downloader = TwitchChatDownloader(
        **({} if client_id is None else {"twitch_client_id": client_id})
    )
    payload = [{"data": {"user": {}}}]
    callback = Mock()
    if degraded:
        payload[0]["errors"] = [
            {"message": "service error", "path": ["user", "primaryTeam"]}
        ]
    post = _post(payload)
    monkeypatch.setattr(downloader, "_session_post", post)
    downloader.set_cookie_value(".twitch.tv", "auth-token", "test-token", secure=True)
    kwargs = {"record_optional_degradation": callback} if degraded else {}
    assert getattr(downloader, method)(_operations(), **kwargs) == payload
    headers = post.call_args.kwargs["headers"]
    assert headers["Client-ID"] == (client_id or CLIENT_ID)
    assert headers["Authorization"] == "OAuth test-token"
    assert callback.call_count == int(degraded)


@pytest.mark.parametrize("method", ["_download_base_gql", "_download_gql"])
def test_gql_rechecks_applicable_cookies_on_each_call(monkeypatch, method):
    with closing(TwitchChatDownloader()) as downloader:
        post = _post([{"data": {}}])
        monkeypatch.setattr(downloader, "_session_post", post)
        download = getattr(downloader, method)

        downloader.set_cookie_value(".twitch.tv", "auth-token", "first", secure=True)
        downloader.set_cookie_value("www.twitch.tv", "auth-token", "first", secure=True)
        download(_operations())
        downloader.set_cookie_value("www.twitch.tv", "auth-token", "next", secure=True)
        download(_operations())
        downloader.set_cookie_value(".twitch.tv", "auth-token", "next", secure=True)
        download(_operations())
        downloader.clear_cookies()
        download(_operations())

    agreed, conflict, replaced, cleared = [
        call.kwargs["headers"] for call in post.call_args_list
    ]
    assert agreed["Authorization"] == "OAuth first"
    assert "Authorization" not in conflict
    assert replaced["Authorization"] == "OAuth next"
    assert "Authorization" not in cleared


def test_badge_refresh_uses_configured_client_id(monkeypatch):
    downloader = TwitchChatDownloader(twitch_client_id="client-123")
    downloader.set_cookie_value(".twitch.tv", "auth-token", "test-token", secure=True)
    post = _post([{"data": {"badges": [], "user": {"broadcastBadges": []}}}])
    monkeypatch.setattr(downloader, "_session_post", post)
    downloader._update_badge_info("channel-name")
    assert post.call_count == 2
    assert all(
        call.kwargs["headers"]["Client-ID"] == "client-123"
        for call in post.call_args_list
    )
    assert all(
        "Authorization" not in call.kwargs["headers"] for call in post.call_args_list
    )


def test_url_generation_does_not_send_the_auth_token(monkeypatch):
    downloader = TwitchChatDownloader()
    downloader.set_cookie_value(".twitch.tv", "auth-token", "test-token", secure=True)
    stream = {"node": {"broadcaster": {"id": "1", "login": "streamer"}}}
    empty = {"edges": [], "pageInfo": {"hasNextPage": False}}
    pages = [
        {"streams": {**empty, "edges": [stream]}},
        {"user": {"id": "1", "videos": empty}},
        {"user": {"clips": empty}},
    ]
    post = Mock(side_effect=[_post([{"data": page}])() for page in pages])
    monkeypatch.setattr(downloader, "_session_post", post)
    assert list(downloader.generate_urls(1, 1, 1)) == ["https://www.twitch.tv/streamer"]
    assert post.call_count == 3
    assert all(
        "Authorization" not in call.kwargs["headers"] for call in post.call_args_list
    )


def test_twitch_badge_refresh_reuses_known_channel_id(monkeypatch):
    downloader = TwitchChatDownloader()
    downloader._session_post = object()
    update = Mock()
    monkeypatch.setattr(
        "chat_downloader.sites.twitch.extractor.update_badge_info", update
    )
    downloader._update_badge_info("CaseOh_", "123")
    downloader._update_badge_info("caseoh_")
    assert [call.kwargs for call in update.call_args_list] == [
        {"channel_id": "123"}
    ] * 2


def test_get_user_clips_breaks_when_clips_none():
    download = Mock(return_value=[{"data": {"user": {"clips": None}}}])
    assert list(get_user_clips(download, "testuser")) == []


@pytest.mark.parametrize("value", [None, 42, []])
def test_twitch_contains_challenge_text_non_string(value):
    assert gql._contains_challenge_text(value) is False


def test_download_base_gql_adds_auth_header():
    post = _post([])
    gql._download_base_gql(post, [], auth_token="test-value")  # noqa: S106
    assert post.call_args.kwargs["headers"]["Authorization"] == "OAuth test-value"


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (None, "unknown operation"),
        ([], "unknown operation"),
        (["One", "Two"], "One, Two"),
    ],
)
def test_describe_operation_names(names, expected):
    assert gql._describe_operation_names(names) == expected


def test_handle_gql_errors_empty_list_is_noop():
    assert gql._handle_gql_errors([]) is False


def test_download_gql_dict_response_with_errors():
    post = _post({"errors": [{"message": "some generic field error", "path": []}]})
    with pytest.raises(ParsingError):
        gql._download_gql(post, _operations())


def test_close_connection_swallows_oserror(monkeypatch):
    transport = MagicMock()
    monkeypatch.setattr(
        "chat_downloader.sites.twitch.irc_transport._create_irc_socket",
        lambda *_: transport,
    )
    irc = TwitchChatIRC()
    transport.sendall.side_effect = OSError("connection reset")
    irc.close_connection()
    transport.close.assert_called_once()


@pytest.mark.parametrize(("value", "default"), [(None, 42), ([], -1), (3.14, 0)])
def test_parse_irc_int_flag_returns_default_for_other_types(value, default):
    assert _parse_irc_int_flag(value, default=default) == default


def test_replay_requests_first_page_at_clip_offset():
    request = ChatRequest(url="https://www.twitch.tv/videos/12345")
    downloader = MagicMock()
    fetch = Mock(return_value=(None, {}))
    messages = iter_vod_chat_messages(
        downloader,
        "12345",
        request,
        max_duration=None,
        offset=10.0,
        fetch_messages=fetch,
    )
    assert list(messages) == []
    fetch.assert_called_once_with(downloader._download_gql, "12345", None, 10.0)


@pytest.mark.parametrize(
    ("payload", "error", "detail"),
    [
        ({"errors": [{"message": "clip not found"}]}, VideoNotFound, "clip not found"),
        ({"data": {"clip": None}}, ParsingError, "Unable to retrieve clip data"),
        (
            [{"errors": [{"message": "clip not found"}]}],
            ParsingError,
            "Unable to retrieve clip data",
        ),
    ],
)
def test_clip_response_errors(payload, error, detail):
    downloader = MagicMock()
    downloader._download_base_gql.return_value = payload
    with pytest.raises(error, match=detail):
        get_chat_by_clip_id(
            downloader, "test_clip", ChatRequest(url="https://www.twitch.tv/clip/test")
        )
    downloader._download_base_gql.assert_called_once()
    downloader.retry.assert_not_called()


@pytest.mark.parametrize("kind", ["vod", "clip", "stream"])
def test_extractor_routing_wrappers_delegate(monkeypatch, kind):
    downloader = TwitchChatDownloader()
    request = ChatRequest(url="https://www.twitch.tv/example")
    build = Mock(return_value="chat")
    monkeypatch.setattr(
        f"chat_downloader.sites.twitch.extractor.build_{kind}_chat", build
    )
    assert getattr(downloader, f"get_chat_by_{kind}_id")("id1", request) == "chat"
    match = Mock()
    match.group.return_value = "id2"
    assert getattr(downloader, f"_get_chat_by_{kind}_id")(match, request) == "chat"


def test_extractor_generate_urls_delegates_to_url_generation(monkeypatch):
    monkeypatch.setattr(
        "chat_downloader.sites.twitch.extractor.generate_twitch_urls",
        lambda owner, livestream, vod, clip: iter([owner._NAME, livestream, vod, clip]),
    )
    assert list(TwitchChatDownloader().generate_urls(1, 2, 3)) == ["twitch.tv", 1, 2, 3]


def test_completed_replay_status_recognizes_past_vods_and_clips() -> None:
    downloader = object.__new__(TwitchChatDownloader)

    assert downloader.is_completed_replay_status("past") is True
    assert downloader.is_completed_replay_status("completed") is False
    assert downloader.is_completed_replay_status("live") is False
    assert downloader.is_completed_replay_status(None) is False
