# SPDX-License-Identifier: MIT

"""Composition tests for the _ContinuationLoop object.

These drive the real assembly of the continuation loop (setup + parse + advance
+ end-message injection) through the loop object's public entry points, faking
only the HTTP boundary (`_get_continuation_info`). The per-behavior branches
(profile fallback, no-progress guard, live-timing, replay) are covered against
the same real assembly in test_youtube_runtime_unit.py and
test_youtube_continuation_guards_unit.py; this file pins the object/factory
contract itself.
"""

from __future__ import annotations

from collections.abc import Generator

import pytest

from chat_downloader.errors import IncompleteContinuationError, NoChatReplay
from tests.youtube_third_helpers import live_loop, response, script_pages


@pytest.fixture(autouse=True)
def _disable_polling_sleep(monkeypatch) -> None:
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.polling_sleep",
        lambda _seconds: None,
    )


def test_run_defers_requests_until_iterated() -> None:
    """run() is lazy: building the generator must not contact YouTube."""
    loop = live_loop(message_groups=["engagement"])
    requests = script_pages(loop, [response()])
    messages = loop.run()

    assert isinstance(messages, Generator)
    assert requests == []
    assert next(messages)["message_type"] == "chat_ended"
    assert requests == [("youtube_web", "token")]


def test_run_yields_chat_ended_on_clean_live_end() -> None:
    """A live payload with no continuations ends cleanly and injects chat_ended.

    Exercises the real parse_continuation_response + _advance_continuation_loop
    path (no continuations → is_end → ended_cleanly) and the real message
    filter (chat_ended belongs to the "engagement" group), only faking the HTTP
    call.
    """
    loop = live_loop(message_groups=["engagement"])
    script_pages(loop, [response()])
    messages = list(loop.run())

    assert messages == [
        {
            "message_type": "chat_ended",
            "action_type": "chat_ended",
            "message": None,
        }
    ]


def test_run_omits_chat_ended_when_group_not_requested() -> None:
    """Clean end terminates without yielding chat_ended if its group is excluded."""
    loop = live_loop()
    script_pages(loop, [response()])

    # Default "messages" group does not include chat_ended (engagement group).
    assert list(loop.run()) == []


def test_run_raises_incomplete_when_live_chat_continuation_missing(
    monkeypatch,
) -> None:
    """A payload lacking liveChatContinuation surfaces IncompleteContinuationError."""
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info",
        lambda *_a, **_k: {"responseContext": {}},
    )

    with pytest.raises(IncompleteContinuationError):
        list(live_loop().run())


def test_real_request_and_action_loop_share_capture_diagnostics(monkeypatch):
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.get_live_start_time_ms",
        lambda: 1_000,
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.live_timing.time_ns", lambda: 1_500_000_000
    )
    loop = live_loop()
    script_pages(loop, [response()])
    assert list(loop.run()) == []
    assert loop.diagnostics == {
        "poll_count": 1,
        "continuation_request_count": 1,
        "active_request_profile": "youtube_web",
        "chat_view": "Live chat",
        "continuation_retry_count": 0,
        "http_error_count": 0,
        "network_error_count": 0,
        "json_error_count": 0,
        "live_timing": {
            "capture_start_timestamp": 1_000_000,
            "stream_count": 1,
            "batch_count": 1,
            "first_batch_received_timestamp": 1_500_000,
            "last_batch_received_timestamp": 1_500_000,
            "initial_batch_emitted_count": 0,
            "initial_batch_pre_start_source_timestamp_count": 0,
            "initial_batch_received_timestamp_fallback_count": 0,
            "pre_start_source_timestamp_count": 0,
            "received_timestamp_fallback_count": 0,
            "source_timestamp_backstep_count": 0,
            "source_timestamp_backstep_over_1s_count": 0,
            "max_pre_start_age_microseconds": 0,
            "max_later_pre_start_age_microseconds": 0,
            "max_source_timestamp_backstep_microseconds": 0,
        },
    }


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"continuationContents": {"liveChatContinuation": {}}},
        {"continuationContents": {"liveChatContinuation": []}},
        {"continuationContents": {"liveChatContinuation": ["invalid"]}},
        {"continuationContents": {"liveChatContinuation": ""}},
        {"continuationContents": {"liveChatContinuation": 1}},
    ],
    ids=["empty-body", "empty-block", "empty-list", "list", "empty-string", "scalar"],
)
def test_real_request_retries_invalid_structure_before_clean_end(invalid) -> None:
    loop = live_loop(message_groups=["engagement"])
    requests = script_pages(loop, [invalid, response()])

    assert list(loop.run()) == [
        {"message_type": "chat_ended", "action_type": "chat_ended", "message": None}
    ]
    assert requests == [("youtube_web", "token")] * 2
    assert loop.diagnostics["continuation_retry_count"] == 1


def test_real_request_recovers_empty_responses_with_next_profile() -> None:
    loop = live_loop(message_groups=["engagement"])
    requests = script_pages(loop, [{}, {}, response()])

    assert list(loop.run()) == [
        {"message_type": "chat_ended", "action_type": "chat_ended", "message": None}
    ]
    assert requests == [
        ("youtube_web", "token"),
        ("youtube_web", "token"),
        ("youtube_android", "token"),
    ]
    assert loop.diagnostics["continuation_profile_switch_count"] == 1
    assert loop.diagnostics["continuation_retry_count"] == 1


def test_retry_and_profile_switch_keep_the_latest_live_token() -> None:
    loop = live_loop()
    first = response(
        continuations=[{"timedContinuationData": {"continuation": "next"}}]
    )
    requests = script_pages(loop, [first, {}, {}, response()])

    assert list(loop.run()) == []
    assert requests == [
        ("youtube_web", "token"),
        ("youtube_web", "next"),
        ("youtube_web", "next"),
        ("youtube_android", "next"),
    ]
    assert loop.diagnostics["continuation_profile_switch_count"] == 1
    assert loop.diagnostics["continuation_retry_count"] == 1


@pytest.mark.parametrize("fallback", [False, True])
def test_real_request_invalid_structure_exhausts_without_false_completion(
    fallback,
) -> None:
    loop = live_loop(message_groups=["engagement"])
    loop.downloader._auto_profile_fallback = fallback
    requests = script_pages(
        loop,
        [{"continuationContents": {"liveChatContinuation": {}}} for _ in range(6)],
    )
    messages = []
    with pytest.raises(IncompleteContinuationError, match="Retries exhausted"):
        messages.extend(loop.run())

    assert messages == []
    expected = [("youtube_web", "token")] * 2
    if fallback:
        expected += [("youtube_android", "token")] * 2 + [("youtube_ios", "token")] * 2
    assert requests == expected
    assert loop.diagnostics.get("continuation_profile_switch_count", 0) == (
        2 if fallback else 0
    )


def test_real_request_terminal_api_error_does_not_retry_or_switch_profiles() -> None:
    loop = live_loop(message_groups=["engagement"])
    requests = script_pages(
        loop, [{"error": {"code": 400, "message": "Replay disabled"}}]
    )

    with pytest.raises(NoChatReplay, match="Replay disabled"):
        list(loop.run())
    assert requests == [("youtube_web", "token")]
