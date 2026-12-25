# SPDX-License-Identifier: MIT

from __future__ import annotations

from contextlib import closing
from json import JSONDecodeError
from types import SimpleNamespace

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError

import chat_downloader.sites.youtube.client_context as _yt_context
import chat_downloader.sites.youtube.client_requests_continuation as _yt_continuation
import chat_downloader.sites.youtube.client_requests_initial as _yt_initial
from chat_downloader.errors import (
    CaptchaChallengeRequired,
    IncompleteContinuationError,
    ParsingError,
    RetriesExceeded,
)
from chat_downloader.models import ChatRequest
from chat_downloader.sites.base import BaseChatDownloader

_SUCCESS_CONTINUATION_PAYLOAD = {
    "continuationContents": {"liveChatContinuation": {"actions": []}},
}
_WATCH_URL = "https://www.youtube.com/watch?v=test"


def _initial(session_get, params):
    return _yt_initial._get_initial_info(
        _WATCH_URL,
        session_get,
        params,
    )


def _continuation(session_post, params, *, browse=False, diagnostics=None):
    endpoint = "browse" if browse else "live_chat/get_live_chat"
    return _yt_continuation._get_continuation_info(
        f"https://www.youtube.com/youtubei/v1/{endpoint}",
        session_post,
        params,
        require_live_chat_continuation=not browse,
        diagnostics=diagnostics,
        json={"continuation": "abc"},
    )


def _page(status, text):
    return SimpleNamespace(status_code=status, text=text)


def _sequence(*responses):
    pending = iter(responses)
    calls = []

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        response = next(pending)
        if isinstance(response, Exception):
            raise response
        return response

    return request, calls


def test_get_innertube_context_normalizes_without_mutating_input() -> None:
    ytcfg = {
        "INNERTUBE_CONTEXT": {
            "client": {
                "hl": "fr",
                "timeZone": "Europe/Paris",
                "utcOffsetMinutes": 60,
                "visitorData": "visitor",
            },
        },
    }
    context = _yt_context._get_innertube_context(ytcfg)
    client = context["client"]
    assert isinstance(client, dict)
    assert client["hl"] == "en"
    assert client["timeZone"] == "UTC"
    assert client["utcOffsetMinutes"] == 0
    assert client["visitorData"] == "visitor"
    assert ytcfg["INNERTUBE_CONTEXT"]["client"]["hl"] == "fr"
    assert ytcfg["INNERTUBE_CONTEXT"]["client"]["timeZone"] == "Europe/Paris"


def test_generate_headers_includes_user_agent_and_bootstrap_logged_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ytcfg = {
        "INNERTUBE_CONTEXT_CLIENT_NAME": 1,
        "INNERTUBE_CLIENT_VERSION": "1.20260101.00.00",
        "LOGGED_IN": True,
        "INNERTUBE_CONTEXT": {
            "client": {"visitorData": "visitor123", "userAgent": "TestYTUA/1.0"},
        },
    }
    monkeypatch.setattr(_yt_context, "_generate_sapisidhash_header", lambda *_: "AUTH")
    with closing(BaseChatDownloader()) as session:
        headers = _yt_context._generate_headers(ytcfg, session)
    assert headers["x-goog-visitor-id"] == "visitor123"
    assert headers["user-agent"] == "TestYTUA/1.0"
    assert headers["x-youtube-bootstrap-logged-in"] == "true"
    assert headers["authorization"] == "AUTH"


@pytest.mark.parametrize(
    ("status", "payload", "typed_request"),
    [
        pytest.param(
            429,
            {"error": {"code": 429, "message": "Too Many Requests"}},
            False,
            id="http-429",
        ),
        pytest.param(
            429,
            {"error": {"code": 429, "message": "Too Many Requests"}},
            True,
            id="chat-request",
        ),
        pytest.param(200, {"responseContext": {}}, False, id="incomplete-body"),
        pytest.param(
            200,
            {"error": {"code": 500, "message": "Unknown error"}},
            False,
            id="json-error",
        ),
        pytest.param(None, OSError("network unreachable"), False, id="oserror"),
    ],
)
def test_get_continuation_info_retries(
    make_fake_http_response, status, payload, typed_request
):
    first = payload if status is None else make_fake_http_response(status, payload)
    request, calls = _sequence(
        first, make_fake_http_response(200, _SUCCESS_CONTINUATION_PAYLOAD)
    )
    params = (
        ChatRequest(url=_WATCH_URL, max_attempts=2)
        if typed_request
        else {"max_attempts": 2, "retry_timeout": 0}
    )
    assert _continuation(request, params) == _SUCCESS_CONTINUATION_PAYLOAD
    assert len(calls) == 2


def test_continuation_diagnostics_accumulate_retries_and_failure_categories(
    make_fake_http_response,
):
    def invalid_json():
        raise JSONDecodeError("bad JSON", "", 0)

    request, calls = _sequence(
        RequestsConnectionError("offline"),
        make_fake_http_response(503, {"error": {"code": 503}}),
        SimpleNamespace(status_code=200, text="bad JSON", json=invalid_json),
        make_fake_http_response(200, {"responseContext": {}}),
        make_fake_http_response(200, _SUCCESS_CONTINUATION_PAYLOAD),
        make_fake_http_response(200, _SUCCESS_CONTINUATION_PAYLOAD),
    )
    diagnostics = {}
    for _ in range(2):
        assert (
            _continuation(
                request,
                {"max_attempts": 5, "retry_timeout": 0},
                diagnostics=diagnostics,
            )
            == _SUCCESS_CONTINUATION_PAYLOAD
        )
    assert len(calls) == 6
    assert diagnostics == {
        "continuation_request_count": 6,
        "continuation_retry_count": 4,
        "http_error_count": 1,
        "network_error_count": 1,
        "json_error_count": 1,
    }
    assert all("diagnostics" not in kwargs for _, kwargs in calls)


@pytest.mark.parametrize(
    ("status", "text", "title", "typed_request"),
    [
        (500, "<html>server error</html>", "Server Error", False),
        (
            429,
            "<html><title>Too Many Requests</title></html>",
            "Too Many Requests",
            False,
        ),
        (500, "<html>server error</html>", "Server Error", True),
    ],
    ids=["http-500", "http-429", "chat-request"],
)
def test_get_initial_info_retries(monkeypatch, status, text, title, typed_request):
    success = '<script>var ytInitialData = {"contents":{}};</script>'
    request, calls = _sequence(_page(status, text), _page(200, success))
    monkeypatch.setattr(_yt_initial, "get_title_of_webpage", lambda _html: title)
    params = (
        ChatRequest(url=_WATCH_URL, max_attempts=2)
        if typed_request
        else {"max_attempts": 2, "retry_timeout": 0}
    )
    assert _initial(request, params) == ({"contents": {}}, {}, {})
    assert len(calls) == 2


def test_get_initial_info_raises_challenge_on_sorry_page(monkeypatch) -> None:
    response = _page(
        429,
        "<html><body>Our systems have detected unusual traffic from your "
        "computer network. <div class='g-recaptcha'></div></body></html>",
    )
    response.url = "https://www.google.com/sorry/index?continue=..."
    monkeypatch.setattr(_yt_initial, "get_title_of_webpage", lambda _html: _WATCH_URL)
    with pytest.raises(CaptchaChallengeRequired) as exc_info:
        _initial(
            lambda _url, **_kwargs: response,
            {"max_attempts": 2, "retry_timeout": 0},
        )
    assert "captcha/challenge" in str(exc_info.value)
    assert "--request_profile" in str(exc_info.value)


@pytest.mark.parametrize("request_path", ["initial", "continuation", "browse"])
def test_sorry_index_anchor_403_stops_after_one_attempt(
    make_fake_http_response, request_path
):
    response = make_fake_http_response(
        403, {}, text='<a href="/sorry/index">Continue</a>'
    )
    request, calls = _sequence(response, response)
    with pytest.raises(CaptchaChallengeRequired) as caught:
        if request_path == "initial":
            _initial(request, {"max_attempts": 2, "retry_timeout": 0})
        else:
            _continuation(
                request,
                {"max_attempts": 2, "retry_timeout": 0},
                browse=request_path == "browse",
            )
    assert len(calls) == 1
    assert "HTTP 403" in str(caught.value)
    assert "https://www.youtube.com/" in str(caught.value)
    assert "--request_profile" in str(caught.value)


@pytest.mark.parametrize("signal", ["url", "api-message", "http-503-body"])
def test_continuation_challenge_signals_stop_after_one_attempt(
    make_fake_http_response, signal
):
    response = make_fake_http_response(
        200 if signal == "api-message" else 503,
        {"error": {"code": 403, "message": "/sorry/index"}}
        if signal == "api-message"
        else {},
        text="Please verify you are human" if signal == "http-503-body" else "",
    )
    if signal == "url":
        response.url = "https://www.google.com/sorry/index"
    request, calls = _sequence(response, response)
    with pytest.raises(CaptchaChallengeRequired) as caught:
        _continuation(request, {"max_attempts": 2, "retry_timeout": 0})
    assert len(calls) == 1
    assert (
        "Endpoint: https://www.youtube.com/youtubei/v1/live_chat/get_live_chat"
        in str(caught.value)
    )
    assert "--request_profile" in str(caught.value)


@pytest.mark.parametrize("request_path", ["initial", "continuation", "browse"])
def test_ordinary_403_retries_before_success(make_fake_http_response, request_path):
    request, calls = _sequence(
        make_fake_http_response(403, {}, text="Forbidden"),
        make_fake_http_response(
            200,
            _SUCCESS_CONTINUATION_PAYLOAD,
            text='<script id="yt-initial-data">{"contents": {}}</script>',
        ),
    )
    params = {"max_attempts": 2, "retry_timeout": 0}
    if request_path == "initial":
        assert _initial(request, params) == ({"contents": {}}, {}, {})
    else:
        assert (
            _continuation(request, params, browse=request_path == "browse")
            == _SUCCESS_CONTINUATION_PAYLOAD
        )
    assert len(calls) == 2


def test_get_initial_info_raises_retries_exceeded_when_attempt_loop_exits(monkeypatch):
    request, calls = _sequence()
    monkeypatch.setattr(
        ChatRequest,
        "from_kwargs",
        classmethod(
            lambda _cls, **_kwargs: SimpleNamespace(max_attempts=0, retry_timeout=None)
        ),
    )
    with pytest.raises(RetriesExceeded) as exc_info:
        _initial(request, {})
    assert calls == []
    assert "Retries exhausted after 0 attempt(s)" in str(exc_info.value)


@pytest.mark.parametrize(
    ("status", "payload", "attempts", "error", "fragments"),
    [
        pytest.param(
            429,
            {},
            2,
            RetriesExceeded,
            ["Retries exhausted", "2 attempt(s)", "live_chat"],
            id="http-429",
        ),
        pytest.param(
            500,
            {},
            1,
            RetriesExceeded,
            ["Retries exhausted", "1 attempt(s)"],
            id="http-500",
        ),
        pytest.param(
            200,
            {"error": {"code": 429, "message": "Rate limited"}},
            2,
            RetriesExceeded,
            ["Retries exhausted", "Rate limited"],
            id="json-429",
        ),
        pytest.param(
            200,
            {"responseContext": {}},
            1,
            IncompleteContinuationError,
            [
                "Missing continuationContents.liveChatContinuation",
                "Summary:",
                "top_level_keys",
            ],
            id="incomplete-body",
        ),
    ],
)
def test_get_continuation_info_exhausted(
    make_fake_http_response, status, payload, attempts, error, fragments
):
    def request(_url, **_kwargs):
        return make_fake_http_response(status, payload)

    with pytest.raises(error) as exc_info:
        _continuation(request, {"max_attempts": attempts, "retry_timeout": 0})
    for fragment in fragments:
        assert fragment in str(exc_info.value)


def test_get_continuation_info_handles_json_decode_before_response() -> None:
    request, _ = _sequence(JSONDecodeError("bad json", "", 0))
    with pytest.raises(RetriesExceeded) as exc_info:
        _continuation(request, {"max_attempts": 1})
    assert "Unable to parse JSON" in str(exc_info.value)


@pytest.mark.parametrize(
    ("payload", "browse"),
    [
        pytest.param(
            {"error": {"code": 400, "message": "Replay disabled"}},
            False,
            id="non-retryable-api-error",
        ),
        pytest.param(
            {
                "onResponseReceivedActions": [
                    {"appendContinuationItemsAction": {"continuationItems": []}}
                ]
            },
            True,
            id="browse",
        ),
        pytest.param({}, True, id="browse-empty-body"),
        pytest.param(
            {"continuationContents": {"liveChatContinuation": {}}},
            True,
            id="browse-empty-live-chat-block",
        ),
        pytest.param(
            {"continuationContents": {"liveChatContinuation": []}},
            True,
            id="browse-wrong-live-chat-block-type",
        ),
    ],
)
def test_get_continuation_info_returns_payload(
    make_fake_http_response, payload, browse
):
    assert (
        _continuation(
            lambda _url, **_kwargs: make_fake_http_response(200, payload),
            {"max_attempts": 1, "retry_timeout": 0},
            browse=browse,
        )
        == payload
    )


@pytest.mark.parametrize(
    ("status", "payload", "response_kwargs"),
    [
        pytest.param(
            429,
            {"error": {"code": 429, "message": "Too Many Requests"}},
            {"text": "<html>captcha challenge required</html>"},
            id="http-challenge",
        ),
        pytest.param(
            200,
            {"error": {"code": 403, "message": "Please verify you are human"}},
            {},
            id="json-challenge",
        ),
    ],
)
def test_get_continuation_info_raises_challenge(
    make_fake_http_response, status, payload, response_kwargs
):
    with pytest.raises(CaptchaChallengeRequired) as exc_info:
        _continuation(
            lambda _url, **_kwargs: make_fake_http_response(
                status, payload, **response_kwargs
            ),
            {"max_attempts": 1, "retry_timeout": 0},
        )
    if response_kwargs:
        assert "--request_profile" in str(exc_info.value)


@pytest.mark.parametrize(
    ("status", "text", "title", "fragments"),
    [
        (
            503,
            "<html>service unavailable</html>",
            "503 Error",
            ["Last error: 503 Error"],
        ),
        (
            429,
            "<html><title>Too Many Requests</title></html>",
            "Too Many Requests",
            ["Retries exhausted", "Too Many Requests"],
        ),
    ],
)
def test_get_initial_info_exhausted(monkeypatch, status, text, title, fragments):
    request, calls = _sequence(_page(status, text), _page(status, text))
    monkeypatch.setattr(_yt_initial, "get_title_of_webpage", lambda _html: title)
    with pytest.raises(RetriesExceeded) as exc_info:
        _initial(request, {"max_attempts": 2, "retry_timeout": 0})
    assert len(calls) == 2
    for fragment in fragments:
        assert fragment in str(exc_info.value)


@pytest.mark.parametrize("title", ["Service busy", None])
@pytest.mark.parametrize(
    ("status", "label"),
    [
        (403, "Retriable HTTP error"),
        (429, "Retriable HTTP error"),
        (500, "Server error"),
        (503, "Server error"),
    ],
)
def test_initial_page_errors_keep_labels_and_detail(caplog, status, label, title):
    caplog.set_level("WARNING", logger="chat_downloader")
    page = _page(status, f"<title>{title}</title>" if title else "<html></html>")
    detail = title or f"HTTP {status}"
    request, calls = _sequence(page, page)
    with pytest.raises(RetriesExceeded) as exc_info:
        _initial(request, {"max_attempts": 2, "retry_timeout": 0})
    assert len(calls) == 2
    assert caplog.messages == [
        f"{label} (attempt 1/2): {detail}",
        f"{label} (attempt 2/2): {detail}",
    ]
    assert str(exc_info.value) == (
        f"Retries exhausted after 2 attempt(s) fetching: {_WATCH_URL}. "
        f"Last error: {detail}"
    )


def test_get_initial_info_raises_retries_exceeded_on_network_error() -> None:
    request, _ = _sequence(RequestsConnectionError("connection refused"))
    with pytest.raises(RequestsConnectionError):
        _initial(request, {"max_attempts": 1})


@pytest.mark.parametrize(
    ("final_url", "host"),
    [
        ("https://m.youtube.com/watch?token=PRIVATE_SENTINEL", "m.youtube.com"),
        (
            "https://user:PRIVATE_SENTINEL@www.google.com/sorry/private",
            "www.google.com",
        ),
        ("https://PRIVATE_SENTINEL.example/private?token=PRIVATE_SENTINEL", "other"),
        ("https://[PRIVATE_SENTINEL", "other"),
        (None, "www.youtube.com"),
        ("", "other"),
    ],
)
def test_initial_page_diagnostics_report_safe_final_host(final_url, host, caplog):
    caplog.set_level("DEBUG", logger="chat_downloader")
    result = SimpleNamespace(status_code=200, text="<html></html>", url=final_url)
    with pytest.raises(ParsingError):
        _initial(lambda _, **_kwargs: result, None)
    assert f"HTTP 200; final_host={host}" in caplog.text
    assert "PRIVATE_SENTINEL" not in caplog.text
