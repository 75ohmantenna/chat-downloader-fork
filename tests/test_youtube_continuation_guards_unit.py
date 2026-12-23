# SPDX-License-Identifier: MIT

"""Guards on the YouTube continuation loop: no-progress + bounded fallbacks."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from chat_downloader.errors import (
    IncompleteContinuationError,
    NoContinuation,
)
from tests.youtube_third_helpers import live_loop, response


@pytest.fixture(autouse=True)
def _disable_polling_sleep(monkeypatch) -> None:
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.polling_sleep",
        lambda _seconds: None,
    )


def test_continuation_loop_raises_after_repeated_empty_polls_with_stale_token(
    monkeypatch,
) -> None:
    """Empty actions + token stays the same → NoContinuation after 5 polls."""
    page = response(
        continuations=[
            {"invalidationContinuationData": {"continuation": "token", "timeoutMs": 1}}
        ]
    )
    pages = iter([page] * 5)
    tokens = []

    def fetch(*_args, **kwargs):
        tokens.append(kwargs["json"]["continuation"])
        return next(pages)

    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info", fetch
    )
    with pytest.raises(NoContinuation, match="No progress"):
        list(live_loop().run())

    assert tokens == ["token"] * 5


@pytest.mark.parametrize(
    ("actions", "next_token"), [([{}], "token"), ([], "next")], ids=["action", "token"]
)
def test_live_progress_resets_stalls(monkeypatch, actions, next_token):
    def page(token, items=()):
        return response(
            items, continuations=[{"timedContinuationData": {"continuation": token}}]
        )

    fetch = Mock(
        side_effect=[
            page("token"),
            page(next_token, actions),
            page(next_token),
            page(next_token),
        ]
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info", fetch
    )
    loop = live_loop()
    loop.progress.max_no_progress_polls = 2
    with pytest.raises(NoContinuation, match="No progress"):
        list(loop.run())

    tokens = [call.kwargs["json"]["continuation"] for call in fetch.call_args_list]
    assert tokens == ["token", "token", next_token, next_token]
    assert loop.progress.no_progress_count == 2


def test_continuation_loop_bounded_profile_fallbacks(monkeypatch, caplog) -> None:
    """If IncompleteContinuationError fires forever, give up after the cap."""
    fallback_calls: list[int] = []

    def fake_fallback(_downloader, _reason) -> bool:
        fallback_calls.append(1)
        return True

    fetch = Mock(
        side_effect=[IncompleteContinuationError("repeated") for _ in range(4)]
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info", fetch
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._ContinuationLoop._attempt_profile_fallback",
        fake_fallback,
    )

    with pytest.raises(IncompleteContinuationError, match="repeated"):
        list(live_loop().run())

    assert fetch.call_count == 4
    assert len(fallback_calls) == 3
    assert (
        "Cannot retry after repeated incomplete continuation responses" in caplog.text
    )
