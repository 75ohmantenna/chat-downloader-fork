# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from chat_downloader.errors import ParsingError
from chat_downloader.sites.base import BaseChatDownloader
from chat_downloader.sites.youtube.client_auth import _generate_sapisidhash_header
from chat_downloader.sites.youtube.client_context import (
    _generate_headers,
    _get_innertube_context,
)
from chat_downloader.sites.youtube.client_requests_initial import _get_initial_info
from chat_downloader.sites.youtube.helpers import (
    _browse_api_headers,
    _update_browse_visitor_data,
)
from chat_downloader.sites.youtube.video_initialization import _parse_chat_bootstrap
from tests.youtube_third_helpers import http_response

if TYPE_CHECKING:
    from chat_downloader.utils.json_types import JSONDict

HOME = "https://www.youtube.com"
FIXTURE = Path(__file__).parent / "fixtures/youtube/initial_data_script.html"


def _read_page(html):
    return _get_initial_info(
        HOME,
        Mock(return_value=http_response(text=html)),
        None,
    )


def test_dedicated_script_bootstraps_initial_config_and_player():
    initial, config, player = _read_page(FIXTURE.read_text())
    assert initial == {
        "contents": {"label": "Chat & messages", "nested": {"value": "};"}}
    }
    assert config == {"INNERTUBE_API_KEY": "fixture-key"}
    assert player == {"videoDetails": {"videoId": "abcdefghijk"}}


def test_page_without_ytcfg_gives_an_empty_config():
    _initial, config, _player = _read_page(
        """<script>ytInitialData = {"title":"page"};</script>"""
    )
    assert config == {}


def test_script_assignments_preserve_title_and_chat_continuation():
    html = FIXTURE.with_name("initial_data_assignments.html").read_text()
    title = "script }; var metadata in title"
    initial, config, player = _read_page(html)

    assert initial["title"] == title
    assert config == {"INNERTUBE_API_KEY": "fixture-key"}
    assert player == {"videoDetails": {"title": title, "videoId": "abcdefghijk"}}
    assert _parse_chat_bootstrap(http_response(text=html)) == initial


@pytest.mark.parametrize(
    "decoy",
    [
        """<div data-title='ytInitialData = {"title":"decoy"};'>page</div>""",
        """<!-- <script>ytInitialData = {"title":"decoy"};</script> -->""",
        """<script>var note = 'ytInitialData = {"title":"decoy"};';</script>""",
        """<script>/* ytInitialData = {"title":"decoy"}; */</script>""",
        """<script>// ytInitialData = {"title":"decoy"};\n</script>""",
        """<script><!-- ytInitialData = {"title":"decoy"};\n</script>""",
        """<script src="remote.js">ytInitialData = {"title":"decoy"};</script>""",
        """<script type="text/plain">ytInitialData = {"title":"decoy"};</script>""",
        """<script>var pattern = /ytInitialData = {"title":"decoy"};/;</script>""",
        """<script>ytInitialData = {broken};</script>""",
        """<script>ytInitialData = {};</script>""",
    ],
)
def test_valid_assignments_follow_decoys_or_invalid_assignments(decoy):
    html = decoy + (
        '<script type="module">window.ytInitialData = {"title":"valid"};</script>'
    )
    assert _read_page(html)[0] == {"title": "valid"}


def test_bare_script_assignments_are_supported():
    html = 'var ytInitialData = {"title":"valid"};\n'
    assert _read_page(html)[0] == {"title": "valid"}


@pytest.mark.parametrize(
    "script",
    [
        '<script data-id="yt-initial-data">{"decoy":true}</script>',
        '<script id="yt-initial-data">broken</script>',
        '<script id="yt-initial-data">[1]</script>',
        '<script id="yt-initial-data">{}</script>',
        '<!-- <script id="yt-initial-data">{"decoy":true}</script> -->',
    ],
)
def test_invalid_or_lookalike_script_falls_back_to_assignment(script):
    initial, _, _ = _read_page(
        script + '<script>ytInitialData = {"valid":true};</script>'
    )
    assert initial == {"valid": True}


@pytest.mark.parametrize("value", ["[1]", '"text"', "null", "{}"])
def test_initial_data_requires_nonempty_object(value):
    with pytest.raises(ParsingError, match="Unable to parse initial video data"):
        _read_page(f'<script id="yt-initial-data">{value}</script>')


def test_dedicated_script_precedence_and_repeated_scripts():
    html = '<script>ytInitialData = {"old":true};</script>'
    html += '<SCRIPT ID="yt-initial-data">{"first":true}</SCRIPT>'
    html += '<script id="yt-initial-data">{"second":true}</script>'
    assert _read_page(html)[0] == {"first": True}


@pytest.mark.parametrize("explicit", ["explicit-user", "", None, 42])
def test_explicit_session_identity_precedes_datasync(monkeypatch, explicit):
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.client_auth.time.time", lambda: 123
    )
    config = {
        "USER_SESSION_ID": explicit,
        "DELEGATED_SESSION_ID": "explicit-page",
        "DATASYNC_ID": "old-page||old-user",
    }
    session = BaseChatDownloader()
    session.set_cookie_value(".youtube.com", "SAPISID", "sid", secure=True)
    headers = _generate_headers(config, session)
    user = explicit if isinstance(explicit, str) and explicit else "old-user"
    digest = hashlib.sha1(f"{user} 123 sid {HOME}".encode()).hexdigest()
    assert headers["authorization"] == f"SAPISIDHASH 123_{digest}_u"
    assert headers["x-goog-pageid"] == "explicit-page"
    assert headers["x-goog-authuser"] == "0"


def test_explicit_user_without_datasync_is_bound(monkeypatch):
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.client_auth.time.time", lambda: 123
    )
    session = BaseChatDownloader()
    session.set_cookie_value(".youtube.com", "SAPISID", "sid", secure=True)
    header = _generate_sapisidhash_header(session, HOME, {"USER_SESSION_ID": "user"})
    digest = hashlib.sha1(f"user 123 sid {HOME}".encode()).hexdigest()
    assert header == f"SAPISIDHASH 123_{digest}_u"


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"VISITOR_DATA": "top"}, "top"),
        ({"responseContext": {"visitorData": "response"}}, "response"),
        (
            {"VISITOR_DATA": 42, "responseContext": {"visitorData": "response"}},
            "response",
        ),
        (
            {
                "VISITOR_DATA": "top",
                "INNERTUBE_CONTEXT": {"client": {"visitorData": "active"}},
            },
            "active",
        ),
        (
            {
                "VISITOR_DATA": "top",
                "INNERTUBE_CONTEXT": {"client": {"visitorData": []}},
            },
            "top",
        ),
        ({"VISITOR_DATA": []}, None),
    ],
)
def test_visitor_fallback_keeps_headers_and_body_aligned(config, expected):
    original = repr(config)
    with closing(BaseChatDownloader()) as session:
        headers = _generate_headers(config, session)
    body = _get_innertube_context(config)
    assert headers.get("x-goog-visitor-id") == expected
    assert isinstance(body["client"], dict)
    assert body["client"].get("visitorData") == expected
    assert repr(config) == original


def test_browse_refresh_overrides_old_config_token():
    config: JSONDict = {"VISITOR_DATA": "old"}
    params: JSONDict = {"context": _get_innertube_context(config)}
    response: JSONDict = {"responseContext": {"visitorData": "refreshed"}}
    _update_browse_visitor_data(params, response)
    with closing(BaseChatDownloader()) as downloader:
        headers = _browse_api_headers(downloader, config, params)
    assert headers["x-goog-visitor-id"] == "refreshed"
    assert isinstance(params["context"], dict)
    client = params["context"]["client"]
    assert isinstance(client, dict)
    assert client["visitorData"] == "refreshed"
    assert config == {"VISITOR_DATA": "old"}


@pytest.mark.parametrize("value", ["", None, 42])
def test_invalid_explicit_delegated_id_uses_datasync(value):
    config = {"DELEGATED_SESSION_ID": value, "DATASYNC_ID": "page||user"}
    with closing(BaseChatDownloader()) as session:
        headers = _generate_headers(config, session)
    assert headers["x-goog-pageid"] == "page"


@pytest.mark.parametrize("value", ["[1]", '"text"', "true", "{broken}", "{}"])
def test_legacy_initial_data_also_requires_object(value):
    with pytest.raises(ParsingError, match="Unable to parse initial video data"):
        _read_page(f"<script>ytInitialData = {value};</script>")


@pytest.mark.parametrize("value", ["[1]", "{broken}", '{"valid":true} + extra'])
def test_invalid_player_assignment_returns_empty_object(value):
    html = (
        '<script>ytInitialData = {"valid":true};\n'
        f"ytInitialPlayerResponse = {value};</script>"
    )
    assert _read_page(html)[2] == {}
