# SPDX-License-Identifier: MIT

"""Twitch replay edge delivery, loss counters and raw shape validation."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from chat_downloader.sites.twitch import replay_service
from chat_downloader.sites.twitch.validation_keys import (
    find_unexpected_vod_edge_paths,
)
from tests.twitch_third_helpers import replay_edges


def _edge(**fields):
    return {
        "__typename": "VideoCommentEdge",
        "cursor": "cursor-abc",
        "node": {
            "__typename": "Comment",
            "contentOffsetSeconds": 10.0,
            "message": {"fragments": []},
            "commenter": {"login": "user1"},
            **fields,
        },
    }


def test_raw_shape_validation_is_debug_only() -> None:
    parsed = {"message_type": "text_message"}
    with (
        patch.object(replay_service.logger, "isEnabledFor", return_value=False),
        patch.object(replay_service, "find_unexpected_vod_edge_paths") as validate,
        patch.object(replay_service, "_parse_item", return_value=parsed),
    ):
        assert replay_edges([_edge()], creator_channel_id="chan-1") == [parsed]
    validate.assert_not_called()


def test_raw_provider_field_is_captured_before_remapping() -> None:
    edge = _edge(newProviderField="provider-value")
    with (
        patch.object(replay_service.logger, "isEnabledFor", return_value=True),
        patch.object(replay_service, "capture_debug_sample") as capture,
        patch.object(replay_service, "debug_log") as debug,
    ):
        (record,) = replay_edges([edge], creator_channel_id="chan-1")
    assert "newProviderField" not in record
    capture.assert_called_once_with(
        "twitch-unknown-gql-shape",
        {"raw": edge, "unexpected_paths": ["edge.node.newProviderField"]},
        sample_limit=10,
    )
    debug.assert_called_once()


def test_valid_edge_yields_data() -> None:
    parsed = {"message_type": "text_message", "time_in_seconds": 10.0}
    with patch.object(replay_service, "_parse_item", return_value=parsed):
        assert replay_edges([_edge()], creator_channel_id="chan-1") == [parsed]


def test_edge_with_badges_and_no_commenter_yields_data() -> None:
    edge = _edge(
        message={
            "userBadges": [{"setID": "moderator", "version": "1"}],
            "fragments": [{"text": "hello"}],
        }
    )
    del edge["node"]["commenter"]
    (record,) = replay_edges([edge], creator_channel_id="chan-1")
    assert record["author"] == {"badges": [{"name": "moderator", "version": 1}]}


def test_bad_edges_increment_existing_losses_and_skip_only_their_records() -> None:
    path = Path(__file__).parent / "fixtures/twitch/replay_malformed_fragments.json"
    video = json.loads(path.read_text(encoding="utf-8"))["raw"][0]["data"]["video"]
    before, malformed, after = video["comments"]["edges"]
    edges = [
        before,
        None,
        {**_edge(), "__typename": "UnknownEdgeType"},
        {"node": None},
        _edge(__typename="UnexpectedNode"),
        malformed,
        after,
    ]
    diagnostics = {"parse_error": 7}
    records = replay_edges(edges, diagnostics=diagnostics)
    assert [item["message_id"] for item in records] == ["before", "after"]
    assert diagnostics == {"parse_error": 12}


def test_time_filter_stop_ends_the_page_before_an_in_range_sibling() -> None:
    edges = [_edge(contentOffsetSeconds=999), _edge()]
    assert replay_edges(edges, end_time=30) == []


def test_vod_edge_shape_validation_reports_nested_drift() -> None:
    edge = {
        "__typename": 123,
        "extraEdge": True,
        "node": {
            "__typename": "MysteryComment",
            "extraNode": True,
            "commenter": {"login": "user", "extraCommenter": True},
            "message": {
                "extraMessage": True,
                "userBadges": [
                    {"setID": "subscriber", "version": "1", "extraBadge": True},
                    "invalid-badge",
                ],
                "fragments": [
                    {
                        "text": "hello",
                        "extraFragment": True,
                        "emote": {"emoteID": "25", "id": "x;0;4", "extra": 1},
                    },
                    "invalid-fragment",
                ],
            },
        },
    }

    assert set(find_unexpected_vod_edge_paths(edge)) == {
        "edge.__typename=123",
        "edge.extraEdge",
        "edge.node.__typename='MysteryComment'",
        "edge.node.extraNode",
        "edge.node.commenter.extraCommenter",
        "edge.node.message.extraMessage",
        "edge.node.message.userBadges[0].extraBadge",
        "edge.node.message.userBadges[1] (expected object)",
        "edge.node.message.fragments[0].extraFragment",
        "edge.node.message.fragments[0].emote.extra",
        "edge.node.message.fragments[1] (expected object)",
    }


def test_vod_edge_shape_validation_reports_invalid_containers() -> None:
    assert find_unexpected_vod_edge_paths({"node": []}) == [
        "edge.node (expected object or null)"
    ]
    assert set(
        find_unexpected_vod_edge_paths(
            {
                "node": {
                    "commenter": [],
                    "message": [],
                }
            }
        )
    ) == {
        "edge.node.commenter (expected object or null)",
        "edge.node.message (expected object or null)",
    }
    assert set(
        find_unexpected_vod_edge_paths(
            {
                "node": {
                    "message": {
                        "userBadges": {},
                        "fragments": {},
                    }
                }
            }
        )
    ) == {
        "edge.node.message.userBadges (expected list or null)",
        "edge.node.message.fragments (expected list or null)",
    }
    assert find_unexpected_vod_edge_paths(
        {
            "node": {
                "message": {
                    "fragments": [{"text": "hello", "emote": []}],
                }
            }
        }
    ) == ["edge.node.message.fragments[0].emote (expected object or null)"]
