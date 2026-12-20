# SPDX-License-Identifier: MIT

"""Check malformed replies across all built-in Kick HTTP backends."""

from __future__ import annotations

import gzip
from contextlib import closing

import cloudscraper
import pytest
import requests
from curl_cffi.requests import Session as CurlSession

from chat_downloader.sites.kick import api_client, http_response
from chat_downloader.sites.kick.errors import KickResourceLimit, KickServerError
from tests.test_http_policy_unit import local_http as _local_http  # noqa: F401 - named fixture

_OK = b"HTTP/1.1 200 OK\r\n"
_CHUNKED = b"Transfer-Encoding: chunked\r\n"
_GOOD_CHUNKS = b"2\r\n{}\r\n0\r\n\r\n"
_BACKENDS = [requests.Session, cloudscraper.CloudScraper, CurlSession]
_CONFLICT = _OK + _CHUNKED + b"Content-Length: 2\r\n\r\n" + _GOOD_CHUNKS


@pytest.fixture
def peer(local_http):
    server = local_http()
    server.mode = "raw"
    return server


@pytest.mark.parametrize("backend", _BACKENDS)
@pytest.mark.parametrize(
    "reply",
    [
        _CONFLICT,
        _OK + b"Set-Cookie: broken=\xff\r\n\r\n{}",
        _OK + b"Set-Cookie: k=v; Max-Age=" + b"9" * 400 + b"\r\n\r\n{}",
        _OK + b"Content-Type: application/json; charset=idna\r\n\r\n{}",
        _OK + b"Content-Type: text/html; charset=utf-8\r\n\r\n{\x00}\x00",
        _OK + b"Transfer-Encoding: invalid\r\n\r\n{}",
        b"HTTP/1.1 200 PRIVATE_REPLY\x1b[2J\r\nContent-Length: 2\r\n\r\n{}",
        _OK + b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}",
        _OK + b"Content-Length: PRIVATE_REPLY\r\n\r\n{}",
        _OK + b"Content-Type: PRIVATE_REPLY\r\n\r\n{}",
        b"HTTP/1.1 999 PRIVATE_REPLY\r\nContent-Length: 2\r\n\r\n{}",
    ],
)
def test_kick_backends_reject_malformed_replies_before_json(
    peer, monkeypatch, backend, reply
):
    peer.body = reply.replace(b"\r\n", b"\r\nSet-Cookie: bad=1\r\n", 1)
    monkeypatch.setattr(api_client, "CHANNEL_API_TEMPLATE", peer.url)
    with closing(backend()) as session:
        session.trust_env = False
        client = api_client.KickApiClient(session=session, timeout=(1, 1))
        with pytest.raises(KickServerError, match="Malformed") as caught:
            client.fetch_channel("channel")
        assert "PRIVATE_REPLY" not in str(caught.value)
        assert session.cookies.get("bad") is None
        peer.mode, peer.body = "body", b'{"ok": true}'
        assert client.fetch_channel("channel") == {"ok": True}
        assert session.cookies.get("sample") == "kept"


@pytest.mark.parametrize("backend", _BACKENDS)
def test_kick_compressed_binary_overflow_remains_terminal(peer, monkeypatch, backend):
    payload = gzip.compress(bytes(4096))
    peer.body = (
        _OK
        + b"Content-Type: application/json\r\nContent-Encoding: gzip\r\n\r\n"
        + payload
    )
    monkeypatch.setattr(http_response, "MAX_OTHER_RESPONSE_BYTES", 128)
    monkeypatch.setattr(api_client, "CHANNEL_API_TEMPLATE", peer.url)
    with closing(backend()) as session:
        session.trust_env = False
        client = api_client.KickApiClient(session=session, timeout=(1, 1))
        with pytest.raises(KickResourceLimit):
            client.fetch_channel("channel")


@pytest.mark.timeout(5)
@pytest.mark.parametrize("backend", _BACKENDS)
def test_kick_dripping_headers_obey_completion_deadline(peer, monkeypatch, backend):
    peer.mode = "headers"
    monkeypatch.setattr(api_client, "CHANNEL_API_TEMPLATE", peer.url)
    with closing(backend()) as session:
        session.trust_env = False
        client = api_client.KickApiClient(session=session, timeout=(0.2, 0.3))
        with pytest.raises(OSError):
            client.fetch_channel("channel")
        assert peer.disconnected.wait(1)


@pytest.mark.parametrize("backend", _BACKENDS)
def test_kick_json_defaults_to_strict_utf8_without_content_type(
    peer, monkeypatch, backend
):
    peer.body = _OK + b'Set-Cookie: bad=1\r\n\r\n{"value":"\xff"}'
    monkeypatch.setattr(api_client, "CHANNEL_API_TEMPLATE", peer.url)
    with closing(backend()) as session:
        session.trust_env = False
        client = api_client.KickApiClient(session=session, timeout=(2, 2))
        with pytest.raises(KickServerError, match="Malformed"):
            client.fetch_channel("test")
        assert session.cookies.get("bad") is None


@pytest.mark.parametrize("backend", _BACKENDS)
def test_unsupported_kick_coding_is_terminal_across_backends(
    peer, monkeypatch, backend
):
    peer.body = _OK + b"Content-Encoding: mystery\r\nSet-Cookie: bad=1\r\n\r\n{}"
    monkeypatch.setattr(api_client, "CHANNEL_API_TEMPLATE", peer.url)
    with closing(backend()) as session:
        session.trust_env = False
        client = api_client.KickApiClient(session=session, timeout=(2, 2))
        with pytest.raises(api_client.KickError, match="Unsupported") as error:
            client.fetch_channel("test")
        assert type(error.value) is api_client.KickError
        assert session.cookies.get("bad") is None


@pytest.mark.parametrize("backend", _BACKENDS)
def test_history_checks_utf8_before_adopting_cookies(peer, monkeypatch, backend):
    # Latin-1 accepts these bytes but history pages are parsed as UTF-8.
    peer.body = (
        _OK
        + b"Content-Type: application/json; charset=iso-8859-1\r\n"
        + b'Set-Cookie: bad=1\r\n\r\n{"data":"\xff"}'
    )
    monkeypatch.setattr(api_client, "CHANNEL_MESSAGES_API", peer.url)
    with closing(backend()) as session:
        session.trust_env = False
        client = api_client.KickApiClient(session=session, timeout=(2, 2))
        with pytest.raises(KickServerError, match="Malformed"):
            client.fetch_message_page("1")
        assert session.cookies.get("bad") is None
