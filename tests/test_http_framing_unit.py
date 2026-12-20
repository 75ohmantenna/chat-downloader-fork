# SPDX-License-Identifier: MIT

"""Loopback wire contracts, including replies that HTTP server helpers normalize."""

from __future__ import annotations

import gzip
import json
import zlib
from contextlib import closing
from unittest.mock import Mock

import pytest
import requests

from chat_downloader.errors import ParsingError
from chat_downloader.sites import http_content, http_deadline
from chat_downloader.sites.http_framing import ResponseHeaders, validate_text
from chat_downloader.sites.session import ChatDownloaderSession
from tests.test_http_policy_unit import TLS_FIXTURES
from tests.test_http_policy_unit import local_http as _local_http  # noqa: F401 - named fixture

_CASES = json.loads(
    (TLS_FIXTURES / "malformed-responses.json").read_text(encoding="utf-8")
)
_OK = b"HTTP/1.1 200 OK\r\n"
_CHUNKED = b"Transfer-Encoding: chunked\r\n"
_GOOD_CHUNKS = b"2\r\n{}\r\n0\r\n\r\n"
_CONFLICT = _OK + _CHUNKED + b"Content-Length: 2\r\n\r\n" + _GOOD_CHUNKS


@pytest.fixture
def peer(local_http):
    server = local_http()
    server.mode = "raw"
    return server


@pytest.mark.parametrize(
    "reply",
    [
        *(
            line.encode() + b"\r\nContent-Length: 2\r\n\r\n{}"
            for line in _CASES["status"]
        ),
        *(_OK + line.encode() + b"\r\n\r\n{}" for line in _CASES["headers"]),
        *(_OK + _CHUNKED + b"\r\n" + body.encode() for body in _CASES["chunks"]),
        _CONFLICT,
        _OK + b"Set-Cookie: broken=\xff\r\n\r\n{}",
        _OK + b"Set-Cookie: k=v; Max-Age=" + b"9" * 400 + b"\r\n\r\n{}",
        _OK + b"Content-Length: 1\r\n\r\n{}",
        _OK + b"Content-Length: 0\r\n\r\n{}",
        b"HTTP/1.1 100 Continue\r\nContent-Length: 0\r\n\r\n" + _OK + b"\r\n{}",
        _OK + _CHUNKED + _CHUNKED + b"\r\n" + _GOOD_CHUNKS,
        b"HTTP/1.0 200 OK\r\n" + _CHUNKED + b"\r\n" + _GOOD_CHUNKS,
        b"HTTP/1.1 204 No Content\r\n" + _CHUNKED + b"\r\n" + _GOOD_CHUNKS,
        _OK + b"Content-Length: 0\r\n",
        _OK + b"X-Test: value\n\n{}",
        b"HTTP/1.1 302 Found\r\nLocation: /\xff\r\n\r\n",
        b"HTTP/1.1 302 Found\r\nLocation: /a\r\nLocation: /b\r\n\r\n",
    ],
)
def test_malformed_reply_never_reaches_hooks_or_cookies(peer, reply, caplog):
    observed = []
    peer.body = reply.replace(b"\r\n", b"\r\nSet-Cookie: bad=1\r\n", 1)
    with closing(ChatDownloaderSession(proxy="")) as http:
        with pytest.raises(ParsingError, match="Malformed provider HTTP") as caught:
            http.get(
                peer.url,
                hooks={"response": lambda response, **_: observed.append(response)},
            )
        assert "PRIVATE_REPLY" not in str(caught.value) + caplog.text
        assert observed == []
        assert http.get_cookie("bad") is None
        peer.mode, peer.body = "body", b'{"ok": true}'
        assert http.get_json(peer.url) == {"ok": True}
        assert http.get_cookie("sample") == "kept"
        assert peer.requests[0][1] != peer.requests[1][1]


@pytest.mark.parametrize(
    "reply",
    [
        _OK + b"\r\n{}",
        _OK + b"Transfer-Encoding: chunked \t\r\n\r\n" + _GOOD_CHUNKS,
        _OK + b"Content-Length: 02\r\n\r\n{}",
        b"HTTP/1.0 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n\r\n{}",
        _OK + _CHUNKED + b"\r\n1;id=4\r\n{\r\n1\r\n}\r\n0\r\nX-End: ok\r\n\r\n",
        b"HTTP/1.1 100 Continue\r\nX-Interim: ok\r\n\r\n"
        + _OK
        + b"Transfer-Encoding: Chunked\r\n\r\n"
        + _GOOD_CHUNKS,
    ],
)
def test_well_formed_responses_remain_usable(peer, reply):
    peer.body = reply
    with closing(ChatDownloaderSession(proxy="")) as http:
        assert http.post(peer.url).json() == {}


@pytest.mark.parametrize(
    "reply",
    [
        b"",
        _OK + b"Content-Length: 5\r\n\r\n{}",
        _OK + _CHUNKED + b"\r\n5\r\n{}",
    ],
)
def test_disconnected_or_truncated_response_is_never_returned(peer, reply):
    peer.body = reply
    with (
        closing(ChatDownloaderSession(proxy="")) as http,
        pytest.raises(requests.ConnectionError),
    ):
        http.get(peer.url)


@pytest.mark.parametrize(
    "fields",
    [
        b"X: " + b"a" * 65536 + b"\r\n",
        b"X: ok\r\n" * 100,
        (b"X: " + b"a" * 45000 + b"\r\n") * 3,
    ],
    ids=["long-line", "too-many-fields", "large-field-block"],
)
def test_oversized_fields_fail_before_the_body(peer, fields):
    peer.body = _OK + fields + b"\r\n{}"
    with (
        closing(ChatDownloaderSession(proxy="")) as http,
        pytest.raises(ParsingError, match="Malformed"),
    ):
        http.session.get(peer.url)


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        (b"Content-Type: application/json; charset=idna", b"{}"),
        (b"Content-Type: text/html", b"<title>\x1b[2J</title>"),
        (b"Content-Type: text/html; charset=utf-8", b"<\x00p\x00>\x00"),
        (b"Content-Type: application/json; charset=UTF-8", b'{"x":"\xff"}'),
        (b"Content-Encoding: gzip", gzip.compress(b"{}", mtime=0)[:-5]),
        (b"Content-Encoding: deflate", zlib.compress(b"{}")[:-2]),
        (b"Content-Encoding: deflate", zlib.compress(b"{}") + b"trailing"),
        (b"Content-Encoding: gzip", b""),
        (b"Content-Encoding: deflate", b""),
        (b"Content-Encoding: gzip", gzip.compress(b"{}", mtime=0) + b"x"),
    ],
)
def test_invalid_text_and_compressed_streams_never_reach_parser(peer, headers, body):
    peer.body = _OK + headers + b"\r\n\r\n" + body
    with (
        closing(ChatDownloaderSession(proxy="")) as http,
        pytest.raises(ParsingError, match="Malformed"),
    ):
        http.post(peer.url)


def test_chunk_reads_preserve_partial_chunk_state(peer):
    body = b"x" * 100000
    peer.body = (
        _OK
        + _CHUNKED
        + b"\r\n"
        + f"{len(body):x}\r\n".encode()
        + body
        + b"\r\n0\r\n\r\n"
    )
    with closing(ChatDownloaderSession(proxy="")) as http:
        assert http.get(peer.url).content == body


@pytest.mark.parametrize("window", [zlib.MAX_WBITS, -zlib.MAX_WBITS])
def test_deflate_header_and_trailing_data_across_reads(window):
    raw = zlib.compress(b"{}", wbits=window)
    with http_deadline.request_budget(2):
        blocks = [raw[:1], raw[1:]]
        assert b"".join(http_content.inflate(iter(blocks), 2, gzip=False)) == b"{}"
        with pytest.raises(ParsingError, match="Malformed"):
            list(http_content.inflate(iter([*blocks, b"extra"]), 2, gzip=False))


def test_gzip_members_share_the_decoded_limit_and_must_all_finish():
    first, second = gzip.compress(b"{"), gzip.compress(b"}")
    with http_deadline.request_budget(2):
        for parts in ([first, second], [first + second]):
            assert b"".join(http_content.inflate(iter(parts), 2, gzip=True)) == b"{}"
        assert (
            b"".join(http_content.inflate(iter([first, second]), 0, gzip=True)) == b"{"
        )
        with pytest.raises(ParsingError, match="Malformed"):
            list(http_content.inflate(iter([first, second[:-1]]), 2, gzip=True))


def test_no_content_status_can_describe_a_compressed_representation(peer):
    peer.body = b"HTTP/1.1 204 No Content\r\nContent-Encoding: gzip\r\n\r\n"
    with closing(ChatDownloaderSession(proxy="")) as http:
        assert http.get(peer.url).content == b""


def test_stalled_decoder_fails_without_spinning(monkeypatch):
    decoder = Mock(unconsumed_tail=b"", eof=False)

    def stalled(data, limit):
        decoder.unconsumed_tail = data
        return b""

    decoder.decompress.side_effect = stalled
    monkeypatch.setattr(zlib, "decompressobj", Mock(return_value=decoder))
    with (
        http_deadline.request_budget(2),
        pytest.raises(ParsingError, match="Malformed"),
    ):
        list(http_content.inflate(iter([b"body"]), 32, gzip=True))
    decoder.decompress.assert_called_once()


def test_partial_character_does_not_hide_overflow_but_charset_is_checked():
    prefix = bytearray(b"\xc2")
    validate_text(prefix, "utf-8", partial=True)
    with pytest.raises(ParsingError, match="Malformed"):
        validate_text(prefix, "idna", partial=True)
    with pytest.raises(ParsingError, match="Malformed"):
        validate_text(prefix, "utf-8")


@pytest.mark.parametrize(("status", "reason"), [(199, b""), (200, b"bad\x1b")])
def test_preparsed_status_and_reason_are_checked(status, reason):
    with pytest.raises(ParsingError, match="Malformed"):
        ResponseHeaders().check(status, http11=False, reason=reason)
