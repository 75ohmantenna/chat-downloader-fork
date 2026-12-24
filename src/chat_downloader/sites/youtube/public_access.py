# SPDX-License-Identifier: MIT

"""YouTube URLs and live states available to bounded public retrieval."""

from __future__ import annotations

from chat_downloader.sites.public_access import PublicAccess, PublicRoute

from .constants_message import _MESSAGE_GROUPS
from .constants_patterns import _YT_HOME, _YT_RESERVED_USER_PATHS
from .video_status_models import REPLAY_STATUSES

_HOSTS = frozenset({"www.youtube.com", "youtube.com", "m.youtube.com"})
_VIDEO_ID = r"[0-9A-Za-z_-]{11}"
_WATCH_URL = _YT_HOME + "/watch?v={id}"
_CHANNEL_PATH = (
    rf"/(?!(?:{'|'.join(_YT_RESERVED_USER_PATHS)})(?:/|$))"
    r"(?P<type>channel/|c/|user/|@)?(?P<id>[A-Za-z0-9_-]{1,100})"
)

PUBLIC_ACCESS = PublicAccess(
    routes=(
        PublicRoute(
            "video", _HOSTS, r"/watch", _WATCH_URL, query="v", query_value=_VIDEO_ID
        ),
        PublicRoute(
            "video", _HOSTS, rf"/(?:live|shorts)/(?P<id>{_VIDEO_ID})/?", _WATCH_URL
        ),
        PublicRoute(
            "video", frozenset({"youtu.be"}), rf"/(?P<id>{_VIDEO_ID})/?", _WATCH_URL
        ),
        PublicRoute(
            "clip",
            _HOSTS,
            r"/clip/(?P<id>[A-Za-z0-9_-]{1,128})/?",
            _YT_HOME + "/clip/{id}",
        ),
        PublicRoute(
            "channel", _HOSTS, _CHANNEL_PATH + r"/live/?", _YT_HOME + "/{type}{id}/live"
        ),
        PublicRoute("channel", _HOSTS, _CHANNEL_PATH + r"/?", _YT_HOME + "/{type}{id}"),
    ),
    message_groups=_MESSAGE_GROUPS,
    broadcasting_statuses=frozenset({"live"}),
    monitor_statuses=frozenset({"live", "upcoming"}),
    replay_statuses=REPLAY_STATUSES,
)
