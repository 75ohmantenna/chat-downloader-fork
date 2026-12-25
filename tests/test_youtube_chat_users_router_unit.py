# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from contextlib import closing
from copy import deepcopy
from unittest.mock import Mock

import pytest
import requests

from chat_downloader import ChatDownloader
from chat_downloader.errors import VideoUnavailable, VideoUnplayable
from chat_downloader.models import ChatRequest
from chat_downloader.sites.models import Chat
from chat_downloader.sites.youtube.chat_users_router import (
    YouTubeChatUsersRouterMixin,
)
from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader
from tests.youtube_third_helpers import http_response, wrap


class _Router(YouTubeChatUsersRouterMixin):
    def __init__(self) -> None:
        self.calls = []

    def _get_chat_by_user_args(self, args, params):
        self.calls.append((args, params))
        return args, params


class _LiveRouter(YouTubeChatUsersRouterMixin):
    _session_get = object()

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = []

    def get_chat_by_video_id(self, video_id, params):
        self.calls.append((video_id, params))
        if self.error is not None:
            raise self.error
        return video_id, params


def _live_match(url: str):
    result = YouTubeChatDownloader.matches(url)
    assert result is not None
    function_name, match = result
    assert function_name == "_get_chat_by_live_user"
    return match


def test_live_user_router_resolves_video_before_chat_lookup(monkeypatch) -> None:
    url = "https://www.youtube.com/channel/UCR3TOnFWDeAlT-Ho6LueDmg/live"
    request = ChatRequest(url=url)
    router = _LiveRouter()
    captured = {}

    def fake_get_initial_info(page_url, session_get, params):
        captured.update(
            page_url=page_url,
            session_get=session_get,
            params=params,
        )
        return {}, {}, {"videoDetails": {"videoId": "LLpNUqHVam8"}}

    monkeypatch.setattr(
        "chat_downloader.sites.youtube.chat_users_router._get_initial_info",
        fake_get_initial_info,
    )

    assert router._get_chat_by_live_user(_live_match(url), request) == (
        "LLpNUqHVam8",
        request,
    )
    assert captured == {
        "page_url": url,
        "session_get": router._session_get,
        "params": request,
    }


@pytest.mark.parametrize(
    "player_response",
    [{}, {"videoDetails": {}}, {"videoDetails": {"videoId": "invalid"}}],
)
def test_live_user_router_rejects_missing_canonical_video(
    monkeypatch,
    player_response,
) -> None:
    url = "https://www.youtube.com/@example/live"
    router = _LiveRouter()
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.chat_users_router._get_initial_info",
        lambda *_args: ({}, {}, player_response),
    )

    with pytest.raises(VideoUnavailable, match="Unable to resolve"):
        router._get_chat_by_live_user(_live_match(url), ChatRequest(url=url))

    assert router.calls == []


def test_live_user_router_preserves_resolved_video_error(monkeypatch) -> None:
    url = "https://www.youtube.com/@example/live"
    error = VideoUnplayable("not available in your country")
    router = _LiveRouter(error)
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.chat_users_router._get_initial_info",
        lambda *_args: ({}, {}, {"videoDetails": {"videoId": "LLpNUqHVam8"}}),
    )

    with pytest.raises(VideoUnplayable, match="not available in your country"):
        router._get_chat_by_live_user(_live_match(url), ChatRequest(url=url))


def test_chat_user_router_helper_methods_delegate_expected_keys() -> None:
    router = _Router()
    params = {"url": "https://example.test"}

    assert router.get_chat_by_channel_id("chan", params) == (
        {"channel_id": "chan"},
        params,
    )
    assert router.get_chat_by_user_id("user", params) == (
        {"user_id": "user"},
        params,
    )
    assert router.get_chat_by_custom_username("custom", params) == (
        {"custom_username": "custom"},
        params,
    )
    assert router.get_chat_by_handle("@handle", params) == (
        {"handle": "@handle"},
        params,
    )

    assert router.calls == [
        ({"channel_id": "chan"}, params),
        ({"user_id": "user"}, params),
        ({"custom_username": "custom"}, params),
        ({"handle": "@handle"}, params),
    ]


@pytest.mark.parametrize(
    ("method", "key"),
    [
        ("get_chat_by_channel_id", "channel_id"),
        ("get_chat_by_user_id", "user_id"),
        ("get_chat_by_custom_username", "custom_username"),
        ("get_chat_by_handle", "handle"),
    ],
)
@pytest.mark.parametrize("typed", [False, True])
def test_user_chat_params_compose_with_lazy_retrieval(monkeypatch, method, key, typed):
    params = {"ignore": ["ignored"], "message_types": ["all"], "max_attempts": 2}
    before = deepcopy(params)
    supplied = ChatRequest(**params) if typed else params
    discovered = []
    requested = []
    message = {"message_type": "text_message", "message": "fixture"}

    def discover(**kwargs):
        discovered.append(kwargs)
        return iter(
            {"video_id": video, "title": video, "video_type": "LIVE"}
            for video in ("ignored", "target")
        )

    def retrieve(video_id, request):
        requested.append((video_id, request))
        return Chat(iter([message]), id=video_id, title="resolved", status="live")

    with closing(YouTubeChatDownloader()) as site:
        monkeypatch.setattr(site, "get_user_videos", discover)
        monkeypatch.setattr(site, "get_chat_by_video_id", retrieve)
        chat = getattr(site, method)("identity", supplied)
        try:
            assert next(iter(chat)) == message
            assert chat.id == "target"
            request = requested[0][1]
            assert isinstance(request, ChatRequest)
            assert request.ignore == ["ignored"]
            assert request.message_types == ["all"]
            assert requested == [("target", request)]
            assert discovered == [
                {key: "identity", "video_type": "live", "params": request}
            ]
            if typed:
                assert request is supplied
            assert params == before
        finally:
            chat.chat.close()


@pytest.mark.parametrize(
    "route", ["channel/UC0000000000000000000000", "user/fixture", "c/fixture"]
)
def test_facade_channel_routes_search_the_streams_tab_lazily(monkeypatch, route):
    url = f"https://www.youtube.com/{route}"
    message = {"message_type": "text_message", "message": "fixture"}
    videos = [
        {
            "videoId": video_id,
            "title": {"simpleText": video_id},
            "thumbnailOverlays": [
                {"thumbnailOverlayTimeStatusRenderer": {"style": style}}
            ],
        }
        for video_id, style in (("finished-01", "DEFAULT"), ("streaming-1", "LIVE"))
    ]
    items = [wrap("richItemRenderer.content.videoRenderer", video) for video in videos]
    tab = {
        "selected": True,
        "title": "Live",
        "content": wrap("richGridRenderer.contents", items),
    }
    page = wrap("contents.twoColumnBrowseResultsRenderer.tabs", [{"tabRenderer": tab}])
    html = (
        f"<script>var ytInitialData = {json.dumps(page)};</script>"
        '<script>ytcfg.set({"INNERTUBE_API_KEY": "key"});</script>'
    )
    fetched = []
    selected = []

    def fetch(_session, method, address, **_kwargs):
        fetched.append((method, address))
        assert fetched == [("GET", f"{url}/streams")]
        return http_response(text=html)

    def retrieve(_site, video_id, _params):
        selected.append(video_id)
        return Chat(iter([message]), id=video_id, title="resolved", status="live")

    monkeypatch.setattr(requests.Session, "request", fetch)
    monkeypatch.setattr(YouTubeChatDownloader, "get_chat_by_video_id", retrieve)
    monkeypatch.setattr(
        "chat_downloader.utils.timed_generator.polling_sleep",
        Mock(side_effect=AssertionError("unexpected poll")),
    )

    with closing(ChatDownloader(proxy="")) as downloader:
        with downloader.get_chat(url) as chat:
            assert fetched == []
            assert next(chat) == message
            assert chat.id == "streaming-1"
        assert fetched == [("GET", f"{url}/streams")]
        assert selected == ["streaming-1"]


@pytest.mark.parametrize("params", [{"unknown": True}, {"max_attempts": 0}])
def test_user_chat_rejects_invalid_params_before_iteration(params):
    with (
        closing(YouTubeChatDownloader()) as site,
        pytest.raises((TypeError, ValueError)),
    ):
        site.get_chat_by_channel_id("identity", params)
