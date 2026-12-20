# SPDX-License-Identifier: MIT

"""Exercise Kick's native HTTP boundary with real curl-cffi transfers."""

from __future__ import annotations

import gzip
import json
from contextlib import closing
from unittest.mock import Mock

import pytest
import requests
from curl_cffi import CurlOpt
from curl_cffi.requests import Session as CurlSession

from chat_downloader.errors import CaptchaChallengeRequired, RetriesExceeded
from chat_downloader.sites.kick import (
    api_client,
    http_response,
    realtime_connection,
    request_retry,
)
from chat_downloader.sites.kick.errors import (
    KickCountryBlocked,
    KickError,
    KickForwardHistoryRejected,
    KickResourceLimit,
    KickServerError,
    KickVideoRestricted,
)
from tests.kick_helpers import request
from tests.test_http_policy_unit import TLS_FIXTURES
from tests.test_http_policy_unit import local_http as _local_http  # noqa: F401 - named fixture

_HISTORY = json.loads(
    (TLS_FIXTURES / "kick-history-gzip.json").read_text(encoding="utf-8")
)
_GZIP = bytes.fromhex(_HISTORY["gzip_hex"])
_VIDEO = "b190fd3b-82e6-4b88-b33c-4b6deae0f968"


@pytest.fixture
def channel(local_http, monkeypatch):
    peer = local_http()
    monkeypatch.setattr(api_client, "CHANNEL_API_TEMPLATE", peer.url)
    with closing(api_client.KickApiClient(trust_env=False, timeout=(2, 2))) as client:
        yield peer, client


def _reply(peer, body, *, status=200, coding="gzip", cookie="probe=new"):
    peer.mode = "raw"
    peer.body = (
        f"HTTP/1.1 {status} Status\r\n"
        "Connection: close\r\n"
        "Content-Type: application/json\r\n"
        "Retry-After: 7\r\n"
        f"Set-Cookie: {cookie}; Path=/\r\n"
        f"Content-Encoding: {coding}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body


@pytest.mark.parametrize("cut", range(1, 9))
def test_history_rejects_missing_gzip_trailer_before_json_or_cookies(
    local_http, monkeypatch, cut
):
    peer = local_http()
    peer.encoding = "gzip"
    peer.body = _GZIP[:-cut]
    monkeypatch.setattr(api_client, "CHANNEL_MESSAGES_API", peer.url)
    with closing(api_client.KickApiClient(trust_env=False, timeout=(2, 2))) as client:
        with monkeypatch.context() as patch:
            decoder = Mock(side_effect=AssertionError("unverified cursor reached JSON"))
            patch.setattr(requests.Response, "json", decoder)
            with pytest.raises(KickServerError, match="Malformed"):
                client.fetch_message_page("1", cursor="previous")
            decoder.assert_not_called()
        assert client._session.cookies.get("sample") is None
        peer.body = _GZIP
        assert client.fetch_message_page("1", cursor="previous") == _HISTORY["payload"]
        assert client._session.cookies.get("sample") == "kept"
        first, second = peer.requests
        assert first[:2] == second[:2]
        assert "Cookie" not in second[2]
        assert second[2]["Accept-Encoding"] == "gzip"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        _GZIP[:15],
        _GZIP[:-8] + b"\x00" * 4 + _GZIP[-4:],
        _GZIP[:-4] + b"\x00" * 4,
        _GZIP + b"hidden",
        _GZIP + _GZIP,
        b'{"unexpected":"already decoded"}',
    ],
)
def test_invalid_gzip_never_drives_json_or_cookie_state(channel, data, caplog):
    peer, client = channel
    _reply(peer, data)
    with pytest.raises(KickServerError, match="Malformed") as caught:
        client.fetch_channel("test")
    assert "unexpected" not in str(caught.value) + caplog.text
    assert client._session.cookies.get("probe") is None


@pytest.mark.parametrize("coding", ["", "br", "zstd", "deflate", "gzip, identity"])
def test_unoffered_encodings_are_terminal(channel, coding):
    peer, client = channel
    _reply(peer, b"{}", coding=coding)
    with pytest.raises(KickError, match="Unsupported") as caught:
        request_retry.fetch_with_retry(
            lambda: client.fetch_channel("test"), request(max_attempts=2)
        )
    assert type(caught.value) is KickError
    assert len(peer.requests) == 1
    assert client._session.cookies.get("probe") is None


@pytest.mark.parametrize("status", [200, 302, 400, 403, 404, 422, 423, 429, 503])
@pytest.mark.parametrize(
    "kind", ["valid", "corrupt", "unsupported", "encoded_over", "decoded_over"]
)
def test_status_precedence_preserves_only_verified_json_classifiers(
    local_http, monkeypatch, status, kind
):
    peer = local_http()
    monkeypatch.setattr(api_client, "VIDEO_API_TEMPLATE", peer.url)
    monkeypatch.setattr(api_client, "CHANNEL_MESSAGES_API", peer.url)
    payload = {
        "uuid": _VIDEO,
        "is_private": True,
        "status": "subscriber_only",
        "errors": {"start_time": ["invalid"]},
    }
    plain = json.dumps(payload).encode()
    for name in ("MAX_HISTORY_RESPONSE_BYTES", "MAX_OTHER_RESPONSE_BYTES"):
        monkeypatch.setattr(http_response, name, len(plain))
    encoded = gzip.compress(plain)
    if kind == "corrupt":
        encoded = encoded[:-1]
    elif kind == "encoded_over":
        encoded = gzip.compress(plain, compresslevel=0)
        monkeypatch.setattr(
            http_response, "HTTP_ENCODING_OVERHEAD_BYTES", len(encoded) - len(plain) - 1
        )
    elif kind == "decoded_over":
        # The retained prefix alone would be a valid restricted-video response.
        encoded = gzip.compress(plain + b" ")
    coding = "br" if kind == "unsupported" else "gzip"
    _reply(peer, encoded, status=status, coding=coding)
    valid = kind == "valid"
    history_error = KickForwardHistoryRejected if valid else KickError
    expected = {
        200: {
            "valid": None,
            "corrupt": KickServerError,
            "unsupported": KickError,
            "encoded_over": KickResourceLimit,
            "decoded_over": KickResourceLimit,
        }[kind],
        302: KickServerError,
        400: history_error,
        403: KickVideoRestricted if valid else CaptchaChallengeRequired,
        404: KickError,
        422: history_error,
        423: KickCountryBlocked,
        429: KickServerError,
        503: KickServerError,
    }[status]
    with closing(api_client.KickApiClient(trust_env=False, timeout=(2, 2))) as client:
        if expected is None:
            assert client.fetch_message_page("1") == payload
        else:
            with pytest.raises(expected) as caught:
                if status == 403:
                    client.fetch_video_metadata(_VIDEO)
                else:
                    client.fetch_message_page("1", start_time="2026-01-01T00:00:00Z")
            assert type(caught.value) is expected
            if status in {429, 503}:
                assert caught.value.retry_after == 7
        keep_cookie = valid and status not in {302, 423}
        assert client._session.cookies.get("probe") == ("new" if keep_cookie else None)


@pytest.mark.parametrize("abort", [False, True])
@pytest.mark.parametrize("cookie", ["probe=poisoned", "probe=; Max-Age=0"])
def test_failed_transfer_cannot_replace_or_delete_previous_cookie(
    channel, monkeypatch, cookie, abort
):
    peer, client = channel
    _reply(peer, _GZIP)
    client.fetch_channel("test")
    with monkeypatch.context() as patch:
        if abort:
            patch.setattr(http_response, "MAX_OTHER_RESPONSE_BYTES", 32)
            patch.setattr(http_response, "HTTP_ENCODING_OVERHEAD_BYTES", 0)
        _reply(peer, _GZIP[:-1], cookie=cookie)
        with pytest.raises(KickResourceLimit if abort else KickServerError):
            client.fetch_channel("test")
    assert client._session.cookies.get("probe") == "new"
    _reply(peer, _GZIP, cookie=cookie)
    client.fetch_channel("test")
    assert peer.requests[-1][2].get("Cookie") == "probe=new"
    expected = "poisoned" if "poisoned" in cookie else None
    assert client._session.cookies.get("probe") == expected


@pytest.mark.parametrize("compressed", [False, True])
def test_multichunk_exact_decoded_limit_and_one_byte_over(
    channel, monkeypatch, compressed
):
    peer, client = channel
    limit = 4 * http_response._HTTP_CHUNK_BYTES
    plain = b"{}" + b" " * (limit - 2)
    monkeypatch.setattr(http_response, "MAX_OTHER_RESPONSE_BYTES", limit)
    peer.encoding = "GZip \t" if compressed else "identity"
    peer.body = gzip.compress(plain) if compressed else plain
    assert client.fetch_channel("test") == {}
    peer.body = gzip.compress(plain + b" ") if compressed else plain + b" "
    with pytest.raises(KickResourceLimit):
        client.fetch_channel("test")


def test_exact_encoded_limit_checks_final_trailer_and_unread_data(channel, monkeypatch):
    peer, client = channel
    plain = b"{}" + b" " * 32766
    encoded = gzip.compress(plain, compresslevel=0)
    monkeypatch.setattr(http_response, "MAX_OTHER_RESPONSE_BYTES", len(plain))
    monkeypatch.setattr(
        http_response, "HTTP_ENCODING_OVERHEAD_BYTES", len(encoded) - len(plain)
    )
    peer.encoding, peer.body = "gzip", encoded
    assert client.fetch_channel("test") == {}
    peer.body = encoded[:-1]
    with pytest.raises(KickServerError, match="Malformed"):
        client.fetch_channel("test")
    peer.body = encoded + b"x"
    with pytest.raises(KickResourceLimit):
        client.fetch_channel("test")
    monkeypatch.setattr(http_response, "HTTP_ENCODING_OVERHEAD_BYTES", len(encoded))
    monkeypatch.setattr(http_response, "_HTTP_CHUNK_BYTES", len(encoded))
    with pytest.raises(KickServerError, match="Malformed"):
        client.fetch_channel("test")


def test_chunked_gzip_is_verified_after_transfer_decoding(channel):
    peer, client = channel
    peer.mode = "raw"
    head = (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
        b"Content-Encoding: gzip\r\nConnection: close\r\n\r\n"
    )
    for data in (_GZIP, _GZIP[:-3]):
        chunks = b"".join(b"1\r\n" + bytes([byte]) + b"\r\n" for byte in data)
        peer.body = head + chunks + b"0\r\n\r\n"
        if data == _GZIP:
            assert client.fetch_channel("test") == _HISTORY["payload"]
        else:
            with pytest.raises(KickServerError, match="Malformed"):
                client.fetch_channel("test")


def test_encoded_overflow_allows_only_decoded_challenge_prefix(channel, monkeypatch):
    peer, client = channel
    monkeypatch.setattr(http_response, "MAX_OTHER_RESPONSE_BYTES", 64)
    monkeypatch.setattr(http_response, "HTTP_ENCODING_OVERHEAD_BYTES", 0)
    peer.encoding = "gzip"
    peer.body = gzip.compress(b"<!doctype html>" + b" " * 128, compresslevel=0)
    with pytest.raises(CaptchaChallengeRequired):
        client.fetch_channel("test")
    assert client._session.cookies.get("sample") is None


def test_corrupt_get_respects_retry_budget_and_post_is_not_replayed(
    channel, monkeypatch
):
    peer, client = channel
    peer.encoding, peer.body = "gzip", _GZIP[:-5]
    with pytest.raises(RetriesExceeded):
        request_retry.fetch_with_retry(
            lambda: client.fetch_channel("test"), request(max_attempts=2)
        )
    assert len(peer.requests) == 2
    monkeypatch.setattr(realtime_connection, "_BASE", peer.url)
    with closing(realtime_connection.KickRealtimeClient(trust_env=False)) as realtime:
        with pytest.raises(KickServerError, match="Malformed"):
            realtime.negotiate()
        assert len(peer.requests) == 3
        assert peer.requests[-1][2]["Accept-Encoding"] == "gzip"
        assert realtime._session.cookies.get("sample") is None


def test_alternate_origin_keeps_header_removals_and_supplied_session_settings(
    local_http, monkeypatch
):
    peer = local_http()
    peer.encoding, peer.body = "gzip", _GZIP
    monkeypatch.setattr(api_client, "MOBILE_CLIP_API_TEMPLATE", peer.url)
    headers = {"Authorization": "private", "accept-encoding": "br", "X-Test": "kept"}
    session = CurlSession(impersonate="chrome", trust_env=False, headers=headers)
    with closing(
        api_client.KickApiClient(mobile_session=session, extra_headers=headers)
    ) as client:
        assert client.fetch_mobile_clip_metadata("clip_1") == _HISTORY["payload"]
        observed = {k.lower(): v for k, v in peer.requests[-1][2].items()}
        assert "authorization" not in observed
        assert observed["accept-encoding"] == "gzip"
        assert observed["x-test"] == "kept"
        assert session.headers["Accept-Encoding"] == "br"
        assert session.get(peer.url, timeout=2).json() == _HISTORY["payload"]


def test_conflicting_native_settings_fail_before_request(local_http, monkeypatch):
    peer = local_http()
    monkeypatch.setattr(api_client, "CHANNEL_API_TEMPLATE", peer.url)
    session = CurlSession(curl_options={CurlOpt.ACCEPT_ENCODING: "br"})
    with (
        closing(api_client.KickApiClient(session=session)) as client,
        pytest.raises(KickError, match="Incompatible curl options"),
    ):
        client.fetch_channel("test")
    assert not peer.requests
