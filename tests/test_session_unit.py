# SPDX-License-Identifier: MIT

from __future__ import annotations

import io
import logging
from http.cookiejar import MozillaCookieJar
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, cast
from unittest.mock import Mock

import pytest
import requests
import urllib3.connectionpool
from requests.exceptions import ConnectionError as RequestsConnectionError

from chat_downloader.errors import CookieError, InvalidParameter, ParsingError
from chat_downloader.request_profiles import REQUEST_PROFILES
from chat_downloader.sites.base import BaseChatDownloader
from chat_downloader.sites.common import get_mapped_keys
from chat_downloader.sites.models import SiteDefault
from chat_downloader.sites.proxy import resolve_session_proxy
from chat_downloader.sites.session import ChatDownloaderSession, CookieSpec
from chat_downloader.sites.youtube import client_context
from chat_downloader.sites.youtube.client_context import (
    apply_request_profile_to_innertube_context,
)

if TYPE_CHECKING:
    from chat_downloader.utils.json_types import JSONDict


class _FakeSession:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.cookies: Any = MozillaCookieJar()
        self.trust_env = True
        self.closed = False
        self.get_calls: list[tuple[str, dict[str, Any]]] = []
        self.post_calls: list[tuple[str, dict[str, Any]]] = []

    def close(self) -> None:
        self.closed = True

    def get(self, url: str, **kwargs: Any) -> Any:
        self.get_calls.append((url, kwargs))
        return SimpleNamespace(
            status_code=200, json=lambda: {"url": url, "kwargs": kwargs}
        )

    def post(self, url: str, **kwargs: Any) -> Any:
        self.post_calls.append((url, kwargs))
        return SimpleNamespace(
            status_code=200, json=lambda: {"url": url, "kwargs": kwargs}
        )


def _http(fake: _FakeSession | None = None, **kwargs: Any) -> ChatDownloaderSession:
    adapter = fake or _FakeSession()
    return ChatDownloaderSession(session_factory=lambda: cast("Any", adapter), **kwargs)


def test_http_session_defaults_and_custom_configuration() -> None:
    default = _http()
    assert default.timeout == (10.0, 30.0)
    assert default.get_header("User-Agent").startswith("Mozilla/5.0")
    assert default.get_header("Accept-Language") == "en-US, en, *"
    assert default.session.proxies == {}
    assert isinstance(default.session.cookies, MozillaCookieJar)

    headers = {"User-Agent": "Custom/1.0", "Accept-Language": "fr"}
    configured = _http(
        headers=headers,
        proxy="http://proxy:8080",
        connect_timeout=3,
        read_timeout=15,
        auto_profile_fallback=False,
        twitch_client_id="client",
    )
    assert configured.session.headers == headers
    assert configured.session.headers is not headers
    assert configured.session.proxies == {
        "http": "http://proxy:8080",
        "https": "http://proxy:8080",
    }
    assert configured.timeout == (3.0, 15.0)
    assert configured.auto_profile_fallback is False
    assert configured.twitch_client_id == "client"


@pytest.mark.parametrize("proxy", ["http://proxy:8080", "https://proxy:8080"])
def test_http_session_configures_supported_proxies(proxy: str) -> None:
    http = _http(proxy=proxy)
    assert http.session.proxies == {"http": proxy, "https": proxy}


def test_http_session_empty_proxy_disables_environment() -> None:
    http = _http(proxy="")
    assert http.session.trust_env is False
    assert http.session.proxies == {}


@pytest.mark.parametrize(
    ("proxy", "expected_proxy", "expected_verify"),
    [
        (None, "http://target-proxy.test:8080", "/custom-ca.pem"),
        ("", None, True),
        (
            "socks5h://explicit.test:1080",
            "socks5h://explicit.test:1080",
            "/custom-ca.pem",
        ),
    ],
)
def test_http_and_live_transports_share_proxy_precedence(
    monkeypatch, proxy, expected_proxy, expected_verify
):
    def environment(_url, **_kwargs):
        return {
            "https": "http://environment.test:8080",
            "https://target.test": "http://target-proxy.test:8080",
        }

    def send(_session, request, **kwargs):
        assert (
            requests.utils.select_proxy(request.url, kwargs["proxies"])
            == expected_proxy
        )
        assert kwargs["verify"] == expected_verify
        response = requests.Response()
        response.status_code = 200
        return response

    monkeypatch.setattr(requests.sessions, "get_environ_proxies", environment)
    monkeypatch.setattr(requests.utils, "get_environ_proxies", environment)
    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/custom-ca.pem")
    url = "https://target.test/gql"
    http = ChatDownloaderSession(proxy=proxy)
    try:
        assert http.get(url).status_code == 200
        assert http.post(url).status_code == 200
        assert resolve_session_proxy(http.session, url) == expected_proxy
    finally:
        http.close()


@pytest.mark.parametrize(
    "proxy",
    [
        "socks10://proxy:1080",
        "http:bad",
        "http://user:secret@proxy.test:99999",
        "http://user:secret@proxy.test:not-a-port",
        "http://proxy.test:0",
        "http://:8080",
    ],
)
def test_http_session_rejects_invalid_proxy(proxy: str) -> None:
    with pytest.raises(InvalidParameter, match="Invalid proxy URL") as error:
        _http(proxy=proxy)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize(
    ("environment_proxy", "url", "expected_error", "expected_message"),
    [
        (
            "http://user:secret@proxy.test:99999",
            "https://target.test/gql",
            InvalidParameter,
            "Invalid proxy URL",
        ),
        (
            "http://proxy.test:8080",
            "https://target.test:99999/gql",
            ParsingError,
            "Invalid provider request",
        ),
        (None, "https://target.test:99999/gql", ParsingError, "Invalid provider"),
    ],
)
def test_http_request_reports_malformed_environment_proxy_as_configuration(
    monkeypatch, method, environment_proxy, url, expected_error, expected_message
):
    def environment(_url, **_kwargs):
        return {} if environment_proxy is None else {"https": environment_proxy}

    def urlopen(*_args, **_kwargs):  # pragma: no cover — URL errors precede I/O
        pytest.fail("A malformed request must not reach the network.")

    monkeypatch.setattr(requests.sessions, "get_environ_proxies", environment)
    monkeypatch.setattr(requests.utils, "get_environ_proxies", environment)
    monkeypatch.setattr(urllib3.connectionpool.HTTPConnectionPool, "urlopen", urlopen)
    http = ChatDownloaderSession()
    try:
        with pytest.raises(expected_error, match=expected_message) as error:
            getattr(http, method)(url)
    finally:
        http.close()
    # The transport error echoes the proxy URL, so it must not be chained.
    assert error.value.__context__ is None or error.value.__suppress_context__
    assert error.value.__cause__ is None
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    ("proxy", "expected_error", "message"),
    [
        ("http://sentinel.test:99999", InvalidParameter, "Invalid proxy URL"),
        (None, ParsingError, "Invalid provider request or redirect URL"),
    ],
)
def test_http_get_classifies_failure_at_redirect_target(
    monkeypatch, proxy, expected_error, message
):
    target = "https://target.test/second"
    redirect = Mock(status_code=302, headers={"Location": "/second"})
    failure = ValueError("sentinel")
    http = _http()
    monkeypatch.setattr(http.session, "get", Mock(side_effect=[redirect, failure]))
    lookups = []

    def environment(url):
        lookups.append(url)
        return {"https": proxy} if proxy and url == target else {}

    monkeypatch.setattr(requests.utils, "get_environ_proxies", environment)
    try:
        with pytest.raises(expected_error, match=message) as error:
            http.get("https://target.test/first", allow_redirects=True)
    finally:
        http.close()
    redirect.close.assert_called_once_with()
    assert lookups == [target]
    assert "sentinel" not in str(error.value)
    assert error.value.__context__ is failure
    assert error.value.__suppress_context__ is True
    assert error.value.__cause__ is None


def test_http_session_loads_cookie_file_and_rejects_missing_file(tmp_path) -> None:
    cookie_path = tmp_path / "cookies.txt"
    seed = _http()
    seed.set_cookie(CookieSpec(".youtube.com", "LOGIN_INFO", "cookie-value"))
    cast("MozillaCookieJar", seed.session.cookies).save(
        str(cookie_path), ignore_discard=True, ignore_expires=True
    )

    loaded = _http(cookies=str(cookie_path))
    assert loaded.get_cookie("LOGIN_INFO") == "cookie-value"
    with pytest.raises(CookieError, match="could not be found"):
        _http(cookies=str(tmp_path / "missing.txt"))


def test_http_session_loads_utf8_cookies_under_legacy_default(
    tmp_path, monkeypatch
) -> None:
    cookie_path = tmp_path / "cookies.txt"
    cookie_path.write_text(
        "# HTTP Cookie File\n"
        "# Á\n"
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t\tLOGIN_INFO\tcafé\n"
        "youtube.com\tFALSE\t/\tFALSE\t1.5\tPREF\t\n"
        "youtube.com\tFALSE\t/\tFALSE\t\t\tSESSION\n",
        encoding="utf-8",
    )
    real_open = io.open

    def legacy_open(path, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        if "b" not in mode and encoding is None:
            encoding = "cp1252"
        return real_open(path, mode, buffering, encoding, *args, **kwargs)

    monkeypatch.setattr("http.cookiejar.open", legacy_open, raising=False)
    monkeypatch.setattr(io, "open", legacy_open)

    loaded = _http(cookies=str(cookie_path))
    cookies = {cookie.name: cookie for cookie in loaded.session.cookies}
    assert cookies["LOGIN_INFO"].value == "café"
    assert cookies["LOGIN_INFO"].has_nonstandard_attr("HTTPOnly")
    assert cookies["LOGIN_INFO"].discard is True
    assert cookies["PREF"].expires == 1
    assert cookies["PREF"].value == ""
    assert cookies["SESSION"].value is None


@pytest.mark.parametrize(
    ("header", "row"),
    [
        (False, b"PRIVATE_SENTINEL"),
        (True, b".youtube.com TRUE / TRUE 0 LOGIN_INFO PRIVATE_SENTINEL"),
        (True, b".youtube.com\tFALSE\t/\tTRUE\t0\tLOGIN_INFO\tPRIVATE_SENTINEL"),
        (True, b".youtube.com\tTRUE\t/\tTRUE\tPRIVATE_SENTINEL\tLOGIN_INFO\tvalue"),
        (True, b".youtube.com\tTRUE\t/\tTRUE\tinf\tLOGIN_INFO\tPRIVATE_SENTINEL"),
        (True, b"PRIVATE_SENTINEL\xff"),
    ],
)
def test_http_session_cookie_errors_drop_parser_details(
    tmp_path, recwarn, header, row
) -> None:
    cookie_path = tmp_path / "cookies.txt"
    cookie_path.write_bytes((b"# Netscape HTTP Cookie File\n" if header else b"") + row)

    with pytest.raises(CookieError, match="Expected UTF-8 Netscape format") as error:
        _http(cookies=str(cookie_path))

    assert "PRIVATE_SENTINEL" not in str(error.value)
    assert error.value.__context__ is None
    assert error.value.__cause__ is None
    assert not recwarn.list


def test_http_session_headers_profiles_and_cookies(monkeypatch) -> None:
    http = _http(headers={"Existing": "1"})
    http.update_headers({"X-Test": "1"})
    assert http.get_header("X-Test") == "1"

    monkeypatch.setattr(
        "chat_downloader.sites.session.get_request_profile_headers",
        lambda name: None if name == "missing" else {"X": name},
    )
    assert http.apply_request_profile("missing") is False
    assert http.apply_request_profile("youtube_web") is True
    assert http.request_profile == "youtube_web"
    assert http.get_header("X") == "youtube_web"

    http.set_cookie(
        CookieSpec(".youtube.com", "sid", "abc", path="/watch", secure=True)
    )
    assert http.cookies_dict() == {"sid": "abc"}
    assert http.get_cookie("sid") == "abc"
    assert http.get_cookie("missing", "fallback") == "fallback"
    cookie = next(iter(http.session.cookies))
    assert cookie.path == "/watch"
    assert cookie.secure is True


def test_http_session_profile_switch_replaces_only_profile_headers() -> None:
    http = _http(
        headers={"Authorization": "token", "User-Agent": "explicit-agent"},
        request_profile="youtube_web",
    )

    assert http.get_header("User-Agent") == "explicit-agent"
    assert http.get_header("Accept-Language") == "en-US,en;q=0.9"
    assert http.apply_request_profile("youtube_android") is True
    assert http.get_header("User-Agent") == "explicit-agent"
    assert http.get_header("Accept-Language") == "en-US,en;q=0.9"
    assert http.get_header("Authorization") == "token"


def test_http_session_profile_switch_updates_unoverridden_user_agent() -> None:
    http = _http(request_profile="youtube_web")

    assert (
        http.get_header("User-Agent") == REQUEST_PROFILES["youtube_web"]["User-Agent"]
    )
    assert http.apply_request_profile("youtube_android") is True
    assert (
        http.get_header("User-Agent")
        == REQUEST_PROFILES["youtube_android"]["User-Agent"]
    )
    http.clear_cookies()
    assert http.cookies_dict() == {}


@pytest.mark.parametrize("domain", ["", ".", "localhost", " example.com"])
def test_http_session_rejects_invalid_cookie_domains(domain: str) -> None:
    with pytest.raises(InvalidParameter, match="Invalid cookie domain"):
        _http().set_cookie(CookieSpec(domain, "sid", "abc"))


def test_http_session_requests_timeouts_json_and_close() -> None:
    fake = _FakeSession()
    http = _http(fake, connect_timeout=2, read_timeout=9)

    get_response = http.get("https://example.com/data")
    post_response = http.post(
        "https://example.com/post", timeout=(1, 1), json={"hello": "world"}
    )
    json_response = http.get_json("https://example.com/json")

    assert fake.get_calls == [
        (
            "https://example.com/data",
            {"timeout": (2.0, 9.0), "allow_redirects": False, "stream": True},
        ),
        (
            "https://example.com/json",
            {"timeout": (2.0, 9.0), "allow_redirects": False, "stream": True},
        ),
    ]
    assert fake.post_calls == [
        (
            "https://example.com/post",
            {
                "timeout": (1, 1),
                "json": {"hello": "world"},
                "allow_redirects": False,
                "stream": True,
            },
        )
    ]
    assert get_response.json()["url"].endswith("/data")
    assert post_response.json()["kwargs"]["json"] == {"hello": "world"}
    assert json_response["url"].endswith("/json")

    http.close()
    http.close()
    assert fake.closed is True
    with pytest.raises(RuntimeError, match="HTTP session is closed"):
        http.get("https://example.com")


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("failed", [False, True])
def test_http_request_timing_covers_success_and_failure_without_tokens(
    monkeypatch, caplog, method, failed
):
    fake = _FakeSession()
    http = _http(fake)
    ticks = iter([10.0, 10.125])
    monkeypatch.setattr(
        "chat_downloader.sites.session.perf_counter", lambda: next(ticks)
    )
    if failed:

        def fail(*args, **kwargs):
            raise RequestsConnectionError("offline")

        monkeypatch.setattr(fake, method, fail)
    url = "https://example.com/chat?continuation=PRIVATE_TOKEN"
    with caplog.at_level(logging.DEBUG, logger="chat_downloader"):
        if failed:
            with pytest.raises(RequestsConnectionError, match="offline"):
                getattr(http, method)(url)
        else:
            getattr(http, method)(url)
    assert "PRIVATE_TOKEN" not in caplog.text
    assert f"HTTP {method.upper()}" in caplog.text
    assert "took 0.125s" in caplog.text


def test_base_downloader_exposes_session_interface_and_rotation_warning(
    monkeypatch,
) -> None:
    fake = _FakeSession()
    monkeypatch.setattr("chat_downloader.sites.session.requests.Session", lambda: fake)
    logs: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "chat_downloader.sites.base.log",
        lambda level, message: logs.append((level, str(message))),
    )

    class AuthDownloader(BaseChatDownloader):
        auth_valid = True

        @property
        def _has_auth_cookies(self) -> bool:
            return self.auth_valid

    downloader = AuthDownloader(connect_timeout=2, read_timeout=9)
    downloader.auth_valid = False
    downloader._session_get("https://example.com/one")
    downloader._session_post("https://example.com/two")

    assert downloader.session is fake
    assert downloader._http_timeout == (2.0, 9.0)
    assert downloader._request_profile is None
    assert downloader._auto_profile_fallback is True
    assert downloader._session_closed is False
    assert [level for level, _ in logs].count("warning") == 1
    expected = (
        "The sign-in cookie check passed at startup but now fails. "
        "If you need a signed-in session, try exporting fresh cookies "
        "from your browser."
    )
    assert ("warning", expected) in logs
    downloader.close()
    downloader.close()
    assert downloader._session_closed is True
    assert [level for level, _ in logs].count("debug") == 1


def test_base_downloader_cookie_and_profile_interface(monkeypatch) -> None:
    fake = _FakeSession()
    monkeypatch.setattr("chat_downloader.sites.session.requests.Session", lambda: fake)
    downloader = BaseChatDownloader(
        request_profile="youtube_web",
        headers={"X-Replacement": "explicit"},
    )

    downloader.update_session_headers({"X-Test": "1"})
    assert downloader.get_session_headers("X-Test") == "1"
    downloader.update_session_headers({"X-Generated": "old"})
    downloader.replace_session_headers(
        {"x-replacement": "new"},
        {"x-generated", "x-replacement"},
    )
    assert downloader.get_session_headers("X-Generated") is None
    assert downloader.get_session_headers("X-Replacement") == "explicit"
    assert "x-replacement" not in downloader.session.headers
    assert downloader.apply_request_profile("youtube_web") is True
    downloader.set_cookie_value(".example.com", "sid", "abc", path="/watch")
    assert downloader.get_cookie_value("sid") == "abc"
    downloader.clear_cookies()
    assert downloader.get_cookie_value("sid") is None
    with pytest.raises(TypeError):
        downloader.set_cookie_value(".example.com", "sid", "abc", httponly=True)


def test_base_downloader_misc_helpers(monkeypatch) -> None:
    class DemoDownloader(BaseChatDownloader):
        _SITE_DEFAULT_PARAMS: ClassVar[dict[str, Any]] = {"format": "demo"}
        _VALID_URLS: ClassVar[dict[str, Any]] = {
            "vod": r"https://twitch\.tv/videos/(?P<id>\d+)",
            "skip": 123,
        }

    downloader = DemoDownloader()
    assert downloader._has_auth_cookies is False
    assert downloader.get_site_value(SiteDefault("format")) == "demo"
    assert downloader.get_site_value(SiteDefault("message_groups")) == ["messages"]
    assert downloader.get_site_value("plain") == "plain"
    assert DemoDownloader.matches("https://twitch.tv/videos/42")[0] == "vod"
    assert DemoDownloader.matches("https://example.com") is None
    with pytest.raises(NotImplementedError):
        downloader.generate_urls()
    assert get_mapped_keys({"a": "x", "b": "y"}) == {"x", "y"}

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "chat_downloader.sites.base.perform_retry",
        lambda **kwargs: calls.append(kwargs),
    )
    BaseChatDownloader.retry(1, max_attempts=2, retry_timeout=0)
    assert calls[0]["attempt_number"] == 1


def test_youtube_profile_context_adds_client_when_missing(monkeypatch) -> None:
    monkeypatch.setattr(
        client_context,
        "get_request_profile_innertube_context",
        lambda _profile_name: {"client": {"clientName": "WEB", "hl": "fr"}},
    )
    context: JSONDict = {"notClient": {"value": 1}}
    result = apply_request_profile_to_innertube_context(context, "youtube_web")
    assert result is not context
    assert result["notClient"] == {"value": 1}
    assert result["client"] == {
        "clientName": "WEB",
        "hl": "en",
        "timeZone": "UTC",
        "utcOffsetMinutes": 0,
    }


def test_youtube_profile_context_detaches_existing_client() -> None:
    context: JSONDict = {"client": {"hl": "fr", "extra": ["original"]}}
    result = apply_request_profile_to_innertube_context(context, "youtube_web")
    client = result["client"]
    assert isinstance(client, dict)
    assert client["hl"] == "en"
    assert client["extra"] == ["original"]
    assert isinstance(context["client"], dict)
    assert client["extra"] is not context["client"]["extra"]
    assert context == {"client": {"hl": "fr", "extra": ["original"]}}


def test_youtube_profile_context_without_client_fields_is_returned_copied() -> None:
    original: JSONDict = {"client": {"visitorData": "v"}}
    result = apply_request_profile_to_innertube_context(original, None)
    assert result == original
    assert result is original
