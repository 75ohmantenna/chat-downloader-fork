# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
import logging
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from chat_downloader.errors import ParsingError
from chat_downloader.sites.twitch import discovery
from chat_downloader.sites.twitch.extractor import TwitchChatDownloader


def _page(kind, edges, more=False):
    connection = {"edges": edges, "pageInfo": {"hasNextPage": more}}
    data = (
        {"streams": connection}
        if kind == "streams"
        else {"user": {"id": "123", kind: connection}}
    )
    return [{"data": data}]


def _discover(kind, download, limit):
    if kind == "streams":
        return discovery.get_top_livestreams(download, limit=limit)
    return getattr(discovery, f"get_user_{kind}")(download, "streamer", limit=limit)


def _edge(node, cursor="cursor-1"):
    return {"cursor": cursor, "node": node}


def _video(number, restriction=None):
    return {
        "id": str(number),
        "animatedPreviewURL": f"anim-{number}",
        "game": {"name": f"Game {number}"},
        "lengthSeconds": number * 10,
        "owner": {"login": "streamer"},
        "previewThumbnailURL": f"thumb-{number}",
        "publishedAt": f"2024-01-0{number}T00:00:00Z",
        "title": f"Video {number}",
        "viewCount": number * 100,
        "resourceRestriction": restriction,
    }


def _mapped_fields(common, fields):
    return (
        {**common, **{source: value for source, _, value, _ in fields}},
        {**common, **{target: value for _, target, _, value in fields}},
    )


@pytest.mark.parametrize(
    ("kind", "node", "expected"),
    [
        (
            "clips",
            *_mapped_fields(
                {
                    "id": "1",
                    "slug": "clip-slug",
                    "title": "Example Clip",
                    "url": "https://clips.twitch.tv/clip-slug",
                    "language": "en",
                    "curator": {"name": "curator"},
                },
                [
                    (
                        "embedURL",
                        "embed_url",
                        "https://embed.example/clip-slug",
                        "https://embed.example/clip-slug",
                    ),
                    ("viewCount", "views", 42, 42),
                    (
                        "game",
                        "game",
                        {"displayName": "Example Game"},
                        {"display_name": "Example Game"},
                    ),
                    (
                        "broadcaster",
                        "broadcaster",
                        {"login": "streamer"},
                        {"name": "streamer"},
                    ),
                    (
                        "thumbnailURL",
                        "thumbnail_url",
                        "https://img.example/thumb.jpg",
                        "https://img.example/thumb.jpg",
                    ),
                    (
                        "createdAt",
                        "created_at",
                        "2024-01-01T00:00:00Z",
                        1704067200000000,
                    ),
                    ("durationSeconds", "duration", 18, 18),
                ],
            ),
        ),
        (
            "streams",
            *_mapped_fields(
                {
                    "id": "101",
                    "title": "Top Stream",
                    "type": "live",
                    "broadcaster": {"name": "one"},
                    "game": {"name": "game-one"},
                },
                [
                    ("viewersCount", "viewers", 1000, 1000),
                    (
                        "previewImageURL",
                        "preview_image_url",
                        "preview-101",
                        "preview-101",
                    ),
                ],
            ),
        ),
    ],
)
def test_discovery_remaps_fields(kind, node, expected):
    download = Mock(return_value=_page(kind, [_edge(node)]))
    if kind == "clips":
        result = list(discovery.get_user_clips(download, "streamer", limit=1))
        assert download.call_args.args[0][0]["operationName"] == "ClipsCards__User"
    else:
        result = list(discovery.get_top_livestreams(download, limit=1))
        assert download.call_args.args[0][0]["operationName"] == "BrowsePage_Popular"
    assert result == [expected]
    download.assert_called_once()


def test_stream_discovery_accounts_for_returned_edges_on_short_pages():
    first = [_edge({"id": "0"}, "next")]
    second = [_edge({"id": str(index)}, "") for index in range(1, 31)]
    download = Mock(
        side_effect=[_page("streams", first, True), _page("streams", second, True)]
    )
    result = list(discovery.get_top_livestreams(download, limit=31))
    assert [item["id"] for item in result] == [str(index) for index in range(31)]
    queries = [call.args[0][0]["variables"] for call in download.call_args_list]
    assert [query["limit"] for query in queries] == [30, 30]
    assert [query["cursor"] for query in queries] == ["", "next"]


@pytest.mark.parametrize("kind", ["clips", "videos", "streams"])
@pytest.mark.parametrize("cursors", [[None], [""], ["next", "next"], ["a", "b", "a"]])
def test_discovery_validates_required_cursor_before_emitting_page(kind, cursors):
    pages = []
    for index, cursor in enumerate(cursors):
        edge = {"node": {"id": str(index)}}
        if cursor is not None:
            edge["cursor"] = cursor
        pages.append(_page(kind, [edge], True))
    download = Mock(side_effect=pages)
    records = _discover(kind, download, 31)
    assert [next(records)["id"] for _ in cursors[:-1]] == [
        str(index) for index in range(len(cursors) - 1)
    ]
    with pytest.raises(ParsingError, match="pagination cursor"):
        next(records)
    assert download.call_count == len(cursors)


@pytest.mark.parametrize("more", [False, True])
def test_stream_discovery_empty_page_never_repeats_its_request(more):
    download = Mock(side_effect=[_page("streams", [], more)])
    if more:
        with pytest.raises(ParsingError, match="pagination cursor"):
            list(discovery.get_top_livestreams(download, limit=31))
    else:
        assert list(discovery.get_top_livestreams(download, limit=31)) == []
    download.assert_called_once()


@pytest.mark.parametrize("cursor", [None, "", "first"])
@pytest.mark.parametrize("more", [False, True])
def test_stream_discovery_limit_does_not_require_an_unused_continuation(cursor, more):
    final_edge = {"node": {"id": "two"}}
    if cursor is not None:
        final_edge["cursor"] = cursor
    download = Mock(
        side_effect=[
            _page("streams", [_edge({"id": "one"}, "first")], True),
            _page("streams", [final_edge], more),
        ]
    )
    assert list(discovery.get_top_livestreams(download, limit=2)) == [
        {"id": "one"},
        {"id": "two"},
    ]
    assert download.call_count == 2


@pytest.mark.parametrize("cursor", [None, "", "first"])
def test_stream_discovery_terminal_page_does_not_require_a_fresh_cursor(cursor):
    final_edge = {"node": {"id": "two"}}
    if cursor is not None:
        final_edge["cursor"] = cursor
    download = Mock(
        side_effect=[
            _page("streams", [_edge({"id": "one"}, "first")], True),
            _page("streams", [final_edge]),
        ]
    )
    assert list(discovery.get_top_livestreams(download, limit=31)) == [
        {"id": "one"},
        {"id": "two"},
    ]
    assert download.call_count == 2


def test_stream_discovery_missing_page_info_terminates():
    download = Mock(
        side_effect=[[{"data": {"streams": {"edges": [_edge({"id": "one"}, "next")]}}}]]
    )
    assert list(discovery.get_top_livestreams(download, limit=31)) == [{"id": "one"}]
    download.assert_called_once()


@pytest.mark.parametrize("kind", ["clips", "videos", "streams"])
def test_discovery_quota_counts_malformed_edges_and_empty_nodes(kind):
    download = Mock(
        side_effect=[
            _page(
                kind, ["not-a-dict", _edge(None), _edge(_video(7), "cursor-2")], True
            ),
            _page(kind, [_edge(_video(8, "restricted"), "")], True),
        ]
    )
    result = list(_discover(kind, download, 4))
    queries = [call.args[0][0]["variables"] for call in download.call_args_list]
    assert [query["limit"] for query in queries] == [4, 1]
    assert queries[1]["cursor"] == "cursor-2"
    assert [item.get("id") for item in result] == (
        ["7", "8"] if kind == "videos" else [None, "7", "8"]
    )
    if kind == "videos":
        assert "cursor" not in queries[0]
        assert result[1]["resource_restriction"] == "restricted"


@pytest.mark.parametrize("kind", ["clips", "videos", "streams"])
def test_discovery_preserves_server_overdelivery_without_another_page(kind):
    download = Mock(
        return_value=_page(kind, [_edge({"id": "one"}), _edge({"id": "two"}, "")], True)
    )
    assert list(_discover(kind, download, 1)) == [{"id": "one"}, {"id": "two"}]
    download.assert_called_once()
    assert download.call_args.args[0][0]["variables"]["limit"] == 1


def test_clip_discovery_uses_returned_cursor_beyond_first_hundred():
    first = [_edge({"id": str(index)}, "opaque-next") for index in range(100)]
    download = Mock(
        side_effect=[
            _page("clips", first, True),
            _page("clips", [_edge({"id": "100"})]),
        ]
    )
    result = list(discovery.get_user_clips(download, "streamer", limit=200))
    assert [item["id"] for item in result] == [str(index) for index in range(101)]
    queries = [call.args[0][0]["variables"] for call in download.call_args_list]
    assert queries[0]["cursor"] == "MA=="
    assert queries[1]["cursor"] == "opaque-next"
    assert [query["limit"] for query in queries] == [100, 100]


def test_clip_discovery_rejects_a_return_to_the_initial_cursor():
    download = Mock(return_value=_page("clips", [_edge({"id": "one"}, "MA==")], True))
    with pytest.raises(ParsingError, match="pagination cursor"):
        next(_discover("clips", download, 100))
    download.assert_called_once()


@pytest.mark.parametrize("more", [False, True])
def test_clip_discovery_empty_page_never_repeats_its_request(more):
    download = Mock(return_value=_page("clips", [], more))
    if more:
        with pytest.raises(ParsingError, match="pagination cursor"):
            list(discovery.get_user_clips(download, "streamer", limit=100))
    else:
        assert list(discovery.get_user_clips(download, "streamer")) == []
    download.assert_called_once()


def test_clip_limit_does_not_require_an_unused_continuation():
    download = Mock(return_value=_page("clips", [_edge({"id": "one"}, "")], True))
    assert list(discovery.get_user_clips(download, "streamer", limit=1)) == [
        {"id": "one"}
    ]
    download.assert_called_once()


@pytest.mark.parametrize("limit", [1, None])
@pytest.mark.parametrize("more", [False, True])
def test_video_discovery_empty_page_never_repeats_its_request(limit, more):
    download = Mock(side_effect=[_page("videos", [], more)])
    if more:
        with pytest.raises(ParsingError, match="pagination cursor"):
            list(discovery.get_user_videos(download, "streamer", limit=limit))
    else:
        assert list(discovery.get_user_videos(download, "streamer", limit=limit)) == []
    download.assert_called_once()


@pytest.mark.parametrize("cursor", ["", "first"])
@pytest.mark.parametrize("more", [False, True])
def test_video_discovery_limit_does_not_require_an_unused_continuation(cursor, more):
    download = Mock(
        side_effect=[
            _page("videos", [_edge({"id": "one"}, "first")], True),
            _page("videos", [_edge({"id": "two"}, cursor)], more),
        ]
    )
    assert list(discovery.get_user_videos(download, "streamer", limit=2)) == [
        {"id": "one"},
        {"id": "two"},
    ]
    assert download.call_count == 2


@pytest.mark.parametrize("cursor", ["", "first"])
def test_video_discovery_terminal_page_does_not_require_a_fresh_cursor(cursor):
    download = Mock(
        side_effect=[
            _page("videos", [_edge({"id": "one"}, "first")], True),
            _page("videos", [_edge({"id": "two"}, cursor)]),
        ]
    )
    assert list(discovery.get_user_videos(download, "streamer")) == [
        {"id": "one"},
        {"id": "two"},
    ]
    assert download.call_count == 2


@pytest.mark.parametrize(
    ("kind", "payload", "limit"),
    [
        ("clips", [], 0),
        ("clips", [], 5),
        ("videos", [], 0),
        ("videos", [], 5),
        ("videos", [{"data": {"user": {"id": "123", "videos": None}}}], 5),
        ("streams", [{"data": {"streams": {"edges": []}}}], 0),
        ("streams", [{"data": {"streams": {"edges": []}}}], 5),
    ],
)
def test_discovery_stops_for_zero_limit_or_empty_result(kind, payload, limit):
    discover = (
        discovery.get_top_livestreams
        if kind == "streams"
        else getattr(discovery, f"get_user_{kind}")
    )
    kwargs = {} if kind == "streams" else {"username": "streamer"}
    download = Mock(return_value=payload)
    assert list(discover(download, limit=limit, **kwargs)) == []
    assert download.call_count == (1 if limit else 0)
    if kind == "streams" and limit:
        assert download.call_args.args[0][0]["variables"]["limit"] == 5


def test_discovery_get_top_livestreams_logs_warning_when_streams_missing(caplog):
    download = Mock(return_value=[{"data": {"streams": None}}])
    with caplog.at_level(logging.WARNING, logger="chat_downloader"):
        assert list(discovery.get_top_livestreams(download, limit=5)) == []
    assert any(
        "Could not retrieve Twitch livestream data" in r.message for r in caplog.records
    )


_OPERATION_KINDS = {
    "BrowsePage_Popular": "streams",
    "FilterableVideoTower_Videos": "videos",
    "ClipsCards__User": "clips",
}


def _generate_urls(monkeypatch, limits, pages):
    """Run the public iterator on queued pages and record each request."""
    queues = {key: iter(queue) for key, queue in pages.items()}
    requests = []

    def post(_url, *, json, headers, **_kwargs):
        assert "Authorization" not in headers
        [operation] = json
        variables = operation["variables"]
        kind = _OPERATION_KINDS[operation["operationName"]]
        channel = variables.get("login") or variables.get("channelOwnerLogin")
        requests.append((kind, channel, variables["limit"], variables.get("cursor")))
        payload = next(queues[kind, channel])
        return Mock(status_code=200, text="", json=Mock(return_value=payload))

    with closing(TwitchChatDownloader()) as downloader:
        monkeypatch.setattr(downloader, "_session_post", post)
        urls = list(downloader.generate_urls(*limits))
    assert [key for key, queue in queues.items() if list(queue)] == []
    return urls, requests


def _streams(*logins):
    return _page("streams", [_edge({"broadcaster": {"login": x}}) for x in logins])


def _vods(*ids, more=False):
    return _page("videos", [_edge({"id": x}) for x in ids], more)


def _clips(*slugs, more=False):
    return _page(
        "clips", [_edge({"url": f"https://clips.twitch.tv/{x}"}) for x in slugs], more
    )


def test_url_generation_without_livestreams_sends_no_requests(monkeypatch):
    assert _generate_urls(monkeypatch, (0, 5, 7), {}) == ([], [])


def test_url_generation_rounds_targets_up_per_channel(monkeypatch):
    urls, requests = _generate_urls(
        monkeypatch,
        (2, 3, 4),
        {
            ("streams", None): [_streams("one", "two")],
            ("videos", "one"): [_vods("11", "12")],
            ("clips", "one"): [_clips("a", "b")],
            ("videos", "two"): [_vods("21", "22")],
            ("clips", "two"): [_clips("c", "d")],
        },
    )
    assert urls == [
        "https://www.twitch.tv/one",
        "https://www.twitch.tv/videos/11",
        "https://www.twitch.tv/videos/12",
        "https://clips.twitch.tv/a",
        "https://clips.twitch.tv/b",
        "https://www.twitch.tv/two",
        "https://www.twitch.tv/videos/21",
        "https://www.twitch.tv/videos/22",
        "https://clips.twitch.tv/c",
        "https://clips.twitch.tv/d",
    ]
    assert requests == [
        ("streams", None, 2, ""),
        ("videos", "one", 2, None),
        ("clips", "one", 2, "MA=="),
        ("videos", "two", 2, None),
        ("clips", "two", 2, "MA=="),
    ]


@pytest.mark.parametrize(
    ("vod_limit", "clip_limit"),
    [(0, 0), (0, 4), (3, 0)],
)
def test_url_generation_zero_sublimit_skips_its_requests(
    monkeypatch, vod_limit, clip_limit
):
    pages = {("streams", None): [_streams("one", "two")]}
    urls, expected = [], [("streams", None, 2, "")]
    for channel in ("one", "two"):
        urls.append(f"https://www.twitch.tv/{channel}")
        if vod_limit:
            pages["videos", channel] = [_vods(f"{channel}-vod")]
            urls.append(f"https://www.twitch.tv/videos/{channel}-vod")
            expected.append(("videos", channel, 2, None))
        if clip_limit:
            pages["clips", channel] = [_clips(channel)]
            urls.append(f"https://clips.twitch.tv/{channel}")
            expected.append(("clips", channel, 2, "MA=="))
    assert _generate_urls(monkeypatch, (2, vod_limit, clip_limit), pages) == (
        urls,
        expected,
    )


def test_url_generation_does_not_reallocate_unused_channel_limits(monkeypatch):
    urls, requests = _generate_urls(
        monkeypatch,
        (3, 5, 5),
        {
            # Twitch returns two of the three requested livestreams.
            ("streams", None): [_streams("one", "two")],
            ("videos", "one"): [_vods()],
            ("clips", "one"): [_clips("a")],
            # A short page that continues is followed within the same channel.
            ("videos", "two"): [_vods("21", more=True), _vods("22")],
            ("clips", "two"): [_clips("b", more=True), _clips("c")],
        },
    )
    assert urls == [
        "https://www.twitch.tv/one",
        "https://clips.twitch.tv/a",
        "https://www.twitch.tv/two",
        "https://www.twitch.tv/videos/21",
        "https://www.twitch.tv/videos/22",
        "https://clips.twitch.tv/b",
        "https://clips.twitch.tv/c",
    ]
    assert requests == [
        ("streams", None, 3, ""),
        ("videos", "one", 2, None),
        ("clips", "one", 2, "MA=="),
        ("videos", "two", 2, None),
        ("videos", "two", 1, "cursor-1"),
        ("clips", "two", 2, "MA=="),
        ("clips", "two", 1, "cursor-1"),
    ]


def test_url_generation_skips_unusable_records(monkeypatch):
    streams = _page(
        "streams",
        [
            _edge({"broadcaster": None}),
            _edge({"broadcaster": {"id": "1"}}),
            _edge({"broadcaster": {"login": "kept"}}),
        ],
    )
    urls, requests = _generate_urls(
        monkeypatch,
        (3, 6, 6),
        {
            ("streams", None): [streams],
            ("videos", "kept"): [
                _page("videos", [_edge({"title": "no ID"}), _edge({"id": "1"})])
            ],
            ("clips", "kept"): [
                _page("clips", [_edge({"url": None}), _edge({"url": "clip-url"})])
            ],
        },
    )
    assert urls == [
        "https://www.twitch.tv/kept",
        "https://www.twitch.tv/videos/1",
        "clip-url",
    ]
    assert requests == [
        ("streams", None, 3, ""),
        ("videos", "kept", 2, None),
        ("clips", "kept", 2, "MA=="),
    ]


def _null_id_vod_page():
    path = Path(__file__).parent / "fixtures/twitch/discovery_null_vod_id.json"
    return json.loads(path.read_text())["response"]


def test_video_discovery_keeps_a_record_with_a_null_id():
    download = Mock(return_value=_null_id_vod_page())
    assert list(discovery.get_user_videos(download, "streamer", limit=1)) == [
        {"id": None, "duration": 60, "title": "VOD without an ID", "views": 5}
    ]
    download.assert_called_once()


def test_video_discovery_converts_non_null_ids_to_strings():
    download = Mock(return_value=_vods(12, "0042", "None", ""))
    assert list(discovery.get_user_videos(download, "streamer", limit=4)) == [
        {"id": "12"},
        {"id": "0042"},
        {"id": "None"},
        {"id": ""},
    ]


def test_url_generation_skips_a_null_vod_id_and_continues(monkeypatch):
    urls, requests = _generate_urls(
        monkeypatch,
        (1, 3, 1),
        {
            ("streams", None): [_streams("one")],
            ("videos", "one"): [_null_id_vod_page(), _vods(12, "0042")],
            ("clips", "one"): [_clips("a")],
        },
    )
    assert urls == [
        "https://www.twitch.tv/one",
        "https://www.twitch.tv/videos/12",
        "https://www.twitch.tv/videos/0042",
        "https://clips.twitch.tv/a",
    ]
    assert requests == [
        ("streams", None, 1, ""),
        ("videos", "one", 3, None),
        ("videos", "one", 2, "after-null"),
        ("clips", "one", 1, "MA=="),
    ]


def test_url_generation_does_not_replace_a_null_vod_id_at_the_limit(monkeypatch):
    urls, requests = _generate_urls(
        monkeypatch,
        (1, 1, 1),
        {
            ("streams", None): [_streams("one")],
            ("videos", "one"): [_null_id_vod_page()],
            ("clips", "one"): [_clips("a")],
        },
    )
    assert urls == ["https://www.twitch.tv/one", "https://clips.twitch.tv/a"]
    assert requests == [
        ("streams", None, 1, ""),
        ("videos", "one", 1, None),
        ("clips", "one", 1, "MA=="),
    ]


def test_url_generation_skips_empty_but_not_other_string_vod_ids(monkeypatch):
    urls, requests = _generate_urls(
        monkeypatch,
        (1, 2, 0),
        {
            ("streams", None): [_streams("one")],
            ("videos", "one"): [_vods("", "None")],
        },
    )
    assert urls == ["https://www.twitch.tv/one", "https://www.twitch.tv/videos/None"]
    assert requests == [("streams", None, 1, ""), ("videos", "one", 2, None)]
