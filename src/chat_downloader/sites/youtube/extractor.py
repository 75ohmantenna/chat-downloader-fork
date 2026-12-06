# SPDX-License-Identifier: MIT

"""Assemble the YouTube downloader from provider-specific mixins."""

from __future__ import annotations

from typing import Any, ClassVar

from chat_downloader.sites.base import BaseChatDownloader

from .capture_inspection import MANIFEST_FIELDS
from .chat_streams import YouTubeChatStreamsMixin
from .chat_users_retrieval import YouTubeChatUsersRetrievalMixin
from .chat_users_router import YouTubeChatUsersRouterMixin
from .client_auth import (
    _get_sid_cookies,
    _get_youtube_cookie_value,
    _initialize_consent,
    _initialize_pref,
)
from .constants_patterns import _VALID_URLS
from .discovery import YouTubeDiscoveryMixin
from .discovery_playlists import YouTubePlaylistDiscoveryMixin
from .video_initialization import YouTubeVideoInitializationMixin
from .video_metadata import YouTubeVideoMetadataCoreMixin
from .video_status_models import COMPLETED_REPLAY_STATUSES

# Live-stream format overrides: when a live YouTube broadcast is requested with
# a base format name, prefer the current live preset. Older resolved names
# remain available to reproduce the text of earlier captures.
_YOUTUBE_LIVE_FORMAT_OVERRIDES: dict[str, str] = {
    "default": "youtube_live_default_v2",
    "youtube": "youtube_live_default_v2",
    "24_hour": "youtube_live_24_hour_v2",
    "12_hour": "youtube_live_12_hour_v2",
}


class YouTubeChatDownloader(
    YouTubeDiscoveryMixin,
    YouTubePlaylistDiscoveryMixin,
    YouTubeVideoMetadataCoreMixin,
    YouTubeVideoInitializationMixin,
    YouTubeChatStreamsMixin,
    YouTubeChatUsersRouterMixin,
    YouTubeChatUsersRetrievalMixin,
    BaseChatDownloader,
):
    """Main class for downloading YouTube chat messages."""

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the YouTube session cookies required by chat pages."""
        super().__init__(**kwargs)
        _initialize_pref(self)
        _initialize_consent(self)

    @property
    def _has_auth_cookies(self) -> bool:
        """Return whether the required YouTube authentication cookies exist.

        YouTube authentication requires LOGIN_INFO cookie plus at least one
        SAPISID variant (SAPISID, __Secure-1PAPISID, or __Secure-3PAPISID).
        """
        has_login_info = bool(_get_youtube_cookie_value(self, "LOGIN_INFO"))
        yt_sapisid, yt_1psapisid, yt_3psapisid = _get_sid_cookies(self)
        return has_login_info and bool(yt_sapisid or yt_1psapisid or yt_3psapisid)

    _NAME = "youtube.com"
    _MANIFEST_FIELDS = MANIFEST_FIELDS

    # Ongoing/recently-ended broadcast statuses (see playability classification).
    _LIVE_STATUSES: ClassVar[frozenset[str]] = frozenset({"live", "post_live"})
    _COMPLETED_REPLAY_STATUSES: ClassVar[frozenset[str]] = COMPLETED_REPLAY_STATUSES

    _SITE_DEFAULT_PARAMS: ClassVar[dict[str, Any]] = {
        "format": "youtube",
    }

    def resolve_live_format(self, format_name: str) -> str:
        """Prefer the timestamp-aware live variant for a base format name."""
        return _YOUTUBE_LIVE_FORMAT_OVERRIDES.get(format_name, format_name)

    _VALID_URLS: ClassVar[dict[str, str]] = _VALID_URLS
