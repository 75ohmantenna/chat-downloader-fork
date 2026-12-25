# SPDX-License-Identifier: MIT

"""Unit tests for continuation request errors and malformed payloads."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from chat_downloader.errors import (
    CaptchaChallengeRequired,
    IncompleteContinuationError,
    ParsingError,
    RetriesExceeded,
)
from chat_downloader.sites.youtube.client_requests_errors import (
    _ContinuationAttempt,
    _handle_http_error,
    _handle_json_api_error,
    _is_retryable_status,
)
from chat_downloader.sites.youtube.client_requests_initial import (
    _get_initial_info,
)
from chat_downloader.sites.youtube.continuations import _extract_next_continuation
from chat_downloader.utils.retry_utils import RetryPolicy
from tests.youtube_third_helpers import http_response


def _attempt(number=1):
    policy = RetryPolicy(max_attempts=3, retry_timeout=0, interruptible_retry=False)
    return _ContinuationAttempt("https://my.endpoint/chat", number, policy)


def _make_response(status_code=200, json_body=None, text=""):
    return http_response(status_code, {} if json_body is None else json_body, text)


@pytest.mark.parametrize(
    "response",
    [
        _make_response(403, {"error": {"message": "captcha required"}}),
        _make_response(503, text="Please verify you are human to continue."),
    ],
)
def test_http_challenge_raises(response) -> None:
    with pytest.raises(CaptchaChallengeRequired):
        _handle_http_error(response, _attempt())


def test_json_challenge_raises() -> None:
    with pytest.raises(CaptchaChallengeRequired):
        _handle_json_api_error(
            {"code": 403, "message": "recaptcha challenge required"}, _attempt()
        )


@pytest.mark.parametrize(
    ("handler", "payload"),
    [
        (_handle_http_error, _make_response(429)),
        (_handle_json_api_error, {"code": 429, "message": "Rate limit exceeded"}),
        (_handle_json_api_error, {"code": 0, "message": "Unknown error occurred"}),
    ],
)
def test_retryable_error_waits_and_continues(handler, payload) -> None:
    policy = MagicMock(spec=RetryPolicy, max_attempts=3)
    policy.can_retry.return_value = True
    assert handler(payload, _ContinuationAttempt("https://url/", 1, policy)) is True
    policy.wait.assert_called_once()


def test_http_error_exhausts_retries() -> None:
    with pytest.raises(RetriesExceeded):
        _handle_http_error(_make_response(500), _attempt(3))


def test_terminal_http_error_returns_false() -> None:
    assert _handle_http_error(_make_response(400), _attempt()) is False


def test_retry_wait_is_not_interruptible() -> None:
    policy = MagicMock(spec=RetryPolicy, max_attempts=3)
    policy.can_retry.return_value = True
    _ContinuationAttempt("https://url/", 1, policy).wait_or_raise("some error")
    policy.wait.assert_called_once_with(1, interruptible=False, server_minimum=None)


def test_exhausted_retry_error_includes_reason_and_url() -> None:
    with pytest.raises(RetriesExceeded) as exc:
        _attempt(3).wait_or_raise("some error")
    assert "some error" in str(exc.value)
    assert "https://my.endpoint/chat" in str(exc.value)


@pytest.mark.parametrize("value", [None, "403"])
def test_retryable_status_ignores_non_integers(value) -> None:
    assert _is_retryable_status(value) is False


@pytest.mark.parametrize("entry", [{}, "not-a-dict", {"someKey": "not_a_dict"}])
def test_extract_next_continuation_rejects_only_malformed_entries(entry) -> None:
    with pytest.raises(IncompleteContinuationError, match="no usable token"):
        _extract_next_continuation({"continuations": [entry]})


def test_get_initial_info_raises_parsing_error_when_html_unparseable() -> None:
    response = http_response(text="<html>nothing useful</html>")
    with pytest.raises(ParsingError, match="Unable to parse initial video data"):
        _get_initial_info(
            url="https://www.youtube.com/watch?v=abc",
            session_get=MagicMock(return_value=response),
            params=None,
        )
