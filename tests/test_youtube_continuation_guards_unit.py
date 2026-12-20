# SPDX-License-Identifier: MIT

"""Guards on the YouTube continuation loop: no-progress + bounded fallbacks."""

from __future__ import annotations

from http.cookiejar import CookieJar
from types import SimpleNamespace

import pytest

from chat_downloader.errors import (
    IncompleteContinuationError,
    NoContinuation,
)
from chat_downloader.models import ChatRequest
from chat_downloader.sites.youtube.continuation import (
    ContinuationLoopState,
    _ContinuationLoop,
)


@pytest.fixture(autouse=True)
def _disable_polling_sleep(monkeypatch) -> None:
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.polling_sleep",
        lambda _seconds: None,
    )


class _DummySession:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.cookies = CookieJar()


class _DummyDownloader:
    def __init__(self) -> None:
        self.session = _DummySession()
        self._session_post = object()
        self._request_profile = "youtube_web"
        self._auto_profile_fallback = True

    def update_session_headers(self, headers) -> None:
        self.session.headers.update(headers)

    def replace_session_headers(self, headers, managed_names) -> None:
        for name in managed_names:
            self.session.headers.pop(name, None)
        self.update_session_headers(headers)

    def apply_request_profile(self, profile_name: str) -> bool:
        self._request_profile = profile_name
        return True


def _stub_loop_dependencies(
    monkeypatch,
    *,
    yt_info: dict,
    advance_returns: bool = False,
) -> None:
    """Wire enough fakes to drive _get_chat_messages without real HTTP."""
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._ContinuationLoop._build_context",
        lambda *_a, **_kw: SimpleNamespace(
            continuation_url="https://example.test/c",
            innertube_context={"client": {}},
            msg_filter=None,
            time_filter=None,
            loop_state=ContinuationLoopState(continuation="token"),
            live_start_time_ms=0,
            is_replay=False,
            offset=None,
        ),
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.build_continuation_params",
        lambda *_a, **_kw: {"continuation": "token"},
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info",
        lambda *_a, **_kw: yt_info,
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._ContinuationLoop._handle_continuation_response",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._advance_continuation_loop",
        lambda *_a, **_kw: advance_returns,
    )


def test_continuation_loop_raises_after_repeated_empty_polls_with_stale_token(
    monkeypatch,
) -> None:
    """Empty actions + token stays the same → NoContinuation after 5 polls."""
    empty_info = {
        "continuationContents": {"liveChatContinuation": {"actions": []}},
    }
    _stub_loop_dependencies(monkeypatch, yt_info=empty_info)

    with pytest.raises(NoContinuation, match="No progress"):
        list(
            _ContinuationLoop(
                _DummyDownloader(),
                {
                    "continuation_info": {"Live chat": "token"},
                    "status": "live",
                },
                {"INNERTUBE_API_KEY": "key"},
                ChatRequest(
                    url="https://www.youtube.com/watch?v=abc",
                    chat_type="live",
                    message_groups=["messages"],
                ),
            ).run()
        )


def test_continuation_loop_bounded_profile_fallbacks(monkeypatch, caplog) -> None:
    """If IncompleteContinuationError fires forever, give up after the cap."""
    fallback_calls: list[int] = []

    def fake_fallback(_downloader, _reason) -> bool:
        fallback_calls.append(1)
        return True

    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._ContinuationLoop._build_context",
        lambda *_a, **_kw: SimpleNamespace(
            continuation_url="https://example.test/c",
            innertube_context={"client": {}},
            msg_filter=None,
            time_filter=None,
            loop_state=ContinuationLoopState(continuation="token"),
            live_start_time_ms=0,
            is_replay=False,
            offset=None,
        ),
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.build_continuation_params",
        lambda *_a, **_kw: {"continuation": "token"},
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._get_continuation_info",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            IncompleteContinuationError("repeated")
        ),
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._ContinuationLoop._attempt_profile_fallback",
        fake_fallback,
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation._profiled_innertube_context",
        lambda *_a, **_kw: {"client": {}},
    )

    with pytest.raises(IncompleteContinuationError, match="repeated"):
        list(
            _ContinuationLoop(
                _DummyDownloader(),
                {
                    "continuation_info": {"Live chat": "token"},
                    "status": "live",
                },
                {"INNERTUBE_API_KEY": "key"},
                ChatRequest(
                    url="https://www.youtube.com/watch?v=abc",
                    chat_type="live",
                    message_groups=["messages"],
                ),
            ).run()
        )

    # Three fallbacks were attempted (cap), then the fourth attempt
    # surfaced the error without another fallback call.
    assert len(fallback_calls) == 3
    assert (
        "Cannot retry after repeated incomplete continuation responses" in caplog.text
    )
