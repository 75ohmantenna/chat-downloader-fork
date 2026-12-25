# SPDX-License-Identifier: MIT

"""Structural type protocols for the YouTube site layer.

These protocols describe the duck-typed interfaces that YouTube module
helper functions depend on, avoiding circular imports with the concrete
``YouTubeChatDownloader`` class while retaining static type checking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    import requests

    from chat_downloader.models import ChatRequest
    from chat_downloader.sites.models import Chat

    from .extractor import YouTubeChatDownloader

    type UserVideoArgs = dict[
        Literal["channel_id", "user_id", "custom_username", "handle"], str
    ]


class YouTubeDownloaderProto(Protocol):
    """Downloader operations used by YouTube helpers and mixins.

    Video bootstrap checks for optional ``_has_auth_cookies`` separately.
    """

    @property
    def session(self) -> requests.Session: ...

    @property
    def _auto_profile_fallback(self) -> bool: ...

    @property
    def _request_profile(self) -> str | None: ...

    def apply_request_profile(self, profile_name: str) -> bool: ...

    def update_session_headers(self, new_headers: dict[str, str]) -> None: ...

    def replace_session_headers(
        self,
        new_headers: dict[str, str],
        managed_names: Iterable[str],
    ) -> None: ...

    def _session_post(self, url: str, **kwargs: Any) -> Any: ...

    def _session_get(self, url: str, **kwargs: Any) -> Any: ...

    def _parse_video_data(
        self,
        video_id: str,
        params: ChatRequest | None = ...,
        video_type: str = ...,
    ) -> tuple[dict[str, Any], Any, Any, Any]: ...

    def _get_initial_video_info(
        self,
        video_id: str,
        params: ChatRequest | None = ...,
        video_type: str = ...,
    ) -> tuple[dict[str, Any], Any]: ...

    def _get_chat_by_user_args(
        self,
        user_video_args: UserVideoArgs,
        params: ChatRequest | dict[str, Any],
    ) -> Chat: ...

    def get_playlist_items(
        self,
        playlist_url: str,
        params: ChatRequest | dict[str, Any] | None = ...,
    ) -> Iterator[dict[str, Any]]: ...

    def get_user_videos(
        self,
        channel_id: str | None = None,
        user_id: str | None = None,
        custom_username: str | None = None,
        handle: str | None = None,
        video_type: str = "videos",
        params: ChatRequest | dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]: ...

    def get_chat_by_video_id(
        self, video_id: str, params: ChatRequest | dict[str, Any]
    ) -> Chat: ...


if TYPE_CHECKING:
    # ty checks here that the assembled downloader satisfies the protocol.
    _conformance: type[YouTubeDownloaderProto] = YouTubeChatDownloader
