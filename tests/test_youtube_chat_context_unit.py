# SPDX-License-Identifier: MIT

from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from typing import TYPE_CHECKING, Any, cast

import pytest

from chat_downloader.errors import (
    IncompleteContinuationError,
    InvalidParameter,
    NoContinuation,
)
from chat_downloader.models import ChatRequest
from chat_downloader.request_profiles import REQUEST_PROFILE_INNERTUBE_CONTEXTS
from chat_downloader.sites.filters import TimeRangeFilter
from chat_downloader.sites.youtube.client_auth import _generate_sapisidhash_header
from chat_downloader.sites.youtube.continuation import (
    _build_continuation_urls,
    _build_message_filters,
    _ContinuationLoop,
)
from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader
from tests.youtube_third_helpers import Downloader, response, returns, video_info

if TYPE_CHECKING:
    from chat_downloader.utils.json_types import JSONDict

URL = "https://www.youtube.com/watch?v=abc"


def _loop(owner=None, info=None, config=None, **params):
    return _ContinuationLoop(
        cast("Any", owner or Downloader()),
        video_info() if info is None else info,
        {"INNERTUBE_API_KEY": "testkey", **(config or {})},
        ChatRequest(url=URL, **params),
    )


def _patch_http(monkeypatch, *, headers=None):
    returns(monkeypatch, "continuation._generate_headers", headers or {})
    returns(monkeypatch, "client_context._generate_sapisidhash_header", None)


@pytest.mark.parametrize(
    ("status", "endpoint"), [("live", "live_chat"), ("past", "live_chat_replay")]
)
def test_context_replay_url(monkeypatch, status, endpoint):
    _patch_http(monkeypatch)
    ctx = _loop(info=video_info(status), chat_type="live")._build_context()
    assert ctx.is_replay is (status == "past")
    assert endpoint in ctx.continuation_url
    assert ("replay" in ctx.continuation_url) == (status == "past")
    assert "testkey" in ctx.continuation_url


def test_context_selects_label_not_insertion_order(monkeypatch):
    _patch_http(monkeypatch)
    info = {
        "continuation_info": {"Live chat": "live-token", "Top chat": "top-token"},
        "status": "live",
    }
    assert _loop(
        info=info, chat_type="top"
    )._build_context().loop_state.continuation == ("top-token")


def test_replay_diagnostics_report_the_selected_continuation_label(monkeypatch):
    _patch_http(monkeypatch)
    labels = {"Live chat replay": "live-token", "Top chat": "top-token"}

    def select(available, *, chat_type, is_replay):
        assert chat_type == "live"
        assert is_replay
        return "Top chat", available["Top chat"]

    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._select_initial_continuation",
        select,
    )
    loop = _loop(info={"status": "past", "continuation_info": labels})
    context = loop._build_context()
    assert context.loop_state.continuation == "top-token"
    assert loop.diagnostics["chat_view"] == "Top chat replay"


def test_context_applies_profile(monkeypatch):
    _patch_http(monkeypatch)
    owner = Downloader()
    owner._request_profile = "youtube_android"
    config = {
        "INNERTUBE_CONTEXT": {"client": {"clientName": "WEB", "clientVersion": "old"}}
    }
    ctx = _loop(owner, config=config, chat_type="live")._build_context()
    client = ctx.innertube_context["client"]
    assert client["clientName"] == "ANDROID"
    assert (
        client["androidSdkVersion"]
        == REQUEST_PROFILE_INNERTUBE_CONTEXTS["youtube_android"]["client"][
            "androidSdkVersion"
        ]
    )


def test_malformed_context_uses_profile_selected_during_header_setup(monkeypatch):
    config = {"INNERTUBE_CONTEXT": "malformed", "VISITOR_DATA": "fallback"}
    with closing(YouTubeChatDownloader()) as site:
        update = site.update_session_headers

        def select_profile(headers):
            update(headers)
            assert site.apply_request_profile("youtube_web")

        monkeypatch.setattr(site, "update_session_headers", select_profile)
        ctx = _loop(site, config=config)._build_context()

    assert ctx.innertube_context == {
        "client": {
            **REQUEST_PROFILE_INNERTUBE_CONTEXTS["youtube_web"]["client"],
            "hl": "en",
            "timeZone": "UTC",
            "utcOffsetMinutes": 0,
        }
    }


@pytest.mark.parametrize(
    "status", ["live", "upcoming", "past", "was_live", "post_live"]
)
@pytest.mark.parametrize("view", ["live", "top"])
@pytest.mark.parametrize("profile", ["youtube_web", "youtube_android", "youtube_ios"])
def test_view_diagnostics_follow_replay_mode_without_changing_selected_token(
    monkeypatch, status, view, profile
):
    _patch_http(monkeypatch)
    replay = status in {"past", "was_live", "post_live"}
    suffix = " replay" if profile == "youtube_web" and replay else ""
    label = f"{view.title()} chat{suffix}"
    info = {"status": status, "continuation_info": {label: "selected-token"}}
    owner = Downloader()
    owner._request_profile = profile
    loop = _loop(owner, info=info, chat_type=view)
    context = loop._build_context()
    assert context.is_replay is replay
    assert context.loop_state.continuation == "selected-token"
    assert loop.diagnostics["chat_view"] == f"{view.title()} chat" + (
        " replay" if replay else ""
    )


@pytest.mark.parametrize(
    ("info", "params", "error", "match"),
    [
        (
            {"continuation_info": {"Top chat": "only-one"}, "status": "live"},
            {"chat_type": "live"},
            NoContinuation,
            None,
        ),
        (
            video_info(),
            {"message_groups": ["no-such-group"]},
            InvalidParameter,
            "Invalid groups specified",
        ),
    ],
)
def test_context_rejects_missing_chat_or_unknown_group(
    monkeypatch, info, params, error, match
):
    _patch_http(monkeypatch)
    with pytest.raises(error, match=match):
        _loop(info=info, **params)._build_context()


def _filters(*, request=None, is_replay=False, start_time=None):
    return _build_message_filters(
        ChatRequest(url=URL, **(request or {})),
        is_replay=is_replay,
        start_time=start_time,
        end_time=None,
        offset=None,
    )


@pytest.mark.parametrize("context", [False, True])
def test_explicit_message_types_override_groups(monkeypatch, context):
    params = {"message_groups": ["messages"], "message_types": ["paid_message"]}
    if context:
        _patch_http(monkeypatch)
        msg_filter = _loop(**params)._build_context().msg_filter
    else:
        msg_filter, _ = _filters(request=params)
    assert msg_filter.should_add({"message_type": "paid_message"})
    assert not msg_filter.should_add({"message_type": "text_message"})


@pytest.mark.parametrize("replay", [False, True])
def test_continuation_urls(replay):
    page = "live_chat_replay" if replay else "live_chat"
    init_page, url = _build_continuation_urls("TOKEN", "KEY", is_replay=replay)
    assert "continuation=TOKEN" in init_page
    assert f"{page}?" in init_page
    assert f"get_{page}?key=KEY" in url
    assert ("replay" in url) == replay
    assert ("replay" in init_page) == replay


@pytest.mark.parametrize("params", [{}, {"message_groups": "messages"}])
def test_live_filter_defaults(params):
    msg_filter, time_filter = _filters(request=params)
    assert time_filter is None
    assert msg_filter is not None


def test_replay_filter_skips_pre_range_across_pages():
    _, time_filter = _filters(is_replay=True, start_time=10.0)
    assert isinstance(time_filter, TimeRangeFilter)
    assert time_filter.check({"time_in_seconds": 9.0}) == "skip"
    time_filter.end_page()
    assert time_filter.check({"time_in_seconds": 9.5}) == "skip"
    assert time_filter.check({"time_in_seconds": 10.0}) == "yield"


def test_profile_recovery_replaces_api_headers_and_keeps_page_headers(monkeypatch):
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.client_auth.time.time", lambda: 123
    )
    config: JSONDict = {"USER_SESSION_ID": "synthetic-user"}
    seen = []

    def fetch(*_args, **_kwargs):
        headers = site.session.headers
        seen.append(dict(headers))
        if len(seen) == 1:
            site.clear_cookies()
            headers.update(
                {
                    "x-youtube-identity-token": "stale",
                    "x-goog-pageid": "stale",
                    "referer": "custom-page",
                    "content-type": "custom-type",
                }
            )
            raise IncompleteContinuationError("incomplete")
        return response()

    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info", fetch
    )
    with closing(YouTubeChatDownloader(request_profile="youtube_web")) as site:
        site.set_cookie_value(".youtube.com", "SAPISID", "synthetic", secure=True)
        expected = _generate_sapisidhash_header(site, "https://www.youtube.com", config)
        assert expected is not None
        items = list(_loop(site, config=config, chat_type="live").run())
        assert [item["message_type"] for item in items] == ["chat_ended"]

    first, second = seen
    assert first["authorization"] == expected
    assert first["x-origin"] == "https://www.youtube.com"
    assert first["x-youtube-client-name"] == "1"
    assert second["x-youtube-client-name"] == "3"
    assert second["referer"] == "custom-page"
    assert second["content-type"] == "custom-type"
    for name in (
        "authorization",
        "x-origin",
        "x-youtube-identity-token",
        "x-goog-pageid",
    ):
        assert name not in second


@pytest.mark.parametrize(
    "initial_context",
    [
        {"client": {"hl": "fr", "timeZone": "CET", "utcOffsetMinutes": 60}},
        "malformed",
    ],
)
def test_profile_recovery_rebuilds_an_isolated_request_context(
    monkeypatch, initial_context
):
    config = {"INNERTUBE_CONTEXT": initial_context, "VISITOR_DATA": "fallback"}
    original = deepcopy(config)
    clients = []

    def fetch(*_args, **kwargs):
        client = kwargs["json"]["context"]["client"]
        clients.append(deepcopy(client))
        if len(clients) == 1:
            client["visitorData"] = "first-request-only"
            raise IncompleteContinuationError("incomplete")
        return response()

    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info", fetch
    )
    with closing(YouTubeChatDownloader(request_profile="youtube_web")) as site:
        list(_loop(site, config=config, chat_type="live").run())

    assert config == original
    assert [client["clientName"] for client in clients] == ["WEB", "ANDROID"]
    for client in clients:
        assert client["visitorData"] == "fallback"
        assert client["hl"] == "en"
        assert client["timeZone"] == "UTC"
        assert client["utcOffsetMinutes"] == 0


def test_session_headers_replace_stale_auth_preserve_custom(monkeypatch):
    _patch_http(monkeypatch, headers={"x-youtube-client-name": "1"})
    owner = Downloader()
    owner.session.headers.update(
        {
            "authorization": "stale-auth",
            "x-youtube-identity-token": "stale-identity",
            "x-custom": "preserved",
        }
    )
    _loop(owner)._apply_session_headers("https://www.youtube.com/init")
    assert "content-type" in owner.session.headers
    assert "referer" in owner.session.headers
    assert "authorization" not in owner.session.headers
    assert "x-youtube-identity-token" not in owner.session.headers
    assert owner.session.headers["x-custom"] == "preserved"
