# SPDX-License-Identifier: MIT

"""Route Kick live, VOD replay, and bounded clip URLs to their service modules.

Supports ``kick.com/{username}``, ``kick.com/{username}/videos/{uuid}``, and
``kick.com/{username}/clips/{clip_id}``; URL matching and the public API live here.
"""

from __future__ import annotations

from dataclasses import fields
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import unquote

from chat_downloader.debugging import log
from chat_downloader.models import (
    ChatRequest,
    DownloaderConfig,
    coerce_chat_request,
    get_field_default,
)
from chat_downloader.sites._message_dedup import _ConsoleState
from chat_downloader.sites.base import (
    BaseChatDownloader,
    warn_unconfigured_chat_options,
)
from chat_downloader.sites.session import get_scoped_cookie
from chat_downloader.utils.json_types import get_dict, get_int, get_list, get_str

from .api_client import KickApiClient
from .clip_service import get_clip_chat as build_clip_chat
from .constants import VALID_URLS
from .errors import KickCountryBlocked, KickError, KickVideoNotFound
from .live_counters import MANIFEST_FIELDS
from .live_service import get_chat_by_channel as build_channel_chat
from .public_access import PUBLIC_ACCESS
from .replay_service import get_vod_chat as build_vod_chat

if TYPE_CHECKING:
    import re
    from collections.abc import Mapping

    from chat_downloader.sites.models import Chat

__all__ = ["KickChatDownloader", "KickCountryBlocked", "KickError"]


class KickChatDownloader(BaseChatDownloader):
    """Download unauthenticated Kick live, VOD, or clip chat (URLs above)."""

    _NAME = "kick.com"
    _PUBLIC_ACCESS = PUBLIC_ACCESS
    _MANIFEST_FIELDS = MANIFEST_FIELDS
    _REORDER_INITIAL_PREROLL = False

    _SITE_DEFAULT_PARAMS: ClassVar[dict[str, str]] = {
        "format": "kick",
    }

    _VALID_URLS: ClassVar[dict[str, str]] = VALID_URLS

    def get_console_state(self, message: Mapping[str, object]) -> _ConsoleState | None:
        """Compact identical prediction updates while preserving lifecycle events."""
        message_type = message.get("message_type")
        if message_type not in ("prediction_created", "prediction_updated"):
            return None
        prediction = get_dict(
            get_dict(get_dict(message, "metadata"), "data"), "prediction"
        )
        identifier = get_str(prediction, "id")
        if not identifier.strip():
            return None
        outcomes = get_list(prediction, "outcomes")
        complete = bool(
            get_str(prediction, "title").strip()
            and get_str(prediction, "state").strip()
            and outcomes
            and all(
                isinstance(outcome, dict)
                and get_str(outcome, "title").strip()
                and get_int(outcome, "vote_count", -1) >= 0
                for outcome in outcomes
            )
        )
        return _ConsoleState(
            f"prediction:{identifier}",
            prediction,
            always_display=message_type == "prediction_created" or not complete,
        )

    def __init__(self, **kwargs: object) -> None:
        """Initialize base HTTP state and an isolated Kick API session."""
        super().__init__(**kwargs)
        ignored = [
            f"--{item.name}"
            for item in fields(DownloaderConfig)
            if item.name
            in {"request_profile", "auto_profile_fallback", "twitch_client_id"}
            and kwargs.get(item.name, get_field_default(item))
            != get_field_default(item)
        ]
        if ignored:
            log(
                "warning", f"Ignoring {', '.join(ignored)}: not applicable to kick.com."
            )
        proxies = dict(self.session.proxies) if self.session.proxies else None
        configured_headers = kwargs.get("headers")
        extra_headers = (
            dict(configured_headers) if isinstance(configured_headers, dict) else None
        )
        self._kick_api_client: KickApiClient | None = None
        try:
            self._kick_api_client = KickApiClient(
                proxy=proxies,
                extra_headers=extra_headers,
                timeout=self._http_timeout,
                trust_env=self.session.trust_env,
                bearer_token_provider=self._get_kick_bearer_token,
            )
        except BaseException:
            super().close()
            raise

    def _get_kick_bearer_token(self) -> str | None:
        """Return a safe, current bearer token from Kick's session cookie."""
        cookie = get_scoped_cookie(
            self.session.cookies,
            "session_token",
            "https://kick.com/",
            frozenset({"kick.com"}),
        )
        if cookie is None or cookie.path != "/" or not cookie.value:
            return None
        return unquote(cookie.value)

    @property
    def _kick_client(self) -> KickApiClient:
        """Return the owned client while the downloader is open."""
        if self._kick_api_client is None:
            msg = "Kick downloader is closed."
            raise RuntimeError(msg)
        return self._kick_api_client

    def close(self) -> None:
        """Close the dedicated Kick API session and base HTTP session."""
        kick_client = getattr(self, "_kick_api_client", None)
        self._kick_api_client = None
        try:
            if kick_client is not None:
                kick_client.close()
        finally:
            super().close()

    def _get_chat_by_channel(
        self,
        match: re.Match[str],
        params: ChatRequest | dict[str, Any],
    ) -> Chat:
        """Stream live chat for the channel username in match group ``id``."""
        return self.get_chat_by_channel(match.group("id"), params)

    def _get_chat_by_video(
        self,
        match: re.Match[str],
        params: ChatRequest | dict[str, Any],
    ) -> Chat:
        """Replay VOD chat for match groups ``id`` (username) and ``video_id``."""
        return self.get_chat_by_video(
            match.group("id"), match.group("video_id"), params
        )

    def _get_chat_by_clip(
        self,
        match: re.Match[str],
        params: ChatRequest | dict[str, Any],
    ) -> Chat:
        """Route a clip URL match to the bounded replay builder."""
        return self.get_chat_by_clip(
            match.group("id"),
            match.group("clip_id"),
            params,
        )

    def _warn_ignored_request_options(self, request: ChatRequest) -> None:
        """Warn about nondefault foreign options without logging their values."""
        ignored = [
            f"--{item.name}"
            for item in fields(ChatRequest)
            if item.metadata.get("cli", {}).get("group") in {"youtube", "twitch"}
            and getattr(request, item.name) != get_field_default(item)
        ]
        if ignored:
            log(
                "warning", f"Ignoring {', '.join(ignored)}: not applicable to kick.com."
            )

    def get_chat_by_channel(
        self,
        username: str,
        params: ChatRequest | dict[str, Any],
    ) -> Chat:
        r"""Stream live chat for a Kick username/slug (e.g. ``"xqc"``).

        Raises:
            UserNotFound: If the channel does not exist.
            CaptchaChallengeRequired: If Kick returns a challenge page.
            KickCountryBlocked: If Kick blocks the request's country or region.
            KickError: If required channel metadata is incomplete.
        """
        request = coerce_chat_request(params)
        self._warn_ignored_request_options(request)
        warn_unconfigured_chat_options(request)
        return build_channel_chat(self, username, request)

    def get_chat_by_video(
        self,
        username: str,
        video_id: str,
        params: ChatRequest | dict[str, Any],
    ) -> Chat:
        r"""Replay historical chat for a channel username/slug and VOD UUID.

        Raises:
            KickCountryBlocked: If Kick blocks the request's country or region.
            KickVideoNotFound: If neither metadata endpoint finds the video.
            KickError: If required metadata is incomplete.
        """
        request = coerce_chat_request(params)
        self._warn_ignored_request_options(request)
        warn_unconfigured_chat_options(request, supports_message_limit=True)
        try:
            return build_vod_chat(
                username,
                video_id,
                request,
                api_client=self._kick_client,
            )
        except KickVideoNotFound as error:
            msg = (
                f"{error}. If the recording is still listed, copy its current "
                "link from the channel's Videos page."
            )
            raise KickVideoNotFound(msg) from error

    def get_chat_by_clip(
        self,
        username: str,
        clip_id: str,
        params: ChatRequest | dict[str, Any],
    ) -> Chat:
        """Get chat replay for a Kick clip.

        ``start_time`` and ``end_time`` remain relative to the clip. Both web
        and mobile metadata can locate it within a source VOD. The mobile
        path can also use a validated clip timestamp without a usable VOD.

        Raises:
            KickCountryBlocked: If Kick blocks the request's country or region.
            KickError: If validated web and mobile metadata cannot establish
                a replay interval.
        """
        request = coerce_chat_request(params)
        self._warn_ignored_request_options(request)
        warn_unconfigured_chat_options(request, supports_message_limit=True)
        return build_clip_chat(
            username,
            clip_id,
            request,
            api_client=self._kick_client,
        )
