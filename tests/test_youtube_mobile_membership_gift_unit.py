# SPDX-License-Identifier: MIT

"""Mobile membership purchases retain the web announcement contract."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from chat_downloader.sites.filters import MessageFilter
from chat_downloader.sites.youtube.constants_message import _MESSAGE_GROUPS
from chat_downloader.sites.youtube.message_pipeline import process_pipeline_action
from chat_downloader.sites.youtube.parsing.modern_elements import normalize_element

_FIXTURE = (
    Path(__file__).parent
    / "fixtures/youtube/live_events/youtube-mobile-membership-gift.json"
)
_PURCHASE = "sponsorships_gift_purchase_announcement"


def _action():
    return json.loads(_FIXTURE.read_text())["continuationContents"][
        "liveChatContinuation"
    ]["actions"][0]


@pytest.mark.parametrize("replay", [False, True])
def test_mobile_purchase_keeps_gifter_and_announcement(replay):
    action = _action()
    if not replay:
        action = action["replayChatItemAction"]["actions"][0]
    before = deepcopy(action)
    result = process_pipeline_action(
        action, 0, MessageFilter(_MESSAGE_GROUPS, types_to_add=[_PURCHASE]), None
    )
    assert result.disposition == "yield"
    message = result.message
    assert message["message_type"] == _PURCHASE
    assert message["action_type"] == "add_chat_item"
    assert message["message_id"] == "mobile-purchase-1"
    assert message["author"]["id"] == "UCfixture-gifter"
    assert message["author"]["name"] == "@FixtureGifter"
    assert message["author"]["badges"][0]["title"] == "Member"
    assert message["author"]["badges"][0]["icons"]
    assert message["author"]["images"]
    assert message["message"] == "Gifted 5 memberships"
    assert "timestamp" not in message
    if replay:
        assert message["time_in_seconds"] == pytest.approx(19340.34)
    else:
        assert "time_in_seconds" not in message
    assert action == before


def test_purchase_matches_web_header_without_optional_metadata():
    mobile = _action()
    item = mobile["replayChatItemAction"]["actions"][0]["addChatItemAction"]["item"]
    element = item["elementRenderer"]
    del element["compatibilityOptions"]
    header = element["newElement"]["type"]["componentType"]["model"][
        "liveChatSponsorshipsGiftPurchaseItemModel"
    ]["headerRenderer"]
    header.update(authorBadges=[None], authorPhoto=None)
    web = deepcopy(mobile)
    web["replayChatItemAction"]["actions"][0]["addChatItemAction"]["item"] = {
        "liveChatSponsorshipsGiftPurchaseAnnouncementRenderer": {
            "header": {
                "liveChatSponsorshipsHeaderRenderer": {
                    "authorName": {"simpleText": "@FixtureGifter"},
                    "primaryText": {"runs": [{"text": "Gifted 5 memberships"}]},
                }
            }
        }
    }
    msg_filter = MessageFilter(_MESSAGE_GROUPS, types_to_add=[_PURCHASE])
    expected = process_pipeline_action(web, 0, msg_filter, None).message
    assert expected["message"] == "Gifted 5 memberships"
    assert "message_id" not in expected
    assert process_pipeline_action(mobile, 0, msg_filter, None).message == expected


@pytest.mark.parametrize("invalid", ["authorName", "primaryText", "sibling"])
def test_malformed_mobile_purchase_stays_diagnosable(monkeypatch, invalid):
    action = _action()["replayChatItemAction"]["actions"][0]
    item = action["addChatItemAction"]["item"]
    model = item["elementRenderer"]["newElement"]["type"]["componentType"]["model"][
        "liveChatSponsorshipsGiftPurchaseItemModel"
    ]
    if invalid == "sibling":
        item["anotherRenderer"] = {}
    else:
        model["headerRenderer"][invalid] = {
            "elementsAttributedString": {"content": " "}
        }
    assert normalize_element(item) is item
    samples = []
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.parsing.actions_handlers_validation.capture_debug_sample",
        lambda *args, **_kwargs: samples.append(args),
    )
    result = process_pipeline_action(
        action, 0, MessageFilter(_MESSAGE_GROUPS, types_to_add=[_PURCHASE]), None
    )
    assert result.disposition == "skip"
    assert samples[-1][0] == "youtube-unknown-message-type-elementRenderer"
