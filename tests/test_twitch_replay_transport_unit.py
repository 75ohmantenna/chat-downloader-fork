# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from chat_downloader.errors import ParsingError
from chat_downloader.sites.twitch.graphql_client import (
    _download_gql,
    _PersistedQueryUnavailable,
)
from chat_downloader.sites.twitch.replay_transport import get_chat_messages_by_vod_id
from chat_downloader.utils.timed_generator import TimedGenerator


def _video_payload(comments, **metadata):
    return [{"data": {"video": {"comments": comments, **metadata}}}]


def _replay(download, *, cursor=None, offset=0, session_post=None):
    return get_chat_messages_by_vod_id(
        session_post=session_post,
        download_gql_func=download,
        vod_id="123",
        cursor=cursor,
        content_offset_seconds=offset,
    )


@pytest.mark.parametrize(
    ("mobile", "cursor", "offset", "variables", "edges", "metadata", "has_next"),
    [
        (False, "cursor-1", 99, {"cursor": "cursor-1"}, [], {"id": "vod"}, None),
        (False, None, None, {"contentOffsetSeconds": 0}, [1], {}, None),
        (True, None, -1, {"contentOffsetSeconds": 0}, [], {}, False),
        (
            True,
            "legacy-cursor",
            4.5,
            {"after": "legacy-cursor"},
            [{"cursor": "mobile-cursor", "node": {}}],
            {},
            True,
        ),
        (
            True,
            None,
            4.9,
            {"contentOffsetSeconds": 4},
            [{"cursor": "", "node": {}}],
            {},
            False,
        ),
        (True, None, 0, {"contentOffsetSeconds": 0}, [], {}, False),
    ],
    ids=[
        "cursor-precedes-offset",
        "missing-offset-defaults-to-zero",
        "negative-resume-seek-mobile",
        "continuing-cursor",
        "empty-cursor-terminal",
        "empty-edges-terminal",
    ],
)
def test_replay_request_position(
    mobile, cursor, offset, variables, edges, metadata, has_next
) -> None:
    expected = {"edges": edges}
    if not mobile and (cursor or edges):
        expected["pageInfo"] = {"hasNextPage": False}
    replies = [_video_payload(expected, **metadata)]
    if mobile:
        replies.insert(0, _PersistedQueryUnavailable("rotated"))
    download = Mock(side_effect=replies)
    comments, info = _replay(download, cursor=cursor, offset=offset)
    assert download.call_count == (2 if mobile else 1)
    assert download.call_args.args[0] == [
        {
            "operationName": (
                "VideoCommentsQuery" if mobile else "VideoCommentsByOffsetOrCursor"
            ),
            "variables": {"vodId" if mobile else "videoID": "123", **variables},
        }
    ]
    if mobile:
        assert comments == {"edges": edges, "pageInfo": {"hasNextPage": has_next}}
    else:
        assert comments == expected
        assert info == {"comments": expected, **metadata}


@pytest.mark.parametrize("mobile", [False, True])
@pytest.mark.parametrize(
    "payload",
    [
        [],
        [{}],
        [{"data": {}}],
        [{"data": {"video": None}}],
        _video_payload(None),
        _video_payload({}),
        _video_payload({"edges": None}),
        _video_payload({"edges": {}}),
    ],
)
def test_replay_rejects_missing_or_malformed_initial_page(payload, mobile):
    responses = (
        [_PersistedQueryUnavailable("rotated"), payload] if mobile else [payload]
    )
    with pytest.raises(ParsingError):
        _replay(Mock(side_effect=responses), offset=1.5)


@pytest.mark.parametrize("mobile", [False, True])
@pytest.mark.parametrize("cursor", [None, "next-page"])
def test_malformed_response_envelopes_use_replay_error_policy(mobile, cursor):
    fixture = Path(__file__).parent / "fixtures/twitch/replay_malformed_envelopes.json"
    for payload in json.loads(fixture.read_text())["responses"]:
        download = Mock(return_value=payload)
        if mobile:
            download.side_effect = [_PersistedQueryUnavailable("rotated"), payload]
        with pytest.raises(ParsingError, match="video disappeared"):
            _replay(download, cursor=cursor)


def test_replay_fallback_composes_persisted_and_full_document_requests() -> None:
    edges = [{"cursor": "mobile-cursor", "node": {}}]
    payloads = [
        [{"errors": [{"message": "PersistedQueryNotFound"}]}],
        [{"errors": [{"message": "Persisted query not found"}]}],
        _video_payload({"edges": edges}),
    ]
    session_post = Mock(
        side_effect=[
            Mock(status_code=200, text="", json=Mock(return_value=p)) for p in payloads
        ],
    )
    comments, _info = _replay(
        partial(_download_gql, session_post),
        session_post=session_post,
        cursor="legacy-cursor",
        offset=4.5,
    )
    requests = [call.kwargs["json"][0] for call in session_post.call_args_list]
    assert [request["operationName"] for request in requests] == [
        "VideoCommentsByOffsetOrCursor",
        "VideoCommentsQuery",
        "VideoCommentsQuery",
    ]
    assert ["extensions" in request for request in requests] == [True, True, False]
    assert requests[2]["variables"] == {"vodId": "123", "after": "legacy-cursor"}
    assert comments == {"edges": edges, "pageInfo": {"hasNextPage": True}}


@pytest.mark.parametrize("blocked_request", [1, 2], ids=["primary", "mobile"])
def test_timed_replay_does_not_start_fallback_after_close(blocked_request):
    entered = Event()
    release = Event()
    hash_error = [{"errors": [{"message": "PersistedQueryNotFound"}]}]

    def respond(*_args, **_kwargs):
        if session_post.call_count == blocked_request:
            entered.set()
            assert release.wait(timeout=2)
        payload = (
            hash_error
            if session_post.call_count <= blocked_request
            else _video_payload({"edges": []})
        )
        return Mock(status_code=200, text="", json=Mock(return_value=payload))

    session_post = Mock(side_effect=respond)

    def source_items():
        yield _replay(partial(_download_gql, session_post))

    source = source_items()
    timed = TimedGenerator(source)
    try:
        assert entered.wait(timeout=2)
        timed.close()
    finally:
        release.set()
        timed.close()
        timed._worker.join(timeout=2)

    assert not timed._worker.is_alive()
    assert source.gi_frame is None
    assert session_post.call_count == blocked_request
    assert timed._result_queue.empty()


def test_replay_empty_continuation_page_requires_pagination_flag():
    download = Mock(return_value=_video_payload({"edges": []}))
    with pytest.raises(ParsingError, match="missing a boolean hasNextPage"):
        _replay(download, cursor="cursor-1")
