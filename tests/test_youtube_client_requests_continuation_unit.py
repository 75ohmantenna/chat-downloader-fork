# SPDX-License-Identifier: MIT

"""Isolated unit tests for client_requests_continuation pure helpers."""

from __future__ import annotations

from json import JSONDecodeError
from unittest.mock import Mock

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ProxyError

from chat_downloader.errors import (
    IncompleteContinuationError,
    RetriesExceeded,
)
from chat_downloader.sites.youtube.client_challenges import contains_challenge_text
from chat_downloader.sites.youtube.client_requests_continuation import (
    _get_continuation_info,
)
from chat_downloader.sites.youtube.client_requests_errors import (
    _ContinuationAttempt,
    _is_retryable_status,
)
from chat_downloader.utils.retry_utils import RetryPolicy
from tests.youtube_third_helpers import http_response


def test_proxy_reply_is_omitted_when_continuation_retries_exhaust(caplog):
    def refuse(*_args, **_kwargs):
        raise ProxyError("PRIVATE_PROXY_REPLY")

    with pytest.raises(RetriesExceeded, match="Unable to connect through the proxy"):
        _get_continuation_info(
            "https://www.youtube.com/youtubei/v1/live_chat/get_live_chat",
            refuse,
            {"max_attempts": 1},
        )

    assert "Unable to connect through the proxy" in caplog.text
    assert "PRIVATE_PROXY_REPLY" not in caplog.text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('<a href="/sorry/index">Continue</a>', True),
        ("contains captcha text", True),
        ("verify you are human now", True),
        ("unusual traffic detected", True),
        ("recaptcha required", True),
        ("challenge response needed", True),
        ("CAPTCHA REQUIRED", True),  # case-insensitive
        ("VERIFY YOU ARE HUMAN", True),
        ("normal response text", False),
        ("", False),
        (123, False),  # non-string
        (None, False),
        ([], False),
    ],
)
def test_contains_challenge_text(text: object, expected: bool) -> None:
    assert contains_challenge_text(text) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (403, True),
        (429, True),
        (500, True),
        (502, True),
        (503, True),
        (599, True),  # 5xx edge
        (400, False),
        (404, False),
        (200, False),
        (None, False),
        ("403", False),  # non-int
        (403.0, False),  # float
    ],
)
def test_is_retryable_status(code: object, expected: bool) -> None:
    assert _is_retryable_status(code) == expected


def test_exhausted_attempt_preserves_error_context() -> None:
    policy = RetryPolicy(max_attempts=1, retry_timeout=0)
    with pytest.raises(RetriesExceeded, match="http://url") as caught:
        _ContinuationAttempt("http://url", 1, policy).wait_or_raise("network failed")
    assert "network failed" in str(caught.value)


@pytest.mark.parametrize("exc_cls", [RetriesExceeded, IncompleteContinuationError])
def test_exhausted_retry_preserves_error_context(exc_cls) -> None:
    policy = RetryPolicy(max_attempts=1, retry_timeout=0)
    with pytest.raises(exc_cls, match="http://url") as caught:
        _ContinuationAttempt("http://url", 1, policy).retry(
            "reason", "test-label", exc_cls
        )
    assert "reason" in str(caught.value)


@pytest.mark.parametrize("incomplete", [False, True])
def test_attempt_waits_before_retrying(monkeypatch, incomplete) -> None:
    waits = []
    monkeypatch.setattr(
        RetryPolicy,
        "wait",
        lambda self, attempt, **kwargs: waits.append((attempt, kwargs)),
    )
    policy = RetryPolicy(max_attempts=2, retry_timeout=0)
    attempt = _ContinuationAttempt("http://url", 1, policy)
    if incomplete:
        assert (
            attempt.retry(
                "reason",
                "incomplete continuation response",
                IncompleteContinuationError,
            )
            is True
        )
    else:
        attempt.wait_or_raise("reason")
    assert waits == [(1, {"interruptible": False, "server_minimum": None})]


@pytest.mark.parametrize("failure", ["http", "api", "json", "network"])
def test_continuation_retry_waits_as_long_as_the_server_asks(
    monkeypatch, failure
) -> None:
    waits = []
    monkeypatch.setattr(
        RetryPolicy,
        "wait",
        lambda self, attempt, **kwargs: waits.append((attempt, kwargs)),
    )
    page = {"continuationContents": {"liveChatContinuation": {"actions": []}}}
    first = http_response(
        429 if failure == "http" else 200,
        {"error": {"code": 429, "message": "slow down"}} if failure == "api" else page,
    )
    first.headers = {"Retry-After": "7"}
    if failure == "json":
        first.json.side_effect = JSONDecodeError("malformed", "", 0)
    error = RequestsConnectionError("offline")
    error.retry_after = 7
    post = Mock(
        side_effect=[error if failure == "network" else first, http_response(200, page)]
    )

    result = _get_continuation_info("http://url", post, {"max_attempts": 2})

    assert result == page
    assert waits == [(1, {"interruptible": False, "server_minimum": 7.0})]
