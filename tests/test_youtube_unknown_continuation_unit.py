# SPDX-License-Identifier: MIT

"""Unknown continuation keys are reported without changing replay behavior.

These drive the real continuation loop and parser, faking only the HTTP
boundary, so diagnostics are checked against the token the loop requests next.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

import chat_downloader.debugging as debugging
import chat_downloader.redaction as redaction
from chat_downloader.models import ChatRequest
from chat_downloader.sites.youtube import continuation as continuation_module
from chat_downloader.sites.youtube.continuation import (
    _ContinuationLoop,
    _report_unknown_continuations,
)
from chat_downloader.sites.youtube.continuations import (
    find_unknown_continuations,
    parse_continuation_response,
)
from tests.core_third_helpers import restore_loggers
from tests.youtube_third_helpers import item_action, returns

_SECRETS = ("heartbeat-secret", "click-secret", "tracking-secret")


class _Downloader:
    def __init__(self) -> None:
        self.session = SimpleNamespace(headers={})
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


@pytest.fixture(autouse=True)
def _stub_setup_boundaries(monkeypatch) -> None:
    returns(monkeypatch, "client_context._generate_sapisidhash_header", None)
    for name, value in {
        "_generate_headers": {},
        "_get_innertube_context": {"client": {}},
    }.items():
        monkeypatch.setattr(continuation_module, name, lambda *_a, _v=value, **_k: _v)
    monkeypatch.setattr(continuation_module, "polling_sleep", lambda _seconds: None)


def _text(number: int) -> dict[str, Any]:
    return {
        "replayChatItemAction": {
            "videoOffsetTimeMsec": str(number * 1000),
            "actions": [
                item_action(
                    "liveChatTextMessageRenderer",
                    {
                        "id": f"m{number}",
                        "timestampUsec": str(1_700_000_000_000_000 + number),
                        "message": {"runs": [{"text": f"Record {number}"}]},
                    },
                )
            ],
        }
    }


def _page(actions, continuations=None) -> dict[str, Any]:
    chat: dict[str, Any] = {"actions": actions}
    if continuations is not None:
        chat["continuations"] = continuations
    return {"continuationContents": {"liveChatContinuation": chat}}


def _replay(token: str) -> dict[str, Any]:
    return {"liveChatReplayContinuationData": {"continuation": token}}


def _run_replay(make_fake_http_response, pages):
    """Return messages, requested (profile, token) pairs, and the loop."""
    loop = _ContinuationLoop(
        cast("Any", _Downloader()),
        {"continuation_info": {"Live chat replay": "token-1"}, "status": "past"},
        {"INNERTUBE_API_KEY": "key"},
        ChatRequest(
            url="https://www.youtube.com/watch?v=sLQbBzaeRIE",
            message_groups=["messages"],
            max_attempts=2,
            retry_timeout=0,
        ),
    )
    responses = iter(pages)
    requests: list[tuple[str, str]] = []

    def post(*_args, **kwargs):
        requests.append(
            (loop.downloader._request_profile, kwargs["json"]["continuation"])
        )
        return make_fake_http_response(200, next(responses))

    loop.downloader._session_post = post
    messages = [message["message"] for message in loop.run()]
    return messages, requests, loop


@pytest.fixture
def debug_log(monkeypatch) -> Mock:
    mock = Mock()
    monkeypatch.setattr(continuation_module, "debug_log", mock)
    return mock


def _reports(debug_log: Mock) -> list[tuple[Any, ...]]:
    return [call.args for call in debug_log.call_args_list]


def test_unknown_entry_without_token_is_reported_before_profile_fallback(
    make_fake_http_response, debug_log
) -> None:
    heartbeat = _page([_text(1)], [{"heartbeat": {"timeoutMs": 5}}])
    messages, requests, loop = _run_replay(
        make_fake_http_response,
        [
            heartbeat,
            heartbeat,
            _page([_text(1)], [_replay("token-2")]),
            _page([_text(2)]),
        ],
    )

    assert messages == ["Record 1", "Record 2"]
    # Each rejected page switches to the next profile and repeats the token.
    assert requests == [
        ("youtube_web", "token-1"),
        ("youtube_android", "token-1"),
        ("youtube_ios", "token-1"),
        ("youtube_ios", "token-2"),
    ]
    assert loop.diagnostics["continuation_profile_switch_count"] == 2
    # Both rejected responses carry the key; one report covers the run.
    [(message, entry, details)] = _reports(debug_log)
    assert message == "Unknown YouTube continuation key 'heartbeat'"
    assert entry == {"heartbeat": {"timeoutMs": 5}}
    assert details["entry_index"] == 0
    assert details["usable"] is False
    assert details["selected"] is False
    assert details["payload_summary"]["continuation_keys"] == ["heartbeat"]


def test_unknown_entry_after_recognized_token_is_reported_and_skipped(
    make_fake_http_response, debug_log
) -> None:
    messages, requests, _loop = _run_replay(
        make_fake_http_response,
        [
            _page(
                [_text(1)],
                [_replay("token-2"), {"heartbeat": {"continuation": "hb-2"}}],
            ),
            _page([_text(2)], [_replay("token-3"), {"heartbeat": {"timeoutMs": 1}}]),
            _page([_text(3)]),
        ],
    )

    assert messages == ["Record 1", "Record 2", "Record 3"]
    assert [token for _profile, token in requests] == ["token-1", "token-2", "token-3"]
    [(message, entry, details)] = _reports(debug_log)
    assert message == "Unknown YouTube continuation key 'heartbeat'"
    assert entry == {"heartbeat": {"continuation": "hb-2"}}
    assert details["entry_index"] == 1
    assert details["usable"] is True
    assert details["selected"] is False


def test_unknown_entry_with_selected_token_keeps_replay_going(
    make_fake_http_response, debug_log
) -> None:
    future = {"futureReplayContinuationData": {"continuation": "token-2"}}
    seek = {"playerSeekContinuationData": {"continuation": "seek-token"}}
    messages, requests, _loop = _run_replay(
        make_fake_http_response,
        [_page([_text(1)], [seek, future]), _page([_text(2)])],
    )

    assert messages == ["Record 1", "Record 2"]
    assert [token for _profile, token in requests] == ["token-1", "token-2"]
    [(message, entry, details)] = _reports(debug_log)
    assert message == "Unknown YouTube continuation key 'futureReplayContinuationData'"
    assert entry == future
    assert details["entry_index"] == 1
    assert details["usable"] is True
    assert details["selected"] is True


def test_scan_reports_each_key_once_and_prefers_the_selected_duplicate() -> None:
    payload = _page(
        [],
        [
            {"heartbeat": {"timeoutMs": 1}},
            "not-an-entry",
            {},
            {"heartbeat": {"continuation": "hb-2"}},
            {"heartbeat": {"continuation": "hb-3"}},
            {"otherFuture": {}},
            _replay("token-2"),
        ],
    )

    found = find_unknown_continuations(payload)

    assert [(u.key, u.index, u.usable, u.selected) for u in found] == [
        ("heartbeat", 3, True, True),
        ("otherFuture", 5, False, False),
    ]
    assert parse_continuation_response(payload).next_continuation == "hb-2"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"continuationContents": {"liveChatContinuation": []}},
        _page([], "not-a-list"),
        _page([], [_replay("token-2"), {"playerSeekContinuationData": {}}]),
    ],
)
def test_scan_ignores_malformed_or_familiar_responses(payload) -> None:
    assert find_unknown_continuations(payload) == []


def test_reports_stop_after_the_run_key_limit(debug_log) -> None:
    limit = continuation_module._UNKNOWN_CONTINUATION_KEY_LIMIT
    reported: set[str] = set()
    keys = [f"future{index}" for index in range(limit + 3)]

    _report_unknown_continuations(_page([], [{key: {}} for key in keys]), reported)
    _report_unknown_continuations(_page([], [{"lateFuture": {}}]), reported)

    assert reported == set(keys[:limit])
    assert len(debug_log.call_args_list) == limit


def test_unknown_continuation_logs_and_samples_redact_tokens(
    make_fake_http_response, tmp_path, monkeypatch, caplog
) -> None:
    sample_dir = tmp_path / "samples"
    monkeypatch.setenv("CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES", "1")
    monkeypatch.setenv("CHAT_DOWNLOADER_DEBUG_SAMPLE_DIR", str(sample_dir))
    monkeypatch.setattr(redaction, "_DEBUG_SAMPLE_DIGESTS", {})
    monkeypatch.setattr(redaction, "_DEBUG_SAMPLE_LIMIT_WARNED", set())
    heartbeat = {
        "heartbeat": {
            "continuation": "heartbeat-secret",
            "clickTrackingParams": "click-secret",
            "trackingParams": "tracking-secret",
        }
    }
    with restore_loggers(), caplog.at_level(logging.DEBUG):
        debugging.set_log_level("debug")
        messages, _requests, _loop = _run_replay(
            make_fake_http_response,
            [_page([_text(1)], [_replay("token-2"), heartbeat]), _page([_text(2)])],
        )

    assert messages == ["Record 1", "Record 2"]
    assert "Unknown YouTube continuation key 'heartbeat'" in caplog.text
    assert "'usable': True, 'selected': False" in caplog.text
    [sample] = list(sample_dir.rglob("*.json"))
    saved = json.loads(sample.read_text(encoding="utf-8"))
    assert saved["continuation_key"] == "heartbeat"
    assert saved["selected"] is False
    assert set(saved["continuation_entry"].values()) == {redaction.REDACTED}
    for secret in _SECRETS:
        assert secret not in caplog.text
        assert secret not in sample.read_text(encoding="utf-8")
