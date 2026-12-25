# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chat_downloader.errors import (
    ChatDownloaderError,
    InvalidParameter,
    NoVideos,
    ParsingError,
    UserNotFound,
    VideoNotFound,
)
from chat_downloader.models import ChatRequest
from chat_downloader.sites.youtube import discovery, discovery_playlists, helpers
from chat_downloader.sites.youtube.chat_users_router import YouTubeChatUsersRouterMixin
from chat_downloader.sites.youtube.discovery import YouTubeDiscoveryMixin
from chat_downloader.sites.youtube.discovery_playlists import (
    YouTubePlaylistDiscoveryMixin,
)
from tests.youtube_third_helpers import http_response, returns, wrap

PLAYLIST = "https://www.youtube.com/playlist?list=PL123"


def _browse(tabs):
    return wrap("contents.twoColumnBrowseResultsRenderer.tabs", tabs)


def _tab(content, title="Videos", selected=True):
    return {"tabRenderer": {"selected": selected, "title": title, "content": content}}


def _rich_video(video_id):
    return wrap("richItemRenderer.content.videoRenderer.videoId", video_id)


def _continuation(token):
    return wrap(
        "continuationItemRenderer.continuationEndpoint.continuationCommand.token", token
    )


def _shelf(url):
    return wrap("shelfRenderer.endpoint.commandMetadata.webCommandMetadata.url", url)


def _section(items):
    return wrap(
        "sectionListRenderer.contents", [wrap("itemSectionRenderer.contents", items)]
    )


def _rich_section(content):
    return wrap(
        "richGridRenderer.contents", [wrap("richSectionRenderer.content", content)]
    )


def _append(items, key="onResponseReceivedActions"):
    return {key: [wrap("appendContinuationItemsAction.continuationItems", items)]}


def _playlist_response(token):
    return {
        **_append([]),
        **wrap(
            "continuationContents.playlistVideoListContinuation.contents",
            [_continuation(token)],
        ),
    }


def _patch_browse(monkeypatch, tabs, *, ytcfg=None):
    returns(
        monkeypatch,
        "discovery._get_initial_info",
        (_browse(tabs), {"INNERTUBE_API_KEY": "key"} if ytcfg is None else ytcfg, {}),
    )


def _patch_playlist(monkeypatch, items, *, parse=False):
    returns(
        monkeypatch,
        "discovery_playlists._get_playlist_initial_items",
        items,
    )
    config = {"INNERTUBE_API_KEY": "key", "VISITOR_DATA": "visitor"}
    returns(monkeypatch, "discovery_playlists._get_initial_info", ({}, config, {}))
    if parse:
        monkeypatch.setattr(
            discovery_playlists, "_parse_video", lambda v: {"video_id": v["videoId"]}
        )


@pytest.fixture(autouse=True)
def _disable_browse_cookie_auth(monkeypatch):
    returns(monkeypatch, "client_context._generate_sapisidhash_header", None)


class _Discovery(YouTubeDiscoveryMixin):
    _session_get = object()
    _session_post = object()


class _Playlist(YouTubePlaylistDiscoveryMixin):
    _session_get = object()
    _session_post = object()


@pytest.mark.parametrize(
    ("selector", "kind"),
    [
        ("channel/", "channel_id"),
        ("user/", "user_id"),
        ("c/", "custom_username"),
        (None, "custom_username"),
        ("@/", "handle"),
        ("unsupported/", None),
    ],
)
def test_user_router_dispatch(selector, kind):
    router = YouTubeChatUsersRouterMixin()
    request = ChatRequest(url="https://www.youtube.com/@example/live")
    match = SimpleNamespace(group=lambda name: "abc" if name == "id" else selector)
    if kind is None:
        with pytest.raises(ValueError, match="Invalid user_type"):
            router._get_chat_by_user(match, request)
    else:
        handler = Mock(return_value=(kind, "abc", request))
        setattr(router, f"get_chat_by_{kind}", handler)
        assert router._get_chat_by_user(match, request) == (kind, "abc", request)
        handler.assert_called_once_with("abc", request)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({}, "No user type specified"),
        ({"channel_id": "abc", "video_type": "unknown"}, "Invalid argument"),
        *[
            ({"channel_id": "abc", "video_type": v}, "non-empty string")
            for v in ("", None, 123)
        ],
        ({"handle": "@"}, "Invalid YouTube handle"),
    ],
)
def test_invalid_discovery_selectors(kwargs, match):
    with pytest.raises(InvalidParameter, match=match):
        list(YouTubeDiscoveryMixin.get_user_videos(object(), **kwargs))


@pytest.mark.parametrize(
    "params", [None, {"url": "https://www.youtube.com/channel/abc"}]
)
def test_discovery_requests_pages_with_typed_params(monkeypatch, params):
    fetch = Mock(return_value=(_browse([_tab({})]), {"INNERTUBE_API_KEY": "key"}, {}))
    monkeypatch.setattr(discovery, "_get_initial_info", fetch)
    assert list(_Discovery().get_user_videos(channel_id="abc", params=params)) == []
    assert fetch.call_args.args[2] == ChatRequest(**(params or {}))


def test_discovery_rejects_unknown_params():
    videos = _Discovery().get_user_videos(channel_id="abc", params={"unknown": 1})
    with pytest.raises(TypeError, match="unknown keyword"):
        list(videos)


@pytest.mark.parametrize(
    ("tabs", "error", "match"),
    [
        ([], UserNotFound, "Unable to find user"),
        ([_tab({}, "Streams")], NoVideos, "has no videos of the requested type"),
    ],
)
def test_missing_requested_tab(monkeypatch, caplog, tabs, error, match):
    _patch_browse(monkeypatch, tabs, ytcfg={})
    with caplog.at_level("DEBUG"), pytest.raises(error, match=match):
        list(_Discovery().get_user_videos(channel_id="abc"))
    mismatch = 'YouTube tab title "streams" does not match "videos".'
    assert (mismatch in caplog.messages) is (error is NoVideos)


def test_tab_selection_skips_malformed_entries():
    content = wrap("richGridRenderer.contents", [])
    assert (
        discovery._select_videos_tab(
            _browse(["malformed", None, _tab(content)]), "channel", "videos"
        )
        == content
    )


@pytest.mark.parametrize("playlist", [False, True])
@pytest.mark.parametrize(
    ("prefix", "video_id"),
    [
        (
            [wrap("continuationItemRenderer.continuationEndpoint", {})],
            "after-empty-token",
        ),
        (["malformed", None, {"unknownRenderer": {}}], "after-unknown"),
    ],
)
def test_item_processing_skips_invalid_entries(monkeypatch, playlist, prefix, video_id):
    module = discovery_playlists if playlist else discovery
    monkeypatch.setattr(module, "_parse_video", lambda v: {"video_id": v["videoId"]})
    process = module._extract_playlist_items if playlist else module._process_page_items
    item = (
        wrap("playlistVideoRenderer.videoId", video_id)
        if playlist
        else _rich_video(video_id)
    )
    assert process([*prefix, item]) == ([{"video_id": video_id}], None)


def test_no_selected_tab_content(monkeypatch):
    _patch_browse(
        monkeypatch,
        [
            _tab(wrap("richGridRenderer.contents", []), title, False)
            for title in ("Videos", "Shorts")
        ],
    )
    assert list(_Discovery().get_user_videos(channel_id="abc")) == []


def test_initial_page_and_continuation(monkeypatch):
    request = ChatRequest(url="https://www.youtube.com/channel/abc/videos")
    _patch_browse(
        monkeypatch,
        [
            _tab(
                wrap(
                    "richGridRenderer.contents",
                    [
                        _rich_video("one"),
                        wrap(
                            "richItemRenderer.content.lockupViewModel.contentId",
                            "lockup-one",
                        ),
                        _continuation("cont-1"),
                    ],
                )
            )
        ],
        ytcfg={"INNERTUBE_API_KEY": "key", "VISITOR_DATA": "visitor"},
    )
    fetch = Mock(return_value=_append([_rich_video("two")]))
    monkeypatch.setattr(helpers, "_get_continuation_info", fetch)
    monkeypatch.setattr(
        discovery,
        "_parse_video",
        lambda v: {"video_id": v.get("videoId") or v["lockupViewModel"]["contentId"]},
    )
    assert list(_Discovery().get_user_videos(channel_id="abc", params=request)) == [
        {"video_id": v} for v in ("one", "lockup-one", "two")
    ]
    assert fetch.call_args.args[2] is request
    assert fetch.call_args.kwargs["json"]["continuation"] == "cont-1"


@pytest.mark.parametrize("unusable_items", [[], [{"unrelatedRenderer": {}}]])
def test_playlist_follows_continuation_only_response(monkeypatch, unusable_items):
    request = ChatRequest(url=PLAYLIST)
    _patch_playlist(
        monkeypatch,
        [wrap("playlistVideoRenderer.videoId", "one"), _continuation("cont-1")],
        parse=True,
    )
    calls = []
    responses = iter(
        [
            {
                **_playlist_response("cont-2"),
                "onResponseReceivedActions": [
                    wrap(
                        "reloadContinuationItemsCommand.continuationItems",
                        unusable_items,
                    )
                ],
            },
            _append(
                [wrap("playlistVideoRenderer.videoId", "two")],
                "onResponseReceivedEndpoints",
            ),
        ]
    )

    def fetch(_url, _post, params, **kwargs):
        calls.append((params, kwargs["json"]["continuation"]))
        return next(responses)

    monkeypatch.setattr(helpers, "_get_continuation_info", fetch)
    assert list(_Playlist().get_playlist_items(PLAYLIST, request)) == [
        {"video_id": "one"},
        {"video_id": "two"},
    ]
    assert calls == [(request, "cont-1"), (request, "cont-2")]


@pytest.mark.parametrize(
    ("content", "playlist_id", "video_id"),
    [
        (_section([_shelf("/playlist?list=PL123")]), "PL123", "abc123"),
        (_rich_section(_shelf("/playlist?list=PL999")), "PL999", "xyz789"),
    ],
)
def test_testing_items_finds_playlists(monkeypatch, content, playlist_id, video_id):
    owner = _Discovery()
    owner.get_playlist_items = Mock(return_value=[{"video_id": video_id}])
    _patch_browse(monkeypatch, [_tab(content)], ytcfg={})
    assert list(owner._get_testing_items()) == [{"video_id": video_id}]
    owner.get_playlist_items.assert_called_once_with(
        f"https://www.youtube.com/playlist?list={playlist_id}"
    )


def test_testing_items_deduplicates_direct_videos(monkeypatch):
    owner = _Discovery()
    owner.get_playlist_items = Mock(side_effect=AssertionError("unexpected playlist"))
    content = _rich_section(
        wrap(
            "richShelfRenderer.contents",
            [_rich_video(v) for v in ("one", "two", "one")],
        )
    )
    _patch_browse(monkeypatch, [_tab(content)], ytcfg={})
    assert list(owner._get_testing_items()) == [
        {"video_id": "one"},
        {"video_id": "two"},
    ]


def test_rendered_content():
    assert discovery_playlists._get_playlist_initial_items(
        _browse([_tab(_section([{"target": "value"}]))])
    ) == [{"target": "value"}]


@pytest.mark.parametrize("params", [{"url": PLAYLIST}, None])
def test_playlist_stops_on_empty_continuation(monkeypatch, params):
    _patch_playlist(
        monkeypatch,
        [wrap("playlistVideoRenderer.videoId", "one"), _continuation("cont-1")],
        parse=True,
    )
    fetch = Mock(return_value=_append([]))
    monkeypatch.setattr(helpers, "_get_continuation_info", fetch)
    assert list(_Playlist().get_playlist_items(PLAYLIST, params)) == [
        {"video_id": "one"}
    ]
    assert isinstance(fetch.call_args.args[2], ChatRequest)
    assert fetch.call_count == 1
    assert fetch.call_args.kwargs["json"]["continuation"] == "cont-1"


@pytest.mark.parametrize("repeat", [False, True])
def test_playlist_without_items_or_repeated_token(monkeypatch, repeat):
    _patch_playlist(monkeypatch, [_continuation("loop")] if repeat else [])
    returns(monkeypatch, "helpers._get_continuation_info", _playlist_response("loop"))
    params = {"url": PLAYLIST} if repeat else None
    assert list(_Playlist().get_playlist_items(PLAYLIST, params)) == []


@pytest.mark.parametrize(
    ("selector", "value", "route"),
    [
        ("user_id", "user123", "user/user123"),
        ("custom_username", "creator", "c/creator"),
        ("handle", "name", "@name"),
        ("handle", "@name", "@name"),
    ],
)
def test_non_channel_selectors(monkeypatch, selector, value, route):
    fetch = Mock(
        return_value=(
            _browse(
                [
                    {"tabRenderer": {"selected": False, "title": "Home"}},
                    _tab(wrap("richGridRenderer.contents", [])),
                ]
            ),
            {"INNERTUBE_API_KEY": "key"},
            {},
        )
    )
    monkeypatch.setattr(discovery, "_get_initial_info", fetch)
    assert list(_Discovery().get_user_videos(**{selector: value})) == []
    assert fetch.call_args.args[0] == f"https://www.youtube.com/{route}/videos"


def test_discovery_breaks_continuation_loop(monkeypatch):
    fetch = Mock(side_effect=[_playlist_response("loop-token")])
    monkeypatch.setattr(helpers, "_get_continuation_info", fetch)
    _patch_browse(
        monkeypatch,
        [_tab(wrap("richGridRenderer.contents", [_continuation("loop-token")]))],
    )
    assert list(_Discovery().get_user_videos(channel_id="abc")) == []
    assert fetch.call_count == 1


def test_generate_watch_urls():
    owner = _Discovery()
    owner._get_testing_items = Mock(
        return_value=[{"video_id": "abc123"}, {"video_id": "def456"}]
    )
    assert list(owner.generate_urls()) == [
        f"https://www.youtube.com/watch?v={v}" for v in ("abc123", "def456")
    ]


def _serve_testing_pages(monkeypatch, site, content, playlists):
    """Serve the live page and its playlists as HTML, with 404 for other URLs."""
    pages = {discovery._LIVE_PLAYLIST_URL: _browse([_tab(content)])}
    for playlist_id, items in playlists.items():
        pages[f"https://www.youtube.com/playlist?list={playlist_id}"] = _browse(
            [_tab(_section([wrap("playlistVideoListRenderer.contents", items)]))]
        )

    def get(url, **_kwargs):
        if url not in pages:
            return http_response(404)
        return http_response(
            text='<script>ytcfg.set({"INNERTUBE_API_KEY": "key"});</script>'
            f'<script id="yt-initial-data">{json.dumps(pages[url])}</script>'
        )

    monkeypatch.setattr(site, "_session_get", get)


@pytest.mark.parametrize(
    "bad_id",
    [{}, {"videoId": None}, {"videoId": ""}, {"videoId": 123}, {"videoId": ["x"]}],
)
def test_generate_urls_skips_playlist_items_without_a_usable_id(monkeypatch, bad_id):
    from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader

    bad = {"playlistVideoRenderer": {"title": {"simpleText": "No ID"}, **bad_id}}
    good = [wrap("playlistVideoRenderer.videoId", v) for v in ("three", "one")]
    content = _section(
        [
            *(wrap("videoRenderer.videoId", v) for v in ("one", "two", "one")),
            _shelf("/playlist?list=PL1"),
            _shelf("/playlist?list=PL2"),
        ]
    )
    with closing(YouTubeChatDownloader()) as site:
        _serve_testing_pages(
            monkeypatch, site, content, {"PL1": [bad, *good], "PL2": good}
        )
        listed = list(
            site.get_playlist_items("https://www.youtube.com/playlist?list=PL1")
        )
        urls = list(site.generate_urls())

    # The listing API keeps the item that URL generation cannot use.
    assert [item["title"] for item in listed if "title" in item] == ["No ID"]
    assert [item["video_id"] for item in listed[1:]] == ["three", "one"]
    # Page videos appear once. Playlist entries can repeat them and each other.
    assert urls == [
        f"https://www.youtube.com/watch?v={v}"
        for v in ("one", "two", "three", "one", "three", "one")
    ]


def test_generate_urls_still_raises_playlist_errors(monkeypatch):
    from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader

    content = _section(
        [wrap("videoRenderer.videoId", "one"), _shelf("/playlist?list=PLgone")]
    )
    with closing(YouTubeChatDownloader()) as site:
        _serve_testing_pages(monkeypatch, site, content, {})
        urls = site.generate_urls()
        assert next(urls) == "https://www.youtube.com/watch?v=one"
        with pytest.raises(VideoNotFound):
            next(urls)


def test_continuation_view_models():
    item = wrap(
        "continuationItemViewModel.continuationCommand.innertubeCommand."
        "continuationCommand.token",
        "view-model-token",
    )
    for process in (
        discovery._process_page_items,
        discovery_playlists._extract_playlist_items,
    ):
        assert process([item]) == ([], "view-model-token")
    assert helpers._extract_browse_continuation_token_from_item("malformed") is None


def test_discovery_composed_on_downloader(monkeypatch):
    from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader

    _patch_browse(
        monkeypatch,
        [_tab(wrap("richGridRenderer.contents", [_rich_video("assembled")]))],
    )
    monkeypatch.setattr(discovery, "_parse_video", lambda v: {"video_id": v["videoId"]})
    assert list(
        object.__new__(YouTubeChatDownloader).get_user_videos(channel_id="channel-id")
    ) == [{"video_id": "assembled"}]


def test_recursion_past_nonmatching_entries():
    content = {
        **_shelf("/watch?v=not-playlist"),
        "nested": [
            wrap("videoRenderer.videoId", ""),
            _shelf("/playlist?list=PL123"),
            wrap("videoRenderer.videoId", "abc123"),
        ],
    }
    assert list(discovery._iter_playlist_urls(content)) == [PLAYLIST]
    assert list(discovery._iter_video_ids(content)) == ["abc123"]


def test_playlist_keeps_items_and_token_of_preferred_append(monkeypatch):
    _patch_playlist(monkeypatch, [_continuation("first")], parse=True)
    fetch = Mock(
        side_effect=[
            {
                "onResponseReceivedActions": [
                    wrap(
                        "reloadContinuationItemsCommand.continuationItems",
                        [wrap("playlistVideoRenderer.videoId", "reloaded")],
                    ),
                    wrap("appendContinuationItemsAction.continuationItems", [{}]),
                    wrap(
                        "appendContinuationItemsAction.continuationItems",
                        [wrap("playlistVideoRenderer.videoId", "preferred")],
                    ),
                ],
                **_append(
                    [
                        wrap("playlistVideoRenderer.videoId", "unrelated"),
                        _continuation("skip"),
                    ],
                    "onResponseReceivedEndpoints",
                ),
                **wrap(
                    "continuationContents.playlistVideoListContinuation.contents",
                    [_continuation("legacy")],
                ),
            }
        ]
    )
    monkeypatch.setattr(helpers, "_get_continuation_info", fetch)
    assert list(_Playlist().get_playlist_items(PLAYLIST)) == [{"video_id": "preferred"}]
    assert fetch.call_count == 1


def _listing(monkeypatch, playlist, config, *, video_ids=(), continuation=None):
    from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader

    if playlist:
        items = [wrap("playlistVideoRenderer.videoId", v) for v in video_ids]
        container = "playlistVideoListRenderer.contents"
    else:
        items = [_rich_video(v) for v in video_ids]
        container = "richGridRenderer.contents"
    if continuation:
        items.append(_continuation(continuation))
    page = _browse([_tab(wrap(container, items))])
    fetch = Mock(return_value=(page, config, {}))
    downloader = object.__new__(YouTubeChatDownloader)
    if playlist:
        monkeypatch.setattr(discovery_playlists, "_get_initial_info", fetch)
        return downloader.get_playlist_items(PLAYLIST)
    monkeypatch.setattr(discovery, "_get_initial_info", fetch)
    return downloader.get_user_videos(channel_id="abc")


@pytest.mark.parametrize("playlist", [False, True])
def test_browse_requires_key_even_without_a_continuation(monkeypatch, playlist):
    module, name = (
        (discovery_playlists, "_get_playlist_initial_items")
        if playlist
        else (discovery, "_process_page_items")
    )
    parse = Mock(wraps=getattr(module, name))
    monkeypatch.setattr(module, name, parse)
    listing = _listing(monkeypatch, playlist, {}, video_ids=("one",))
    with pytest.raises(ParsingError, match="INNERTUBE_API_KEY"):
        next(listing)
    parse.assert_not_called()


@pytest.mark.parametrize("playlist", [False, True])
def test_closing_after_initial_videos_skips_browse_post(monkeypatch, playlist):
    post = Mock(return_value={})
    monkeypatch.setattr(helpers, "_get_continuation_info", post)
    listing = _listing(
        monkeypatch,
        playlist,
        {"INNERTUBE_API_KEY": "key"},
        video_ids=("one", "two"),
        continuation="next",
    )
    assert next(listing)["video_id"] == "one"
    assert next(listing)["video_id"] == "two"
    listing.close()
    post.assert_not_called()


@pytest.mark.parametrize("playlist", [False, True])
def test_browse_refreshes_visitor_in_next_request(monkeypatch, playlist):
    client = {"visitorData": "visitor-1"}
    config = {"INNERTUBE_API_KEY": "key", "INNERTUBE_CONTEXT": {"client": client}}
    listing = _listing(monkeypatch, playlist, config, continuation="first")
    calls = []
    pages = iter(
        [
            {
                "responseContext": {"visitorData": "visitor-2"},
                **_append([_continuation("second")]),
            },
            {},
        ]
    )

    def fetch(url, *_args, **kwargs):
        assert url == "https://www.youtube.com/youtubei/v1/browse?key=key"
        body = kwargs["json"]
        calls.append(
            (
                body["continuation"],
                body["context"]["client"]["visitorData"],
                kwargs["headers"]["x-goog-visitor-id"],
            )
        )
        return next(pages)

    monkeypatch.setattr(helpers, "_get_continuation_info", fetch)
    assert list(listing) == []
    assert config["INNERTUBE_CONTEXT"]["client"] == {"visitorData": "visitor-1"}
    assert calls == [
        ("first", "visitor-1", "visitor-1"),
        ("second", "visitor-2", "visitor-2"),
    ]


@pytest.mark.parametrize("playlist", [False, True])
@pytest.mark.parametrize("case_number", [0, 1, 2, 3])
def test_terminal_browse_failures_surface_after_initial_items(
    monkeypatch, make_fake_http_response, playlist, case_number
):
    fixture = Path(__file__).parent / (
        "fixtures/youtube/continuations/failure-responses-synthetic.json"
    )
    case = json.loads(fixture.read_text(encoding="utf-8"))["responses"][case_number]
    if playlist:
        _patch_playlist(
            monkeypatch,
            [wrap("playlistVideoRenderer.videoId", "one"), _continuation("next")],
            parse=True,
        )
        downloader = _Playlist()
    else:
        _patch_browse(
            monkeypatch,
            [
                _tab(
                    wrap(
                        "richGridRenderer.contents",
                        [_rich_video("one"), _continuation("next")],
                    )
                )
            ],
        )
        monkeypatch.setattr(
            discovery, "_parse_video", lambda value: {"video_id": value["videoId"]}
        )
        downloader = _Discovery()
    post = Mock(return_value=make_fake_http_response(case["status"], case["body"]))
    downloader._session_post = post
    request = ChatRequest(max_attempts=3, retry_timeout=0)
    items = (
        downloader.get_playlist_items(PLAYLIST, request)
        if playlist
        else downloader.get_user_videos(channel_id="example", params=request)
    )
    assert next(items) == {"video_id": "one"}
    with pytest.raises(ChatDownloaderError, match="YouTube browse"):
        next(items)
    assert post.call_count == 1


@pytest.mark.parametrize("error", [None, [], "denied"])
def test_malformed_browse_error_is_not_silent_end_of_results(
    monkeypatch, make_fake_http_response, error
):
    _patch_playlist(monkeypatch, [_continuation("next")])
    downloader = _Playlist()
    downloader._session_post = Mock(
        return_value=make_fake_http_response(200, {"error": error})
    )
    with pytest.raises(ChatDownloaderError, match="contains an API error"):
        list(downloader.get_playlist_items(PLAYLIST, ChatRequest(max_attempts=3)))


def test_valid_empty_browse_response_still_ends_normally(
    monkeypatch, make_fake_http_response
):
    _patch_playlist(
        monkeypatch,
        [wrap("playlistVideoRenderer.videoId", "one"), _continuation("next")],
        parse=True,
    )
    downloader = _Playlist()
    post = Mock(return_value=make_fake_http_response(200, {}))
    downloader._session_post = post
    assert list(downloader.get_playlist_items(PLAYLIST, ChatRequest())) == [
        {"video_id": "one"}
    ]
    assert post.call_count == 1


@pytest.mark.parametrize("kind", ["channel", "playlist"])
@pytest.mark.parametrize("has_videos", [False, True])
def test_discovery_limits_pagination(monkeypatch, kind, has_videos):
    monkeypatch.setattr(helpers, "_MAX_BROWSE_CONTINUATION_PAGES", 4)
    monkeypatch.setattr(helpers, "_MAX_EMPTY_BROWSE_PAGES", 2)
    initial = [_continuation("initial")]
    if kind == "channel":
        _patch_browse(monkeypatch, [_tab(wrap("richGridRenderer.contents", initial))])
        listing = _Discovery().get_user_videos(channel_id="abc")
        video = _rich_video("video")
    else:
        _patch_playlist(monkeypatch, initial, parse=True)
        listing = _Playlist().get_playlist_items(PLAYLIST)
        video = {"playlistVideoRenderer": {"videoId": "video"}}

    def fetch(*_args, **_kwargs):
        return _append(
            [*([video] if has_videos else []), _continuation(str(post.call_count))]
        )

    post = Mock(side_effect=fetch)
    monkeypatch.setattr(helpers, "_get_continuation_info", post)
    videos = list(listing)
    assert [item["video_id"] for item in videos] == (
        ["video"] * 4 if has_videos else []
    )
    assert post.call_count == (4 if has_videos else 2)
