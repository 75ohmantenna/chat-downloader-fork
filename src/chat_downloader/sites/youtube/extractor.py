# SPDX-License-Identifier: MIT

"""Assemble the YouTube downloader from provider-specific mixins."""

from __future__ import annotations

import base64
import re
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import unquote

from chat_downloader.sites.base import BaseChatDownloader
from chat_downloader.utils.json_types import get_str
from chat_downloader.utils.retrieval_policy import active_policy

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
from .public_access import PUBLIC_ACCESS
from .video_initialization import YouTubeVideoInitializationMixin
from .video_metadata import YouTubeVideoMetadataCoreMixin
from .video_status_models import COMPLETED_REPLAY_STATUSES

if TYPE_CHECKING:
    from collections.abc import Mapping

# The Web and mobile replay welcome notice embeds the request time in its ID.
_REPLAY_NOTICE_ID = re.compile(
    rb"\n#\n!REPLAY_VEM\d{4}/\d\d/\d\d-\d\d:\d\d:\d\d\.\d{3}"
)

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
        """Initialize YouTube preferences and consent cookies."""
        super().__init__(**kwargs)
        if active_policy() is None:
            _initialize_pref(self)
            _initialize_consent(self)

    @property
    def _has_auth_cookies(self) -> bool:
        """Check for LOGIN_INFO and a SAPISID variant in scope for YouTube.

        This guides the first bootstrap attempt and the session warning.
        Generating the authorization header only needs a SAPISID variant.
        """
        has_login_info = bool(_get_youtube_cookie_value(self, "LOGIN_INFO"))
        yt_sapisid, yt_1psapisid, yt_3psapisid = _get_sid_cookies(self)
        return has_login_info and bool(yt_sapisid or yt_1psapisid or yt_3psapisid)

    _NAME = "youtube.com"
    _MANIFEST_FIELDS = MANIFEST_FIELDS
    _PUBLIC_ACCESS = PUBLIC_ACCESS

    # Ongoing and post-live states from video_status_helpers._determine_status.
    _LIVE_STATUSES: ClassVar[frozenset[str]] = frozenset({"live", "post_live"})
    _COMPLETED_REPLAY_STATUSES: ClassVar[frozenset[str]] = COMPLETED_REPLAY_STATUSES

    _SITE_DEFAULT_PARAMS: ClassVar[dict[str, Any]] = {
        "format": "youtube",
    }

    def resolve_live_format(self, format_name: str) -> str:
        """Prefer the timestamp-aware live variant for a base format name."""
        return _YOUTUBE_LIVE_FORMAT_OVERRIDES.get(format_name, format_name)

    def get_checkpoint_key(
        self, message: Mapping[str, object]
    ) -> tuple[str, str] | None:
        """Match repeat deliveries of the same opening notice across requests."""
        if (
            message.get("message_type") != "viewer_engagement_message"
            or message.get("action_type") != "add_chat_item"
            or message.get("time_in_seconds") != 0
        ):
            return None
        identity = get_str(message, "message_id")
        text = get_str(message, "message")
        # The 37-byte envelope encodes to 52 characters, or 56 with escaped padding.
        if not text or len(identity) not in {52, 56}:
            return None
        try:
            decoded = base64.b64decode(unquote(identity), altchars=b"-_", validate=True)
        except ValueError:
            return None
        return ("replay_notice", text) if _REPLAY_NOTICE_ID.fullmatch(decoded) else None

    _VALID_URLS: ClassVar[dict[str, str]] = _VALID_URLS
