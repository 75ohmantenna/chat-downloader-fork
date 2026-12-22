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
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chat_downloader.errors import IncompleteContinuationError, NoChatReplay
from chat_downloader.models import ChatRequest
from chat_downloader.sites.youtube.continuation import _ContinuationLoop


class _DummyDownloader:
    def __init__(self) -> None:
        self.session = SimpleNamespace(headers={})
        self._session_post = object()
        self._request_profile = "youtube_web"
        self._auto_profile_fallback = True

    def update_session_headers(self, headers: dict[str, str]) -> None:
        self.session.headers.update(headers)

    def replace_session_headers(self, headers, managed_names) -> None:
        for name in managed_names:
            self.session.headers.pop(name, None)
        self.update_session_headers(headers)

    def apply_request_profile(self, profile_name: str) -> bool:
        self._request_profile = profile_name
        return True


def _make_loop(message_groups: list[str] | None = None) -> _ContinuationLoop:
    return _ContinuationLoop(
        cast("Any", _DummyDownloader()),
        {"continuation_info": {"Live chat": "token"}, "status": "live"},
        {"INNERTUBE_API_KEY": "key"},
        ChatRequest(
            url="https://www.youtube.com/watch?v=abc",
            chat_type="live",
            message_groups=message_groups or ["messages"],
            max_attempts=2,
            retry_timeout=0,
        ),
    )


@pytest.fixture(autouse=True)
def _stub_setup_boundaries(monkeypatch) -> None:
    """Fake only the network/auth boundaries; keep parse/advance real."""
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._generate_headers",
        lambda *_a, **_k: {},
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.client_context._generate_sapisidhash_header",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_innertube_context",
        lambda _ytcfg: {"client": {}},
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.polling_sleep",
        lambda _seconds: None,
    )


def test_run_defers_requests_until_iterated(monkeypatch) -> None:
    """run() is lazy: building the generator must not contact YouTube."""
    requests = []

    def fetch(*_args, **kwargs):
        requests.append(kwargs["json"]["continuation"])
        return {"continuationContents": {"liveChatContinuation": {"actions": []}}}

    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info", fetch
    )

    messages = _make_loop(message_groups=["engagement"]).run()

    assert isinstance(messages, Generator)
    assert requests == []
    assert next(messages)["message_type"] == "chat_ended"
    assert requests == ["token"]


def test_run_yields_chat_ended_on_clean_live_end(monkeypatch) -> None:
    """A live payload with no continuations ends cleanly and injects chat_ended.

    Exercises the real parse_continuation_response + _advance_continuation_loop
    path (no continuations → is_end → ended_cleanly) and the real message
    filter (chat_ended belongs to the "engagement" group), only faking the HTTP
    call.
    """
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info",
        lambda *_a, **_k: {
            "continuationContents": {"liveChatContinuation": {"actions": []}},
        },
    )

    messages = list(_make_loop(message_groups=["engagement"]).run())

    assert messages == [
        {
            "message_type": "chat_ended",
            "action_type": "chat_ended",
            "message": None,
        }
    ]


def test_run_omits_chat_ended_when_group_not_requested(monkeypatch) -> None:
    """Clean end terminates without yielding chat_ended if its group is excluded."""
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info",
        lambda *_a, **_k: {
            "continuationContents": {"liveChatContinuation": {"actions": []}},
        },
    )

    # Default "messages" group does not include chat_ended (engagement group).
    assert list(_make_loop().run()) == []


def test_run_raises_incomplete_when_live_chat_continuation_missing(
    monkeypatch,
) -> None:
    """A payload lacking liveChatContinuation surfaces IncompleteContinuationError."""
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info",
        lambda *_a, **_k: {"responseContext": {}},
    )

    with pytest.raises(IncompleteContinuationError):
        list(_make_loop().run())


def test_real_request_and_action_loop_share_capture_diagnostics(monkeypatch):
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.get_live_start_time_ms",
        lambda: 1_000,
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.live_timing.time_ns", lambda: 1_500_000_000
    )
    loop = _make_loop()
    loop.downloader._session_post = lambda *_a, **_k: SimpleNamespace(
        status_code=200,
        text="",
        json=lambda: {
            "continuationContents": {"liveChatContinuation": {"actions": []}},
        },
    )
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
def test_real_request_retries_invalid_structure_before_clean_end(
    make_fake_http_response, invalid
) -> None:
    loop = _make_loop(message_groups=["engagement"])
    responses = iter(
        [
            invalid,
            {"continuationContents": {"liveChatContinuation": {"actions": []}}},
        ]
    )
    profiles = []

    def post(*_args, **_kwargs):
        profiles.append(loop.downloader._request_profile)
        return make_fake_http_response(200, next(responses))

    loop.downloader._session_post = post

    assert list(loop.run()) == [
        {"message_type": "chat_ended", "action_type": "chat_ended", "message": None}
    ]
    assert profiles == ["youtube_web", "youtube_web"]
    assert loop.diagnostics["continuation_retry_count"] == 1


def test_real_request_recovers_empty_responses_with_next_profile(
    make_fake_http_response,
) -> None:
    loop = _make_loop(message_groups=["engagement"])
    profiles = []

    def post(*_args, **_kwargs):
        profile = loop.downloader._request_profile
        profiles.append(profile)
        payload = (
            {}
            if profile == "youtube_web"
            else {"continuationContents": {"liveChatContinuation": {"actions": []}}}
        )
        return make_fake_http_response(200, payload)

    loop.downloader._session_post = post

    assert list(loop.run()) == [
        {"message_type": "chat_ended", "action_type": "chat_ended", "message": None}
    ]
    assert profiles == ["youtube_web", "youtube_web", "youtube_android"]
    assert loop.diagnostics["continuation_profile_switch_count"] == 1
    assert loop.diagnostics["continuation_retry_count"] == 1


@pytest.mark.parametrize("fallback", [False, True])
def test_real_request_invalid_structure_exhausts_without_false_completion(
    make_fake_http_response, fallback
) -> None:
    loop = _make_loop(message_groups=["engagement"])
    loop.downloader._auto_profile_fallback = fallback
    profiles = []

    def post(*_args, **_kwargs):
        profiles.append(loop.downloader._request_profile)
        return make_fake_http_response(
            200, {"continuationContents": {"liveChatContinuation": {}}}
        )

    loop.downloader._session_post = post
    messages = []
    with pytest.raises(IncompleteContinuationError, match="Retries exhausted"):
        messages.extend(loop.run())

    assert messages == []
    assert profiles == (
        [
            "youtube_web",
            "youtube_web",
            "youtube_android",
            "youtube_android",
            "youtube_ios",
            "youtube_ios",
        ]
        if fallback
        else ["youtube_web", "youtube_web"]
    )
    assert loop.diagnostics.get("continuation_profile_switch_count", 0) == (
        2 if fallback else 0
    )


def test_real_request_terminal_api_error_does_not_retry_or_switch_profiles(
    make_fake_http_response,
) -> None:
    loop = _make_loop(message_groups=["engagement"])
    profiles = []

    def post(*_args, **_kwargs):
        profiles.append(loop.downloader._request_profile)
        return make_fake_http_response(
            200, {"error": {"code": 400, "message": "Replay disabled"}}
        )

    loop.downloader._session_post = post

    with pytest.raises(NoChatReplay, match="Replay disabled"):
        list(loop.run())
    assert profiles == ["youtube_web"]
