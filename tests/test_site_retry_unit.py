# SPDX-License-Identifier: MIT
from __future__ import annotations

from json import JSONDecodeError

import pytest

from chat_downloader.errors import RetriesExceeded
from chat_downloader.models import ChatRequest
from chat_downloader.sites import retry as site_retry
from chat_downloader.utils import retry_utils


@pytest.fixture
def retry_events(monkeypatch):
    logs, sleeps = [], []
    monkeypatch.setattr(
        site_retry, "log", lambda level, value: logs.append((level, value))
    )
    monkeypatch.setattr(site_retry, "polling_sleep", sleeps.append)
    return logs, sleeps


@pytest.mark.parametrize(
    ("text", "attempt", "limit", "typed"),
    [("prefix", 1, 3, False), (("prefix",), 1, 2, False), (None, 2, 4, True)],
)
def test_retry_text_and_typed_policy(retry_events, text, attempt, limit, typed):
    policy = {"max_attempts": limit, "retry_timeout": 0, "interruptible_retry": False}
    options = (
        {"request": ChatRequest(url="https://example.invalid/watch?v=1", **policy)}
        if typed
        else policy
    )
    site_retry.retry(
        attempt_number=attempt, error=ConnectionError("offline"), text=text, **options
    )
    logs, sleeps = retry_events
    prefix = ["prefix"] if text else []
    assert logs == [
        (
            "warning",
            [
                *prefix,
                f"Retry #{attempt}/{limit} (sleep for 0.0s). offline (ConnectionError)",
            ],
        )
    ]
    assert sleeps == [0.0]


def test_retry_json_decode_does_not_log_response_document(retry_events):
    error = JSONDecodeError("invalid JSON", "<title>PRIVATE_CHAT_SENTINEL</title>", 4)
    site_retry.retry(
        attempt_number=1,
        max_attempts=2,
        error=error,
        retry_timeout=0,
        interruptible_retry=False,
    )
    logs, sleeps = retry_events
    assert "PRIVATE_CHAT_SENTINEL" not in str(logs)
    assert any(level == "warning" for level, _value in logs)
    assert sleeps == [0.0]


@pytest.mark.parametrize("reconnect", [False, True])
@pytest.mark.parametrize(
    ("minimum", "terminal", "expected"),
    [(None, False, 1.25), (5, True, 5.0), (1, True, 1.25)],
)
def test_retry_logs_the_actual_wait(
    monkeypatch, retry_events, reconnect, minimum, terminal, expected
):
    delays = iter([1.25, 1.75])
    monkeypatch.setattr(retry_utils, "backoff_seconds", lambda *_: next(delays))
    monkeypatch.setattr(retry_utils, "stdin_is_interactive", lambda: terminal)
    request = ChatRequest(max_attempts=3)
    error = ConnectionError("unavailable")
    error.retry_after = minimum
    if reconnect:
        site_retry.wait_for_reconnect(
            2, error=error, request=request, provider="Twitch IRC"
        )
    else:
        site_retry.retry(2, error=error, request=request)
    logs, sleeps = retry_events
    assert sleeps == [expected]
    assert f"(sleep for {expected}s)" in str(logs)
    assert "press Enter" not in str(logs)
    assert next(delays) == 1.75


@pytest.mark.parametrize(
    ("timeout", "description"),
    [(-1, "(require interactive input)"), (2, "(sleep for 2.0s or press Enter)")],
)
def test_retry_announces_interactive_input_before_prompting(
    monkeypatch, retry_events, timeout, description
):
    logs, sleeps = retry_events
    monkeypatch.setattr(retry_utils, "stdin_is_interactive", lambda: True)
    prompts = []

    def prompt(*args, **kwargs):
        assert description in str(logs)
        prompts.append((args, kwargs))

    monkeypatch.setattr(retry_utils, "timed_input", prompt)
    site_retry.retry(1, max_attempts=2, retry_timeout=timeout)
    assert len(prompts) == 1
    assert not sleeps


def test_attempt_numbers_rejects_non_positive_limits():
    with pytest.raises(RetriesExceeded):
        site_retry._attempt_numbers(0)


def test_attempt_numbers_returns_1_indexed_range():
    assert list(site_retry._attempt_numbers(3)) == [1, 2, 3]
