# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from chat_downloader.sites.filters import MessageFilter, TimeRangeFilter
from chat_downloader.sites.youtube.capture_inspection import inspect_capture
from chat_downloader.sites.youtube.constants_message import _MESSAGE_GROUPS
from chat_downloader.sites.youtube.continuations import (
    parse_continuation_response,
)
from chat_downloader.sites.youtube.message_pipeline import (
    process_pipeline_action,
)

_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "youtube" / "live_events"


def _load_fixture(name: str) -> list[dict]:
    payload = json.loads((_FIXTURE_DIR / name).read_text(encoding="utf-8"))
    assert isinstance(payload, list)
    return payload


def _load_payload(name: str) -> dict:
    return json.loads((_FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _parse_actions(result, offset=0, *, allow_skipped=False):
    all_filter = MessageFilter(
        _MESSAGE_GROUPS, groups_to_add=["all"], types_to_add=None
    )
    parsed = []
    for action in result.actions:
        message = process_pipeline_action(action, offset, all_filter, None).message
        if not allow_skipped:
            assert message is not None
        if message:
            parsed.append(message)
    return parsed


def _assert_paid_ticker_timing(parsed, seconds, text):
    assert [item["message_type"] for item in parsed] == [
        "paid_message",
        "ticker_paid_message_item",
    ]
    assert [item["time_in_seconds"] for item in parsed] == [seconds, seconds]
    assert [item["time_text"] for item in parsed] == [text, text]


@pytest.mark.parametrize("text_only", [False, True])
def test_negative_replay_end_survives_opening_notice(text_only):
    payload = _load_payload("youtube-replay-opening-notice.json")
    message_filter = MessageFilter(
        _MESSAGE_GROUPS, types_to_add=["text_message"] if text_only else None
    )
    time_filter = TimeRangeFilter(end_time=-1, skip_mode="always")
    actions = parse_continuation_response(payload).actions
    notice = process_pipeline_action(actions[0], 0, message_filter, time_filter)
    misleading_offset = deepcopy(actions[-1])
    wrapper = misleading_offset["replayChatItemAction"]
    wrapper["videoOffsetTimeMsec"] = "0"
    wrapper["actions"][0]["addChatItemAction"]["item"]["liveChatTextMessageRenderer"][
        "timestampText"
    ]["simpleText"] = "0:01"
    misplaced = process_pipeline_action(
        misleading_offset, 0, message_filter, time_filter
    )
    untimed = process_pipeline_action(
        {"removeChatItemAction": {"targetItemId": "old-item"}},
        0,
        message_filter,
        time_filter,
    )
    time_filter.end_page()
    results = [
        process_pipeline_action(action, 0, message_filter, time_filter)
        for action in actions[1:]
    ]
    assert notice.disposition == misplaced.disposition == untimed.disposition == "skip"
    assert [r.disposition for r in results] == ["yield", "skip", "stop"]
    assert results[0].message["time_in_seconds"] == -18


def test_replay_notice_timing_is_reported_without_replacing_timestamp(tmp_path):
    payload = _load_payload("youtube-replay-opening-notice.json")
    actions = parse_continuation_response(payload).actions
    rows = _parse_actions(parse_continuation_response(payload), offset=2)
    assert rows[0]["time_in_seconds"] == -2
    assert rows[0]["timestamp"] > rows[1]["timestamp"]
    assert rows[0]["timestamp_source"] == "provider_request_time"
    assert all("timestamp_source" not in item for item in rows[1:])

    opening = actions[0]["replayChatItemAction"]
    original = opening["actions"][0]
    missing_timestamp = deepcopy(actions[0])
    del missing_timestamp["replayChatItemAction"]["actions"][0]["addChatItemAction"][
        "item"
    ]["liveChatViewerEngagementMessageRenderer"]["timestampUsec"]
    other_notice = deepcopy(actions[0])
    other_notice["replayChatItemAction"]["actions"][0]["addChatItemAction"]["item"][
        "liveChatViewerEngagementMessageRenderer"
    ]["icon"]["iconType"] = "OTHER_NOTICE"
    for action in (
        original,
        missing_timestamp,
        other_notice,
        {"replayChatItemAction": {**opening, "videoOffsetTimeMsec": "10"}},
    ):
        item = process_pipeline_action(action, 0, MessageFilter({}), None).message
        assert "timestamp_source" not in item

    output = tmp_path / "capture.jsonl"
    output.write_text("".join(json.dumps(row) + "\n" for row in rows))
    report = inspect_capture(output)
    assert report["status"] == "ok"
    assert report["request_time_notice_timestamps"] == 1


@pytest.mark.parametrize(
    ("clip_offset", "subscriber_time", "slow_mode_time"),
    [(0, "0:42", "4:20"), (40, "0:02", "3:40")],
)
def test_replay_restricted_participation_retains_notices_and_offsets(
    clip_offset, subscriber_time, slow_mode_time
):
    payload = _load_payload("youtube-replay-restricted-participation.json")
    parsed = _parse_actions(parse_continuation_response(payload), clip_offset)

    assert parsed == [
        {
            "action_type": "replace_live_chat_renderer",
            "message_type": "restricted_participation",
            "message": "Subscribers-only mode was enabled",
            "icon": "TAB_SUBSCRIPTIONS",
            "time_in_seconds": pytest.approx(42.647 - clip_offset),
            "time_text": subscriber_time,
        },
        {
            "action_type": "replace_live_chat_renderer",
            "message_type": "restricted_participation",
            "message": "Slow mode was enabled",
            "icon": "LOCK",
            "time_in_seconds": pytest.approx(260.12 - clip_offset),
            "time_text": slow_mode_time,
        },
    ]


@pytest.mark.parametrize(
    ("clip_offset", "expected_text"),
    [(0, "4:48:50"), (17300, "0:30"), (17331, "-0:00")],
)
def test_replay_pinned_banner_preserves_wrapper_time(clip_offset, expected_text):
    payload = _load_payload("youtube-replay-pinned-banner-timing.json")
    parsed = _parse_actions(parse_continuation_response(payload), clip_offset)
    assert [item["message_type"] for item in parsed] == ["text_message", "banner"]
    assert [item["time_in_seconds"] for item in parsed] == pytest.approx(
        [17330.356 - clip_offset, 17330.715 - clip_offset]
    )
    assert parsed[1]["timestamp"] == 1791910497630202
    assert parsed[1]["time_text"] == expected_text


@pytest.mark.parametrize("clip_offset", [0, 10])
def test_replay_pinned_banner_zero_floor_retains_signed_display_time(clip_offset):
    payload = _load_payload("youtube-replay-pinned-banner-timing.json")
    action = payload["continuationContents"]["liveChatContinuation"]["actions"][1]
    wrapper = action["replayChatItemAction"]
    wrapper["videoOffsetTimeMsec"] = "0"
    banner = wrapper["actions"][0]["addBannerToLiveChatCommand"]["bannerRenderer"][
        "liveChatBannerRenderer"
    ]
    banner["contents"]["liveChatTextMessageRenderer"]["timestampText"] = {
        "simpleText": "-0:15"
    }
    parsed = _parse_actions(parse_continuation_response(payload), clip_offset)
    assert parsed[1]["time_in_seconds"] == -15 - clip_offset
    assert parsed[1]["time_text"] == ("-0:15" if clip_offset == 0 else "-0:25")


@pytest.mark.parametrize("wrapper_offset", [None, "bad", "-1", "nan", "inf", True])
def test_replay_pinned_banner_invalid_wrapper_uses_display_time(wrapper_offset):
    payload = _load_payload("youtube-replay-pinned-banner-timing.json")
    action = payload["continuationContents"]["liveChatContinuation"]["actions"][1]
    action["replayChatItemAction"]["videoOffsetTimeMsec"] = wrapper_offset
    parsed = _parse_actions(parse_continuation_response(payload), 17300)
    assert parsed[1]["time_in_seconds"] == 26
    assert parsed[1]["time_text"] == "0:26"
    assert parsed[1]["timestamp"] == 1791910497630202


def test_live_pinned_banner_keeps_original_display_time():
    payload = _load_payload("youtube-replay-pinned-banner-timing.json")
    actions = payload["continuationContents"]["liveChatContinuation"]["actions"]
    actions[:] = actions[1]["replayChatItemAction"]["actions"]
    parsed = _parse_actions(parse_continuation_response(payload))
    assert parsed[0]["message_type"] == "banner"
    assert parsed[0]["time_in_seconds"] == 17326
    assert parsed[0]["time_text"] == "4:48:46"
    assert parsed[0]["timestamp"] == 1791910497630202


def test_replay_pinned_banner_without_display_time_keeps_wrapper():
    payload = _load_payload("youtube-replay-pinned-banner-timing.json")
    action = payload["continuationContents"]["liveChatContinuation"]["actions"][1]
    banner = action["replayChatItemAction"]["actions"][0]["addBannerToLiveChatCommand"][
        "bannerRenderer"
    ]["liveChatBannerRenderer"]
    content = banner["contents"]["liveChatTextMessageRenderer"]
    del content["timestampText"]
    del content["timestampUsec"]
    parsed = _parse_actions(parse_continuation_response(payload))
    assert parsed[1]["time_in_seconds"] == 17330.715
    assert parsed[1]["time_text"] == "4:48:50"
    assert "timestamp" not in parsed[1]


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [(17330.5, 17331, "yield"), (0, 17330.5, "stop")],
)
def test_replay_pinned_banner_filters_on_wrapper_time(start, end, expected):
    payload = _load_payload("youtube-replay-pinned-banner-timing.json")
    action = payload["continuationContents"]["liveChatContinuation"]["actions"][1]
    result = process_pipeline_action(
        action,
        17300,
        MessageFilter(_MESSAGE_GROUPS, groups_to_add=["all"]),
        TimeRangeFilter(start, end, offset=17300, skip_mode="always"),
    )
    assert result.disposition == expected


def test_shu_live_event_fixture_covers_paid_membership_and_ticker_paths() -> None:
    items = _load_fixture("youtube-shu-pokopia-10m-events.json")

    message_types = {item["message_type"] for item in items}
    assert message_types == {
        "banner",
        "membership_item",
        "paid_message",
        "ticker_paid_message_item",
        "ticker_sponsor_item",
        "viewer_engagement_message",
    }

    paid = next(item for item in items if item["message_type"] == "paid_message")
    assert paid["money"]["currency"] == "JPY"
    assert paid["money"]["text"] == "\u00a55,000"
    assert paid["time_text"] == "9:44"

    ticker_paid = next(
        item for item in items if item["message_type"] == "ticker_paid_message_item"
    )
    assert ticker_paid["ticker_duration"] == 1800
    assert ticker_paid["message_id"] == paid["message_id"]

    sponsor_ticker = next(
        item for item in items if item["message_type"] == "ticker_sponsor_item"
    )
    assert sponsor_ticker["ticker_duration"] == 120
    assert sponsor_ticker["time_text"] == "4:00"

    null_membership = next(
        item
        for item in items
        if item["message_type"] == "membership_item" and item["message"] is None
    )
    assert null_membership["header_secondary_text"] == "Welcome to Yaminions!"


def test_crimson_live_event_fixture_covers_banner_moderation_and_engagement() -> None:
    items = _load_fixture("youtube-shapy-crimson-desert-10m-events.json")

    assert [item["message_type"] for item in items] == [
        "banner",
        "banner",
        "ban_user",
        "viewer_engagement_message",
    ]

    rich_banner = items[1]
    assert rich_banner["author"]["name"] == "@shapyxavier"
    assert "igamers.com.tw" in rich_banner["message"]

    ban = items[2]
    assert ban["action_type"] == "remove_chat_item"
    assert ban["target_message_id"].startswith("ChwK")
    assert ban["message"] is None

    engagement = items[3]
    assert engagement["icon"] == "YOUTUBE_ROUND"
    assert "community guidelines" in engagement["message"]


def test_IzopCEgh2G8_first_live_poll_fixture_parses_text_and_summary_banner() -> None:
    payload = _load_payload("youtube-IzopCEgh2G8-live-chat-first.json")
    result = parse_continuation_response(payload)
    parsed = _parse_actions(result, allow_skipped=True)

    message_types = {item["message_type"] for item in parsed}
    assert result.next_continuation
    assert result.timeout_ms == 10000
    assert "text_message" in message_types
    assert "viewer_engagement_message" in message_types
    assert "banner_chat_summary" in message_types

    summary = next(
        item for item in parsed if item["message_type"] == "banner_chat_summary"
    )
    assert summary["summary_id"].startswith("IzopCEgh2G8_")
    assert "Chat summary" in summary["message"]


@pytest.mark.parametrize(
    ("preroll", "clip_offset", "expected_time", "expected_text"),
    [
        (False, 100, 1037.252, "17:17"),
        (True, 0, -15, "-0:15"),
        (True, 100, -115, "-1:55"),
    ],
    ids=["precise-wrapper-offset", "zero-wrapper-preroll", "clipped-preroll"],
)
def test_replay_paid_ticker_fixture_shares_timing(
    preroll,
    clip_offset,
    expected_time,
    expected_text,
) -> None:
    payload = _load_payload("youtube-replay-paid-ticker-shared-offset.json")
    if preroll:
        actions = payload["continuationContents"]["liveChatContinuation"]["actions"]
        direct_renderer = actions[0]["replayChatItemAction"]["actions"][0][
            "addChatItemAction"
        ]["item"]["liveChatPaidMessageRenderer"]
        ticker_renderer = actions[1]["replayChatItemAction"]["actions"][0][
            "addLiveChatTickerItemAction"
        ]["item"]["liveChatTickerPaidMessageItemRenderer"]["showItemEndpoint"][
            "showLiveChatItemEndpoint"
        ]["renderer"]["liveChatPaidMessageRenderer"]
        for action in actions:
            action["replayChatItemAction"]["videoOffsetTimeMsec"] = "0"
        for renderer in (direct_renderer, ticker_renderer):
            renderer["timestampText"]["simpleText"] = "-0:15"

    parsed = _parse_actions(parse_continuation_response(payload), clip_offset)
    _assert_paid_ticker_timing(parsed, expected_time, expected_text)
    assert [item["message_id"] for item in parsed] == ["paid-1", "paid-1"]


@pytest.mark.parametrize(
    "raw_offset",
    ["", "not-a-number", "nan", "inf", "-1", 123, [], True],
)
def test_replay_paid_ticker_fixture_rejects_invalid_wrapper_offset(
    raw_offset,
    monkeypatch,
) -> None:
    debug_calls: list[object] = []
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.parsing.actions_router.debug_log",
        lambda *args: debug_calls.append(args),
    )
    payload = _load_payload("youtube-replay-paid-ticker-shared-offset.json")
    result = parse_continuation_response(payload)
    for action in result.actions:
        action["replayChatItemAction"]["videoOffsetTimeMsec"] = raw_offset
    parsed = _parse_actions(result, 1000)
    _assert_paid_ticker_timing(parsed, 137, "2:17")
    assert len(debug_calls) == 2


def test_mobile_element_chat_fixture_parses_through_real_pipeline() -> None:
    payload = _load_payload("youtube-CH0uI-v2Cbc-mobile-element-chat.json")
    result = parse_continuation_response(payload)
    messages_filter = MessageFilter(
        _MESSAGE_GROUPS,
        groups_to_add=["messages"],
        types_to_add=None,
    )

    pipeline_result = process_pipeline_action(
        result.actions[0],
        0,
        messages_filter,
        None,
    )

    assert result.next_continuation == "next-mobile-token"
    assert result.timeout_ms == 5000
    assert pipeline_result.disposition == "yield"
    assert pipeline_result.message == {
        "action_type": "add_chat_item",
        "author": {
            "badges": [
                {
                    "title": "Member",
                    "icons": [
                        {"url": "https://img.example/member", "id": "source"},
                        {
                            "url": "https://img.example/member=s16",
                            "width": 16,
                            "height": 16,
                            "id": "16x16",
                        },
                    ],
                },
            ],
            "id": "UC-sanitized-author",
            "images": [
                {"url": "https://img.example/avatar", "id": "source"},
                {
                    "url": "https://img.example/avatar=s32",
                    "width": 32,
                    "height": 32,
                    "id": "32x32",
                },
            ],
            "is_sponsor": True,
            "name": "@fixture-viewer",
        },
        "message": "Fixture mobile chat message",
        "message_id": "sanitized-message-id",
        "message_type": "text_message",
    }


def test_jewels_gift_fixture_parses_through_real_pipeline() -> None:
    payload = _load_payload("youtube-MLmJY7SeISw-jewels-gift-event.json")
    result = parse_continuation_response(payload)
    superchat_filter = MessageFilter(
        _MESSAGE_GROUPS,
        groups_to_add=["superchat"],
        types_to_add=None,
    )

    pipeline_result = process_pipeline_action(
        result.actions[0],
        0,
        superchat_filter,
        None,
    )

    assert result.next_continuation == "NEXT_GIFT_FIXTURE_TOKEN"
    assert pipeline_result.disposition == "yield"
    assert pipeline_result.message is not None
    assert pipeline_result.message["action_type"] == (
        "update_or_add_interactivity_widget"
    )
    assert pipeline_result.message["message_type"] == "gift_message_view_model"
    assert pipeline_result.message["message_id"] == "gift-event-001"
    assert pipeline_result.message["message"] == "Sent a gift"
    assert pipeline_result.message["combo_count"] == 3
    assert pipeline_result.message["gift_image_a11y_label"] == (
        "@gift_sender sent a gift, Image of a star"
    )
    assert pipeline_result.message["gift_images"][1] == {
        "url": "https://example.com/gift-80.png",
        "width": 80,
        "height": 80,
        "id": "80x80",
    }
    assert pipeline_result.message["author"]["id"] == "UC-gift-sender"
    assert pipeline_result.message["author"]["name"] == "@gift_sender"
    assert pipeline_result.message["author"]["images"][1] == {
        "url": "https://example.com/avatar-32.png",
        "width": 32,
        "height": 32,
        "id": "32x32",
    }


def test_replay_emoji_and_creator_heart_fixture_parses_through_real_pipeline():
    payload = _load_payload("youtube-replay-emoji-creator-heart.json")
    skin, flags, paid, ticker = _parse_actions(parse_continuation_response(payload))

    folded = "\U0001f64f\U0001f3fb"
    raised = "\U0001f64c\U0001f3fb"
    brazil, liberia = "\U0001f1e7\U0001f1f7", "\U0001f1f1\U0001f1f7"
    assert skin["message"] == f" example text {folded}{raised}:red_heart:"
    assert [emote["name"] for emote in skin["emotes"]] == [
        folded,
        raised,
        ":red_heart:",
    ]
    assert skin["emotes"][0]["images"] == [
        {
            "url": "https://fonts.gstatic.com/s/e/notoemoji/15.1/1f64f_1f3fb/72.png",
            "id": "source",
        }
    ]
    assert flags["message"] == (
        f" example text {brazil}{liberia}{brazil}{liberia}{brazil}"
    )
    assert [emote["name"] for emote in flags["emotes"]] == [brazil, liberia]

    expected_button = {
        "creator_name": "@ExampleCreator",
        "creator_images": [
            {"url": "https://yt3.ggpht.com/example-creator-avatar", "id": "source"},
            {
                "url": (
                    "https://yt3.ggpht.com/example-creator-avatar"
                    "=s48-c-k-c0x00ffffff-no-rj"
                )
            },
        ],
    }
    assert paid["message_type"] == "paid_message"
    assert ticker["message_type"] == "ticker_paid_message_item"
    for message in (paid, ticker):
        assert message["creator_heart_button"] == expected_button
