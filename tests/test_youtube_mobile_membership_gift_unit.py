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
from chat_downloader.sites.youtube.parsing.modern_elements import (
    normalize_element,
)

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


def _ticker_action():
    fixture = _FIXTURE.with_name("youtube-mobile-membership-ticker.json")
    return json.loads(fixture.read_text())["continuationContents"][
        "liveChatContinuation"
    ]["actions"][0]


@pytest.mark.parametrize("replay", [False, True])
def test_mobile_sponsor_ticker_keeps_outer_identity_and_nested_gift(replay):
    action = _ticker_action()
    if not replay:
        action = action["replayChatItemAction"]["actions"][0]
        ticker = action["addLiveChatTickerItemAction"]["item"][
            "liveChatTickerSponsorItemRenderer"
        ]
        renderer = ticker["showItemEndpoint"]["showLiveChatItemEndpoint"]["renderer"]
        renderer["elementRenderer"]["compatibilityOptions"] = {
            "liveChatId": "mobile-purchase-1",
            "liveChatAuthorExternalChannelId": "UCfixture-gifter",
        }
    before = deepcopy(action)
    result = process_pipeline_action(
        action,
        0,
        MessageFilter(_MESSAGE_GROUPS, types_to_add=["ticker_sponsor_item"]),
        None,
    )
    message = result.message
    assert message["message_type"] == "ticker_sponsor_item"
    assert message["action_type"] == "add_live_chat_ticker_item"
    assert message["message_id"] == "mobile-purchase-1"
    assert message["ticker_duration"] == 120
    if replay:
        assert message["time_in_seconds"] == pytest.approx(19340.34)
    else:
        assert "time_in_seconds" not in message
    assert message["message"] == "Gifted 5 memberships"
    assert message["author"]["id"] == "UCfixture-gifter"
    assert message["author"]["name"] == "@FixtureGifter"
    assert message["author"]["badges"][0]["title"] == "Member"
    assert "timestamp" not in message
    assert action == before


@pytest.mark.parametrize(
    "variant",
    [
        "mixed_renderer",
        "mixed_overlay",
        "multiple",
        "other_slot",
        "mixed_model",
        "other_model",
        "blank_author",
        "blank_text",
        "liveChatId",
        "liveChatAuthorExternalChannelId",
        "malformed_id",
    ],
)
def test_sponsor_ticker_keeps_details_on_unsupported_overlay(monkeypatch, variant):
    action = _ticker_action()["replayChatItemAction"]["actions"][0]
    item = action["addLiveChatTickerItemAction"]["item"][
        "liveChatTickerSponsorItemRenderer"
    ]
    renderer = item["showItemEndpoint"]["showLiveChatItemEndpoint"]["renderer"]
    models = renderer["elementRenderer"]["newElement"]["type"]["componentType"]["model"]
    slots = models["liveChatItemCtaOverlayModel"]["slotContents"]["mappings"]
    inner = slots[0]["element"]["type"]["componentType"]["model"]
    if variant == "mixed_renderer":
        renderer["anotherRenderer"] = {}
    elif variant == "mixed_overlay":
        models["anotherModel"] = {}
    elif variant == "multiple":
        slots.append(deepcopy(slots[0]))
    elif variant == "other_slot":
        slots[0]["slotName"] = "button"
    elif variant == "mixed_model":
        inner["anotherModel"] = {}
    elif variant in {"liveChatId", "liveChatAuthorExternalChannelId"}:
        renderer["elementRenderer"]["compatibilityOptions"] = {variant: "other-id"}
    elif variant == "malformed_id":
        renderer["elementRenderer"]["compatibilityOptions"] = {"liveChatId": []}
    elif variant.startswith("blank"):
        header = inner["liveChatSponsorshipsGiftPurchaseItemModel"]["headerRenderer"]
        field = "authorName" if variant == "blank_author" else "primaryText"
        header[field]["elementsAttributedString"]["content"] = " "
    else:
        inner["liveChatSponsorshipsNewMemberAnnouncementModel"] = inner.pop(
            "liveChatSponsorshipsGiftPurchaseItemModel"
        )
    samples = []
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.parsing.modern_elements.capture_debug_sample",
        lambda *args, **_kwargs: samples.append(args),
    )
    result = process_pipeline_action(
        action, 0, MessageFilter(_MESSAGE_GROUPS, groups_to_add=["all"]), None
    )
    assert result.message["message_type"] == "ticker_sponsor_item"
    assert result.message["message_id"] == "mobile-purchase-1"
    assert result.message["message"] == "5"
    assert result.message["author"]["id"] == "UCfixture-gifter"
    assert result.message["author"]["name"] == ""
    assert samples == [("youtube-unsupported-sponsor-ticker-overlay", renderer)]


def test_web_sponsor_ticker_keeps_native_purchase_header():
    action = _ticker_action()
    ticker = action["replayChatItemAction"]["actions"][0][
        "addLiveChatTickerItemAction"
    ]["item"]["liveChatTickerSponsorItemRenderer"]
    ticker["showItemEndpoint"]["showLiveChatItemEndpoint"]["renderer"] = {
        "liveChatSponsorshipsGiftPurchaseAnnouncementRenderer": {
            "header": {
                "liveChatSponsorshipsHeaderRenderer": {
                    "authorName": {"simpleText": "@WebGifter"},
                    "primaryText": {"runs": [{"text": "Gifted 10 memberships"}]},
                }
            }
        }
    }
    result = process_pipeline_action(
        action, 0, MessageFilter(_MESSAGE_GROUPS, groups_to_add=["all"]), None
    )
    assert result.message["message"] == "Gifted 10 memberships"
    assert result.message["author"]["name"] == "@WebGifter"
    assert result.message["message_id"] == "mobile-purchase-1"
    assert result.message["time_in_seconds"] == pytest.approx(19340.34)
