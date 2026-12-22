# SPDX-License-Identifier: MIT

from __future__ import annotations

import json

import pytest

from chat_downloader.sites.kick.capture_inspection import inspect_capture as kick
from chat_downloader.sites.twitch.capture_inspection import inspect_capture as twitch


@pytest.mark.parametrize(
    ("inspect", "marker", "fields"),
    [
        (kick, ":Kappa:", {"id": "1", "name": "Kappa"}),
        (twitch, "Kappa", {"name": "Kappa"}),
    ],
    ids=["kick", "twitch"],
)
def test_inspection_checks_all_inclusive_emote_ranges(
    tmp_path, inspect, marker, fields
):
    message = f"🌟{marker}"
    end = len(marker)
    exact = f"1-{end}"

    def emote(*locations):
        return {**fields, "locations": locations}

    cases = [
        [emote(f"{1:012d}-{end:012d}")],
        [emote(f"{1:013d}-{end}")],
        [emote(f"1-{end:013d}")],
        [emote(f"\N{ARABIC-INDIC DIGIT ONE}-{end}")],
        [emote(f"1-{end - 1}")],
        [emote(f"1-{len(message)}")],  # Slicing alone would clip to the exact text.
        [emote(exact, "0-0")],
        [emote(exact), emote("0-0")],
    ]
    path = tmp_path / "chat.jsonl"
    with path.open("w", encoding="utf-8") as output:
        for index, emotes in enumerate(cases):
            record = {
                "message_id": str(index),
                "message_type": "subscription",
                "message": message,
                "emotes": emotes,
            }
            print(json.dumps(record), file=output)

    assert inspect(path)["issues"] == {
        "invalid_emote_locations": {"count": len(cases) - 1, "first_line": 2}
    }


@pytest.mark.parametrize(
    ("inspect", "missing_ids", "expected"),
    [
        (
            kick,
            2,
            [
                "missing_message_id",
                "missing_text_author_id",
                "invalid_received_timestamp",
                "invalid_timestamp",
                "invalid_emote_locations",
                "invalid_reply_emote_locations",
                "missing_text_content",
            ],
        ),
        (
            twitch,
            1,
            [
                "missing_text_message_id",
                "missing_text_author_id",
                "invalid_timestamp",
                "invalid_emote_locations",
            ],
        ),
    ],
    ids=["kick", "twitch"],
)
def test_inspection_preserves_provider_findings_in_record_order(
    tmp_path, inspect, missing_ids, expected
):
    path = tmp_path / "chat.jsonl"
    record = {
        "message_type": "text_message",
        "received_timestamp": True,
        "timestamp": -1,
        "emotes": [{}],
        "in_reply_to": {"emotes": [{}]},
    }
    path.write_text(
        json.dumps(record) + '\n{"message_type":"subscription"}\n', encoding="utf-8"
    )
    report = inspect(path)
    assert list(report["issues"]) == expected
    assert report["issues"][expected[0]] == {
        "count": missing_ids,
        "first_line": 1,
    }
    assert report["status"] == "review"


@pytest.mark.parametrize("inspect", [kick, twitch], ids=["kick", "twitch"])
def test_inspection_tracks_exact_backsteps_across_invalid_records(tmp_path, inspect):
    path = tmp_path / "chat.jsonl"
    start = 2**56
    records = [
        {"message_type": "subscription", "message_id": "a", "timestamp": start + 1},
        {"message_type": "subscription", "message_id": "b", "timestamp": True},
        {"message_type": "subscription", "message_id": "c"},
        {"message_type": "subscription", "message_id": "a", "timestamp": start},
    ]
    path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
    report = inspect(path)
    assert report["issues"] == {
        "invalid_timestamp": {"count": 1, "first_line": 2},
        "duplicate_message_id": {"count": 1, "first_line": 4},
    }
    assert report["missing_timestamps"] == 1
    assert report["timestamp_backsteps"] == 1
    assert report["first_timestamp_backstep_line"] == 4
    assert report["max_timestamp_backstep_microseconds"] == 1


@pytest.mark.parametrize("inspect", [kick, twitch], ids=["kick", "twitch"])
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("unknown", ["unknown_message_type", "duplicate_message_id"]),
        ("text_message", ["duplicate_message_id", "missing_text_author_id"]),
    ],
)
def test_inspection_orders_duplicates_between_type_and_author_checks(
    tmp_path, inspect, kind, expected
):
    path = tmp_path / "chat.jsonl"
    first = {"message_type": "subscription", "message_id": "a", "timestamp": 1}
    duplicate = {**first, "message_type": kind, "message": "hello"}
    path.write_text("\n".join(map(json.dumps, [first, duplicate])), encoding="utf-8")
    assert list(inspect(path)["issues"]) == expected
