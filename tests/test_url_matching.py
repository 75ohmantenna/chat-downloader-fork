# SPDX-License-Identifier: MIT

from __future__ import annotations

import re

import pytest

from chat_downloader.sites import YouTubeChatDownloader, get_all_sites
from chat_downloader.sites.base import BaseChatDownloader
from chat_downloader.sites.kick.extractor import KickChatDownloader
from chat_downloader.sites.twitch.extractor import TwitchChatDownloader


@pytest.mark.parametrize(
    ("url", "expected_id"),
    [
        ("https://www.youtube.com/watch?v=jfKfPfyJRdk", "jfKfPfyJRdk"),
        ("https://youtube.com/watch?v=jfKfPfyJRdk", "jfKfPfyJRdk"),
        ("https://www.youtube.com/watch?v=abc_-123456", "abc_-123456"),
        ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/v/jfKfPfyJRdk", "jfKfPfyJRdk"),
        ("https://www.youtube.com/embed/jfKfPfyJRdk", "jfKfPfyJRdk"),
        ("https://www.YouTube.com/watch?v=jfKfPfyJRdk", "jfKfPfyJRdk"),
        ("https://www.YOUTUBE.com/watch?v=jfKfPfyJRdk", "jfKfPfyJRdk"),
        ("http://www.youtube.com/watch?v=jfKfPfyJRdk", "jfKfPfyJRdk"),
        ("//www.youtube.com/watch?v=jfKfPfyJRdk", "jfKfPfyJRdk"),
        ("https://www.youtube.com/watch?foo=bar&v=jfKfPfyJRdk&baz=qux", "jfKfPfyJRdk"),
    ],
)
def test_youtube_video_route(url, expected_id):
    result = YouTubeChatDownloader.matches(url)
    assert isinstance(result, tuple)
    handler, match = result
    assert handler == "_get_chat_by_video_id"
    assert isinstance(match, re.Match)
    assert match.group("id") == expected_id


@pytest.mark.parametrize(
    ("url", "expected_id", "expected_type"),
    [
        (
            "https://www.youtube.com/channel/UCR3TOnFWDeAlT-Ho6LueDmg/live",
            "UCR3TOnFWDeAlT-Ho6LueDmg",
            "channel/",
        ),
        ("https://www.youtube.com/@example/live", "example", "@"),
        ("https://www.youtube.com/user/example/live", "example", "user/"),
    ],
)
def test_youtube_live_channel_url_matching(
    url: str,
    expected_id: str,
    expected_type: str,
) -> None:
    result = YouTubeChatDownloader.matches(url)

    assert result is not None
    function_name, match = result
    assert function_name == "_get_chat_by_live_user"
    assert match.group("id") == expected_id
    assert match.group("type") == expected_type
    assert match.end() == len(url)


def test_youtube_live_channel_url_accepts_query_suffix() -> None:
    url = "https://www.youtube.com/@example/live?app=desktop"

    result = YouTubeChatDownloader.matches(url)

    assert result is not None
    function_name, match = result
    assert function_name == "_get_chat_by_live_user"
    assert match.group("id") == "example"


@pytest.mark.parametrize("suffix", ["/lives", "/live/extra"])
def test_youtube_live_channel_url_rejects_lookalike_suffix(suffix: str) -> None:
    url = f"https://www.youtube.com/@example{suffix}"

    assert YouTubeChatDownloader.matches(url) is None


def test_youtube_without_protocol() -> None:
    """Test YouTube URL matching without protocol."""
    url = "www.youtube.com/watch?v=jfKfPfyJRdk"
    result = YouTubeChatDownloader.matches(url)
    # URL matching expects a scheme; ChatDownloader.get_chat() handles
    # missing schemes by retrying with https://.
    assert result is None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.twitch.tv/videos/1234567890",
        "https://twitch.tv/videos/9876543210",
    ],
)
def test_twitch_url_matching(url: str) -> None:
    """Test Twitch URL matching."""
    result = TwitchChatDownloader.matches(url)
    assert result is not None, f"Failed to match URL: {url}"
    handler, match = result
    assert handler == "_get_chat_by_vod_id"
    assert isinstance(match, re.Match)
    assert match.group("id") == url.rsplit("/", 1)[1]


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "https://not-a-valid-site.com/video/123",
        "invalid url",
        "",
    ],
)
def test_invalid_url_no_match(url: str) -> None:
    """Test that invalid URLs don't match."""
    result = YouTubeChatDownloader.matches(url)
    assert result is None, f"Should not match invalid URL: {url}"


def test_get_all_sites() -> None:
    """Test that get_all_sites returns site classes."""
    sites = get_all_sites()
    assert sites == [
        TwitchChatDownloader,
        YouTubeChatDownloader,
        KickChatDownloader,
    ]


def test_get_all_sites_include_parent() -> None:
    """Test that get_all_sites can include the base downloader."""
    assert get_all_sites(include_parent=True) == [
        BaseChatDownloader,
        TwitchChatDownloader,
        YouTubeChatDownloader,
        KickChatDownloader,
    ]


def test_matches_returns_first_eligible_pattern(monkeypatch):
    monkeypatch.setattr(
        BaseChatDownloader, "_VALID_URLS", {"specific": r"abc\d+", "general": r"\w+"}
    )
    result = BaseChatDownloader.matches("abc123")
    assert result is not None
    handler, match = result
    assert handler == "specific"
    assert match.group() == "abc123"


@pytest.mark.parametrize(
    ("site", "url"),
    [
        (
            TwitchChatDownloader,
            "https://evil.example/?next=https://www.twitch.tv/realchannel",
        ),
        (KickChatDownloader, "prefix https://kick.com/xqc"),
        (YouTubeChatDownloader, "ABCDEFGHIJK-extra"),
        (TwitchChatDownloader, "https://www.twitch.tv/videos"),
        (YouTubeChatDownloader, "https://www.youtube.com/watch"),
        (YouTubeChatDownloader, "https://www.youtube.com/playlist"),
    ],
)
def test_url_matching_rejects_embedded_trailing_and_reserved_routes(
    site: type[BaseChatDownloader],
    url: str,
) -> None:
    assert site.matches(url) is None


@pytest.mark.parametrize(
    ("site", "url", "handler", "resource_id"),
    [
        (
            YouTubeChatDownloader,
            "https://www.youtube.com/watch?v=jfKfPfyJRdk&list=example",
            "_get_chat_by_video_id",
            "jfKfPfyJRdk",
        ),
        (
            TwitchChatDownloader,
            "https://www.twitch.tv/realchannel?referrer=raid",
            "_get_chat_by_stream_id",
            "realchannel",
        ),
        (
            KickChatDownloader,
            "https://kick.com/xqc?clip=example",
            "_get_chat_by_channel",
            "xqc",
        ),
        (
            YouTubeChatDownloader,
            "https://youtube.com/clip/example",
            "_get_chat_by_clip_id",
            "example",
        ),
        (
            YouTubeChatDownloader,
            "https://youtube.com/@example",
            "_get_chat_by_user",
            "example",
        ),
        (
            TwitchChatDownloader,
            "https://clips.twitch.tv/Example",
            "_get_chat_by_clip_id",
            "Example",
        ),
    ],
)
def test_provider_url_resolves_to_callable_handler(site, url, handler, resource_id):
    result = site.matches(url)
    assert result is not None
    name, match = result
    assert name == handler
    assert callable(getattr(site, name))
    assert match.group("id") == resource_id
