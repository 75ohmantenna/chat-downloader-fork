# SPDX-License-Identifier: MIT

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from chat_downloader.formatting.format import ItemFormatter
from chat_downloader.sites.filters import MessageFilter
from chat_downloader.sites.twitch.capture_inspection import inspect_capture
from chat_downloader.sites.twitch.constants import MESSAGE_GROUPS, MESSAGE_REGEX
from chat_downloader.sites.twitch.parsing.messages import _parse_irc_item
from chat_downloader.sites.twitch.types import BadgeSet

_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "twitch" / "live_events"


def _parse_fixture(name: str) -> dict[str, Any]:
    payload = json.loads((_FIXTURE_DIR / name).read_text(encoding="utf-8"))
    match = MESSAGE_REGEX.search(payload["raw"])
    assert match is not None
    return _parse_irc_item(
        match,
        badge_set=BadgeSet(global_badges={}, channel_badges={}),
    )


@pytest.mark.parametrize(
    ("fixture", "message_type", "group"),
    [
        ("irc-usernotice-charity-donation.json", "charity_donation", "charity"),
        ("irc-usernotice-emote-chest.json", "emotelevelingchestshare", "notices"),
        ("irc-usernotice-gifted-drops.json", "gifteddropssummary", "notices"),
        (
            "irc-usernotice-gift-sub-base-match.json",
            "gift_subscription_match",
            "subscriptions",
        ),
        (
            "irc-usernotice-one-tap-breakpoint.json",
            "one_tap_breakpoint_achieved",
            "bits",
        ),
        (
            "irc-usernotice-one-tap-gift-redeemed.json",
            "one_tap_gift_redeemed",
            "bits",
        ),
        (
            "irc-usernotice-one-tap-streak-expired.json",
            "one_tap_streak_expired",
            "bits",
        ),
        (
            "irc-usernotice-one-tap-streak-started.json",
            "one_tap_streak_started",
            "bits",
        ),
        (
            "irc-usernotice-moderator-anniversary.json",
            "moderator_anniversary",
            "mods",
        ),
        (
            "irc-usernotice-modiversary.json",
            "moderator_anniversary",
            "mods",
        ),
    ],
)
def test_current_usernotice_types_are_parsed_and_grouped(
    fixture: str,
    message_type: str,
    group: str,
) -> None:
    parsed = _parse_fixture(fixture)

    assert parsed["message_type"] == message_type
    assert MessageFilter(MESSAGE_GROUPS, groups_to_add=[group]).should_add(parsed)
    assert not MessageFilter(
        MESSAGE_GROUPS,
        groups_to_add=["messages"],
    ).should_add(parsed)


@pytest.mark.parametrize(
    ("fixture", "system_message"),
    [
        ("irc-usernotice-emote-chest.json", "Opened a chest and got 1 emote(s)!"),
        (
            "irc-usernotice-gifted-drops.json",
            "Viewer's gift gave drops progress to 20 users!",
        ),
    ],
)
def test_reward_notice_renders_and_passes_inspection(
    tmp_path: Path, fixture: str, system_message: str
) -> None:
    parsed = _parse_fixture(fixture)
    assert parsed["action_type"] == "user_notice"
    path = tmp_path / "chat.jsonl"
    path.write_text(json.dumps(parsed) + "\n", encoding="utf-8")
    assert inspect_capture(path)["status"] == "ok"
    for preset in ("twitch", "twitch_events"):
        rendered = ItemFormatter().format(parsed, preset)
        assert rendered.endswith(system_message)
        with_text = ItemFormatter().format({**parsed, "message": "Hello"}, preset)
        assert with_text == f"{rendered} — Hello"


def test_reward_notices_preserve_provider_fields() -> None:
    chest = _parse_fixture("irc-usernotice-emote-chest.json")
    assert {
        "msg_param_emote_id_0": "emotesv2_example",
        "msg_param_emote_rarity_0": "5",
        "msg_param_emote_token_0": "SampleWave",
    }.items() <= chest.items()
    drops = _parse_fixture("irc-usernotice-gifted-drops.json")
    assert drops["msg_param_recipient_count"] == "20"


def test_mystery_gift_match_preserves_bonus_tags() -> None:
    parsed = _parse_fixture("irc-usernotice-mystery-gift-match.json")
    assert parsed["msg_param_gift_match"] == "bonus"
    assert parsed["msg_param_gift_match_bonus_count"] == "1"
    assert parsed["msg_param_gift_match_extra_count"] == "0"
    assert parsed["msg_param_gift_match_gifter_display_name"] == "Supporter"


def test_paid_pinned_chat_preserves_integer_monetary_components() -> None:
    parsed = _parse_fixture("irc-privmsg-paid-pinned-chat.json")

    assert parsed["message_type"] == "text_message"
    assert parsed["pinned_chat_paid_amount"] == 1250
    assert parsed["pinned_chat_paid_canonical_amount"] == 1250
    assert parsed["pinned_chat_paid_currency"] == "USD"
    assert parsed["pinned_chat_paid_exponent"] == 2
    assert parsed["pinned_chat_paid_level"] == "ONE"
    assert parsed["pinned_chat_paid_is_system_message"] is False
    assert isinstance(parsed["pinned_chat_paid_amount"], int)
    assert isinstance(parsed["pinned_chat_paid_canonical_amount"], int)
    assert isinstance(parsed["pinned_chat_paid_exponent"], int)


def test_timeout_target_and_crowd_chant_parent_stay_top_level() -> None:
    timeout = _parse_fixture("irc-clearchat-timeout.json")
    assert timeout["target_author_id"] == "200"
    assert "author" not in timeout

    chant = _parse_fixture("irc-privmsg-crowd-chant.json")
    assert chant["crowd_chant_in_reply_to_message_id"] == "parent"
    assert "in_reply_to" not in chant


def test_gif_tag_is_recognized_and_preserved_losslessly() -> None:
    parsed = _parse_fixture("irc-privmsg-gif.json")

    assert parsed["message_type"] == "text_message"
    assert parsed["message"] == "[Example GIF]"
    assert parsed["gifs"] == "0-12|example-gif|https://example.invalid/example.gif"


def test_charity_and_gift_match_notice_fields_are_typed() -> None:
    charity = _parse_fixture("irc-usernotice-charity-donation.json")
    gift_match = _parse_fixture("irc-usernotice-gift-sub-base-match.json")

    assert charity["charity_name"] == "Example Charity"
    assert charity["donation_amount"] == 2500
    assert charity["donation_currency"] == "USD"
    assert isinstance(charity["donation_amount"], int)
    assert gift_match["advertiser_name"] == "Example Sponsor"
    assert gift_match["gift_subscription_match_quantity"] == 5
    assert isinstance(gift_match["gift_subscription_match_quantity"], int)


def test_one_tap_notice_fields_are_typed_and_bounded_to_three_contributors() -> None:
    breakpoint_notice = _parse_fixture("irc-usernotice-one-tap-breakpoint.json")
    redeemed = _parse_fixture("irc-usernotice-one-tap-gift-redeemed.json")
    expired = _parse_fixture("irc-usernotice-one-tap-streak-expired.json")
    started = _parse_fixture("irc-usernotice-one-tap-streak-started.json")

    assert breakpoint_notice["one_tap_breakpoint_number"] == 3
    assert breakpoint_notice["one_tap_breakpoint_threshold_bits"] == 10000
    assert breakpoint_notice["one_tap_gift_id"] == "gift-123"
    assert redeemed["one_tap_user_display_name"] == "Redeemer"
    assert redeemed["one_tap_bits_spent"] == 500
    assert expired["one_tap_largest_contributor_count"] == 3
    assert expired["one_tap_streak_size_bits"] == 15000
    assert expired["one_tap_streak_size_taps"] == 9
    assert expired["one_tap_contributor_1"] == "Alpha"
    assert expired["one_tap_contributor_1_taps"] == 4
    assert expired["one_tap_contributor_2"] == "Beta"
    assert expired["one_tap_contributor_2_taps"] == 3
    assert expired["one_tap_contributor_3"] == "Gamma"
    assert expired["one_tap_contributor_3_taps"] == 2
    assert started["one_tap_gift_id"] == "gift-999"
    assert started["one_tap_ms_remaining"] == 30000

    typed_fields = [
        breakpoint_notice["one_tap_breakpoint_number"],
        breakpoint_notice["one_tap_breakpoint_threshold_bits"],
        redeemed["one_tap_bits_spent"],
        expired["one_tap_largest_contributor_count"],
        expired["one_tap_streak_size_bits"],
        expired["one_tap_streak_size_taps"],
        expired["one_tap_contributor_1_taps"],
        expired["one_tap_contributor_2_taps"],
        expired["one_tap_contributor_3_taps"],
        started["one_tap_ms_remaining"],
    ]
    assert all(isinstance(value, int) for value in typed_fields)


def test_moderator_anniversary_reuses_typed_months_field() -> None:
    parsed = _parse_fixture("irc-usernotice-moderator-anniversary.json")

    assert parsed["months"] == 24
    assert isinstance(parsed["months"], int)
