# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from chat_downloader.errors import (
    CaptchaChallengeRequired,
    NoContinuation,
    ParsingError,
)
from chat_downloader.models import ChatRequest
from chat_downloader.sites.youtube.client_requests_bootstrap import (
    _build_fallback_initial_data,
    _build_fallback_ytcfg,
    _extract_reload_continuation,
    get_innertube_video_bootstrap,
)
from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader
from chat_downloader.sites.youtube.video_metadata import (
    YouTubeVideoMetadataCoreMixin,
)
from tests.youtube_third_helpers import http_response, response, video_info

_FIXTURE_DIR = (
    Path(__file__).resolve().parent / "fixtures" / "youtube" / "innertube_bootstrap"
)


def _load_fixture(name: str) -> dict:
    return json.loads((_FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _fixture_post(next_fixture="youtube-IzopCEgh2G8-next-web.json", calls=None):
    def post(url, **kwargs):
        if calls is not None:
            calls.append((url, kwargs["json"]))
        if "/player?" in url:
            fixture = "youtube-IzopCEgh2G8-player-web.json"
        elif "/next?" in url:
            fixture = next_fixture
        else:
            raise AssertionError(f"unexpected URL: {url}")
        return SimpleNamespace(json=lambda: _load_fixture(fixture))

    return post


class _FallbackDummy(YouTubeVideoMetadataCoreMixin):
    def __init__(self) -> None:
        self._request_profile = None
        self.post_urls: list[str] = []

    def _session_get(self, _url: str, **_kwargs):
        return SimpleNamespace(
            status_code=429,
            text="<html>captcha challenge required</html>",
            url="https://www.google.com/sorry/index",
        )

    def _session_post(self, url: str, **kwargs):
        self.post_urls.append(url)
        return _fixture_post()(url, **kwargs)


def test_innertube_bootstrap_extracts_primary_live_continuation() -> None:
    calls: list[tuple[str, dict]] = []

    yt_initial_data, ytcfg, player_response = get_innertube_video_bootstrap(
        "IzopCEgh2G8",
        _fixture_post(calls=calls),
        None,
    )

    continuation_info = yt_initial_data["_chat_downloader_continuation_info"]
    assert continuation_info["Live chat"].startswith("0ofMyAO")
    assert continuation_info["Top chat"].startswith("0ofMyAM")
    assert ytcfg["INNERTUBE_API_KEY"]
    assert ytcfg["INNERTUBE_CONTEXT"]["client"]["clientName"] == "WEB"
    assert ytcfg["INNERTUBE_CONTEXT_CLIENT_NAME"] == 1
    assert ytcfg["INNERTUBE_CONTEXT"]["client"]["visitorData"]
    assert player_response["videoDetails"]["videoId"] == "IzopCEgh2G8"
    assert [call[1]["videoId"] for call in calls] == [
        "IzopCEgh2G8",
        "IzopCEgh2G8",
    ]


@pytest.mark.parametrize("profile", ["youtube_android", "youtube_ios"])
def test_innertube_bootstrap_extracts_mobile_chat_continuations(profile: str) -> None:
    calls: list[tuple[str, dict]] = []
    yt_initial_data, ytcfg, _player_response = get_innertube_video_bootstrap(
        "CH0uI-v2Cbc",
        _fixture_post("youtube-CH0uI-v2Cbc-next-mobile-sanitized.json", calls),
        profile,
    )

    # Indentation can push a large mobile "next" response over the decoded limit.
    urls = [urlsplit(url) for url, _ in calls]
    assert [url.path for url in urls] == ["/youtubei/v1/player", "/youtubei/v1/next"]
    for url in urls:
        query = parse_qs(url.query, keep_blank_values=True)
        assert query["key"] == [ytcfg["INNERTUBE_API_KEY"]]
        assert query.get("prettyPrint") == ["false"]
    assert yt_initial_data["_chat_downloader_continuation_info"] == {
        "Top chat": "mobile-top-token",
        "Live chat": "mobile-filter-live-token",
    }
    expected_client = "ANDROID" if profile == "youtube_android" else "IOS"
    expected_client_id = 3 if profile == "youtube_android" else 5
    assert ytcfg["INNERTUBE_CONTEXT"]["client"]["clientName"] == expected_client
    assert ytcfg["INNERTUBE_CONTEXT_CLIENT_NAME"] == expected_client_id
    assert ytcfg["INNERTUBE_CONTEXT"]["client"]["visitorData"]


def test_parse_video_data_falls_back_after_watch_challenge(monkeypatch) -> None:
    from chat_downloader.sites.youtube import client_requests_initial

    dummy = _FallbackDummy()
    monkeypatch.setattr(
        client_requests_initial,
        "get_title_of_webpage",
        lambda _html: "https://www.youtube.com/watch?v=IzopCEgh2G8",
    )

    details, player_response, yt_initial_data, ytcfg = dummy._parse_video_data(
        "IzopCEgh2G8",
        ChatRequest(url="https://www.youtube.com/watch?v=IzopCEgh2G8"),
    )

    assert details["status"] == "live"
    assert details["title"] == "Destiny 2"
    assert details["continuation_info"]["Live chat"].startswith("0ofMyAO")
    assert player_response["videoDetails"]["isLive"] is True
    assert yt_initial_data["_chat_downloader_continuation_info"]
    assert ytcfg["INNERTUBE_CONTEXT"]["client"]["visitorData"]
    assert len(dummy.post_urls) == 2


@pytest.mark.parametrize("error_type", [CaptchaChallengeRequired, ParsingError])
def test_bootstrap_warning_names_failure_without_exposing_exception_text(
    monkeypatch, caplog, error_type
):
    caplog.set_level("DEBUG", logger="chat_downloader")
    dummy = _FallbackDummy()

    def fail(_url, **_kwargs):
        raise error_type("PRIVATE_SENTINEL")

    monkeypatch.setattr(dummy, "_session_get", fail)
    dummy._parse_video_data("IzopCEgh2G8")
    assert error_type.__name__ in caplog.text
    assert "PRIVATE_SENTINEL" not in caplog.text
    assert len(dummy.post_urls) == 2


def test_parse_video_data_does_not_fallback_for_clips(monkeypatch) -> None:
    from chat_downloader.sites.youtube import client_requests_initial

    dummy = _FallbackDummy()
    monkeypatch.setattr(
        client_requests_initial,
        "get_title_of_webpage",
        lambda _html: "https://www.youtube.com/clip/abc",
    )

    with pytest.raises(CaptchaChallengeRequired):
        dummy._parse_video_data("abc", video_type="clip")

    assert dummy.post_urls == []


def test_build_fallback_ytcfg_handles_non_dict_client() -> None:
    result = _build_fallback_ytcfg(
        context={"client": "not-a-dict"},
        player_response={},
        next_response={},
    )
    assert result["INNERTUBE_CONTEXT"] == {"client": "not-a-dict"}
    assert result["INNERTUBE_CLIENT_VERSION"] is None


def test_build_fallback_initial_data_keeps_submenus_without_primary_continuation() -> (
    None
):
    submenu = {
        "subMenuItems": [
            {
                "title": "Top chat",
                "continuation": {
                    "reloadContinuationData": {"continuation": "top-token"}
                },
            }
        ]
    }
    header = {
        "liveChatHeaderRenderer": {
            "viewSelector": {"sortFilterSubMenuRenderer": submenu},
        }
    }
    initial_data = _build_fallback_initial_data(
        {
            "continuationContents": {"liveChatContinuation": {"header": header}},
        }
    )

    assert initial_data["_chat_downloader_continuation_info"] == {
        "Top chat": "top-token",
    }


def test_build_fallback_initial_data_omits_empty_continuation_metadata() -> None:
    assert _build_fallback_initial_data({"contents": {}}) == {"contents": {}}


def test_extract_reload_continuation_ignores_malformed_entries() -> None:
    assert _extract_reload_continuation({"continuations": [None]}) is None


@pytest.mark.parametrize("profile", ["youtube_android", "youtube_ios"])
@pytest.mark.parametrize("view", ["top", "live"])
def test_mobile_replay_selector_reaches_poll_request(monkeypatch, profile, view):
    initial = _build_fallback_initial_data(_load_fixture("replay-next-mobile.json"))
    calls = []

    def post(_url, **kwargs):
        calls.append(kwargs["json"])
        return http_response(payload=response())

    with closing(YouTubeChatDownloader(request_profile=profile)) as site:
        monkeypatch.setattr(site, "_session_post", post)
        monkeypatch.setattr(
            site,
            "_get_initial_video_info",
            lambda *_: (
                video_info("was_live")
                | {"continuation_info": initial["_chat_downloader_continuation_info"]},
                {"INNERTUBE_API_KEY": "fixture"},
            ),
        )
        messages = list(
            site.get_chat_by_video_id("ch8nhMihz04", ChatRequest(chat_type=view))
        )
        assert [m["message_type"] for m in messages] == ["chat_ended"]
    assert calls[0]["continuation"] == f"fixture-mobile-{view}"


@pytest.mark.parametrize("missing", ["top", "live"])
def test_partial_mobile_selector_never_substitutes_primary_token(monkeypatch, missing):
    data = deepcopy(_load_fixture("replay-next-mobile.json"))
    options = data["engagementPanels"][0]["engagementPanelSectionListRenderer"][
        "header"
    ]["engagementPanelTitleHeaderRenderer"]["actionButtons"][0]["buttonRenderer"][
        "command"
    ]["elementsCommand"]["showActionSheetCommand"]["listOption"]
    options.pop(0 if missing == "top" else 1)
    initial = _build_fallback_initial_data(data)
    with closing(YouTubeChatDownloader()) as site:
        monkeypatch.setattr(
            site,
            "_get_initial_video_info",
            lambda *_: (
                {
                    "status": "was_live",
                    "continuation_info": initial["_chat_downloader_continuation_info"],
                },
                {"INNERTUBE_API_KEY": "fixture"},
            ),
        )
        with pytest.raises(NoContinuation):
            list(
                site.get_chat_by_video_id("ch8nhMihz04", ChatRequest(chat_type=missing))
            )


def test_malformed_mobile_filter_tokens_do_not_relabel_primary_as_live():
    data = _load_fixture("replay-next-mobile.json")

    def corrupt(value):
        if isinstance(value, dict):
            if "reloadLiveChatCommand" in value:
                value["reloadLiveChatCommand"] = {"continuation": {}}
            for child in value.values():
                corrupt(child)
        elif isinstance(value, list):
            for child in value:
                corrupt(child)

    corrupt(data)
    assert "_chat_downloader_continuation_info" not in _build_fallback_initial_data(
        data
    )
