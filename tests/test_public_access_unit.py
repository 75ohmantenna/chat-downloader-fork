# SPDX-License-Identifier: MIT

"""Public URL forms that bounded callers may retrieve."""

from __future__ import annotations

import pytest

from chat_downloader.runtime import site_dispatch
from chat_downloader.sites import get_all_sites

VIDEO = "97w16cYskVI"
UUID = "0f0e1f2a-0b1c-4d2e-8f3a-123456789abc"
YOUTUBE_VIDEO = f"https://www.youtube.com/watch?v={VIDEO}"
ACCEPTED = [
    ("youtube.com", "video", YOUTUBE_VIDEO, YOUTUBE_VIDEO),
    (
        "youtube.com",
        "video",
        f"https://m.youtube.com/watch?t=5&v={VIDEO}&list=x#frag",
        YOUTUBE_VIDEO,
    ),
    ("youtube.com", "video", f"HTTPS://YouTube.com/live/{VIDEO}?si=x", YOUTUBE_VIDEO),
    ("youtube.com", "video", f"https://youtube.com/shorts/{VIDEO}/", YOUTUBE_VIDEO),
    ("youtube.com", "video", f"https://youtu.be/{VIDEO}?t=3", YOUTUBE_VIDEO),
    (
        "youtube.com",
        "clip",
        "https://www.youtube.com/clip/Ugk_ab-1",
        "https://www.youtube.com/clip/Ugk_ab-1",
    ),
    (
        "youtube.com",
        "channel",
        "https://youtube.com/@some-name/",
        "https://www.youtube.com/@some-name",
    ),
    (
        "youtube.com",
        "channel",
        "https://www.youtube.com/channel/UC4R8DWoMoI7CAwX8_LjQHig/live",
        "https://www.youtube.com/channel/UC4R8DWoMoI7CAwX8_LjQHig/live",
    ),
    (
        "youtube.com",
        "channel",
        "https://www.youtube.com/watcher",
        "https://www.youtube.com/watcher",
    ),
    (
        "twitch.tv",
        "video",
        "https://m.twitch.tv/videos/87136772?t=1h",
        "https://www.twitch.tv/videos/87136772",
    ),
    (
        "twitch.tv",
        "video",
        "https://www.twitch.tv/someone/v/6528877",
        "https://www.twitch.tv/videos/6528877",
    ),
    (
        "twitch.tv",
        "clip",
        "https://www.twitch.tv/someone/clip/Faint-Light_1",
        "https://clips.twitch.tv/Faint-Light_1",
    ),
    (
        "twitch.tv",
        "clip",
        "https://clips.twitch.tv/FaintLight",
        "https://clips.twitch.tv/FaintLight",
    ),
    (
        "twitch.tv",
        "channel",
        "https://twitch.tv/Some_One/",
        "https://www.twitch.tv/Some_One",
    ),
    ("kick.com", "channel", "https://www.kick.com/a-b_c", "https://kick.com/a-b_c"),
    (
        "kick.com",
        "video",
        f"https://kick.com/abc/videos/{UUID}",
        f"https://kick.com/abc/videos/{UUID}",
    ),
    (
        "kick.com",
        "clip",
        "https://kick.com/abc/clips/clip_01ABC/",
        "https://kick.com/abc/clips/clip_01ABC",
    ),
]
REJECTED = [
    "",
    VIDEO,
    f"//www.youtube.com/watch?v={VIDEO}",
    f"http://www.youtube.com/watch?v={VIDEO}",
    f"ftp://www.youtube.com/watch?v={VIDEO}",
    f"https://user@www.youtube.com/watch?v={VIDEO}",
    f"https://user:pass@www.youtube.com/watch?v={VIDEO}",
    f"https://www.youtube.com:443/watch?v={VIDEO}",
    f"https://www.youtube.com./watch?v={VIDEO}",
    f"https://www.youtube.com.evil.test/watch?v={VIDEO}",
    f"https://evil-youtube.com/watch?v={VIDEO}",
    f"https://a.b.youtube.com/watch?v={VIDEO}",
    f"https://evil.test/https://www.youtube.com/watch?v={VIDEO}",
    f"https://[www.youtube.com/watch?v={VIDEO}",
    f"https://www.youtube.com/watch?v={VIDEO}&v={VIDEO}",
    f"https://www.youtube.com/watch?v={VIDEO}x",
    f"https://www.youtube.com/watch?v={VIDEO[:-1]}",
    "https://www.youtube.com/watch",
    "https://www.youtube.com/watch?v=",
    "https://www.youtube.com/watch?v=9%377w16cYskV",
    f"https://www.youtube.com/watch/{VIDEO}",
    f"https://www.youtube.com/embed/{VIDEO}",
    f"https://www.youtube.com/live/{VIDEO}/extra",
    f"https://youtu.be/{VIDEO}/extra",
    f"https://www.youtube.com//watch?v={VIDEO}",
    f"https://www.youtube.com/a/../watch?v={VIDEO}",
    "https://www.youtube.com/playlist?list=PL123",
    "https://www.youtube.com/@name/videos",
    "https://www.youtube.com/@name/live/x",
    "https://www.youtube.com/@na.me",
    "https://www.youtube.com/results?search_query=x",
    "https://www.youtube.com/",
    "https://www.youtube.com/" + "a" * 101,
    f"https://www.youtube.com/watch?v={VIDEO}\n",
    f"https://www.youtube.com/watch?v={VIDEO}\r\nHost: evil.test",
    f"https://www.youtube.com/watch?v={VIDEO} ",
    f"https://www.youtube.com/\twatch?v={VIDEO}",
    f"https://www.youtube.com\\@evil.test/watch?v={VIDEO}",
    f"https://www.youtube.com/watch?v={VIDEO}&q=é",
    f"https://www.youtube.com/watch?v={VIDEO}&q=" + "a" * 2048,
    "https://player.twitch.tv/?video=v123",
    "https://www.twitch.tv/directory",
    "https://www.twitch.tv/videos/",
    "https://www.twitch.tv/videos/12a",
    "https://www.twitch.tv/videos/" + "1" * 21,
    "https://www.twitch.tv/some-one",
    "https://www.twitch.tv/" + "a" * 26,
    "https://www.twitch.tv/someone/clips",
    "https://clips.twitch.tv/embed?clip=FaintLight",
    "https://www.twitch.tv/someone/clip/embed",
    "https://clips.twitch.tv/a/b",
    "https://www.twitch.tv/some$/clip/abc",
    "https://kick.com/browse",
    "https://kick.com/abc/videos",
    "https://kick.com/abc/videos/123",
    f"https://kick.com/browse/videos/{UUID}",
    "https://kick.com/abc/clips/123",
    f"https://kick.com/abc/videos/{UUID}/x",
    "https://api.kick.com/abc",
    "https://example.com/abc",
]


def resolve(url):
    return [
        (name, route.kind, canonical)
        for name, access in site_dispatch.public_access_policies().items()
        for route, canonical in filter(None, [access.resolve(url)])
    ]


@pytest.mark.parametrize(("site", "kind", "url", "canonical"), ACCEPTED)
def test_public_urls_resolve_to_one_canonical_url(site, kind, url, canonical):
    assert resolve(url) == [(site, kind, canonical)]
    # The provider registry must send the canonical URL to the same provider.
    matched = [item._NAME for item in get_all_sites() if item.matches(canonical)]
    assert matched[0] == site
    assert resolve(canonical) == [(site, kind, canonical)]


def test_only_live_chat_that_refuses_a_window_says_so():
    refusing = {
        (name, route.kind)
        for name, access in site_dispatch.public_access_policies().items()
        for route in access.routes
        if not route.accepts_window
    }
    assert refusing == {("twitch.tv", "channel"), ("kick.com", "channel")}


@pytest.mark.parametrize("url", REJECTED)
def test_other_urls_are_rejected(url):
    assert resolve(url) == []


def test_each_provider_declares_consistent_live_semantics():
    policies = site_dispatch.public_access_policies()
    assert set(policies) == {"youtube.com", "twitch.tv", "kick.com"}
    for access in policies.values():
        assert access.message_groups
        # A request would take this name as every type.
        assert "all" not in access.message_types
        assert access.broadcasting_statuses <= access.monitor_statuses
        assert "post_live" not in access.monitor_statuses
        assert not access.monitor_statuses & {"past", "completed", "was_live"}
        assert not access.monitor_statuses & access.replay_statuses


def test_replay_statuses_include_every_status_of_a_finished_recording():
    for site in get_all_sites():
        finished = site._COMPLETED_REPLAY_STATUSES
        assert finished <= site._PUBLIC_ACCESS.replay_statuses
    youtube = site_dispatch.public_access_policies()["youtube.com"]
    assert "post_live" in youtube.replay_statuses


def test_loss_fields_name_counters_that_the_provider_records():
    for site in get_all_sites():
        recorded = set(site._MANIFEST_FIELDS.counters)
        assert set(site._PUBLIC_ACCESS.live_loss_fields) <= recorded


def test_providers_without_a_declaration_offer_no_public_access(monkeypatch):
    class Undeclared:
        _NAME = "example.com"

    monkeypatch.setattr(site_dispatch, "get_all_sites", lambda: [Undeclared])
    assert site_dispatch.public_access_policies() == {}
