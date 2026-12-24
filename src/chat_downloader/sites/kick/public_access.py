# SPDX-License-Identifier: MIT

"""Kick URLs and live states available to bounded public retrieval."""

from __future__ import annotations

from chat_downloader.sites.public_access import PublicAccess, PublicRoute

from .constants import (
    _CLIP_ID_PATTERN,
    _VIDEO_ID_PATTERN,
    MESSAGE_GROUPS,
    RESERVED_PATHS,
)

_HOSTS = frozenset({"kick.com", "www.kick.com"})
_NOT_RESERVED = rf"(?!(?:{'|'.join(RESERVED_PATHS)})(?:/|$))"
_USER = _NOT_RESERVED + r"(?P<user>[A-Za-z0-9_-]{1,100})"
_HOME = "https://kick.com/{user}"

PUBLIC_ACCESS = PublicAccess(
    routes=(
        PublicRoute(
            "video",
            _HOSTS,
            rf"/{_USER}/videos/(?P<id>{_VIDEO_ID_PATTERN})/?",
            _HOME + "/videos/{id}",
        ),
        PublicRoute(
            "clip",
            _HOSTS,
            rf"/{_USER}/clips/(?P<id>{_CLIP_ID_PATTERN})/?",
            _HOME + "/clips/{id}",
        ),
        PublicRoute("channel", _HOSTS, rf"/{_USER}/?", _HOME, accepts_window=False),
    ),
    message_groups=MESSAGE_GROUPS,
    broadcasting_statuses=frozenset({"live"}),
    # An offline channel's chatroom stays open.
    monitor_statuses=frozenset({"live", "idle"}),
    replay_statuses=frozenset({"completed"}),
    live_loss_fields=(
        "malformed_event_count",
        "invalid_websocket_frame_count",
        "history_recovery_failure_count",
        "reconnect_backfill_truncated_count",
    ),
)
