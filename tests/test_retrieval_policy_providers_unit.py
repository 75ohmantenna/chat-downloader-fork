# SPDX-License-Identifier: MIT

"""Provider behavior under a retrieval policy, and unchanged without one."""

from __future__ import annotations

import gc
import gzip
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import tracemalloc
import weakref
from contextlib import contextmanager, nullcontext, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from curl_cffi import CurlInfo, CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import Headers
from curl_cffi.requests import Response as CurlResponse
from requests.exceptions import Timeout
from urllib3 import HTTPConnectionPool, HTTPResponse
from websocket import (
    WebSocketBadStatusException,
    WebSocketTimeoutException,
    _handshake,
)
from websocket._cookiejar import SimpleCookieJar

from chat_downloader.errors import (
    CaptchaChallengeRequired,
    ChatDownloaderError,
    NoContinuation,
)
from chat_downloader.models import ChatRequest
from chat_downloader.sites import http_content
from chat_downloader.sites.http_content import UnsupportedEncoding
from chat_downloader.sites.http_deadline import _RequestDeadlineExceeded
from chat_downloader.sites.http_framing import FramedResponse, MalformedResponse
from chat_downloader.sites.kick import (
    api_client,
    centrifugo_transport,
    clip_service,
    history,
    http_response,
    http_session,
    live_recovery,
    live_service,
    replay_service,
    resource_limits,
    websocket_transport,
)
from chat_downloader.sites.kick import errors as kick_errors
from chat_downloader.sites.kick import public_state as ps
from chat_downloader.sites.kick import public_transport as pt
from chat_downloader.sites.kick import realtime_connection as rc
from chat_downloader.sites.kick.api_client import KickApiClient
from chat_downloader.sites.kick.centrifugo_transport import KickCentrifugoTransport
from chat_downloader.sites.kick.constants import PUSHER_SUBSCRIPTION_SUCCEEDED
from chat_downloader.sites.kick.errors import (
    KickError,
    KickResourceLimit,
    KickServerError,
)
from chat_downloader.sites.kick.extractor import KickChatDownloader
from chat_downloader.sites.kick.live_counters import LIVE_OUTCOMES
from chat_downloader.sites.kick.live_recovery import LiveHistoryRecovery
from chat_downloader.sites.kick.negotiated_pusher_transport import (
    _NegotiatedPusherTransport,
)
from chat_downloader.sites.models import Chat
from chat_downloader.sites.twitch import (
    graphql_client,
    irc_framing,
    irc_transport,
)
from chat_downloader.sites.twitch import live_service as twitch_live_service
from chat_downloader.sites.twitch import replay_service as twitch_replay
from chat_downloader.sites.twitch.extractor import TwitchChatDownloader
from chat_downloader.sites.twitch.irc_diagnostics import _TwitchLiveDiagnostics
from chat_downloader.sites.twitch.types import BadgeSet
from chat_downloader.sites.youtube import (
    client_requests_bootstrap,
    client_requests_initial,
)
from chat_downloader.sites.youtube import continuation as continuation_module
from chat_downloader.sites.youtube.chat_users_retrieval import (
    YouTubeChatUsersRetrievalMixin,
)
from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader
from chat_downloader.sites.youtube.parsing.actions_router import (
    count_action_occurrences,
    iter_action_occurrences,
)
from chat_downloader.sites.youtube.video_initialization import (
    _enrich_chat_submenus,
)
from chat_downloader.utils import retrieval_policy as rp
from chat_downloader.utils.retrieval_policy import (
    active_policy,
    charge,
    end_retrieval,
    hold_delivery,
    observe_live,
    release_delivery,
)
from chat_downloader.utils.timed_generator import _PollingCancelled
from tests.kick_helpers import (
    FakeDownloader,
    FakeKickSession,
    FakeResponse,
    FakeWebSocket,
    message_page,
    pusher_frame,
    raw_message,
)
from tests.policy_helpers import bounded_retrieval
from tests.twitch_third_helpers import (
    ScriptedLiveIRC,
    chat_request,
    gql_comment,
    irc_control,
    irc_frame,
    live_messages,
    stream_messages,
)
from tests.youtube_third_helpers import http_response as youtube_response
from tests.youtube_third_helpers import (
    item_action,
    live_loop,
    response,
    returns,
    script_pages,
    submenu_item,
    wrap,
)


def eventually(condition):
    """Wait for another thread to bring about a condition."""
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.001)


@contextmanager
def watched_releases(monkeypatch, bounded):
    """Note the last observation and any loss right after each release."""
    states = []
    release = rp.RetrievalPolicy.release

    def watch(self, count=1):
        release(self, count)
        states.append((bounded.observed[-1:], self.record_loss))

    with monkeypatch.context() as patched:
        patched.setattr(rp.RetrievalPolicy, "release", watch)
        yield states


JOINED = (
    ":justinfan67420.tmi.twitch.tv 366 justinfan67420 #example :End of /NAMES list\r\n"
)


# --- HTTP bodies and cookies ------------------------------------------------


class HttpSocket:
    """Serve one HTTP response from memory, as much at a time as fits."""

    def __init__(self, data):
        self.input = io.BytesIO(data)

    def makefile(self, *_args, **_options):
        return io.BytesIO()

    def gettimeout(self):
        return None

    def settimeout(self, _timeout):
        pass

    def recv_into(self, buffer):
        return self.input.readinto(buffer)


@contextmanager
def scripted_http(monkeypatch, *responses):
    """Answer the real Requests stack from a socket and record both directions."""
    wire, remaining = SimpleNamespace(sent=[], received=0), list(responses)

    def urlopen(_pool, *_args, headers, **_kwargs):
        wire.sent.append({name.lower(): value for name, value in headers.items()})
        status, fields, body = remaining.pop(0)
        if ("Transfer-Encoding", "chunked") not in fields:
            fields = [*fields, ("Content-Length", str(len(body)))]
        lines = [f"HTTP/1.1 {status} OK", *map(": ".join, fields), "", ""]
        data = "\r\n".join(lines).encode() + body
        wire.received += len(data)
        native = FramedResponse(HttpSocket(data))
        native.begin()
        return HTTPResponse(
            body=native,
            headers=dict(fields),
            status=status,
            preload_content=False,
            decode_content=False,
            original_response=native,
        )

    monkeypatch.setattr(HTTPConnectionPool, "urlopen", urlopen)
    yield wire


SET_COOKIE = ("Set-Cookie", "VISITOR=abc; Domain=.youtube.com; Path=/; Secure")


def test_bounded_retrieval_stores_and_sends_no_cookie(monkeypatch):
    pages = [
        (200, [SET_COOKIE], b"one"),
        (302, [SET_COOKIE, ("Location", "https://www.youtube.com/next")], b""),
        (200, [SET_COOKIE], b"two"),
        (200, [], b"three"),
    ]
    with (
        scripted_http(monkeypatch, *pages) as wire,
        bounded_retrieval() as bounded,
    ):
        site = YouTubeChatDownloader(proxy="")
        try:
            assert list(site.session.cookies) == []
            assert site._session_get("https://www.youtube.com/a").text == "one"
            assert (
                site._session_get(
                    "https://www.youtube.com/b", allow_redirects=True
                ).text
                == "two"
            )
            assert site._session_post("https://www.youtube.com/c").text == "three"
            assert list(site.session.cookies) == []
        finally:
            site.close()
        assert bounded.policy.received_bytes == wire.received
    assert len(wire.sent) == 4
    for headers in wire.sent:
        assert not {"cookie", "authorization"} & set(headers)


@pytest.mark.parametrize("bounded_call", [False, True])
def test_a_response_holds_no_cookie_under_a_policy(monkeypatch, bounded_call):
    redirect = [SET_COOKIE, ("Location", "https://www.youtube.com/next")]
    pages = [(200, [SET_COOKIE], b"one"), (302, redirect, b"")]
    with (
        scripted_http(monkeypatch, *pages),
        bounded_retrieval() if bounded_call else nullcontext(),
    ):
        site = YouTubeChatDownloader(proxy="")
        try:
            page = site.session.get("https://www.youtube.com/a")
            moved = site.session.get("https://www.youtube.com/b", allow_redirects=False)
        finally:
            site.close()
    kept = not bounded_call
    assert moved.next.url == "https://www.youtube.com/next"
    assert ("Cookie" in moved.next.headers) is kept
    for answer in (page, moved):
        assert bool(list(answer.cookies)) is kept
        assert ("Set-Cookie" in answer.headers) is kept


EIGHT_MIB = 8 * 1024 * 1024


@pytest.mark.parametrize("excess", [0, 1])
def test_the_ceiling_of_eight_mebibytes_is_exact(monkeypatch, excess):
    head = len(f"HTTP/1.1 200 OK\r\nContent-Length: {EIGHT_MIB}\r\n\r\n")
    pages = [(200, [], b"x" * (EIGHT_MIB - head + excess))]
    with (
        scripted_http(monkeypatch, *pages),
        bounded_retrieval(body_bytes=EIGHT_MIB, received_bytes=10**9) as bounded,
    ):
        site = TwitchChatDownloader(proxy="")
        try:
            with pytest.raises(_PollingCancelled) if excess else nullcontext():
                assert len(site._session_get("https://gql.twitch.tv/gql").content)
        finally:
            site.close()
        assert bounded.policy.received_bytes == EIGHT_MIB + excess
        assert bounded.reasons == ["resource_limit"] * excess


def test_ordinary_retrieval_keeps_youtube_preferences_and_cookies(monkeypatch):
    pages = [(200, [SET_COOKIE], b"one"), (200, [], b"two")]
    with scripted_http(monkeypatch, *pages) as wire:
        site = YouTubeChatDownloader(proxy="")
        try:
            site._session_get("https://www.youtube.com/a")
            site._session_get("https://www.youtube.com/b")
        finally:
            site.close()
    first, second = (headers["cookie"] for headers in wire.sent)
    assert "PREF=" in first
    assert "SOCS=" in first
    assert "VISITOR" not in first
    assert "VISITOR=abc" in second


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_a_body_above_its_ceiling_stops_retrieval(monkeypatch, encoding):
    body = b"x" * 5_000
    wire = gzip.compress(body) if encoding == "gzip" else body
    pages = [(200, [("Content-Encoding", encoding)], wire)]
    with (
        scripted_http(monkeypatch, *pages),
        bounded_retrieval(body_bytes=4_999) as bounded,
    ):
        site = TwitchChatDownloader(proxy="")
        try:
            with pytest.raises(_PollingCancelled):
                site._session_get("https://gql.twitch.tv/gql")
        finally:
            site.close()
        assert bounded.reasons == ["resource_limit"]


@pytest.mark.parametrize(
    ("encoding", "checks"), [("identity", 1), ("gzip", 1), ("gzip", 2)]
)
def test_a_part_that_arrives_too_late_is_charged(monkeypatch, encoding, checks):
    body = os.urandom(5_000)
    wire = gzip.compress(body) if encoding == "gzip" else body
    page = (200, [("Content-Encoding", encoding)], wire)
    for ceiling, error in ((10**6, Timeout), (4, _PollingCancelled)):
        budget = Mock()
        budget.remaining.side_effect = [1] * checks + [_RequestDeadlineExceeded()]
        monkeypatch.setattr(http_content, "current_budget", lambda b=budget: b)
        with (
            scripted_http(monkeypatch, page) as answers,
            bounded_retrieval(received_bytes=ceiling) as bounded,
        ):
            site = TwitchChatDownloader(proxy="")
            try:
                with pytest.raises(error):
                    site._session_get("https://gql.twitch.tv/gql")
            finally:
                site.close()
            assert bounded.policy.received_bytes == answers.received
            assert bounded.reasons == ([] if error is Timeout else ["resource_limit"])


LOCATION = ("Location", "https://www.youtube.com/next")
CHUNKED = ("Transfer-Encoding", "chunked")


@pytest.mark.parametrize(
    ("status", "fields", "body", "error"),
    [
        (200, [], b"x" * 4_000, None),
        (200, [CHUNKED], b"fa0\r\n" + b"x" * 4_000 + b"\r\n0\r\n\r\n", None),
        (302, [LOCATION], b"x" * 4_000, None),
        (200, [("Content-Encoding", "br")], b"x" * 4_000, UnsupportedEncoding),
        (200, [("Content-Type", "text")], b"x" * 4_000, MalformedResponse),
        (200, [("Set-Cookie", "a=b; Max-Age=c")], b"x" * 4_000, MalformedResponse),
        (204, [], b"x" * 4_000, MalformedResponse),
    ],
    ids=["identity", "chunked", "redirect", "encoding", "type", "cookie", "surplus"],
)
def test_a_response_is_charged_once_even_if_nothing_reads_its_body(
    monkeypatch, status, fields, body, error
):
    """The client reads ahead, also in a response that it then refuses."""
    for ceiling in (10_000, 3_000):
        limited = _PollingCancelled if ceiling < len(body) else error
        with (
            scripted_http(monkeypatch, (status, fields, body)) as wire,
            bounded_retrieval(received_bytes=ceiling) as bounded,
        ):
            site = YouTubeChatDownloader(proxy="")
            try:
                with pytest.raises(limited) if limited else nullcontext():
                    site.session.get("https://www.youtube.com/a", allow_redirects=False)
            finally:
                site.close()
            assert bounded.policy.received_bytes == wire.received
            stopped = limited is _PollingCancelled
            assert bounded.reasons == ["resource_limit"] * stopped


def test_input_that_decodes_to_nothing_is_charged(monkeypatch):
    wire = gzip.compress(b"") * 300
    page = (200, [("Content-Encoding", "gzip")], wire)
    with scripted_http(monkeypatch, page) as answers, bounded_retrieval() as bounded:
        site = TwitchChatDownloader(proxy="")
        try:
            assert site._session_get("https://gql.twitch.tv/gql").content == b""
        finally:
            site.close()
        assert bounded.policy.received_bytes == answers.received > len(wire)


# --- Kick HTTP --------------------------------------------------------------


def test_kick_session_discards_cookies_only_under_a_policy():
    with bounded_retrieval():
        bounded = http_session.create_kick_session(trust_env=False)
    ordinary = http_session.create_kick_session(trust_env=False)
    try:
        assert bounded.discard_cookies is True
        assert ordinary.discard_cookies is False
    finally:
        bounded.close()
        ordinary.close()


def test_kick_never_falls_back_to_another_client_under_a_policy(monkeypatch):
    fallback = Mock()
    monkeypatch.setattr(http_session, "_try_curl_cffi", lambda: None)
    monkeypatch.setattr(http_session, "_try_cloudscraper", fallback)
    with bounded_retrieval(), pytest.raises(KickError, match="requires curl-cffi"):
        http_session.create_kick_session()
    fallback.assert_not_called()
    assert http_session.create_kick_session() is fallback.return_value


def kick_native_transfer(monkeypatch, wire, *, coding=b"identity", status=200):
    """Pass one scripted native transfer through the real verification."""

    def fetch(_request, _url, _kwargs, encoded):
        encoded.meter.add(received=len(wire))
        encoded.collect(wire)
        if status is None:
            raise ConnectionError("lost")
        return Mock(status_code=status, encoding="utf-8")

    monkeypatch.setattr(http_response, "_raw_options", Mock())
    monkeypatch.setattr(http_response, "_fetch_curl_response", fetch)
    monkeypatch.setattr(http_response, "_native_coding", lambda _native: coding)
    body = http_response._ResponseBody(1_000_000, history=False)
    http_response._native_request(Mock(), Mock(), "", {}, body)
    return body


def test_kick_native_transfers_are_charged_once(monkeypatch):
    packed = gzip.compress(b"x" * 100_000)
    with bounded_retrieval() as bounded:
        charged = []

        def transfer(wire, **options):
            before = bounded.policy.received_bytes
            try:
                return kick_native_transfer(monkeypatch, wire, **options)
            finally:
                charged.append(bounded.policy.received_bytes - before)

        assert transfer(b"abcd").content == b"abcd"
        assert len(transfer(packed, coding=b"gzip").content) == 100_000
        # Decoded work counts even if verification then rejects the body.
        rejected = transfer(packed[:-8], coding=b"gzip")
        assert rejected.error is http_response.BodyFailure.MALFORMED
        assert transfer(b"abcd", coding=b"br").content == b""
        assert transfer(b"abcd", status=304).content == b""
        with pytest.raises(ConnectionError):
            transfer(b"abcd", status=None)
        assert charged == [4, 100_000, 100_000, 4, 4, 4]
        # A small body is larger when it is compressed.
        small = gzip.compress(b"hello")
        assert transfer(small, coding=b"gzip").content == b"hello"
        # Trailing garbage was received, although it was never decoded.
        garbage = gzip.compress(b"hello") + b"x" * 1_000
        assert transfer(garbage, coding=b"gzip").content == b""
        assert charged[-2:] == [len(small), len(garbage)]


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_failed_transfer_keeps_no_cookies_under_a_policy(bounded_call):
    """The client attaches a response with cookies to some of its errors."""
    failed = Mock(headers={"Set-Cookie": "session=1", "X": "1"}, status_code=200)
    error = ConnectionError("lost")
    error.response = failed
    request = Mock(side_effect=error)
    body = http_response._ResponseBody(100, history=False)
    with bounded_retrieval() if bounded_call else nullcontext():
        with pytest.raises(ConnectionError):
            http_response._fetch_curl_response(request, "", {}, body)
        assert failed.cookies.clear.called is bounded_call
        assert failed.headers == (
            {"X": "1"} if bounded_call else {"Set-Cookie": "session=1", "X": "1"}
        )


@pytest.mark.parametrize("ceiling", [1_000, 5])
@pytest.mark.parametrize("raises", [False, True])
def test_kick_transfer_above_every_limit_keeps_no_cookies(raises, ceiling):
    """One part can pass the body limit and the ceiling of the retrieval."""
    answer = Mock(headers={"Set-Cookie": "session=1", "X": "1"}, status_code=200)

    def request(_url, content_callback, **_options):
        assert content_callback(b"x" * 11) == CURL_WRITEFUNC_ERROR
        if raises:
            error = ConnectionError("write failed")
            error.response = answer
            raise error
        return answer

    with bounded_retrieval(received_bytes=ceiling) as bounded:
        body = http_response._ResponseBody(10, history=False)
        with pytest.raises(_PollingCancelled):
            http_response._fetch_curl_response(request, "", {}, body)
        assert bounded.reasons == ["resource_limit"]
        assert bounded.policy.received_bytes == 11
        answer.cookies.clear.assert_called()
        assert answer.headers == {"X": "1"}


@pytest.mark.parametrize("bounded_call", [False, True])
@pytest.mark.parametrize("ending", ["success", "failure", "ceiling"])
def test_kick_native_handle_keeps_no_cookies_under_a_policy(bounded_call, ending):
    """Libcurl keeps a list of its own besides the one of the session."""
    native = CurlResponse()
    native.status_code, native.reason = 200, "OK"
    native.infos = {CurlInfo.COOKIECHANGES: []}
    with bounded_retrieval(body_bytes=5) if bounded_call else nullcontext():
        session = http_session.create_kick_session()

        def request(_url, content_callback, **_options):
            line = b"Set-Cookie: session=1; domain=kick.com; path=/"
            session.curl.setopt(CurlOpt.COOKIELIST, line)
            assert session.curl.getinfo(CurlInfo.COOKIELIST)
            if ending == "failure":
                raise ConnectionError
            content_callback(b"{}" if ending == "success" else b"123456")
            return native

        body = http_response._ResponseBody(100, history=False)
        error = {"failure": ConnectionError, "ceiling": _PollingCancelled}.get(ending)
        if ending == "ceiling" and not bounded_call:
            error = None
        try:
            with pytest.raises(error) if error else nullcontext():
                http_response._native_request(session, request, "", {}, body)
            kept = session.curl.getinfo(CurlInfo.COOKIELIST)
            assert bool(kept) is not bounded_call
        finally:
            session.close()


@pytest.mark.parametrize("bounded_call", [False, True])
@pytest.mark.parametrize("cookies", [2, 100])
def test_kick_header_limits_include_the_cookies(monkeypatch, cookies, bounded_call):
    """Verification sees every header, and only then are the cookies dropped."""
    monkeypatch.setattr(http_response, "_raw_options", Mock())
    native = CurlResponse()
    native.status_code, native.reason = 200, "OK"
    native.headers = Headers([("Set-Cookie", f"c{n}=1") for n in range(cookies)])
    native.cookies.set("c", "1", domain="kick.com")

    def request(_url, content_callback, **_options):
        assert content_callback(b"{}") == 2
        return native

    body = http_response._ResponseBody(100, history=False)
    with bounded_retrieval() if bounded_call else nullcontext():
        with nullcontext() if cookies == 2 else pytest.raises(MalformedResponse):
            http_response._native_request(Mock(), request, "", {}, body)
        assert ("set-cookie" in native.headers) is not bounded_call
        assert bool(len(native.cookies)) is not bounded_call


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("ceiling", ["received_bytes", "body_bytes"])
def test_kick_native_transfer_stops_while_it_arrives(monkeypatch, ceiling, raises):
    """Libcurl passes no exception on, so the transfer is aborted first."""
    monkeypatch.setattr(http_response, "_raw_options", Mock())
    seen = []

    def request(_url, content_callback, **_options):
        for _ in range(2):
            written = content_callback(b"12345")
            seen.append((written, bounded.policy.received_bytes, *bounded.reasons))
        if raises:
            raise ConnectionError
        return Mock()

    with bounded_retrieval(**{ceiling: 5}) as bounded:
        body = http_response._ResponseBody(100, history=False)
        with pytest.raises(_PollingCancelled):
            http_response._native_request(Mock(), request, "", {}, body)
        assert seen[0] == (5, 5)
        assert seen[1] == (CURL_WRITEFUNC_ERROR, 10, "resource_limit")


@pytest.mark.parametrize("coding", [b"identity", b"gzip"])
@pytest.mark.parametrize("ceiling", ["body_bytes", "received_bytes"])
def test_kick_native_body_above_a_ceiling_stops_once(monkeypatch, coding, ceiling):
    wire = gzip.compress(b"hello") if coding == b"gzip" else b"hello"
    with bounded_retrieval(**{ceiling: 4}) as bounded:
        with pytest.raises(_PollingCancelled):
            kick_native_transfer(monkeypatch, wire, coding=coding)
        assert bounded.policy.received_bytes == len(wire)
        assert bounded.reasons == ["resource_limit"]


@pytest.mark.parametrize("in_time", [0, 1])
def test_kick_transfer_counts_when_decoding_times_out(monkeypatch, in_time):
    """The transfer arrived, however little of it was decoded in time."""
    # Random bytes do not compress, so the decoded prefix is smaller than the wire.
    wire = gzip.compress(os.urandom(100_000))
    budget = Mock()
    monkeypatch.setattr(http_content, "current_budget", lambda: budget)
    for ceiling, error in ((1_000_000, Timeout), (2, _PollingCancelled)):
        budget.remaining.side_effect = [1] * in_time + [Timeout()]
        with bounded_retrieval(received_bytes=ceiling) as bounded:
            with pytest.raises(error):
                kick_native_transfer(monkeypatch, wire, coding=b"gzip")
            if error is Timeout:
                assert bounded.policy.received_bytes == len(wire)
            else:
                assert bounded.reasons == ["resource_limit"]


@pytest.mark.parametrize("coding", [b"identity", b"gzip"])
def test_kick_oversized_transfer_counts_completely(monkeypatch, coding):
    """Verification sees only a prefix, but all of it was received."""
    size = 1_000_000 + http_response.HTTP_ENCODING_OVERHEAD_BYTES + 5_000
    wire = b"x" * size
    if coding == b"gzip":
        # A long comment in the header decodes to nothing.
        wire = b"\x1f\x8b\x08\x10" + bytes(6) + wire + b"\0"
    for ceiling in (10**8, 100):
        with bounded_retrieval(received_bytes=ceiling, body_bytes=10**8) as bounded:
            with pytest.raises(_PollingCancelled):
                kick_native_transfer(monkeypatch, wire, coding=coding)
            assert bounded.policy.received_bytes == len(wire)
            assert bounded.reasons == ["resource_limit"]
    body = kick_native_transfer(monkeypatch, wire, coding=coding)
    assert body.error is http_response.BodyFailure.LIMIT


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_identity_verification_makes_one_copy(monkeypatch, bounded_call):
    size = 4_000_000
    options = {"received_bytes": 2 * size, "body_bytes": 2 * size}
    monkeypatch.setattr(http_response, "_native_coding", lambda _native: b"identity")
    native = Mock(status_code=200, encoding="utf-8")
    with bounded_retrieval(**options) if bounded_call else nullcontext() as bounded:
        body = http_response._ResponseBody(size, history=True)
        transfer = http_response._ResponseBody(size, history=True, meter=body.meter)
        transfer.meter.add(received=size)
        transfer.collect(b" " * size)
        tracemalloc.start()
        try:
            http_response._verify_native_body(native, transfer, body)
            _size, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        if bounded_call:
            assert bounded.policy.received_bytes == size
    assert len(body.content) == size
    assert peak < 1.5 * size


@contextmanager
def recording_proxy(*replies):
    """Answer proxied HTTP requests locally and record what arrives."""
    received, remaining = [], list(replies)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append({name.lower(): self.headers[name] for name in self.headers})
            status, body = remaining.pop(0)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", f"seen={len(received)}; Path=/")
            self.send_header(
                "Set-Cookie", "session_token=leaked; Domain=kick.com; Path=/"
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", received
        finally:
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_requests_carry_no_cookie_under_a_policy(monkeypatch, bounded_call):
    channel = json.dumps(CHANNEL).encode()
    replies = [(503, b"{}"), (200, channel), (200, channel)]
    monkeypatch.setattr(
        api_client, "CHANNEL_API_TEMPLATE", "http://kick.com/api/{username}"
    )
    responses, kept = [], []
    native_request = http_response._native_request

    def record(session, *args):
        responses.append(native_request(session, *args))
        kept.append(bool(session.curl.getinfo(CurlInfo.COOKIELIST)))
        return responses[-1]

    monkeypatch.setattr(http_response, "_native_request", record)
    with (
        bounded_retrieval() if bounded_call else nullcontext(),
        recording_proxy(*replies) as (proxy, received),
    ):
        site = KickChatDownloader(proxy=proxy)
        site.retry = Mock()
        try:
            for _ in range(2):
                found = live_service._fetch_channel_with_retry(
                    site, "slug", ChatRequest(url="", max_attempts=2)
                )
                assert found == CHANNEL
            site.retry.assert_called_once()
        finally:
            site.close()
    assert len(received) == len(responses) == 3
    assert kept == [not bounded_call] * 3
    for answer in responses:
        assert bool(answer.cookies) is not bounded_call
        assert ("set-cookie" in answer.headers) is not bounded_call
    if bounded_call:
        for headers in received:
            assert not {"cookie", "authorization"} & set(headers)
    else:
        assert "cookie" not in received[0]
        assert "seen=2" in received[2]["cookie"]


def test_kick_history_is_counted_before_deduplication():
    duplicate = raw_message("same", "2026-01-01T00:00:01Z")
    session = FakeKickSession(
        [FakeResponse(200, message_page([duplicate, duplicate, "malformed"]))] * 2
    )
    client = KickApiClient(session=session)
    with bounded_retrieval() as bounded:
        client.fetch_preloaded_chat_state("1", "name")
        assert bounded.policy.records == 3
        replay_service.fetch_reverse_page(
            client,
            "1",
            ChatRequest(url="https://kick.com/x"),
            cursor="5",
            cancelled=threading.Event(),
        )
        assert bounded.policy.records == 6


@pytest.mark.parametrize("pinned", [None, {}])
def test_kick_counts_no_pin_where_there_is_none(pinned):
    page = {"data": {"messages": [{}], "pinned_message": pinned}}
    client = KickApiClient(session=FakeKickSession([FakeResponse(200, page)]))
    with bounded_retrieval() as bounded:
        assert not client.fetch_preloaded_chat_state("1", "name").malformed_pin
        assert bounded.policy.records == 1


@pytest.mark.parametrize("pinned", [{"id": 1}, "malformed", 0, False, "", []])
def test_kick_counts_a_pin_with_the_recent_messages(pinned):
    page = {"data": {"messages": [], "pinned_message": pinned}}
    session = FakeKickSession([FakeResponse(200, page)] * 3)
    client = KickApiClient(session=session)
    with bounded_retrieval(records=2) as bounded:
        for total in (1, 2):
            client.fetch_preloaded_chat_state("1", "name")
            assert bounded.policy.records == total
        with pytest.raises(_PollingCancelled):
            client.fetch_preloaded_chat_state("1", "name")
        assert bounded.reasons == ["resource_limit"]


def test_kick_counts_a_history_page_that_rejects_the_request():
    page = {**message_page([raw_message("a"), "malformed"]), "errors": {}}
    rejected = {**page, "errors": {"start_time": ["invalid"]}}
    client = KickApiClient(
        session=FakeKickSession([FakeResponse(422, rejected), FakeResponse(400, page)])
    )
    with bounded_retrieval() as bounded:
        for total in (2, 4):
            with pytest.raises(KickError):
                client.fetch_message_page("1", start_time="2026-01-01T00:00:00Z")
            assert bounded.policy.records == total


class Tracked(dict):
    """A message that a test can watch."""


def test_kick_history_releases_a_page_before_it_sorts_the_next(monkeypatch):
    watched, alive = [], []
    pages = [("9", "8"), ("8", None)]
    ordered = history._ordered_page_messages

    def sort(*args):
        alive.append(sum(message() is not None for message in watched[:3]))
        return ordered(*args)

    def fetch(_channel, *, cursor):
        del cursor
        number, following = pages.pop(0)
        messages = [
            Tracked(raw_message(f"{number}-{index}", f"2026-01-01T00:00:0{number}Z"))
            for index in range(3)
        ]
        watched.extend(weakref.ref(message) for message in messages)
        return message_page(messages, cursor=following)

    monkeypatch.setattr(history, "_ordered_page_messages", sort)
    start = history._as_utc(replay_service.datetime(2026, 1, 1))
    found = history.iter_reverse_history(
        SimpleNamespace(fetch_message_page=fetch),
        "1",
        start,
        start.replace(minute=1),
        ChatRequest(url="https://kick.com/x"),
    )
    assert sum(1 for _message in found) == 6
    # The loop variable still refers to the last message of the first page.
    assert alive == [3, 1]


# --- Kick and Twitch replay buffers -----------------------------------------


@contextmanager
def no_disk_writes(monkeypatch):
    """Fail on any file or database that retrieval could write to."""
    armed = threading.local()
    armed.active = True

    def audit(event, args):
        if not getattr(armed, "active", False):
            return
        if event == "open":
            flags = args[2] if isinstance(args[2], int) else 0
            assert not flags & 3, f"opened for writing: {args[0]!r}"
        elif event == "sqlite3.connect":
            assert args[0] == ":memory:"
        else:
            assert not event.startswith("tempfile."), event

    sys.addaudithook(audit)
    try:
        yield
    finally:
        armed.active = False


def kick_replay(count):
    page = message_page(
        [
            raw_message(
                f"m{index}",
                f"2026-01-01T00:{index // 60:02}:{index % 60:02}Z",
                "x" * 2_000,
                chatroom_id=1,
                sender={"id": 1, "username": "a", "slug": "a"},
            )
            for index in range(count)
        ],
        cursor=None,
    )
    client = KickApiClient(session=FakeKickSession([FakeResponse(200, page)]))
    base = replay_service.datetime(2026, 1, 1, tzinfo=replay_service.UTC)
    return list(
        replay_service._iter_vod_messages(
            "1",
            base,
            base.replace(hour=1),
            ChatRequest(url="https://kick.com/x", message_groups=["all"]),
            api_client=client,
        )
    )


def test_kick_replay_above_the_spill_size_stays_in_memory(monkeypatch):
    ordinary = kick_replay(700)
    with bounded_retrieval(replay_bytes=10_000_000), no_disk_writes(monkeypatch):
        bounded = kick_replay(700)
    assert len(bounded) == 700
    assert sum(len(json.dumps(item)) for item in bounded) > 1024 * 1024
    assert bounded == ordinary


def test_kick_replay_ceiling_stops_the_retrieval():
    with bounded_retrieval(replay_bytes=5_000) as bounded:
        with pytest.raises(_PollingCancelled):
            kick_replay(50)
        assert bounded.reasons == ["resource_limit"]


@pytest.mark.parametrize("bounded_call", [False, True])
@pytest.mark.parametrize("size", [1_500, 5_000], ids=["decoded", "encoded"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(
    ("status", "error"),
    [
        (200, KickResourceLimit),
        (403, CaptchaChallengeRequired),
        (429, KickServerError),
        (503, KickServerError),
    ],
)
def test_kick_status_never_hides_a_body_limit_under_a_policy(
    monkeypatch, status, error, native, size, bounded_call
):
    """Ordinary use reports the status first, which can lead to another request."""
    monkeypatch.setattr(http_response, "MAX_OTHER_RESPONSE_BYTES", 1_000)
    monkeypatch.setattr(http_response, "HTTP_ENCODING_OVERHEAD_BYTES", 1_000)
    monkeypatch.setattr(
        api_client, "CHANNEL_API_TEMPLATE", "http://kick.com/api/{username}"
    )
    payload = {"text": "x" * size}
    expected = _PollingCancelled if bounded_call else error
    injected = FakeKickSession([FakeResponse(status, payload)])
    reply = (status, json.dumps(payload).encode())
    with (
        bounded_retrieval() if bounded_call else nullcontext() as bounded,
        recording_proxy(reply) if native else nullcontext() as proxy,
    ):
        session = (
            http_session.create_kick_session(proxy={"http": proxy[0]})
            if native
            else injected
        )
        client = KickApiClient(session=session)
        try:
            with pytest.raises(expected):
                client.fetch_channel("slug")
        finally:
            client.close()
        if bounded_call:
            assert bounded.reasons == ["resource_limit"]


def test_every_kick_resource_limit_ends_a_bounded_retrieval():
    """The error itself could be handled, so nothing else may build it.

    A response body stops the retrieval as soon as it is above its limit, before
    ``http_response`` builds the error for ordinary use.
    """
    sources = Path(live_service.__file__).parent.rglob("*.py")
    direct = {path.name for path in sources if "KickResourceLimit(" in path.read_text()}
    assert direct == {"errors.py", "http_response.py"}
    assert isinstance(kick_errors.resource_limit("full"), KickResourceLimit)
    with bounded_retrieval() as bounded:
        with pytest.raises(_PollingCancelled):
            kick_errors.resource_limit("full")
        assert bounded.reasons == ["resource_limit"]


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_clip_limit_has_no_fallback_under_a_policy(monkeypatch, bounded_call):
    monkeypatch.setattr(http_response, "MAX_OTHER_RESPONSE_BYTES", 1_000)
    large = FakeResponse(payload={"clip": "x" * 2_000})
    mobile = FakeKickSession([FakeResponse(404, {})])
    client = KickApiClient(session=FakeKickSession([large]), mobile_session=mobile)
    request = ChatRequest(url="https://kick.com/slug", max_attempts=1)
    with (
        bounded_retrieval() if bounded_call else nullcontext() as bounded,
        pytest.raises(_PollingCancelled if bounded_call else KickError),
    ):
        clip_service._fetch_clip_metadata(client, "slug", "clip_1", request)
    assert bool(mobile.requested_urls) is not bounded_call
    if bounded_call:
        assert bounded.reasons == ["resource_limit"]


def twitch_page(index, *, more, **extra):
    """Build the JSON body of one replay page with one comment."""
    comments = {
        "edges": [{"cursor": f"c{index}", "node": gql_comment(id=f"m{index}")}],
        "pageInfo": {"hasNextPage": more},
    }
    video = {"creator": {"id": "1", "channel": {"id": "1"}}, "comments": comments}
    return json.dumps([{"data": {"video": video}, **extra}]).encode()


def twitch_replay_messages(monkeypatch, *responses):
    """Retrieve a VOD through the real session; return messages and headers."""
    with scripted_http(monkeypatch, *responses) as wire:
        site = TwitchChatDownloader(proxy="")
        site.retry = Mock()
        try:
            messages = list(
                twitch_replay.iter_vod_chat_messages(
                    site,
                    "1",
                    chat_request(message_groups=["all"]),
                    max_duration=None,
                    badge_set=BadgeSet(global_badges={}, channel_badges={}),
                )
            )
        finally:
            site.close()
    return messages, wire.sent


def test_twitch_replay_keeps_its_cursors_in_memory(monkeypatch):
    connect = Mock(side_effect=sqlite3.connect)
    monkeypatch.setattr(twitch_replay.sqlite3, "connect", connect)
    pages = [(200, [], twitch_page(index, more=index < 39)) for index in range(40)]
    ordinary, _sent = twitch_replay_messages(monkeypatch, *pages)
    with bounded_retrieval() as bounded, no_disk_writes(monkeypatch):
        messages, _sent = twitch_replay_messages(monkeypatch, *pages)
        assert bounded.policy.records == 40
    assert [call.args[0] for call in connect.call_args_list] == ["", ":memory:"]
    assert messages == ordinary
    assert len(messages) == 40


def test_disk_guard_detects_the_ordinary_paths(monkeypatch):
    with no_disk_writes(monkeypatch), pytest.raises(AssertionError):
        tempfile.TemporaryFile()  # noqa: SIM115
    with no_disk_writes(monkeypatch), pytest.raises(AssertionError):
        sqlite3.connect("")


# --- Twitch IRC -------------------------------------------------------------


def test_twitch_counts_every_frame_and_byte_before_filtering():
    chunks = [irc_frame(), irc_frame() + "unmatched line\r\nPING :x\r\n", None]
    with bounded_retrieval() as bounded:
        irc, delivery = ScriptedLiveIRC(chunks), rp.DeliveryHold()
        with pytest.raises(ConnectionError):
            list(stream_messages(irc, delivery=delivery))
        assert bounded.policy.records == 4
        assert bounded.policy.received_bytes == sum(len(item or "") for item in chunks)
        # The end of the connection waits until the caller has reported it.
        assert not bounded.policy.caught_up
        delivery.abandon()
        assert bounded.policy.caught_up


@pytest.mark.parametrize("known", [True, False])
def test_twitch_reports_a_line_that_it_cannot_parse(known):
    line = "PING :tmi.twitch.tv\r\n" if known else "@id=x PRIVMSG\r\n"
    with bounded_retrieval() as bounded:
        messages = stream_messages(ScriptedLiveIRC([line + irc_frame("id=a")]))
        assert next(messages)["message_id"] == "a"
        assert bounded.policy.record_loss is not known
        messages.close()


def test_twitch_observation_starts_with_the_read_after_the_confirmation():
    chunks = [
        irc_frame("id=early") + JOINED + irc_frame("id=same-read"),
        irc_frame("id=late"),
        None,
    ]
    with bounded_retrieval() as bounded:
        seen = []
        with pytest.raises(ConnectionError):
            seen.extend(
                (item["message_id"], list(bounded.observed))
                for item in stream_messages(ScriptedLiveIRC(chunks))
            )
        assert seen == [("early", []), ("same-read", []), ("late", [True])]


LAST_LINE = irc_frame("id=begun")


@pytest.mark.parametrize("length", [1, 20, len(LAST_LINE) - 2, len(LAST_LINE) - 1])
@pytest.mark.parametrize("alone", [False, True])
def test_twitch_line_begun_by_the_confirming_read_predates_observation(length, alone):
    late = irc_frame("id=late")
    rest = LAST_LINE[length:]
    chunks = [JOINED + LAST_LINE[:length], *([rest, late] if alone else [rest + late])]
    with bounded_retrieval() as bounded:
        seen = []
        with pytest.raises(ConnectionError):
            seen.extend(
                (item["message_id"], list(bounded.observed))
                for item in stream_messages(ScriptedLiveIRC([*chunks, None]))
            )
        assert seen == [("begun", []), ("late", [True])]


def test_twitch_keepalive_begun_by_the_confirming_read_ends_the_wait():
    chunks = [JOINED + "PING :tmi", ".twitch.tv\r\n" + irc_frame("id=late"), None]
    with bounded_retrieval() as bounded:
        messages = stream_messages(ScriptedLiveIRC(chunks))
        assert next(messages)["message_id"] == "late"
        assert bounded.observed == [True]
        messages.close()


def test_twitch_reply_for_another_channel_does_not_confirm():
    other = JOINED.replace("#example", "#other")
    with bounded_retrieval() as bounded:
        with pytest.raises(ConnectionError):
            list(stream_messages(ScriptedLiveIRC([other, irc_frame(), None])))
        assert bounded.observed == []


def test_twitch_work_is_outstanding_until_the_read_is_delivered():
    irc, states = ScriptedLiveIRC([irc_frame("id=a") + irc_frame("id=b")]), []
    with bounded_retrieval() as bounded:
        policy, messages = bounded.policy, stream_messages(irc)
        assert next(messages)["message_id"] == "a"
        assert not bounded.policy.caught_up
        assert next(messages)["message_id"] == "b"
        assert not bounded.policy.caught_up
        irc.recv = Mock(side_effect=lambda _size: states.append(policy.caught_up))
        with pytest.raises(ConnectionError):
            next(messages)
        assert states == [True]


@pytest.mark.parametrize("split", [False, True])
def test_twitch_oversized_line_is_reported_as_loss(monkeypatch, split):
    monkeypatch.setattr(irc_transport, "_MAX_IRC_FRAME_BYTES", 1_000)
    long = irc_frame("id=long", text="x" * 2_000)
    chunks = [long[:1_500], long[1_500:]] if split else [long]
    with bounded_retrieval() as bounded:
        messages = stream_messages(ScriptedLiveIRC([*chunks, irc_frame("id=ok"), None]))
        assert next(messages)["message_id"] == "ok"
        assert bounded.policy.record_loss
        assert bounded.policy.records == 2


def test_twitch_reports_loss_before_an_oversized_line_ends(monkeypatch):
    monkeypatch.setattr(irc_transport, "_MAX_IRC_FRAME_BYTES", 1_000)
    unfinished = irc_frame("id=long", text="x" * 2_000)[:1_500]

    class CheckedIRC(ScriptedLiveIRC):
        def recv(self, size):
            lost.append(bounded.policy.record_loss)
            return super().recv(size)

    lost = []
    with bounded_retrieval() as bounded:
        with pytest.raises(ConnectionError):
            list(stream_messages(CheckedIRC([irc_frame(), unfinished, None])))
        assert lost == [False, False, True]
        assert bounded.policy.records == 1


def test_twitch_input_is_outstanding_before_it_is_counted():
    caught_up = []

    class Diagnostics(_TwitchLiveDiagnostics):
        def increment(self, name, *args, **kwargs):
            if name == "received_irc_chunk_count":
                caught_up.append(bounded.policy.caught_up)
            super().increment(name, *args, **kwargs)

    with bounded_retrieval() as bounded:
        messages = stream_messages(
            ScriptedLiveIRC([irc_frame(), None]), diagnostics=Diagnostics()
        )
        with pytest.raises(ConnectionError):
            list(messages)
        assert caught_up == [False]


TWITCH_LOGIN = ("Set-Cookie", "auth-token=leaked; Domain=.twitch.tv; Path=/; Secure")
FAILED_PAGE = {"errors": [{"message": "service error", "path": ["video", "comments"]}]}


def twitch_pages_with_errors():
    """Return a rejected page with a comment, its repetition and the last page."""
    return [
        (200, [TWITCH_LOGIN], twitch_page(0, more=True, **FAILED_PAGE)),
        (200, [TWITCH_LOGIN], twitch_page(0, more=True)),
        (200, [], twitch_page(1, more=False)),
    ]


def test_twitch_replay_sends_no_cookie_and_counts_rejected_pages(monkeypatch):
    with bounded_retrieval() as bounded:
        messages, sent = twitch_replay_messages(
            monkeypatch, *twitch_pages_with_errors()
        )
        assert bounded.policy.records == 3
    assert [message["message_id"] for message in messages] == ["m0", "m1"]
    assert len(sent) == 3
    for headers in sent:
        assert not {"cookie", "authorization"} & set(headers)

    _messages, sent = twitch_replay_messages(monkeypatch, *twitch_pages_with_errors())
    assert [headers.get("authorization") for headers in sent] == [
        None,
        "OAuth leaked",
        "OAuth leaked",
    ]


def test_twitch_counts_a_replay_page_that_it_must_fetch_again(monkeypatch):
    unfinished = json.loads(twitch_page(0, more=True))
    del unfinished[0]["data"]["video"]["comments"]["pageInfo"]
    pages = [
        (200, [], json.dumps(unfinished).encode()),
        (200, [], twitch_page(0, more=False, **FAILED_PAGE)),
    ]
    with bounded_retrieval(records=1) as bounded:
        with pytest.raises(_PollingCancelled):
            twitch_replay_messages(monkeypatch, *pages)
        assert bounded.policy.records == 2
        assert bounded.reasons == ["resource_limit"]


def test_twitch_does_not_scan_a_response_without_a_policy():
    class Entries(list):
        def __iter__(self):
            raise AssertionError("scanned")

    graphql_client._charge_replay_comments(Entries([{}]))
    with bounded_retrieval(), pytest.raises(AssertionError, match="scanned"):
        graphql_client._charge_replay_comments(Entries([{}]))


def test_twitch_reconnect_ends_observation(monkeypatch):
    first = ScriptedLiveIRC([JOINED, irc_frame("id=a"), None])
    second = ScriptedLiveIRC([JOINED, irc_frame("id=b")])
    with bounded_retrieval() as bounded, twitch_live(monkeypatch, first, second) as run:
        ids = [next(run.messages)["message_id"] for _ in range(2)]
        assert ids == ["a", "b"]
        assert bounded.observed == [True, False, True]


@contextmanager
def twitch_live(monkeypatch, *connections):
    """Compose the live iterator; note the state in which each reconnect began."""
    remaining, between = iter(connections), []

    def wait(*_args, **_kwargs):
        policy = active_policy()
        between.append((policy.caught_up, policy.record_loss))

    monkeypatch.setattr(twitch_live_service, "wait_for_reconnect", wait)
    messages = live_messages(
        irc_factory=lambda **_kwargs: next(remaining),
        diagnostics=_TwitchLiveDiagnostics(),
    )
    try:
        yield SimpleNamespace(messages=messages, between=between)
    finally:
        messages.close()


RECONNECT = irc_control("RECONNECT")
# The parser keeps an unknown command, so this one has the same action type.
TAGGED_RECONNECTS = [f"@a=b {irc_control(name)}" for name in ("RECONNECT", "reconnect")]


@pytest.mark.parametrize(
    ("ending", "lost"),
    [
        ([None], False),
        ([OSError("reset")], False),
        ([irc_frame("id=b")[:30], None], True),
        ([RECONNECT], False),
        ([RECONNECT + irc_frame("id=b")[:-1]], True),
    ],
)
def test_twitch_reconnect_loses_only_the_line_that_it_cuts_off(
    monkeypatch, ending, lost
):
    first = ScriptedLiveIRC([JOINED, irc_frame("id=a"), *ending])
    second = ScriptedLiveIRC([JOINED, irc_frame("id=c")])
    with (
        bounded_retrieval(live_only=True) as bounded,
        twitch_live(monkeypatch, first, second) as run,
    ):
        assert next(run.messages)["message_id"] == "a"
        assert next(run.messages)["message_id"] == "c"
        assert run.between == [(True, lost)]
        run.messages.close()
        # The owner ended the retrieval before it came back for more.
        assert not bounded.policy.caught_up


def test_twitch_failed_pong_loses_no_delivered_message(monkeypatch):
    first = ScriptedLiveIRC([irc_frame("id=a") + "PING :x\r\n"])
    first.send_error = OSError("reset")
    second = ScriptedLiveIRC([JOINED, irc_frame("id=c")])
    with bounded_retrieval(), twitch_live(monkeypatch, first, second) as run:
        ids = [next(run.messages)["message_id"] for _ in range(2)]
        assert ids == ["a", "c"]
        assert run.between == [(True, False)]


def test_twitch_failed_pong_ends_observation_before_the_read_is_released(monkeypatch):
    first = ScriptedLiveIRC([JOINED, irc_frame("id=a") + "PING :x\r\n"])
    first.send_error = OSError("reset")
    second = ScriptedLiveIRC([JOINED, irc_frame("id=c")])
    with (
        bounded_retrieval() as bounded,
        twitch_live(monkeypatch, first, second) as run,
        watched_releases(monkeypatch, bounded) as states,
    ):
        assert [next(run.messages)["message_id"] for _ in range(2)] == ["a", "c"]
        assert states[:2] == [([], False), ([False], False)]


@pytest.mark.parametrize("ending", [None, OSError("reset")])
def test_twitch_lost_connection_is_never_observed_and_caught_up(monkeypatch, ending):
    first = ScriptedLiveIRC([JOINED, irc_frame("id=a"), ending])
    second = ScriptedLiveIRC([JOINED, irc_frame("id=c")])
    with (
        bounded_retrieval() as bounded,
        twitch_live(monkeypatch, first, second) as run,
        watched_releases(monkeypatch, bounded) as states,
    ):
        assert [next(run.messages)["message_id"] for _ in range(2)] == ["a", "c"]
        # The end of the connection is held like input.
        after = [([False], False)] * 2
        assert states == [([], False), ([True], False), *after]


OWN = "justinfan67420"
DEPARTURE = irc_control("PART #Example", f"{OWN}!{OWN}@{OWN}.tmi.twitch.tv")


@pytest.mark.parametrize(
    ("reads", "delivered", "observed"),
    [
        ([JOINED, irc_frame("id=a") + DEPARTURE], ["a"], [True, False, True]),
        ([JOINED, DEPARTURE + "PING :x\r\n"], [], [True, False, True]),
        ([JOINED, f"@a=b {DEPARTURE}"], [], [True, False, True]),
        # Nothing is observed if the confirming read, or the line it begins, departs.
        ([JOINED + DEPARTURE], [], [True]),
        ([JOINED + DEPARTURE[:9], DEPARTURE[9:] + irc_frame("id=a")], ["a"], [True]),
    ],
    ids=["after chat", "before ping", "tagged", "same read", "split"],
)
def test_twitch_departure_from_the_channel_ends_observation(
    monkeypatch, reads, delivered, observed
):
    """The server can remove the client while the connection stays open."""
    first = ScriptedLiveIRC(reads)
    second = ScriptedLiveIRC([JOINED, irc_frame("id=c")])
    with (
        bounded_retrieval() as bounded,
        twitch_live(monkeypatch, first, second) as run,
        watched_releases(monkeypatch, bounded) as states,
    ):
        ids = [next(run.messages)["message_id"] for _ in range(len(delivered) + 1)]
        assert ids == [*delivered, "c"]
        assert bounded.observed == observed
        assert run.between == [(True, False)]
        # The last release belongs to the new connection, the one before to the read
        # with the departure.
        assert states[-2] == ([] if len(observed) == 1 else [False], False)


@pytest.mark.parametrize(
    ("prefix", "target"),
    [
        ("other!other@other.tmi.twitch.tv", "example"),
        (f"{OWN}!{OWN}@{OWN}.tmi.twitch.tv", "example2"),
        (f"{OWN}2!{OWN}2@{OWN}2.tmi.twitch.tv", "example"),
    ],
)
def test_twitch_other_departures_change_nothing(prefix, target):
    reads = [JOINED, irc_control(f"PART #{target}", prefix), irc_frame("id=a")]
    with bounded_retrieval() as bounded:
        messages = stream_messages(ScriptedLiveIRC(reads))
        assert next(messages)["message_id"] == "a"
        assert bounded.observed == [True]


def test_twitch_own_departure_changes_nothing_without_a_policy():
    messages = stream_messages(ScriptedLiveIRC([JOINED, DEPARTURE, irc_frame("id=a")]))
    assert next(messages)["message_id"] == "a"


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("idle", [100, 181])
def test_twitch_idle_connection_is_outstanding_while_it_is_pinged(
    monkeypatch, idle, fails
):
    """The PING can block, although the idle connection is already lost."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(irc_transport.time, "monotonic", clock)

    class IdleIRC(ScriptedLiveIRC):
        def recv(self, buffer_size):
            data = super().recv(buffer_size)
            if data is None:
                clock.return_value += idle
                raise TimeoutError
            return data

        def send_raw(self, _message):
            pinged.append(bounded.policy.caught_up)
            if fails:
                raise OSError

    pinged = []
    first = IdleIRC([JOINED, irc_frame("id=a"), None, OSError("reset")])
    second = ScriptedLiveIRC([JOINED, irc_frame("id=c")])
    with (
        bounded_retrieval() as bounded,
        twitch_live(monkeypatch, first, second) as run,
        watched_releases(monkeypatch, bounded) as states,
    ):
        assert [next(run.messages)["message_id"] for _ in range(2)] == ["a", "c"]
        assert pinged == [idle == 100]
        assert run.between == [(True, False)]
        # Every ending is released only after the observation has ended.
        after = [([False], False)] * 2
        assert states == [([], False), ([True], False), *after]


@pytest.mark.parametrize("following", ["", irc_frame("id=late")])
@pytest.mark.parametrize("line", [RECONNECT, *TAGGED_RECONNECTS])
def test_twitch_reconnect_line_begun_by_the_confirming_read(
    monkeypatch, line, following
):
    """The parser moves the request behind the messages of its read."""
    first = ScriptedLiveIRC([JOINED + line[:9], line[9:] + following])
    second = ScriptedLiveIRC([JOINED, irc_frame("id=new")])
    with bounded_retrieval() as bounded, twitch_live(monkeypatch, first, second) as run:
        seen = []
        while not seen or seen[-1][0] != "new":
            seen.append((next(run.messages)["message_id"], list(bounded.observed)))
        assert seen == (
            [("late", [True]), ("new", [True, False, True])]
            if following
            else [("new", [True])]
        )


@pytest.mark.parametrize("length", [1, 30, -2, -1])
@pytest.mark.parametrize("line", [LAST_LINE, f"PING :{'x' * 200}\r\n"])
def test_twitch_unfinished_line_is_outstanding(line, length):
    states = []

    class CheckedIRC(ScriptedLiveIRC):
        def recv(self, size):
            states.append(bounded.policy.caught_up)
            return super().recv(size)

    chunks = [irc_frame() + line[:length], TimeoutError(), line[length:], None]
    with bounded_retrieval() as bounded:
        with pytest.raises(ConnectionError):
            list(stream_messages(CheckedIRC(chunks)))
        assert states == [True, False, False, True]


class RawIRC(ScriptedLiveIRC):
    """Deliver bytes that need not be valid text."""

    def recv(self, _size):
        return next(self.responses)


def damaged(line, at):
    """Insert a byte that no UTF-8 text contains."""
    head, tail = line.encode().split(at, 1)
    return head + b"\xff" + at + tail


@pytest.mark.parametrize("at", [b"ample", b"End of"])
def test_twitch_damaged_reply_does_not_confirm_the_join(at):
    chunks = [damaged(JOINED, at), irc_frame("id=a").encode(), None]
    with bounded_retrieval() as bounded:
        with pytest.raises(ConnectionError):
            list(stream_messages(RawIRC(chunks)))
        assert bounded.observed == []
        assert bounded.policy.record_loss


def test_twitch_replacement_character_that_arrives_is_no_damage():
    """The character can also be part of valid text."""
    chunks = [JOINED.replace("End", "\ufffd").encode(), irc_frame("id=a").encode()]
    with bounded_retrieval() as bounded:
        messages = stream_messages(RawIRC(chunks))
        assert next(messages)["message_id"] == "a"
        assert bounded.observed == [True]
        assert not bounded.policy.record_loss


def test_twitch_failure_inside_a_read_loses_it(monkeypatch):
    """The parser rejects the second line, so the first one is never delivered."""
    broken = "@slow-mode=bad :tmi.twitch.tv ROOMSTATE #example\r\n"
    irc = ScriptedLiveIRC([JOINED, irc_frame("id=a") + broken])
    states = []
    release = rp.RetrievalPolicy.release

    def watch(self, count=1):
        states.append((self.record_loss, bounded.observed[-1:]))
        release(self, count)

    monkeypatch.setattr(rp.RetrievalPolicy, "release", watch)
    with bounded_retrieval() as bounded, twitch_live(monkeypatch, irc) as run:
        with pytest.raises(ValueError, match="bad"):
            next(run.messages)
        assert states == [(False, []), (True, [False])]
        assert bounded.observed == [True, False]
        assert bounded.policy.caught_up


def test_twitch_damaged_text_is_reported_only_under_a_policy():
    chunks = [damaged(irc_frame("id=a", text="hello"), b"llo")]
    with bounded_retrieval() as bounded:
        message = next(stream_messages(RawIRC(chunks)))
        assert message["message"] == "he\ufffdllo"
        assert bounded.policy.record_loss
    assert next(stream_messages(RawIRC(chunks)))["message"] == "hello"


def test_twitch_costs_nothing_extra_without_a_policy(monkeypatch):
    compiled = Mock()
    monkeypatch.setattr(irc_framing.re, "compile", compiled)
    start = irc_framing._ObservationStart(irc_framing._IrcFramer(100), "example")
    start.read_delivered(confirmed=True)
    frames, items = iter(["line"]), [{"message_id": "a"}]
    assert start.lines(frames) is frames
    assert start.deliver(items, [Mock()]) is items
    compiled.assert_not_called()


def test_twitch_frame_ceiling_unwinds_the_receive_loop():
    with bounded_retrieval(records=2) as bounded:
        messages = stream_messages(ScriptedLiveIRC([irc_frame() * 5]))
        with pytest.raises(_PollingCancelled):
            next(messages)
        assert bounded.reasons == ["resource_limit"]
        assert not bounded.policy.caught_up


# --- YouTube ----------------------------------------------------------------


def text_action(message_id):
    renderer = {
        "id": message_id,
        "timestampUsec": "1767225600000000",
        "authorExternalChannelId": "UC1",
        "authorName": {"simpleText": "a"},
        "message": {"runs": [{"text": "hi"}]},
    }
    return item_action("liveChatTextMessageRenderer", renderer)


def continuation(token):
    return [{"timedContinuationData": {"continuation": token, "timeoutMs": 0}}]


@pytest.fixture
def youtube_loop(monkeypatch):
    returns(monkeypatch, "continuation.polling_sleep", None)
    return live_loop()


@pytest.mark.parametrize(
    "rejected",
    [
        response([text_action("a")] * 3, continuations={"not": "a list"}),
        response(
            [text_action("a")] * 3,
            continuations=continuation("1"),
            error={"code": 503, "message": "try again"},
        ),
    ],
)
def test_youtube_counts_a_page_that_it_must_fetch_again(youtube_loop, rejected):
    script_pages(
        youtube_loop, [rejected, response([], continuations=continuation("2"))]
    )
    with bounded_retrieval(records=2) as bounded:
        with pytest.raises(_PollingCancelled):
            next(youtube_loop.run())
        assert bounded.policy.records == 3
        assert bounded.reasons == ["resource_limit"]


def error_page(status, *actions):
    return youtube_response(
        status, response(actions, error={"code": status, "message": "try again"})
    )


def test_youtube_counts_an_http_error_page_that_it_must_fetch_again(youtube_loop):
    actions = [text_action("a")] * 3
    post = Mock(side_effect=[error_page(503, *actions)])
    youtube_loop.downloader._session_post = post
    with bounded_retrieval(records=2) as bounded:
        with pytest.raises(_PollingCancelled):
            next(youtube_loop.run())
        assert bounded.policy.records == 3
        assert bounded.reasons == ["resource_limit"]
    post.assert_called_once()


def test_youtube_counts_a_terminal_error_page_once(youtube_loop):
    """The error handler decodes this page, and so does the validation."""
    post = Mock(return_value=error_page(400, text_action("a")))
    youtube_loop.downloader._session_post = post
    with bounded_retrieval() as bounded:
        with pytest.raises(ChatDownloaderError):
            next(youtube_loop.run())
        assert bounded.policy.records == post.call_count


def test_youtube_releases_a_rejected_page_before_the_next_one(youtube_loop):
    class Page(dict):
        """A page that a test can watch."""

    pages = []

    def decode():
        assert [page() for page in pages] == [None] * len(pages)
        failed = {"code": 503, "message": "try again"} if not pages else None
        extra = {"error": failed} if failed else {}
        page = Page(
            response([text_action("a")], continuations=continuation("1"), **extra)
        )
        pages.append(weakref.ref(page))
        return page

    answer = SimpleNamespace(status_code=200, text="", json=decode)
    youtube_loop.downloader._session_post = Mock(return_value=answer)
    assert next(youtube_loop.run())["message_id"] == "a"
    assert len(pages) == 2


def test_youtube_releases_every_page_before_the_next_one(youtube_loop):
    """The second page is refused because of its structure."""

    class Page(dict):
        """A page that a test can watch."""

    pages = []
    remaining = iter(["1", None, "2"])

    def decode():
        assert [page() for page in pages] == [None] * len(pages)
        token = next(remaining)
        following = continuation(token) if token else {"not": "a list"}
        page = Page(response([text_action(token)], continuations=following))
        pages.append(weakref.ref(page))
        return page

    answer = SimpleNamespace(status_code=200, text="", json=decode)
    youtube_loop.downloader._session_post = Mock(return_value=answer)
    messages = youtube_loop.run()
    assert [next(messages)["message_id"] for _ in range(2)] == ["1", "2"]
    assert len(pages) == 3


def test_youtube_counts_siblings_without_copying_their_wrapper():
    class Wrapper(dict):
        def keys(self):
            raise AssertionError("copied")

        # CPython copies a dict subclass without keys() unless this is replaced.
        __iter__ = keys

    siblings = [
        {"replayChatItemAction": {"actions": [{}] * count}} for count in range(4)
    ]
    actions = [*siblings, "malformed", None, {}, {"replayChatItemAction": []}]
    expected = len(list(iter_action_occurrences(actions)))
    assert count_action_occurrences(actions) == expected == 11
    large = [{"replayChatItemAction": Wrapper(actions=[{}] * 1_000)}]
    assert count_action_occurrences(large) == 1_000
    with pytest.raises(AssertionError, match="copied"):
        list(iter_action_occurrences(large))


def test_youtube_observes_after_the_first_accepted_continuation(youtube_loop):
    script_pages(
        youtube_loop,
        [
            response(
                [text_action("a"), text_action("b")], continuations=continuation("1")
            ),
            response([text_action("c")], continuations=continuation("2")),
        ],
    )
    with bounded_retrieval() as bounded:
        messages = youtube_loop.run()
        assert next(messages)["message_id"] == "a"
        assert not bounded.policy.caught_up
        assert next(messages)["message_id"] == "b"
        assert bounded.observed == []
        assert next(messages)["message_id"] == "c"
        assert bounded.observed == [True]
        assert bounded.policy.records == 3
        messages.close()
        # The owner ended the retrieval before it came back for more.
        assert not bounded.policy.caught_up


def test_youtube_error_inside_a_page_loses_the_rest_of_it(youtube_loop, monkeypatch):
    script_pages(youtube_loop, [response([text_action("a")] * 2, continuations=[])])

    def fail(*_args, **_kwargs):
        yield {"message_id": "a"}
        raise ChatDownloaderError

    monkeypatch.setattr(continuation_module, "_process_actions", fail)
    with bounded_retrieval() as bounded:
        messages = youtube_loop.run()
        assert next(messages) == {"message_id": "a"}
        assert not bounded.policy.caught_up
        assert not bounded.policy.record_loss
        with pytest.raises(ChatDownloaderError):
            next(messages)
        assert bounded.policy.caught_up
        assert bounded.policy.record_loss


def test_youtube_is_caught_up_only_between_a_page_and_the_next_request(
    youtube_loop, monkeypatch
):
    states = []

    def sleep(_seconds):
        states.append(bounded.policy.caught_up)

    monkeypatch.setattr(continuation_module, "polling_sleep", sleep)
    pages = [response([text_action("a")], continuations=continuation("1"))]
    script_pages(youtube_loop, pages)
    post = youtube_loop.downloader._session_post

    def refuse_the_second(*args, **kwargs):
        states.append(bounded.policy.caught_up)
        if len(states) == 3:
            raise ChatDownloaderError
        return post(*args, **kwargs)

    youtube_loop.downloader._session_post = refuse_the_second
    with bounded_retrieval() as bounded:
        with pytest.raises(ChatDownloaderError):
            list(youtube_loop.run())
        assert states == [False, True, False]
        # The refused request brought nothing that could be lost.
        assert bounded.policy.caught_up
        assert not bounded.policy.record_loss


def test_youtube_page_that_is_fetched_again_keeps_observation(youtube_loop):
    """The next profile asks with the same token, so the page misses nothing."""
    pages = [
        response([], continuations=continuation("1")),
        response([], continuations={"not": "a list"}),
        response([text_action("a")], continuations=continuation("2")),
    ]
    requests = script_pages(youtube_loop, pages)
    with bounded_retrieval() as bounded:
        messages = youtube_loop.run()
        assert next(messages)["message_id"] == "a"
        assert bounded.observed == [True]
        assert not bounded.policy.record_loss
        messages.close()
    (_first, second, third) = requests
    assert second[1] == third[1] == "1"
    assert second[0] != third[0]


@pytest.mark.parametrize("polls", [0, 1])
def test_youtube_end_of_the_source_is_not_observed(youtube_loop, polls):
    youtube_loop.params = youtube_loop.params.with_updates(message_groups=["all"])
    pages = [response([], continuations=continuation("1"))] * polls
    script_pages(youtube_loop, [*pages, response([], continuations=[])])
    with bounded_retrieval() as bounded:
        messages = youtube_loop.run()
        assert next(messages)["message_type"] == "chat_ended"
        assert bounded.observed == [True, False] * polls
        # This event is the last one of the source that ended.
        assert bounded.policy.delivering is bool(polls)
        assert list(messages) == []
        assert not bounded.policy.delivering


@pytest.mark.parametrize("ending", ["terminal page", "refused", "no progress"])
def test_youtube_ends_observation_before_it_is_caught_up(
    youtube_loop, monkeypatch, ending
):
    """An owner may read the state at any moment, also while the source ends."""
    pages = [response([text_action("a")], continuations=continuation("1"))]
    if ending == "terminal page":
        pages.append(response([], continuations=[]))
    elif ending == "no progress":
        pages *= 2
        youtube_loop.progress.max_no_progress_polls = 1
        monkeypatch.setattr(
            continuation_module._ContinuationProgress,
            "_response_advanced",
            Mock(side_effect=[True, False]),
        )
    script_pages(youtube_loop, pages)
    post = youtube_loop.downloader._session_post
    remaining = iter(pages)

    def refuse_the_last(*args, **kwargs):
        if next(remaining, None) is None:
            raise ChatDownloaderError
        return post(*args, **kwargs)

    youtube_loop.downloader._session_post = refuse_the_last
    states = []
    release = rp.RetrievalPolicy.release

    def watch(self, count=1):
        release(self, count)
        states.append((self.caught_up, self._observed))

    monkeypatch.setattr(rp.RetrievalPolicy, "release", watch)
    with bounded_retrieval() as bounded:
        error = {"refused": ChatDownloaderError, "no progress": NoContinuation}
        with pytest.raises(error[ending]) if ending in error else nullcontext():
            list(youtube_loop.run())
        assert states[-1] == (True, False)
        assert bounded.observed == [True, False]
        assert not bounded.policy.record_loss


@pytest.mark.parametrize("bounded_call", [False, True])
def test_youtube_stalled_source_ends_before_the_last_delay(
    youtube_loop, monkeypatch, bounded_call
):
    """No later response can undo a stall, so nothing is left to wait for."""
    limit = youtube_loop.progress.max_no_progress_polls
    page = response([], continuations=continuation("same"))
    script_pages(youtube_loop, [page] * (limit + 1))
    delays = Mock()
    monkeypatch.setattr(continuation_module, "polling_sleep", delays)
    with bounded_retrieval() if bounded_call else nullcontext() as bounded:
        with pytest.raises(NoContinuation):
            list(youtube_loop.run())
        assert youtube_loop.progress.no_progress_count == limit
        if bounded_call:
            # The first page changed the token, and the last one had no delay.
            assert delays.call_count == limit
            assert bounded.observed == [True, False]
            assert bounded.policy.caught_up
        else:
            assert delays.call_count == limit + 1


def test_youtube_reports_loss_before_its_next_request(youtube_loop):
    script_pages(
        youtube_loop,
        [response([{}], continuations=continuation("1"))],
    )
    with bounded_retrieval() as bounded:
        states = []
        post = youtube_loop.downloader._session_post

        def record(*args, **kwargs):
            states.append((bounded.policy.record_loss, bounded.policy.caught_up))
            if len(states) == 2:
                raise _PollingCancelled
            return post(*args, **kwargs)

        youtube_loop.downloader._session_post = record
        with pytest.raises(_PollingCancelled):
            list(youtube_loop.run())
        assert states == [(False, False), (True, False)]


def test_youtube_counts_replay_siblings_and_unmatched_actions(youtube_loop):
    siblings = {
        "replayChatItemAction": {
            "videoOffsetTimeMsec": "0",
            "actions": [text_action("a"), text_action("a"), {"ignored": {}}],
        }
    }
    script_pages(youtube_loop, [response([siblings, {}], continuations=[])])
    with bounded_retrieval(records=3) as bounded:
        with pytest.raises(_PollingCancelled):
            list(youtube_loop.run())
        assert bounded.policy.records == 4


CHAT_PAGE_SCRIPTS = {
    "assignment": "<script>ytInitialData = {};</script>",
    "dedicated": '<script id="yt-initial-data" type="application/json">{}</script>',
    # The parser refuses this one, because its statement does not end.
    "unfinished": "<script>ytInitialData = {} + more</script>",
}


def chat_script(actions, *, tokens=True, form="assignment"):
    """The chat of a page, with the menu that names its views if it has tokens."""
    page = response(actions)
    if tokens:
        menu = "liveChatHeaderRenderer.viewSelector.sortFilterSubMenuRenderer"
        items = [submenu_item("top"), submenu_item("all")]
        chat = page["continuationContents"]["liveChatContinuation"]
        chat["header"] = wrap(f"{menu}.subMenuItems", items)
    return CHAT_PAGE_SCRIPTS[form].replace("{}", json.dumps(page))


@pytest.mark.parametrize("form", CHAT_PAGE_SCRIPTS)
@pytest.mark.parametrize("tokens", [True, False])
@pytest.mark.parametrize("status", ["live", "past"])
def test_youtube_counts_the_chat_of_a_page_that_brings_the_tokens(form, tokens, status):
    if status == "past":
        inner = {"actions": [text_action("a")] * 3}
        actions = [{"replayChatItemAction": inner}]
    else:
        actions = [text_action("a")] * 3
    page = chat_script(actions, tokens=tokens, form=form) + chat_script([])
    get = Mock(return_value=youtube_response(text=page))
    with bounded_retrieval(records=2) as bounded:
        with pytest.raises(_PollingCancelled):
            _enrich_chat_submenus(get, "first", None, is_replay=status == "past")
        assert bounded.policy.records == 3
        assert bounded.reasons == ["resource_limit"]
    get.assert_called_once()


@pytest.mark.parametrize("form", CHAT_PAGE_SCRIPTS)
def test_youtube_counts_each_chat_page_that_it_must_fetch_again(form):
    actions = [text_action("a")] * 3
    pages = [
        youtube_response(text=chat_script(actions, tokens=False, form=form)),
        youtube_response(text=chat_script(actions)),
    ]
    request = ChatRequest(max_attempts=2, retry_timeout=0)
    with bounded_retrieval() as bounded:
        found = _enrich_chat_submenus(
            Mock(side_effect=pages), "first", request, is_replay=False
        )
        assert found == {"Top chat": "top", "Live chat": "all"}
        assert bounded.policy.records == 6


@pytest.mark.parametrize(
    "script",
    [
        "ytInitialData = {};",
        "ytInitialPlayerResponse = {};",
        "ytInitialPlayerResponse = {} + more",
        "ytcfg.set({});",
    ],
)
def test_youtube_counts_chat_in_every_object_of_the_first_page(script):
    """This page brings none today, but the ceiling does not rely on that."""
    chat = json.dumps(response([text_action("a")] * 3))
    page = youtube_response(
        text=f"<script>{script.replace('{}', chat)}</script>" + chat_script([])
    )
    page.url = "https://www.youtube.com/watch"
    page.headers, page.history, page.is_redirect = {}, [], False
    with bounded_retrieval(records=2) as bounded:
        with pytest.raises(_PollingCancelled):
            client_requests_initial._get_initial_info(
                page.url, lambda *_args, **_kwargs: page, None
            )
        assert bounded.policy.records == 3
        assert bounded.reasons == ["resource_limit"]


@pytest.mark.parametrize("endpoint", ["player", "next"])
def test_youtube_counts_chat_in_every_answer_of_the_bootstrap(endpoint):
    answer = youtube_response(payload=response([text_action("a")] * 3))
    with bounded_retrieval(records=2) as bounded:
        with pytest.raises(_PollingCancelled):
            client_requests_bootstrap._post_innertube_json(
                lambda *_args, **_kwargs: answer, endpoint, {}, None
            )
        assert bounded.policy.records == 3


def paid_action(message_id, text):
    action = text_action(message_id)
    renderer = action["addChatItemAction"]["item"].pop("liveChatTextMessageRenderer")
    renderer["message"] = {"runs": [{"text": text}]}
    renderer["purchaseAmountText"] = {"simpleText": "$5.00"}
    return item_action("liveChatPaidMessageRenderer", renderer)


REPLAY_PAGES = {
    # The same token and content again, which the loop recognizes and leaves out.
    "repeated": lambda _number: ("0", [text_action("a")] * 40),
    # Each page leads to another one, but none has a message to deliver.
    "empty": lambda number: (str(number), []),
    "unmatched": lambda number: (str(number), [{"ignored": {}}] * 40),
    "paid": lambda number: (str(number), [paid_action(f"p{number}", "x" * 20_000)]),
    "oversized ID": lambda number: (str(number), [text_action(f"{number}" * 9_000)]),
}


@pytest.mark.parametrize(
    ("kind", "ceiling"),
    [
        ("repeated", {"records": 100}),
        ("repeated", {"received_bytes": 30_000}),
        ("unmatched", {"records": 100}),
        ("unmatched", {"received_bytes": 5_000}),
        ("empty", {"received_bytes": 5_000}),
        ("paid", {"records": 3}),
        ("paid", {"received_bytes": 100_000}),
        ("oversized ID", {"received_bytes": 100_000}),
    ],
)
def test_youtube_replay_ends_at_a_ceiling(youtube_loop, monkeypatch, kind, ceiling):
    """Bodies come through the real session, so that their bytes count."""
    pages = []
    for number in range(500):
        token, actions = REPLAY_PAGES[kind](number)
        page = response(actions, continuations=continuation(token), padding="x" * 200)
        pages.append((200, [], json.dumps(page).encode()))
    youtube_loop.params = youtube_loop.params.with_updates(message_groups=["all"])
    youtube_loop.initial_info["status"] = "past"
    youtube_loop.initial_info["continuation_info"] = {"Live chat replay": "0"}
    with (
        scripted_http(monkeypatch, *pages) as wire,
        bounded_retrieval(**ceiling) as bounded,
    ):
        youtube_loop.downloader = YouTubeChatDownloader(proxy="")
        ids = []
        try:
            with pytest.raises(_PollingCancelled):
                ids.extend(item["message_id"] for item in youtube_loop.run())
        finally:
            youtube_loop.downloader.close()
        assert bounded.reasons == ["resource_limit"]
    assert 1 < len(wire.sent) < 500
    assert len(ids) == {"repeated": 40, "empty": 0, "unmatched": 0}.get(
        kind, len(wire.sent) - 1
    )


class Users(YouTubeChatUsersRetrievalMixin):
    """Discover scripted child chats for one channel."""

    def __init__(self, *children):
        self.children = iter(children)
        self.closed = []
        self._request_diagnostics = None

    def get_user_videos(self, **_kwargs):
        try:
            self.child = next(self.children)
        except StopIteration:
            raise _PollingCancelled from None
        return iter(
            [{"video_id": self.child.id, "video_type": "LIVE", "title": "Live"}]
        )

    def get_chat_by_video_id(self, _video_id, _params):
        return self.child


class ChildChat(Chat):
    """Record its own close without an attribute that the outer chat would copy."""

    def close(self):
        if not self._closed:
            self._users_closed.append(self.id)
        super().close()


def child_chat(users_closed, video_id, status, messages):
    chat = ChildChat(
        iter(messages),
        title=f"title {video_id}",
        status=status,
        id=video_id,
        duration=9,
    )
    chat.start_time, chat.video_type = 5, "video"
    chat._users_closed = users_closed
    return chat


def channel_chat(users):
    request = ChatRequest(url="https://www.youtube.com/@example")
    return users._get_chat_by_user_args({"handle": "example"}, request)


def described(chat):
    return (
        chat.title,
        chat.id,
        chat.status,
        chat.duration,
        chat.start_time,
        chat.video_type,
        chat._metadata_pending,
    )


def test_youtube_channel_forgets_a_finished_stream_under_a_policy(monkeypatch):
    monkeypatch.setattr(
        "chat_downloader.utils.timed_generator.polling_sleep", lambda _seconds: None
    )
    closed = []
    pending = ("example", "example", None, None, None, None, True)
    with bounded_retrieval(monitor_statuses=frozenset({"live"})) as bounded:
        users = Users(
            child_chat(closed, "one", "live", [{"message_id": "1"}]),
            child_chat(closed, "two", "live", [{"message_id": "2"}]),
        )
        chat = channel_chat(users)
        assert described(chat) == pending
        assert next(chat.chat) == {"message_id": "1"}
        assert described(chat) == ("title one", "one", "live", 9, 5, "video", False)
        observe_live(active=True)
        states = []
        users_search = users.get_user_videos

        def search(**kwargs):
            states.append(described(chat))
            return users_search(**kwargs)

        users.get_user_videos = search
        assert next(chat.chat) == {"message_id": "2"}
        assert described(chat)[:2] == ("title two", "two")
        with pytest.raises(_PollingCancelled):
            next(chat.chat)
        assert states == [pending, pending]
        assert bounded.observed == [True, False]
        assert closed == ["one", "two"]
        assert not chat._closed
        chat.close()
        assert chat._closed
    assert closed == ["one", "two"]


def test_youtube_channel_keeps_the_last_stream_without_a_policy(monkeypatch):
    monkeypatch.setattr(
        "chat_downloader.utils.timed_generator.polling_sleep", lambda _seconds: None
    )
    chat = channel_chat(Users(child_chat([], "one", "live", [])))
    with pytest.raises(_PollingCancelled):
        next(chat.chat)
    assert described(chat) == ("title one", "one", "live", 9, 5, "video", False)


def test_youtube_channel_closes_a_stream_that_cannot_be_monitored():
    closed = []
    with bounded_retrieval(monitor_statuses=frozenset({"live"})) as bounded:
        chat = channel_chat(Users(child_chat(closed, "one", "post_live", [{}])))
        with pytest.raises(_PollingCancelled):
            next(chat.chat)
        assert bounded.reasons == ["not_live"]
        # The owner still learns which stream it was.
        assert described(chat) == (
            "title one",
            "one",
            "post_live",
            9,
            5,
            "video",
            False,
        )
    assert closed == ["one"]


@pytest.mark.parametrize("ending", ["ceiling", "owner"])
def test_youtube_channel_describes_the_stream_that_retrieval_ended_in(ending):
    def messages():
        yield {"message_id": "1"}
        charge(records=2)

    closed = []
    with bounded_retrieval(records=1):
        chat = channel_chat(Users(child_chat(closed, "one", "live", messages())))
        assert next(chat.chat) == {"message_id": "1"}
        if ending == "ceiling":
            with pytest.raises(_PollingCancelled):
                next(chat.chat)
        chat.close()
        assert described(chat) == ("title one", "one", "live", 9, 5, "video", False)
    assert closed == ["one"]


def test_youtube_channel_forgets_a_stream_that_failed(monkeypatch):
    monkeypatch.setattr(
        "chat_downloader.utils.timed_generator.polling_sleep", lambda _seconds: None
    )

    def messages():
        yield {"message_id": "1"}
        raise ChatDownloaderError

    closed = []
    with bounded_retrieval():
        chat = channel_chat(Users(child_chat(closed, "one", "live", messages())))
        assert next(chat.chat) == {"message_id": "1"}
        with pytest.raises(_PollingCancelled):
            next(chat.chat)
        assert described(chat)[:3] == ("example", "example", None)
        assert chat._metadata_pending
    assert closed == ["one"]


# --- Kick live --------------------------------------------------------------


class WireSocket:
    """Serve scripted bytes to websocket-client in small reads."""

    # websocket-client asks for this private attribute before it closes a socket.
    _closed = False

    def __init__(self, data):
        self.data, self.sent, self.closed = data, b"", False

    def recv(self, size):
        if not self.data:
            raise TimeoutError
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk

    def send(self, data):
        self.sent += data
        return len(data)

    sendall = send

    def gettimeout(self):
        return 0

    def settimeout(self, _timeout):
        pass

    def shutdown(self, _how):
        pass

    def close(self):
        self.closed = True


def text_frame(payload):
    return bytes([0x81, len(payload)]) + payload


@pytest.fixture
def kick_socket(monkeypatch):
    sockets = []

    def connect(data):
        def open_socket(*_args, **_kwargs):
            sockets.append(WireSocket(data))
            return sockets[-1]

        monkeypatch.setattr(websocket_transport, "open_proxied_tls_socket", open_socket)
        monkeypatch.setattr(
            "websocket._handshake._create_sec_websocket_key", lambda: "k"
        )
        monkeypatch.setattr(
            "websocket._handshake._validate", lambda *_args: (True, None)
        )
        return websocket_transport._default_connector("wss://ws.kick.com/x", 1), sockets

    monkeypatch.setattr(_handshake, "CookieJar", SimpleCookieJar())
    return connect


UPGRADE = (
    b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
    b"Connection: Upgrade\r\nSec-WebSocket-Accept: x\r\n"
    b"Set-Cookie: session=1; Domain=kick.com\r\n\r\n"
)


def test_kick_socket_counts_each_byte_and_never_returns_cookies(kick_socket):
    frames = text_frame(b'{"event":"a"}') + bytes([0x89, 0]) + text_frame(b"[]")
    with bounded_retrieval() as bounded:
        for index in range(1, 3):
            connection, sockets = kick_socket(UPGRADE + frames)
            assert connection.recv() == '{"event":"a"}'
            assert connection.recv() == "[]"
            assert bounded.policy.received_bytes == index * len(UPGRADE + frames)
            assert _handshake.CookieJar.jar == {}
            assert "set-cookie" not in connection.getheaders()
        assert all(b"Cookie" not in item.sent for item in sockets)


@pytest.mark.parametrize("missing", [0, 1, 3])
def test_kick_socket_counts_fragments_and_unfinished_payloads(kick_socket, missing):
    ping = bytes([0x89, 0])
    frames = (
        (bytes([0x01, 5]) + b'{"eve' + ping + bytes([0x00, 4]) + b'nt":' + ping)
        + bytes([0x80, 4])
        + b'"a"}'
    )
    wire = (UPGRADE + frames)[: len(UPGRADE + frames) - missing]
    with bounded_retrieval() as bounded:
        connection, _sockets = kick_socket(wire)
        if missing:
            with pytest.raises(WebSocketTimeoutException):
                connection.recv()
        else:
            assert connection.recv() == '{"event":"a"}'
        assert bounded.policy.received_bytes == len(wire)


def test_kick_ceiling_at_the_first_message_leaves_it_outstanding(kick_socket):
    with bounded_retrieval(received_bytes=len(UPGRADE)) as bounded:
        connection, _sockets = kick_socket(UPGRADE + text_frame(b'{"event":"a"}'))
        assert bounded.policy.caught_up
        with pytest.raises(_PollingCancelled):
            connection.recv()
        assert bounded.reasons == ["resource_limit"]
        assert not bounded.policy.caught_up


def test_kick_socket_cookies_return_when_the_policy_ends(kick_socket):
    kick_socket(UPGRADE)
    with bounded_retrieval():
        for _ in range(2):
            _connection, sockets = kick_socket(UPGRADE.replace(b"n=1", b"n=2"))
            assert b"Cookie" not in sockets[-1].sent
        jar = _handshake.CookieJar
    _connection, sockets = kick_socket(UPGRADE.replace(b"n=1", b"n=3"))
    assert b"Cookie: session=1\r\n" in sockets[-1].sent
    _connection, sockets = kick_socket(UPGRADE)
    assert b"Cookie: session=3\r\n" in sockets[-1].sent
    assert _handshake.CookieJar is jar


def test_kick_socket_keeps_handshake_cookies_without_a_policy(kick_socket):
    kick_socket(UPGRADE)
    connection, sockets = kick_socket(UPGRADE)
    assert "set-cookie" in connection.getheaders()
    assert b"Cookie: session=1" in sockets[1].sent
    assert isinstance(sockets[1], WireSocket)


def test_kick_failed_handshakes_are_counted(kick_socket):
    refusal = (
        b"HTTP/1.1 403 Forbidden\r\nContent-Length: 4\r\n"
        b"Set-Cookie: session=1\r\n\r\nnope"
    )
    with bounded_retrieval() as bounded:
        for _ in range(2):
            with pytest.raises(WebSocketBadStatusException) as refused:
                kick_socket(refusal)
            assert refused.value.resp_headers is None
        assert bounded.policy.received_bytes == 2 * len(refusal)


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_rejected_handshake_leaves_no_cookie_in_its_error(
    kick_socket, bounded_call
):
    refusal = (
        b"HTTP/1.1 403 Forbidden\r\nContent-Length: 4\r\n"
        b"Set-Cookie: session=1\r\n\r\nnope"
    )
    transport = websocket_transport.KickPusherTransport(
        url="wss://x", connector=lambda *_args, **_kwargs: kick_socket(refusal)
    )
    with bounded_retrieval() if bounded_call else nullcontext():
        with pytest.raises(ConnectionError, match="HTTP 403") as refused:
            transport.connect(1)
        rejection = refused.value.__cause__
        assert "Handshake status 403" in str(rejection)
        assert rejection.status_code == 403
        kept = f"{rejection} {rejection.__dict__}"
        for text in ("session", "Forbidden", "nope"):
            assert (text in kept) is not bounded_call


@pytest.mark.parametrize("missing", [0, 1])
def test_kick_refused_upgrade_counts_as_one_body(kick_socket, missing):
    refusal = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 5\r\n\r\n12345"
    with bounded_retrieval(body_bytes=len(refusal) - missing) as bounded:
        error = _PollingCancelled if missing else WebSocketBadStatusException
        with pytest.raises(error):
            kick_socket(refusal)
        assert bounded.policy.received_bytes == len(refusal)
        assert bounded.reasons == ["resource_limit"] * missing


def test_kick_batch_entries_are_counted_before_decoding():
    raw = b'{}\nnot json\n[]\n{"push":{"pub":{"data":{"event":"x"}},"channel":"c"}}'
    transport = KickCentrifugoTransport(client=Mock(), url="wss://x")
    transport._ws = FakeWebSocket([raw, TimeoutError(), TimeoutError()])
    with bounded_retrieval() as bounded:
        assert transport.recv()["event"] == "pusher:ping"
        assert bounded.policy.records == 4
        assert not bounded.policy.caught_up
        assert transport.recv()["event"] == "x"
        assert not bounded.policy.caught_up
        assert transport.recv() is None
        assert bounded.policy.caught_up


def test_kick_batch_entries_after_a_disconnect_are_counted():
    raw = b'{"push":{"disconnect":{"code":3000}}}\n{}\n{}\n{}'
    transport = KickCentrifugoTransport(client=Mock(), url="wss://x")
    transport._ws = FakeWebSocket([raw])
    with bounded_retrieval(records=3) as bounded:
        with pytest.raises(_PollingCancelled):
            transport.recv()
        assert bounded.policy.records == 4
        assert bounded.reasons == ["resource_limit"]
    transport = KickCentrifugoTransport(client=Mock(), url="wss://x")
    transport._ws = FakeWebSocket([raw])
    with pytest.raises(ConnectionError):
        transport.recv()


@pytest.mark.parametrize("following", [b"", b"\n{}"])
def test_kick_batch_entries_after_a_disconnect_are_lost(following):
    raw = b'{"push":{"disconnect":{"code":3000}}}' + following
    transport = KickCentrifugoTransport(client=Mock(), url="wss://x")
    transport._ws = FakeWebSocket([raw])
    with bounded_retrieval() as bounded:
        with pytest.raises(ConnectionError):
            transport.recv()
        assert bounded.policy.record_loss is bool(following)


@pytest.mark.parametrize("ending", ["", "\n"])
@pytest.mark.parametrize("encode", [str, str.encode])
def test_kick_oversized_batch_is_counted_completely(encode, ending):
    limit = centrifugo_transport.MAX_CENTRIFUGO_BATCH_ENTRIES
    disconnect = '{"push":{"disconnect":{"code":3000}}}'
    for entries, ceiling, error in (
        (["{}"] * (limit + 1), limit + 1, _PollingCancelled),
        (["{}"] * (limit + 1), 2, _PollingCancelled),
        (["{}"] * limit, limit, None),
        (["[]"] * (limit - 1) + [disconnect, "{}"], limit + 1, ConnectionError),
    ):
        transport = KickCentrifugoTransport(client=Mock(), url="wss://x")
        transport._heartbeat_at = float("inf")
        transport._ws = FakeWebSocket([encode("\n".join(entries) + ending)])
        with bounded_retrieval(records=ceiling) as bounded:
            with pytest.raises(error) if error else nullcontext():
                transport.recv()
            assert bounded.policy.records == len(entries)
            stopped = error is _PollingCancelled
            assert bounded.reasons == ["resource_limit"] * stopped
            assert bounded.policy.record_loss is (error is ConnectionError)


@pytest.mark.parametrize(
    ("frame", "lost"),
    [
        ({"data": {}}, True),
        ({"event": 5}, True),
        ({"event": ""}, True),
        ({"event": "App\\Events\\Unfamiliar"}, False),
    ],
)
def test_kick_frame_without_an_event_name_is_lost(frame, lost):
    transport = websocket_transport.KickPusherTransport(url="wss://x")
    transport._ws = FakeWebSocket([json.dumps(frame)])
    with bounded_retrieval() as bounded:
        assert transport.recv() == frame
        assert bounded.policy.record_loss is lost


@pytest.mark.parametrize(
    "broken",
    [
        '{"push":' + "[" * 200_000,
        '{"id":1,"connect":{"ping":1' + "0" * 400 + "}}",
    ],
)
def test_kick_batch_that_cannot_be_decoded_is_lost(broken):
    """The error ends the reader before it took the publication."""
    connection = KickCentrifugoTransport(client=Mock(), url="wss://x")
    connection._heartbeat_at = float("inf")
    published = '{"push":{"pub":{"data":{"event":"x"}}}}'
    connection._ws = FakeWebSocket([f"{published}\n{broken}"])
    connection._command("connect", {})
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    with bounded_retrieval() as bounded:
        owner._read(connection)
        assert isinstance(
            owner._reader_errors.get_nowait(), (RecursionError, OverflowError)
        )
        assert bounded.policy.record_loss
        assert bounded.policy.caught_up


def test_kick_batch_is_delivered_before_the_token_is_renewed():
    caught_up = []
    client = Mock()
    client.connection_token.side_effect = lambda: (
        caught_up.append(bounded.policy.caught_up) or "token"
    )
    raw = b'{"push":{"pub":{"data":{"event":"x"}},"channel":"c"}}'
    transport = KickCentrifugoTransport(client=client, url="wss://x")
    transport._ws = FakeWebSocket([raw, TimeoutError()])
    transport._heartbeat_at = float("inf")
    with bounded_retrieval() as bounded:
        assert transport.recv()["event"] == "x"
        assert not bounded.policy.caught_up
        transport._refresh_at = 0.0
        assert transport.recv() is None
    assert caught_up == [True]


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_only_an_acknowledgement_confirms_the_chat(bounded_call):
    channel = "chatrooms.456.v2"
    confirms = LiveHistoryRecovery("456", allow_untagged=False).confirms_chat
    event = json.dumps({"event": PUSHER_SUBSCRIPTION_SUCCEEDED, "data": {}})
    published = {"push": {"channel": channel, "pub": {"data": event}}}
    reply = {"id": 1, "subscribe": {}}
    transport = KickCentrifugoTransport(client=Mock(), url="wss://x")
    transport._ws = FakeWebSocket([json.dumps(published), json.dumps(reply)])
    transport._heartbeat_at = float("inf")
    transport.subscribe_channels([channel])
    with bounded_retrieval() if bounded_call else nullcontext():
        forged, acknowledged = transport.recv(), transport.recv()
    assert forged["event"] == acknowledged["event"]
    assert forged["channel"] == acknowledged["channel"] == channel
    assert not confirms(forged)
    assert confirms(acknowledged) is bounded_call
    assert (type(acknowledged) is dict) is not bounded_call


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_acknowledgement_is_copied_only_under_a_policy(bounded_call):
    transport = pt._NegotiatedPusherTransport(url="wss://x")
    transport._ws = FakeWebSocket([CONFIRMED])
    transport._pending_subscriptions["chatrooms.456.v2"] = float("inf")
    received = []
    receive = websocket_transport.KickPusherTransport.recv

    class Recording(websocket_transport.KickPusherTransport):
        def recv(self):
            received.append(receive(self))
            return received[-1]

    transport.__class__ = type("Negotiated", (type(transport), Recording), {})
    with bounded_retrieval() if bounded_call else nullcontext():
        frame = transport.recv()
    assert frame == received[0] == json.loads(CONFIRMED)
    assert (frame is received[0]) is not bounded_call
    assert not transport._pending_subscriptions


def test_kick_only_the_reader_settles_a_wire_message():
    transport = websocket_transport.KickPusherTransport(url="wss://x")
    transport._ws = FakeWebSocket(['{"event":"a"}'])
    with bounded_retrieval() as bounded:
        assert transport.recv() == {"event": "a"}
        assert bounded.policy.records == 1
        transport.close()
        assert not bounded.policy.caught_up
        transport.settle_input()
        assert bounded.policy.caught_up


@pytest.mark.parametrize("stop", ["close", "request_stop"])
def test_kick_reader_that_outlives_the_shutdown_keeps_its_input(monkeypatch, stop):
    """Closing the socket decides nothing about a frame that the reader has."""
    connection = websocket_transport.KickPusherTransport(url="wss://x")
    connection._ws = FakeWebSocket(['{"event":"message"}'])
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    decoded, resume = threading.Event(), threading.Event()
    read_frames = pt.read_frames

    def block_after_the_first(transport):
        for frame in read_frames(transport):
            decoded.set()
            assert resume.wait(5)
            yield frame

    monkeypatch.setattr(pt, "read_frames", block_after_the_first)
    reader = threading.Thread(target=owner._read, args=(connection,), daemon=True)
    owner._transports.append(connection)
    owner._clients.append(Mock())
    owner._workers.append(reader)
    with bounded_retrieval() as bounded:
        reader.start()
        assert decoded.wait(5)
        getattr(owner, stop)()
        owner.close()
        assert reader.is_alive()
        assert not bounded.policy.caught_up
        assert not bounded.policy.record_loss
        resume.set()
        reader.join(5)
        assert bounded.policy.caught_up is (stop == "close")
        assert bounded.policy.record_loss is (stop == "close")


@pytest.mark.parametrize("ending", [b"", OSError("reset")])
@pytest.mark.parametrize("stop", ["close", "request_stop"])
@pytest.mark.parametrize(
    ("wire", "lost"),
    [
        (bytes([0x88]), True),
        (bytes([0x88, 2, 0x03]), True),
        (bytes([0x81]), True),
        (bytes([0x81, 0]), True),
        (bytes([0x88, 2, 0x03, 0xE8]), False),
    ],
    ids=lambda part: part.hex() if isinstance(part, bytes) else None,
)
def test_kick_reader_that_outlives_the_shutdown_reports_what_was_cut_off(
    kick_socket, monkeypatch, wire, lost, stop, ending
):
    """The transport is closed before its reader learns how the connection ended."""
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    arrived, resume = threading.Event(), threading.Event()
    with bounded_retrieval() as bounded:
        transport, sock = kick_wire_transport(kick_socket, wire)
        receive = websocket_transport._BoundedWebSocket.recv

        def resume_late(connection):
            try:
                return receive(connection)
            finally:
                arrived.set()
                assert resume.wait(5)

        monkeypatch.setattr(websocket_transport._BoundedWebSocket, "recv", resume_late)
        parts = [bytes([byte]) for byte in wire]
        sock.recv = Mock(side_effect=[*parts, ending])
        reader = threading.Thread(target=owner._read, args=(transport,), daemon=True)
        owner._transports.append(transport)
        owner._clients.append(Mock())
        owner._workers.append(reader)
        reader.start()
        assert arrived.wait(5)
        getattr(owner, stop)()
        owner.close()
        assert reader.is_alive()
        assert transport._ws is None
        assert not bounded.policy.record_loss
        resume.set()
        reader.join(5)
        # After the owner's stop, the report stays as it was.
        assert bounded.policy.caught_up is (stop == "close")
        assert bounded.policy.record_loss is (lost and stop == "close")
        # An empty message still counts as one record.
        assert bounded.policy.records == (wire == text_frame(b""))
        assert isinstance(owner._reader_errors.get_nowait(), ConnectionError)


def kick_wire_transport(kick_socket, wire):
    """Connect a transport through websocket-client to scripted bytes."""
    connection, sockets = kick_socket(UPGRADE + wire)
    transport = websocket_transport.KickPusherTransport(
        url="wss://x", connector=lambda *_args, **_kwargs: connection
    )
    transport.connect(1)
    return transport, sockets[-1]


FRAGMENTS = [bytes([0x01, 5]) + b'{"eve', bytes([0x80, 7]) + b'nt":""}']


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_closed_connection_keeps_no_input(kick_socket, monkeypatch, bounded_call):
    """A caller can hold on to the chat, and so to the transport, for long."""
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    clock = Mock(side_effect=[0.0, 181.0])
    monkeypatch.setattr(websocket_transport, "time", Mock(monotonic=clock))
    with bounded_retrieval() if bounded_call else nullcontext():
        transport, _sock = kick_wire_transport(kick_socket, FRAGMENTS[0])
        transport._connector = None
        owner._transports.append(transport)
        connection = weakref.ref(transport._ws)
        frames = weakref.ref(transport._ws.frame_buffer)
        owner._read(transport)
        gc.collect()
        assert connection() is None
        assert frames() is None


@pytest.mark.parametrize(
    ("begun", "rest"),
    [
        (text_frame(b'{"event":"a"}')[:1], text_frame(b'{"event":"a"}')[1:]),
        (bytes([0x82]), text_frame(b'{"event":"a"}')[1:]),
        (text_frame(b'{"event":"a"}')[:2], text_frame(b'{"event":"a"}')[2:]),
        (text_frame(b'{"event":"a"}')[:9], text_frame(b'{"event":"a"}')[9:]),
        (FRAGMENTS[0], FRAGMENTS[1]),
        (FRAGMENTS[0] + bytes([0x89, 0]), FRAGMENTS[1]),
    ],
)
def test_kick_unfinished_wire_message_is_outstanding(kick_socket, begun, rest):
    with bounded_retrieval() as bounded:
        transport, sock = kick_wire_transport(kick_socket, begun)
        for _ in range(2):
            assert transport.recv() is None
            assert not bounded.policy.caught_up
        sock.data = rest
        assert "event" in transport.recv()
        assert not bounded.policy.caught_up
        assert transport.recv() is None
        assert bounded.policy.caught_up


@pytest.mark.parametrize("begun", [b"", FRAGMENTS[0]])
@pytest.mark.parametrize(
    ("arrived", "rest"),
    [
        (bytes([0x83]), bytes([0])),
        (bytes([0x83, 2]), b"{}"),
        (bytes([0x8B]), bytes([0])),
        (bytes([0xC1]), bytes([2]) + b"{}"),
        (bytes([0xC9]), bytes([0])),
        (bytes([0x9A]), bytes([0])),
        (bytes([0x09]), bytes([0])),
        # A PING is too long as soon as its length must be above 125.
        (bytes([0x89, 126, 1]), bytes([0]) + b"x" * 256),
        (bytes([0x89, 126, 0, 126]), b"x" * 126),
        (bytes([0x89, 127]) + bytes(7) + bytes([126]), b"x" * 126),
        (bytes([0x89, 126, 0, 126]) + b"x" * 125, b"x"),
        (bytes([0xC8]), bytes([0])),
        (bytes([0x88]), bytes([1, 0])),
        (bytes([0x88, 1]), bytes([0])),
        (bytes([0x88, 2, 0]), bytes([0])),
        (bytes([0x88, 3, 0x03, 0xE8]), bytes([0xFF])),
    ],
    ids=lambda part: part[:3].hex(),
)
def test_kick_frame_that_the_library_refuses_is_lost_input(
    kick_socket, begun, arrived, rest
):
    """It could have been a message, and it ends the connection."""
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    with bounded_retrieval() as bounded:
        transport, sock = kick_wire_transport(kick_socket, begun + arrived)
        for _ in range(3):
            assert transport.recv() is None
            assert not bounded.policy.caught_up
        assert not bounded.policy.record_loss
        sock.data = rest
        owner._read(transport)
        assert isinstance(owner._reader_errors.get_nowait(), ConnectionError)
        assert bounded.policy.caught_up
        assert bounded.policy.record_loss


@pytest.mark.parametrize("ending", ["end of input", "reset", "idle"])
@pytest.mark.parametrize(
    ("wire", "lost"),
    [
        (bytes([0x83]), True),
        (bytes([0xC8]), True),
        (bytes([0x88, 1]), True),
        (bytes([0x88, 126, 0, 126]), True),
        (bytes([0x88, 5, 0, 0]), True),
        # Nobody knows how this one would have ended.
        (bytes([0x88]), True),
        (bytes([0x88, 0]), False),
        (bytes([0x88, 2, 0x03, 0xE8]), False),
        (bytes([0x89]), False),
        (bytes([0x89, 5]) + b"x", False),
        (b"", False),
    ],
    ids=lambda part: part.hex() or "nothing" if isinstance(part, bytes) else None,
)
def test_kick_frame_that_the_connection_cuts_off_is_lost(
    kick_socket, monkeypatch, wire, lost, ending
):
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    last = {"end of input": b"", "reset": OSError("reset"), "idle": TimeoutError()}
    clock = Mock(side_effect=[0.0, 181.0])
    monkeypatch.setattr(websocket_transport, "time", Mock(monotonic=clock))
    with bounded_retrieval() as bounded:
        transport, sock = kick_wire_transport(kick_socket, wire)
        parts = (bytes([byte]) for byte in wire)
        sock.recv = Mock(side_effect=[*parts, last[ending]])
        owner._read(transport)
        assert isinstance(owner._reader_errors.get_nowait(), ConnectionError)
        assert bounded.policy.caught_up
        assert bounded.policy.record_loss is lost


@pytest.mark.parametrize(
    "wire",
    [
        b"",
        bytes([0x89]),
        bytes([0x89, 0]),
        bytes([0x89, 125]),
        bytes([0x89, 125]) + b"x" * 125,
        bytes([0x8A]),
        bytes([0x8A, 0]),
        # The shortest form of a length is not required either.
        bytes([0x89, 126]),
        bytes([0x89, 126, 0, 0]),
        bytes([0x89, 126, 0, 5]) + b"hello",
        bytes([0x89, 127]) + bytes(8),
        # The library accepts these, although the protocol forbids them.
        bytes([0x0A, 0]),
        bytes([0x8A, 126, 0, 126]) + b"x" * 126,
    ],
    ids=lambda wire: wire[:3].hex() or "nothing",
)
def test_kick_control_frames_are_not_outstanding(kick_socket, wire):
    with bounded_retrieval() as bounded:
        transport, _sock = kick_wire_transport(kick_socket, wire)
        assert transport.recv() is None
        assert bounded.policy.caught_up


@pytest.mark.parametrize(
    ("wire", "held"),
    [
        (text_frame(b'{"event":"a"}'), True),
        (FRAGMENTS[0] + bytes([0x89, 0]) + FRAGMENTS[1], True),
        (bytes([0x88, 2, 0x03, 0xE8]), True),
        (bytes([0x89, 0]), False),
    ],
)
def test_kick_input_is_outstanding_before_it_is_charged(
    kick_socket, monkeypatch, wire, held
):
    states = []
    with bounded_retrieval() as bounded:
        transport, _sock = kick_wire_transport(kick_socket, wire)
        charge = rp.RetrievalPolicy.charge

        def watch(self, *, records=0, received=0):
            charge(self, records=records, received=received)
            states.append(not self.caught_up)

        monkeypatch.setattr(rp.RetrievalPolicy, "charge", watch)
        with suppress(ConnectionError):
            transport.recv()
        assert states
        assert set(states) == {held}
        assert bounded.policy.received_bytes == len(UPGRADE + wire)


def test_kick_ping_is_outstanding_as_soon_as_its_length_is_too_large(
    kick_socket, monkeypatch
):
    states = []
    with bounded_retrieval():
        wire = bytes([0x89, 126, 0, 126])
        transport, sock = kick_wire_transport(kick_socket, b"")
        sock.recv = Mock(side_effect=[*(bytes([byte]) for byte in wire), TimeoutError])
        charge = rp.RetrievalPolicy.charge

        def watch(self, **amounts):
            charge(self, **amounts)
            states.append(self.caught_up)

        monkeypatch.setattr(rp.RetrievalPolicy, "charge", watch)
        assert transport.recv() is None
        assert states == [True, True, True, False]


@pytest.mark.parametrize("begun", [b"", FRAGMENTS[0]])
@pytest.mark.parametrize("ending", ["close frame", "end of input", "reset"])
def test_kick_close_ends_observation_before_anything_else(
    kick_socket, monkeypatch, ending, begun
):
    """The reply to a close frame can block, and nothing follows the frame."""
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    with bounded_retrieval() as bounded:
        close_frame = bytes([0x88, 2, 0x03, 0xE9]) if ending == "close frame" else b""
        transport, sock = kick_wire_transport(kick_socket, begun + close_frame)
        observe_live(active=True, source=owner)
        if ending != "close frame":
            assert transport.recv() is None
            lost = OSError("reset") if ending == "reset" else b""
            sock.recv = Mock(side_effect=[lost])
        replies = []

        def reply(_data):
            replies.append(bounded.observed[-1])
            raise TimeoutError

        sock.send = sock.sendall = reply
        with watched_releases(monkeypatch, bounded) as states:
            owner._read(transport)
        assert states == [([False], bool(begun))]
        assert not any(replies)
        assert bool(replies) is (ending != "end of input")
        lost = owner._reader_errors.get_nowait()
        assert lost.close_code == (1001 if ending == "close frame" else None)


@pytest.mark.parametrize("outer", [False, True])
def test_kick_idle_connection_is_outstanding_before_it_is_reported(
    kick_socket, monkeypatch, outer
):
    """The reader and the consumer of its frames each have a deadline."""
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    owner._receive_timeout = 0.01
    states = []
    clock = Mock(side_effect=[0.0, 181.0])
    monkeypatch.setattr(websocket_transport, "time", Mock(monotonic=clock))

    def note(*_args):
        states.append((bounded.policy.caught_up, bounded.policy.record_loss))

    with bounded_retrieval() as bounded:
        transport, _sock = kick_wire_transport(kick_socket, b"")
        observe_live(active=True, source=owner)
        monkeypatch.setattr(websocket_transport, "logger", Mock(debug=note))
        with watched_releases(monkeypatch, bounded) as released:
            if outer:
                with pytest.raises(ConnectionError, match="idle"):
                    next(websocket_transport.read_frames(owner))
                observe_live(active=False, source=owner)
                owner.close()
            else:
                owner._read(transport)
                assert "idle" in str(owner._reader_errors.get_nowait())
        assert states[0] == (False, False)
        # The end is no input that could be lost.
        assert released
        assert set(map(repr, released)) == {repr(([False], False))}
        assert bounded.policy.caught_up


@pytest.mark.parametrize(
    ("missed", "refusal", "error"),
    [
        ("heartbeat", None, ConnectionError),
        ("reply", None, ConnectionError),
        ("subscription", None, ConnectionError),
        ("renewal", KickServerError("unavailable"), ConnectionError),
        ("renewal", KickError("refused"), KickError),
        ("renewal", CaptchaChallengeRequired("denied"), CaptchaChallengeRequired),
    ],
)
def test_kick_missed_deadline_is_outstanding_until_it_is_reported(
    missed, refusal, error
):
    client = Mock()
    client.connection_token.side_effect = refusal
    transport = KickCentrifugoTransport(client=client, url="wss://x")
    transport._ws = FakeWebSocket([])
    if missed == "heartbeat":
        transport._heartbeat_at = 0.0
    elif missed == "reply":
        transport._commands[1] = ("subscribe", "c", 0.0)
    elif missed == "renewal":
        transport._refresh_at = 0.0
    else:
        transport = _NegotiatedPusherTransport(url="wss://x")
        transport._pending_subscriptions["c"] = 0.0
    with bounded_retrieval() as bounded:
        with pytest.raises(error) as caught:
            transport.recv()
        assert not bounded.policy.caught_up
        transport.settle_input(caught.value)
        assert bounded.policy.caught_up
        assert not bounded.policy.record_loss


@pytest.mark.parametrize("arrived", [1, 2, 3])
@pytest.mark.parametrize("begun", [b"", FRAGMENTS[0]])
def test_kick_close_frame_that_arrives_in_parts_stays_outstanding(
    kick_socket, arrived, begun
):
    close_frame = bytes([0x88, 2, 0x03, 0xE8])
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    with bounded_retrieval() as bounded:
        transport, sock = kick_wire_transport(
            kick_socket, begun + close_frame[:arrived]
        )
        for _ in range(3):
            assert transport.recv() is None
            assert not bounded.policy.caught_up
        sock.data = close_frame[arrived:]
        owner._read(transport)
        assert owner._reader_errors.get_nowait().close_code == 1000
        assert bounded.policy.caught_up
        assert bounded.policy.record_loss is bool(begun)


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_ping_reply_that_times_out_ends_only_a_bounded_connection(
    kick_socket, bounded_call
):
    """A part of the reply was sent, so the connection is of no more use."""
    with bounded_retrieval() if bounded_call else nullcontext():
        transport, sock = kick_wire_transport(kick_socket, bytes([0x89, 0]))
        sock.send = sock.sendall = Mock(side_effect=[1, TimeoutError()])
        if bounded_call:
            with pytest.raises(ConnectionError, match="closed"):
                transport.recv()
        else:
            assert transport.recv() is None


def test_kick_close_reply_that_times_out_looks_idle_without_a_policy(kick_socket):
    transport, sock = kick_wire_transport(kick_socket, bytes([0x88, 0]))
    sock.send = sock.sendall = Mock(side_effect=TimeoutError)
    assert transport.recv() is None


@pytest.mark.parametrize("begun", [b"", bytes([0x81]), FRAGMENTS[0]])
@pytest.mark.parametrize("ended", [False, True])
def test_kick_connection_loss_cuts_off_an_unfinished_message(kick_socket, begun, ended):
    """Without the owner's stop, retrieval goes on with another connection."""
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    with bounded_retrieval() as bounded:
        transport, sock = kick_wire_transport(kick_socket, begun)
        assert transport.recv() is None
        sock.recv = Mock(side_effect=OSError("reset"))
        if ended:
            owner.request_stop()
        owner._read(transport)
        assert bounded.policy.caught_up is not (ended and bool(begun))
        assert bounded.policy.record_loss is (not ended and bool(begun))


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_closing_reads_no_further_input_under_a_policy(kick_socket, bounded_call):
    """Nobody is left to take what arrives before the reply to a close frame."""
    late = text_frame(b'{"event":"a"}') + bytes([0x88, 0])
    with bounded_retrieval() if bounded_call else nullcontext() as bounded:
        transport, sock = kick_wire_transport(kick_socket, late)
        transport.close()
        assert (sock.data == late) is bounded_call
        assert sock.closed
        # The close frame itself is still sent.
        assert bytes([0x88]) in sock.sent
        if bounded_call:
            assert bounded.policy.received_bytes == len(UPGRADE)
            assert bounded.policy.caught_up


@pytest.mark.parametrize(
    ("wire", "records"),
    [
        (text_frame(b""), 1),
        (bytes([0x82, 0]), 1),
        (bytes([0x88, 0]), 0),
        (bytes([0x88, 2, 0x03, 0xE8]), 0),
    ],
)
def test_kick_empty_message_counts_but_a_close_frame_does_not(
    kick_socket, wire, records
):
    with bounded_retrieval() as bounded:
        transport, _sock = kick_wire_transport(kick_socket, wire)
        with pytest.raises(ConnectionError, match="closed"):
            transport.recv()
        assert bounded.policy.records == records
        assert bounded.policy.record_loss is bool(records)


class BlockingSocket(FakeWebSocket):
    """Deliver scripted frames, then wait until the transport is stopped.

    A scripted connection loss waits until the consumer has seen the
    subscription, because readers run ahead of it.
    """

    def __init__(self, frames, confirmed=None):
        super().__init__(frames)
        self.confirmed = confirmed
        self.aborted = threading.Event()

    def recv(self):
        if self._recv_results:
            if isinstance(self._recv_results[0], ConnectionError):
                assert self.confirmed.wait(5)
            return super().recv()
        if self.aborted.wait(0.01):
            raise OSError("closed")
        raise TimeoutError

    def abort(self):
        self.aborted.set()

    def close(self):
        self.abort()
        super().close()


class PostSession(FakeKickSession):
    post = FakeKickSession.get


CHANNEL = {"id": 123, "chatroom": {"id": 456}, "livestream": None}
CONFIRMED = json.dumps(
    {"event": PUSHER_SUBSCRIPTION_SUCCEEDED, "channel": "chatrooms.456.v2"}
)


def chat_event(message_id, created_at="2026-01-01T00:00:05Z"):
    frame = pusher_frame(
        "App\\Events\\ChatMessageEvent", raw_message(message_id, created_at)
    )
    return json.dumps({**frame, "channel": "chatrooms.456.v2"})


@contextmanager
def public_kick_chat(
    monkeypatch, *connections, preload=(), history=(), viewers=(), channel=None
):
    """Compose the real public transport from scripted sockets and responses."""
    channel = channel or CHANNEL
    descriptor = {
        "data": {
            "mode": "websocket",
            "connections": [
                {"provider": "pusher", "credentials": {"app_key": "k", "cluster": "u"}}
            ],
        }
    }
    monkeypatch.setattr(
        rc,
        "create_kick_session",
        lambda **_kwargs: PostSession([FakeResponse(payload=descriptor)]),
    )
    pending_viewers = list(viewers)

    class StateSession(FakeKickSession):
        def get(self, url, **_kwargs):
            if "viewers" in url:
                return FakeResponse(payload=pending_viewers.pop(0))
            return FakeResponse(payload=channel)

    monkeypatch.setattr(ps, "create_kick_session", lambda **_kwargs: StateSession())
    sockets = []
    confirmed = threading.Event()
    for chat_frames, global_frames in connections:
        sockets += [
            BlockingSocket(list(chat_frames), confirmed),
            BlockingSocket(list(global_frames), confirmed),
        ]
    waiting = iter(sockets)
    monkeypatch.setattr(pt, "_default_connector", lambda *_a, **_k: next(waiting))
    monkeypatch.setattr(live_service, "wait_for_reconnect", Mock())
    monkeypatch.setattr(live_service, "_MIN_RECEIVE_TIMEOUT_SECONDS", 0.05)
    downloader = FakeDownloader()
    client = downloader._kick_api_client = MagicMock()
    client.fetch_channel.return_value = channel
    client.fetch_preloaded_chat_state.return_value = preload or None
    pages = iter(history)

    def fetch_page(*_args, **_kwargs):
        # The consumer asks for history right after it saw the subscription.
        confirmed.set()
        return next(pages, message_page([], cursor=None))

    client.fetch_message_page.side_effect = fetch_page
    chat = live_service.get_chat_by_channel(
        downloader,
        "slug",
        ChatRequest(
            url="https://kick.com/slug",
            message_groups=["all"],
            max_attempts=1,
            message_receive_timeout=0.05,
        ),
    )
    try:
        yield SimpleNamespace(
            chat=chat, sockets=sockets, client=client, confirmed=confirmed
        )
    finally:
        chat.close()


def preload_of(data):
    """Return the state that the real client builds from one response."""
    page = {"data": data}
    client = KickApiClient(session=FakeKickSession([FakeResponse(200, page)]))
    return client.fetch_preloaded_chat_state("1", "slug")


def preload(*messages, pin=None):
    return preload_of({"messages": list(messages), "pinned_message": pin})


@pytest.mark.parametrize("data", [None, {}, {"messages": None}, {"messages": []}])
def test_kick_empty_recent_messages_are_not_malformed(data):
    state = preload_of(data)
    assert not state.messages
    assert not state.malformed_messages
    assert not state.malformed_pin


def pin(message_id):
    return {"id": f"pin-{message_id}", "message": raw_message(message_id)}


@pytest.mark.parametrize("live_only", [None, False, True])
@pytest.mark.parametrize("online", [True, False])
def test_kick_live_only_skips_preload_startup_history_and_setup_state(
    monkeypatch, live_only, online
):
    """None stands for ordinary retrieval, without any policy."""
    livestream = {"id": 9, "session_title": "t"} if online else None
    startup = message_page(
        [raw_message("startup", "2026-01-01T00:00:02Z")], cursor=None
    )
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    # Both setup snapshots wait in the queue while the subscription is confirmed.
    queued, consumed = threading.Event(), threading.Event()
    states = {"queued": 0, "consumed": 0}
    put_state, receive = pt.KickPublicTransport._put_state, pt.KickPublicTransport.recv

    def count_queued(self, frame):
        put_state(self, frame)
        states["queued"] += 1
        if states["queued"] == 2:
            queued.set()

    def count_consumed(self):
        frame = receive(self)
        if frame is not None and frame.get("source") == "public_rest":
            states["consumed"] += 1
            if states["consumed"] == 2:
                consumed.set()
        return frame

    monkeypatch.setattr(pt.KickPublicTransport, "_put_state", count_queued)
    monkeypatch.setattr(pt.KickPublicTransport, "recv", count_consumed)

    class OrderedSocket(BlockingSocket):
        def recv(self):
            gate = {2: queued, 1: consumed}.get(len(self._recv_results))
            assert gate is None or gate.wait(5)
            return super().recv()

    ordinary = nullcontext(SimpleNamespace(observed=[True]))
    with (
        ordinary
        if live_only is None
        else bounded_retrieval(live_only=live_only) as bounded,
        public_kick_chat(
            monkeypatch,
            ([], []),
            preload=preload(raw_message("old", "2026-01-01T00:00:01Z"), pin=pin("p")),
            history=[startup],
            viewers=[[{"livestream_id": 9, "viewers": 5}]],
            channel={**CHANNEL, "livestream": livestream},
        ) as run,
    ):
        sockets = iter(
            [OrderedSocket([CONFIRMED, chat_event("live")]), *run.sockets[1:]]
        )
        monkeypatch.setattr(pt, "_default_connector", lambda *_a, **_k: next(sockets))
        seen = []
        for message in run.chat.chat:
            state = message["message_type"] in {"channel_metadata", "viewer_count"}
            seen.append(message["message_type"] if state else message["message_id"])
            if seen[-1] == "live":
                break
        assert states == {"queued": 2, "consumed": 2}
        # Every parsed event has a delivery decision, also a suppressed one.
        counts = run.chat.diagnostics
        assert counts["live_pending_count"] == 0
        assert counts["parsed_event_count"] == sum(counts[k] for k in LIVE_OUTCOMES)
        assert counts["live_filtered_count"] == (2 if live_only else 0)
        assert counts["preloaded_filtered_count"] == (2 if live_only else 0)
        assert bounded.observed == [True]
        if live_only:
            assert seen == ["live"]
            return
        # Startup history follows the confirmation, wherever the state arrives.
        assert [item for item in seen if not item.endswith(("metadata", "count"))] == [
            "old",
            "pin-p",
            "startup",
            "live",
        ]
        assert seen[:2] == ["old", "pin-p"]
        assert sorted(seen[2:-1]) == ["channel_metadata", "startup", "viewer_count"]
        assert seen.index("channel_metadata") < seen.index("viewer_count")


def test_kick_live_only_delivers_a_later_viewer_change(monkeypatch):
    monkeypatch.setattr(pt, "_PUBLIC_STATE_POLL_INTERVAL", 0.05)
    counts = [[{"livestream_id": 9, "viewers": viewers}] for viewers in (5, 5, 6)]
    with (
        bounded_retrieval(live_only=True),
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED], []),
            viewers=counts + counts[-1:] * 1_000,
            channel={**CHANNEL, "livestream": {"id": 9, "session_title": "t"}},
        ) as run,
    ):
        # The count from setup and its repetition are no news of the live chat.
        assert next(run.chat.chat)["message"] == "viewer count: 6"


def test_kick_reconnect_delivers_missed_messages_but_no_refetched_pin(monkeypatch):
    missed = message_page([raw_message("missed", "2026-01-01T00:00:06Z")], cursor=None)
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    clock = iter(range(1_767_225_605, 1_767_225_700))
    monkeypatch.setattr(live_service, "time_ns", lambda: next(clock) * 10**9)
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, chat_event("one"), ConnectionError("lost")], []),
            ([CONFIRMED, chat_event("two", "2026-01-01T00:00:09Z")], []),
            preload=preload(pin=pin("p")),
            history=[message_page([], cursor=None), missed],
        ) as run,
    ):
        ids = []
        for message in run.chat.chat:
            ids.append(message.get("message_id"))
            if ids[-1] == "two":
                break
        assert ids == ["one", "missed", "two"]
        assert bounded.observed == [True, False, True]


def test_kick_history_does_not_hide_the_same_message_when_it_arrives_live(
    monkeypatch,
):
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    overlap = message_page([raw_message("one", "2026-01-01T00:00:05Z")], cursor=None)
    with (
        bounded_retrieval(live_only=True),
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, chat_event("one"), chat_event("two")], []),
            history=[overlap],
        ) as run,
    ):
        messages = run.chat.chat
        assert [next(messages)["message_id"] for _ in range(2)] == ["one", "two"]
        assert run.client.fetch_message_page.called


@pytest.mark.parametrize("live_first", [False, True])
def test_kick_reconnect_never_delivers_chat_from_before_the_sample(
    monkeypatch, live_first
):
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    clock = iter(range(1_767_225_605, 1_767_225_700))
    monkeypatch.setattr(live_service, "time_ns", lambda: next(clock) * 10**9)
    recovered = message_page(
        [
            raw_message("missed", "2026-01-01T00:00:07Z"),
            raw_message("older", "2026-01-01T00:00:02Z"),
        ],
        cursor=None,
    )
    first = [chat_event("one")] if live_first else []
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, *first, ConnectionError("lost")], []),
            ([CONFIRMED, chat_event("two", "2026-01-01T00:00:09Z")], []),
            history=[message_page([], cursor=None), recovered],
        ) as run,
    ):
        ids = []
        for message in run.chat.chat:
            ids.append(message.get("message_id"))
            if ids[-1] == "two":
                break
        assert ids == (["one", "missed", "two"] if live_first else ["two"])
        # Without a live message there is no provider time to compare with.
        assert bounded.policy.record_loss is not live_first


def test_kick_unconfirmed_connection_sets_no_boundary(monkeypatch):
    """Only the first and the third connection acknowledge the subscription."""
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    clock = iter(range(1_767_225_605, 1_767_225_700))
    monkeypatch.setattr(live_service, "time_ns", lambda: next(clock) * 10**9)
    recovered = message_page([raw_message("x", "2026-01-01T00:00:06Z")], cursor=None)
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, ConnectionError("lost")], []),
            ([chat_event("unconfirmed"), ConnectionError("lost")], []),
            ([CONFIRMED, chat_event("two", "2026-01-01T00:00:09Z")], []),
            history=[message_page([], cursor=None), recovered, recovered],
        ) as run,
    ):
        ids = [next(run.chat.chat)["message_id"] for _ in range(2)]
        assert ids == ["unconfirmed", "two"]
        assert bounded.observed == [True, False, True]
        # The recovered message may be older than the sample.
        assert bounded.policy.record_loss


def test_kick_boundary_excludes_its_whole_second():
    recovery = LiveHistoryRecovery("456", allow_untagged=False)
    frame = {"event": "message", "channel": "chatrooms.456.v2"}
    second = 1_767_225_605 * 1_000_000

    def live(timestamp):
        message = {"message_type": "text_message", "timestamp": timestamp}
        recovery.observe_frame(frame, message, timestamp)

    def precedes(timestamp):
        message = {"message_type": "text_message", "timestamp": timestamp}
        return recovery.precedes_sample(message, "reconnect_backfill")

    # A message from a connection that was never accepted sets no boundary.
    live(second - 5_000_000)
    with bounded_retrieval() as bounded:
        assert precedes(second)
        assert bounded.policy.record_loss
    recovery.begin_sample()
    live(second)
    live(second + 3_000_000)
    assert precedes(second + 600_000)
    assert precedes(second + 999_999)
    assert not precedes(second + 1_000_000)


def test_kick_confirmation_of_a_lost_connection_sets_no_boundary(monkeypatch):
    """The first connection breaks before the consumer reads its confirmation."""
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    clock = iter(range(1_767_225_605, 1_767_225_700))
    monkeypatch.setattr(live_service, "time_ns", lambda: next(clock) * 10**9)
    before_sample = message_page(
        [raw_message("before", "2026-01-01T00:00:06Z")], cursor=None
    )
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, chat_event("stale"), ConnectionError("lost")], []),
            ([CONFIRMED, chat_event("live", "2026-01-01T00:00:07Z")], []),
            history=[message_page([], cursor=None), before_sample],
        ) as run,
    ):
        run.confirmed.set()
        receive = pt.KickPublicTransport.recv
        waited = []

        def receive_after_the_loss(self):
            if not waited:
                waited.append(self)
                for worker in self._workers:
                    worker.join(5)
            return receive(self)

        monkeypatch.setattr(pt.KickPublicTransport, "recv", receive_after_the_loss)
        ids = []
        for message in run.chat.chat:
            ids.append(message.get("message_id"))
            if ids[-1] == "live":
                break
        # The owner leaves out what arrives before the first observation.
        assert ids == ["stale", "live"]
        assert bounded.observed == [True]
        assert bounded.policy.record_loss


def test_kick_observation_ends_when_a_reader_loses_its_connection(monkeypatch):
    """The consumer may wait in an empty queue long after the readers ended."""
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, chat_event("one"), ConnectionError("lost")], []),
        ) as run,
    ):
        messages = run.chat.chat
        assert next(messages)["message_id"] == "one"
        transport = messages.transport
        for worker in transport._workers:
            worker.join(5)
        assert bounded.observed == [True, False]
        # A confirmation that waited behind the loss cannot undo it.
        observe_live(active=True, source=transport)
        assert bounded.observed == [True, False]


def test_kick_reported_loss_of_a_connection_outruns_its_confirmation():
    """The reader waits for a lock that the snapshot worker holds."""
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    with bounded_retrieval() as bounded:
        with owner._poll_lock:
            reader = threading.Thread(
                target=owner._request_reconnect, args=(ConnectionError("lost"),)
            )
            reader.start()
            eventually(lambda: not owner._reader_errors.empty())
            assert not observe_live(active=True, source=owner)
        reader.join(5)
        assert bounded.observed == []


@pytest.mark.parametrize("snapshot", ["_metadata_snapshot", "_viewer_snapshot"])
def test_kick_change_is_outstanding_as_soon_as_it_is_known(monkeypatch, snapshot):
    channel = {**CHANNEL, "livestream": {"id": 9}}
    viewers = {"livestream_id": 9, "viewers": 5}

    class StateSession(FakeKickSession):
        def get(self, url, **_kwargs):
            return FakeResponse(
                payload=[dict(viewers)] if "viewers" in url else dict(channel)
            )

    build = getattr(ps.KickPublicState, snapshot)
    states = []

    def watch(self, *args):
        before = bounded.policy.caught_up
        frame = build(self, *args)
        states.append((before, frame is not None, bounded.policy.caught_up))
        return frame

    monkeypatch.setattr(ps, "create_kick_session", lambda **_kwargs: StateSession())
    monkeypatch.setattr(ps.KickPublicState, snapshot, watch)
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    owner._state = ps.KickPublicState(proxy=None, trust_env=True, timeout=(1, 1))
    with bounded_retrieval() as bounded:
        for changes in ({}, {"viewers": 6, "followers_count": 7}):
            viewers.update(changes)
            if snapshot == "_metadata_snapshot":
                channel.update(changes)
            owner._next_poll = 0.0
            owner._poll()
            while not owner._pending.empty():
                owner.recv()
            owner.delivery.settle()
            assert bounded.policy.caught_up
        assert states[-1] == (True, True, False)


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_stop_during_a_request_ends_the_ordinary_poll_there(
    monkeypatch, bounded_call
):
    stopped = threading.Event()

    class StateSession(FakeKickSession):
        def get(self, _url, **_kwargs):
            stopped.set()
            return FakeResponse(payload=CHANNEL)

    build = Mock(return_value=None)
    monkeypatch.setattr(ps.KickPublicState, "_metadata_snapshot", build)
    state = ps.KickPublicState(session=StateSession())
    with bounded_retrieval() if bounded_call else nullcontext():
        assert list(state.snapshots("slug", stopped, Mock())) == []
    assert build.called is bounded_call


@pytest.mark.parametrize("bounded_call", [False, True])
def test_kick_change_of_category_ends_observation_at_once(monkeypatch, bounded_call):
    """The connection lacks the new feeds, although the next request comes first."""
    requested, resume = threading.Event(), threading.Event()

    class StateSession(FakeKickSession):
        def get(self, url, **_kwargs):
            if "viewers" not in url:
                live = {"id": 9, "categories": [{"id": 2}]}
                return FakeResponse(payload={**CHANNEL, "livestream": live})
            requested.set()
            assert resume.wait(5)
            return FakeResponse(payload=[{"livestream_id": 9, "viewers": 5}])

    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    owner._receive_timeout = 0.01
    owner._state = state = ps.KickPublicState(session=StateSession())
    state._channel = {"livestream": {"id": 9, "categories": [{"id": 1}]}}
    polling = threading.Thread(target=owner._poll, daemon=True)
    with bounded_retrieval() if bounded_call else nullcontext() as bounded:
        observe_live(active=True, source=owner)
        polling.start()
        assert requested.wait(5)
        assert owner.recv()["event"] == "kick:public_state"
        assert owner.recv() is None
        if bounded_call:
            assert bounded.policy.caught_up
            assert bounded.observed == [True, False]
        # The order of the snapshots and the reconnect stays the same.
        assert not owner._reconnect_requested.is_set()
        resume.set()
        polling.join(5)
        assert owner.recv()["event"] == "kick:viewer_count"
        with pytest.raises(ConnectionError, match="category feeds changed"):
            owner.recv()
        if bounded_call:
            assert bounded.observed == [True, False]
            assert not bounded.policy.record_loss


def test_kick_error_that_waits_in_the_queue_ends_observation(monkeypatch):
    """The reader knows that the connection failed before the consumer starts."""
    error = json.dumps({"event": "pusher:error", "data": {"code": 4200}})
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, chat_event("stale"), error], []),
            ([CONFIRMED, chat_event("live", "2026-01-01T00:00:07Z")], []),
        ) as run,
    ):
        receive = pt.KickPublicTransport.recv
        waited = []

        def receive_behind_the_error(self):
            if not waited:
                waited.append(self)
                eventually(lambda: len(self._queue._items) == 3)
            return receive(self)

        monkeypatch.setattr(pt.KickPublicTransport, "recv", receive_behind_the_error)
        messages = run.chat.chat
        assert next(messages)["message_id"] == "stale"
        assert bounded.observed == []
        assert next(messages)["message_id"] == "live"
        assert bounded.observed == [True]


@pytest.mark.parametrize("bounded_call", [False, True])
@pytest.mark.parametrize("replaced", [False, True])
@pytest.mark.parametrize("resource", ["channels", "viewers"])
def test_kick_oversized_state_ends_only_a_bounded_retrieval(
    monkeypatch, resource, replaced, bounded_call
):
    """The limit counts even if another connection has taken over meanwhile."""
    channel = {**CHANNEL, "livestream": {"id": 9}}
    monkeypatch.setattr(http_response, "MAX_OTHER_RESPONSE_BYTES", 1_000)
    owner = pt.KickPublicTransport(username="slug", channel_id="123")

    class StateSession(FakeKickSession):
        def get(self, url, **_kwargs):
            if resource not in url:
                return FakeResponse(payload=channel)
            if replaced:
                owner.close()
            return FakeResponse(payload=["x" * 2_000])

    owner._state = ps.KickPublicState(session=StateSession())
    with bounded_retrieval() if bounded_call else nullcontext() as bounded:
        with pytest.raises(_PollingCancelled) if bounded_call else nullcontext():
            owner._poll()
        assert not owner._reconnect_requested.is_set()
        if bounded_call:
            assert bounded.reasons == ["resource_limit"]
            assert not bounded.policy.caught_up


def test_kick_cooldown_is_known_before_the_failure_is_reported():
    """A replacement connection can poll as soon as it sees the failure."""
    limited = FakeResponse(429, {})
    limited.headers["Retry-After"] = "90"
    retry = ps.PublicSnapshotRetry()
    state = ps.KickPublicState(session=FakeKickSession([limited]), snapshot_retry=retry)
    state._channel = {"livestream": {"id": 9}}
    waits = []
    state._poll_viewers(threading.Event(), lambda _name: waits.append(retry.viewers_at))
    assert waits[0] > time.monotonic() + 60


def test_kick_shutdown_without_a_policy_looks_at_no_frame():
    class Untouched(dict):
        get = Mock(side_effect=AssertionError)

    transport = Mock(buffered_frames=lambda: iter([Untouched()]))
    transport.recv.return_value = {"event": "x"}
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    owner._queue.put(Untouched(), 1)
    pending, lock = Mock(), MagicMock()
    owner.request_stop()
    assert not owner._queue._items
    owner._read(transport)
    assert owner._reader_errors.empty()
    resource_limits.drop_pending_snapshots(pending, lock)
    assert not lock.mock_calls
    assert not pending.mock_calls


@pytest.mark.parametrize("before_live", [False, True])
@pytest.mark.parametrize("live_only", [False, True])
@pytest.mark.parametrize("stop", ["close", "request_stop"])
def test_kick_abandoned_snapshot_is_lost_if_nothing_delivers_it_again(
    stop, live_only, before_live
):
    """The next connection takes its first snapshot as setup state."""
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    frame = {"event": "x", **({"before_live": True} if before_live else {})}
    lost = stop == "close" and live_only and not before_live
    for waiting in (0, 1):
        with bounded_retrieval(live_only=live_only) as bounded:
            owner = pt.KickPublicTransport(username="slug", channel_id="123")
            setup = {"event": "x", "before_live": True}
            hold_delivery(2 * waiting + 1)
            for _ in range(2 * waiting):
                owner._put_state(setup)
            worker = threading.Thread(target=owner._put_state, args=(frame,))
            worker.start()
            full = 2 * waiting
            eventually(lambda o=owner, f=full: o._pending.qsize() == (f or 1))
            getattr(owner, stop)()
            worker.join(5)
            assert bounded.policy.caught_up is (stop == "close")
            assert bounded.policy.record_loss is lost


def test_kick_observation_needs_the_confirmation_of_the_chat_socket(monkeypatch):
    marker = json.dumps({"event": "marker"})
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(monkeypatch, ([], [CONFIRMED, chat_event("one")])) as run,
    ):
        assert next(run.chat.chat)["message_id"] == "one"
        assert bounded.observed == []
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch, ([CONFIRMED, chat_event("one")], [marker])
        ) as run,
    ):
        assert next(run.chat.chat)["message_id"] == "one"
        assert bounded.observed == [True]


@pytest.mark.parametrize("behind", [[], [chat_event("behind")]])
def test_kick_reconnect_settles_what_the_old_connection_had_queued(monkeypatch, behind):
    error = json.dumps({"event": "pusher:error", "data": {"code": 4200}})
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, chat_event("one"), error, *behind], []),
            ([CONFIRMED, chat_event("two", "2026-01-01T00:00:09Z")], []),
        ) as run,
    ):
        messages = run.chat.chat
        assert next(messages)["message_id"] == "one"
        abandoned = messages.transport
        # The reader runs ahead of the consumer, which has yet to see the error.
        eventually(lambda: len(abandoned._queue._items) == 1 + len(behind))
        assert next(messages)["message_id"] == "two"
        assert messages.transport is not abandoned
        assert bounded.policy.record_loss is bool(behind)
        eventually(lambda: messages.transport.recv() or bounded.policy.caught_up)


def test_kick_stopped_transport_keeps_unread_input_outstanding(monkeypatch):
    """Nothing else tells the owner that its sample ended before them."""
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch, ([CONFIRMED, chat_event("one"), chat_event("two")], [])
        ) as run,
    ):
        messages = run.chat.chat
        assert next(messages)["message_id"] == "one"
        eventually(lambda: messages.transport._queue._items)
        messages.request_stop()
        messages.close()
        assert not bounded.policy.caught_up
        assert not bounded.policy.record_loss


def test_kick_input_taken_before_the_stop_stays_outstanding(monkeypatch):
    """The owner stops after the live loop took a frame and before it looks at it."""
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch, ([CONFIRMED, chat_event("one"), chat_event("two")], [])
        ) as run,
    ):
        messages = run.chat.chat
        assert next(messages)["message_id"] == "one"
        eventually(lambda: messages.transport._queue._items)
        receive = pt.KickPublicTransport.recv

        def stop_after_the_receive(self):
            frame = receive(self)
            assert frame["event"].endswith("ChatMessageEvent")
            messages.request_stop()
            return frame

        monkeypatch.setattr(pt.KickPublicTransport, "recv", stop_after_the_receive)
        assert list(messages) == []
        messages.close()
        assert not bounded.policy.caught_up


@pytest.mark.parametrize("step", ["the event is set", "the queue has stopped"])
def test_kick_cleanup_during_the_owners_stop_releases_nothing(monkeypatch, step):
    """The live loop closes its connection while the owner is still stopping it."""
    paused, resume = threading.Event(), threading.Event()
    stop_queue, receive = pt.PublicationBuffer.stop, pt.KickPublicTransport.recv
    stop_transport = pt.KickPublicTransport.request_stop

    def pause_the_owner():
        if threading.current_thread() is owner:
            paused.set()
            assert resume.wait(5)

    def pause_before_the_transport(self):
        pause_the_owner()
        stop_transport(self)

    def pause_after_the_queue(self):
        stop_queue(self)
        pause_the_owner()

    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch, ([CONFIRMED, chat_event("one"), chat_event("two")], [])
        ) as run,
    ):
        messages = run.chat.chat
        assert next(messages)["message_id"] == "one"
        eventually(lambda: messages.transport._queue._items)
        owner = threading.Thread(target=messages.request_stop)

        def stop_after_the_receive(self):
            frame = receive(self)
            owner.start()
            assert paused.wait(5)
            return frame

        if step == "the event is set":
            monkeypatch.setattr(
                pt.KickPublicTransport, "request_stop", pause_before_the_transport
            )
        else:
            monkeypatch.setattr(pt.PublicationBuffer, "stop", pause_after_the_queue)
        monkeypatch.setattr(pt.KickPublicTransport, "recv", stop_after_the_receive)
        try:
            assert list(messages) == []
            assert not bounded.policy.caught_up
        finally:
            resume.set()
            owner.join(5)
        assert not bounded.policy.caught_up
        assert not bounded.policy.record_loss


PROTOCOL_ERROR = {"push": {"pub": {"data": {"event": "pusher:error"}}}}


@pytest.mark.parametrize(
    "ending",
    [
        [{"push": {"disconnect": {"code": 3000}}}],
        [{"push": {"disconnect": {"code": 3500}}}],
        [PROTOCOL_ERROR],
        [PROTOCOL_ERROR, {}],
    ],
)
def test_kick_known_disconnect_behind_a_full_queue_ends_observation(ending):
    """The reader waits for the consumer before it can raise the error."""
    channel = "chatrooms.456.v2"
    batch = [
        {"id": 1, "subscribe": {}},
        *[{"push": {"pub": {"data": {"event": "x"}}}} for _ in range(5)],
        *ending,
    ]
    connection = KickCentrifugoTransport(client=Mock(), url="wss://x")
    connection._ws = FakeWebSocket(["\n".join(map(json.dumps, batch))])
    connection._heartbeat_at = float("inf")
    connection.subscribe_channels([channel])
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    owner._queue = pt.PublicationBuffer(max_items=2)
    confirms = LiveHistoryRecovery("456", allow_untagged=True).confirms_chat
    with bounded_retrieval() as bounded:
        reader = threading.Thread(target=owner._read, args=(connection,), daemon=True)
        reader.start()
        eventually(lambda: len(owner._queue._items) == 2)
        assert owner._reader_errors.empty()
        assert confirms(owner.recv())
        assert not observe_live(active=True, source=owner)
        assert bounded.observed == []
        # The publications before the disconnect still arrive.
        assert [owner.recv()["event"] for _ in range(5)] == ["x"] * 5
        if PROTOCOL_ERROR in ending:
            # The live loop raises this one when it sees the event.
            assert owner.recv()["event"] == "pusher:error"
        else:
            reader.join(5)
            assert not owner._reader_errors.empty()
        owner.close()
        reader.join(5)


def test_kick_input_behind_a_resource_limit_stays_outstanding():
    """The limit ends the retrieval at once, like a ceiling of the policy."""
    entries = centrifugo_transport.MAX_CENTRIFUGO_BATCH_ENTRIES + 1
    connection = KickCentrifugoTransport(client=Mock(), url="wss://x")
    connection._heartbeat_at = float("inf")
    connection._ws = FakeWebSocket(["\n".join(["{}"] * entries)])
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    with bounded_retrieval(records=entries) as bounded:
        owner._read(connection)
        assert bounded.policy.records == entries
        assert bounded.reasons == ["resource_limit"]
        assert owner._reader_errors.empty()
        assert not bounded.policy.caught_up
        owner.close()
        assert not bounded.policy.caught_up


@pytest.mark.parametrize("changed", ["metadata", "viewers"])
@pytest.mark.parametrize("stop", ["close", "request_stop"])
def test_kick_change_that_arrives_during_a_stop_is_not_forgotten(
    monkeypatch, stop, changed
):
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    channel = {**CHANNEL, "livestream": {"id": 9, "session_title": "t"}}
    viewers = [{"livestream_id": 9, "viewers": 5}]
    stopping = []

    class StateSession(FakeKickSession):
        def get(self, url, **_kwargs):
            resource = "viewers" if "viewers" in url else "metadata"
            if stopping and resource == changed:
                getattr(owner, stop)()
                viewers[0] = {"livestream_id": 9, "viewers": 6}
                channel["followers_count"] = 7
            return FakeResponse(
                payload=list(viewers) if resource == "viewers" else dict(channel)
            )

    monkeypatch.setattr(ps, "create_kick_session", lambda **_kwargs: StateSession())
    owner._state = ps.KickPublicState(proxy=None, trust_env=True, timeout=(1, 1))
    with bounded_retrieval(live_only=True) as bounded:
        owner._poll()
        assert [owner.recv()["event"] for _ in range(2)] == [
            "kick:public_state",
            "kick:viewer_count",
        ]
        owner.delivery.settle()
        assert bounded.policy.caught_up
        stopping.append(True)
        owner._next_poll = 0.0
        owner._poll()
        assert owner._pending.empty()
        # What arrives after the owner's stop no longer concerns the retrieval.
        assert bounded.policy.caught_up
        assert bounded.policy.record_loss is (stop == "close")


@pytest.mark.parametrize("abandoned", [True, False])
def test_kick_queued_input_is_lost_only_with_its_connection(abandoned):
    queue = pt.PublicationBuffer(max_items=1)
    with bounded_retrieval() as bounded:
        queue.put({"event": "pusher:ping"}, 1)
        blocked = threading.Thread(
            target=queue.put, args=({"event": "message"}, 1), daemon=True
        )
        blocked.start()
        eventually(lambda: bounded.policy._outstanding == 2)
        assert not bounded.policy.record_loss
        if not abandoned:
            end_retrieval()
        queue.stop()
        blocked.join(5)
        assert bounded.policy.caught_up is abandoned
        assert bounded.policy.record_loss is abandoned


@pytest.mark.parametrize("behind", [[], ["x"]])
@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("stop", ["close", "request_stop"])
def test_kick_reader_settles_what_it_holds_only_for_a_reconnect(
    monkeypatch, stop, batched, behind
):
    """The reader has a harmless frame in hand, and perhaps a decoded one after it."""
    abandoned = stop == "close"
    if batched:
        published = [{"push": {"pub": {"data": {"event": name}}}} for name in behind]
        wire = ["\n".join(json.dumps(item) for item in ({}, *published))]
        connection = KickCentrifugoTransport(client=Mock(), url="wss://x")
        connection._heartbeat_at = float("inf")
    else:
        wire = [json.dumps({"event": (*behind, "pusher:ping")[0]})]
        connection = websocket_transport.KickPusherTransport(url="wss://x")
    connection._ws = FakeWebSocket(wire)
    owner = pt.KickPublicTransport(username="slug", channel_id="123")
    read_frames = pt.read_frames

    def stop_after_the_first(transport):
        for frame in read_frames(transport):
            getattr(owner, stop)()
            yield frame

    monkeypatch.setattr(pt, "read_frames", stop_after_the_first)
    with bounded_retrieval() as bounded:
        owner._read(connection)
        assert bounded.policy.caught_up is abandoned
        assert bounded.policy.record_loss is (abandoned and bool(behind))


BROKEN_HISTORY = [
    raw_message(None, "2026-01-01T00:00:07Z"),
    raw_message("untimed"),
    "not an object",
]


@pytest.mark.parametrize("source", ["history", "recent"])
@pytest.mark.parametrize("broken", BROKEN_HISTORY)
def test_kick_reports_a_malformed_message_of_the_missed_interval(
    monkeypatch, source, broken
):
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    clock = iter(range(1_767_225_605, 1_767_225_700))
    monkeypatch.setattr(live_service, "time_ns", lambda: next(clock) * 10**9)
    valid = raw_message("missed", "2026-01-01T00:00:07Z")
    pages = {"history": [valid, broken]}.get(source, [valid])
    with (
        bounded_retrieval() as bounded,
        public_kick_chat(
            monkeypatch,
            ([CONFIRMED, chat_event("one"), ConnectionError("lost")], []),
            ([CONFIRMED, chat_event("two", "2026-01-01T00:00:09Z")], []),
            history=[
                message_page([], cursor=None),
                message_page(pages, cursor=None),
            ],
        ) as run,
    ):
        messages = run.chat.chat
        while next(messages)["message_id"] != "one":
            pass
        assert not bounded.policy.record_loss
        if source == "recent":
            run.client.fetch_preloaded_chat_state.return_value = preload(broken)
        ids = []
        while "two" not in ids:
            ids.append(next(messages)["message_id"])
        assert "missed" in ids
        assert bounded.policy.record_loss


@contextmanager
def kick_reconnect(monkeypatch, *missed, refreshed, first="one"):
    """Yield a live chat that delivered one message and then lost its connection."""
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    clock = iter(range(1_767_225_605, 1_767_225_700))
    monkeypatch.setattr(live_service, "time_ns", lambda: next(clock) * 10**9)
    with public_kick_chat(
        monkeypatch,
        ([CONFIRMED, chat_event(first), ConnectionError("lost")], []),
        ([CONFIRMED, chat_event("two", "2026-01-01T00:00:09Z")], []),
        history=[
            message_page([], cursor=None),
            message_page(list(missed), cursor=None),
        ],
    ) as run:
        while next(run.chat.chat).get("message_id") != first:
            pass
        run.client.fetch_preloaded_chat_state.return_value = refreshed
        yield run.chat.chat


def test_kick_sample_reports_a_missed_message_that_it_cannot_order(monkeypatch):
    """History understands this time, but messages keep no such timestamp."""
    odd = raw_message("odd", "2026-01-01T00:00:07+00:00:00")
    with (
        bounded_retrieval(live_only=True) as bounded,
        kick_reconnect(monkeypatch, odd, refreshed=preload()) as messages,
    ):
        assert next(messages)["message_id"] == "two"
        assert bounded.policy.record_loss


@pytest.mark.parametrize("ending", ["stop", "limit", "failure"])
def test_kick_recovery_that_is_cut_off_is_not_complete(monkeypatch, ending):
    """The confirmation stays in hand until the missed messages are recovered."""
    with (
        bounded_retrieval(live_only=True) as bounded,
        kick_reconnect(monkeypatch, refreshed=preload()) as messages,
    ):
        errors = {"limit": _PollingCancelled, "failure": KeyError}

        def cut_off(*_args, **_kwargs):
            # Nothing but the confirmation may be outstanding.
            while not messages.transport._pending.empty():
                messages.transport._pending.get_nowait()
                release_delivery()
            if ending == "limit":
                resource_limits.check_replay_cursor("x" * 5_000)
            if ending == "failure":
                raise KeyError
            messages.request_stop()
            yield from ()

        monkeypatch.setattr(live_service, "iter_reverse_history", cut_off)
        with pytest.raises(errors[ending]) if ending in errors else nullcontext():
            assert list(messages) == []
        assert bounded.policy.caught_up is (ending == "failure")
        assert bounded.policy.record_loss is (ending == "failure")
        assert bounded.observed[-1] is (ending != "failure")


@pytest.mark.parametrize(
    ("extra", "lost"),
    [
        (raw_message("extra", "2026-01-01T00:00:07Z"), True),
        (raw_message("first", "2026-01-01T00:00:06Z"), False),
        (raw_message("older", "2025-12-31T00:00:00Z"), False),
    ],
)
def test_kick_reports_missed_messages_above_the_recovery_limit(
    monkeypatch, extra, lost
):
    monkeypatch.setattr(live_service, "_RECONNECT_BACKFILL_RECORD_LIMIT", 2)
    missed = [
        raw_message("first", "2026-01-01T00:00:06Z"),
        raw_message("second", "2026-01-01T00:00:07Z"),
    ]
    with (
        bounded_retrieval(live_only=True) as bounded,
        kick_reconnect(monkeypatch, *missed, refreshed=preload(extra)) as messages,
    ):
        ids = [next(messages)["message_id"] for _ in range(3)]
        assert ids == ["first", "second", "two"]
        assert bounded.policy.record_loss is lost


@pytest.mark.parametrize("refetched", [pin("p"), {"id": None}, "not an object"])
@pytest.mark.parametrize("live_only", [True, False])
def test_kick_reconnect_reports_a_pin_only_if_it_was_wanted(
    monkeypatch, live_only, refetched
):
    with (
        bounded_retrieval(live_only=live_only) as bounded,
        kick_reconnect(monkeypatch, refreshed=preload(pin=refetched)) as messages,
    ):
        while next(messages).get("message_id") != "two":
            pass
        malformed = refetched != pin("p")
        assert bounded.policy.record_loss is (malformed and not live_only)


def test_kick_reconnect_costs_nothing_extra_without_a_policy(monkeypatch):
    missed = raw_message("missed", "2026-01-01T00:00:07Z")
    watched = []
    parse, timestamp = live_service.iter_preloaded_messages, []

    def track(raw_messages, *args):
        for message in parse(raw_messages, *args):
            tracked = Tracked(message)
            watched.append(weakref.ref(tracked))
            yield tracked
            del tracked

    def read_timestamp(message):
        timestamp.append(message["message_id"])
        return live_recovery.provider_timestamp(message)

    with kick_reconnect(
        monkeypatch, missed, refreshed=preload(*[missed] * 50)
    ) as messages:
        monkeypatch.setattr(live_service, "iter_preloaded_messages", track)
        monkeypatch.setattr(live_service, "provider_timestamp", read_timestamp)
        while next(messages).get("message_id") != "missed":
            pass
        assert len(watched) == 51
        assert sum(message() is not None for message in watched) == 1
        # Once for the window of each refreshed message, once to sort the other.
        assert len(timestamp) == 51


@pytest.mark.parametrize("live_only", [True, False])
def test_kick_malformed_setup_history_is_lost_only_when_it_was_wanted(
    monkeypatch, live_only
):
    monkeypatch.setattr(live_service, "time", lambda: 1_767_225_600)
    broken = raw_message(None, "2026-01-01T00:00:01Z")
    for sources in (
        {"preload": preload(broken)},
        {"preload": preload("not an object")},
        {"preload": preload(pin={"message": {}})},
        {"preload": preload(pin="not an object")},
        {"preload": preload_of({"messages": {"0": raw_message("a")}})},
        {"preload": preload_of({"messages": "text"})},
        {"preload": preload_of("text")},
        {"history": [message_page([broken], cursor=None)]},
    ):
        with (
            bounded_retrieval(live_only=live_only) as bounded,
            public_kick_chat(
                monkeypatch, ([CONFIRMED, chat_event("one")], []), **sources
            ) as run,
        ):
            while next(run.chat.chat)["message_id"] != "one":
                pass
            assert bounded.policy.record_loss is not live_only


def test_kick_queued_work_is_outstanding_until_the_consumer_returns(monkeypatch):
    with (
        bounded_retrieval(live_only=True) as bounded,
        public_kick_chat(
            monkeypatch, ([CONFIRMED, chat_event("one"), chat_event("two")], [])
        ) as run,
    ):
        messages = run.chat.chat
        assert next(messages)["message_id"] == "one"
        assert not bounded.policy.caught_up
        assert next(messages)["message_id"] == "two"
        assert not bounded.policy.caught_up
        # Snapshots that arrived meanwhile are outstanding until read as well.
        deadline = time.monotonic() + 5
        while not bounded.policy.caught_up and time.monotonic() < deadline:
            messages.transport.recv()
        assert bounded.policy.caught_up


@pytest.mark.parametrize("worker", ["reader", "snapshot"])
def test_kick_threads_end_quietly_at_a_ceiling(monkeypatch, worker):
    class State(Mock):
        def snapshots(self, *_args, **_kwargs):
            charge(records=2)
            yield {}

    monkeypatch.setattr(pt, "KickPublicState", State)
    transport = pt.KickPublicTransport(username="slug", channel_id="123")
    socket_transport = websocket_transport.KickPusherTransport(url="wss://x")
    socket_transport._ws = FakeWebSocket(["{}", "{}"])
    work = threading.Thread(
        target=transport._read if worker == "reader" else transport._poll_loop,
        args=(socket_transport,) if worker == "reader" else (),
    )
    with bounded_retrieval(records=1) as bounded:
        work.start()
        work.join(5)
        assert not work.is_alive()
        assert bounded.reasons == ["resource_limit"]
        assert transport._reader_errors.empty()


@pytest.mark.parametrize(
    "diagnostics", [live_service._KickLiveDiagnostics, _TwitchLiveDiagnostics]
)
def test_the_owner_can_read_each_live_counter_before_it_changes(diagnostics):
    counters = diagnostics()
    names = [name for name, value in counters.summary.items() if type(value) is int]
    seen = []
    with bounded_retrieval(before_change=lambda: seen.append(dict(counters.summary))):
        for name in names:
            before = dict(counters.summary)
            counters.increment(name)
            assert seen == [before]
            assert counters.summary[name] == before[name] + 1
            seen.clear()


def test_kick_snapshot_rejected_during_shutdown_is_not_outstanding():
    transport = pt.KickPublicTransport(username="slug", channel_id="123")
    with bounded_retrieval() as bounded:
        transport._poll_stopped.set()
        hold_delivery()
        transport._put_state({"event": "x"})
        assert bounded.policy.caught_up
        assert transport._pending.empty()


# --- Sessions ---------------------------------------------------------------


def test_bounded_sessions_ignore_the_environment_and_hold_no_cookies():
    with bounded_retrieval():
        for site in (YouTubeChatDownloader, TwitchChatDownloader, KickChatDownloader):
            session = site(proxy="", connect_timeout=1, read_timeout=1)
            assert session.session.trust_env is False
            assert list(session.session.cookies) == []
            session.close()
