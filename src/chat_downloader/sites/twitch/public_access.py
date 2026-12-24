# SPDX-License-Identifier: MIT

"""Twitch URLs and live states available to bounded public retrieval."""

from __future__ import annotations

from chat_downloader.sites.public_access import PublicAccess, PublicRoute

from .constants import _RESERVED_CHANNEL_PATHS, MESSAGE_GROUPS

_HOSTS = frozenset({"www.twitch.tv", "twitch.tv", "m.twitch.tv"})
_LOGIN = r"[A-Za-z0-9_]{1,25}"
_VIDEO_URL = "https://www.twitch.tv/videos/{id}"
_CLIP_ID = r"(?!embed/?$)(?P<id>[A-Za-z0-9_-]{1,200})"
_CLIP_URL = "https://clips.twitch.tv/{id}"

PUBLIC_ACCESS = PublicAccess(
    routes=(
        PublicRoute("video", _HOSTS, r"/videos/(?P<id>[0-9]{1,20})/?", _VIDEO_URL),
        PublicRoute(
            "video",
            _HOSTS,
            rf"/{_LOGIN}/v(?:ideo)?/(?P<id>[0-9]{{1,20}})/?",
            _VIDEO_URL,
        ),
        PublicRoute("clip", _HOSTS, rf"/{_LOGIN}/clip/{_CLIP_ID}/?", _CLIP_URL),
        PublicRoute(
            "clip",
            frozenset({"clips.twitch.tv"}),
            rf"/{_CLIP_ID}/?",
            _CLIP_URL,
        ),
        PublicRoute(
            "channel",
            _HOSTS,
            rf"/(?!(?:{'|'.join(_RESERVED_CHANNEL_PATHS)})/?$)(?P<id>{_LOGIN})/?",
            "https://www.twitch.tv/{id}",
            accepts_window=False,
        ),
    ),
    message_groups=MESSAGE_GROUPS,
    broadcasting_statuses=frozenset({"live"}),
    monitor_statuses=frozenset({"live", "upcoming"}),
    replay_statuses=frozenset({"past"}),
    # Twitch offers no history for the time between two connections.
    live_loss_fields=("reconnect_count",),
)
