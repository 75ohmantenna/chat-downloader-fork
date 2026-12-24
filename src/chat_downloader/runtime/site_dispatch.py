# SPDX-License-Identifier: MIT

"""Deep URL-to-configured-chat dispatch module."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import urlparse

from chat_downloader.debugging import log
from chat_downloader.errors import (
    ChatGeneratorError,
    InvalidURL,
    SiteNotSupported,
    URLNotProvided,
)
from chat_downloader.output.continuous_write import validate_output_extension
from chat_downloader.redaction import preflight_debug_samples, sanitize_for_log
from chat_downloader.sites import get_all_sites
from chat_downloader.sites.base import (
    CaptureDiagnostics,
    handled_chat_request,
    request_diagnostics_scope,
)
from chat_downloader.utils.filename_utils import requested_output_names

from .chat_pipeline import configure_chat

if TYPE_CHECKING:
    import re
    from collections.abc import Mapping

    from chat_downloader.models import ChatRequest
    from chat_downloader.sites.base import BaseChatDownloader
    from chat_downloader.sites.models import Chat
    from chat_downloader.sites.public_access import PublicAccess


def public_access_policies() -> dict[str, PublicAccess]:
    """Return the public routes and live semantics each provider declares."""
    policies: dict[str, PublicAccess] = {}
    for site in get_all_sites():
        access = getattr(site, "_PUBLIC_ACCESS", None)
        if site._NAME is not None and access is not None:
            policies[site._NAME] = access
    return policies


def select_manifest_diagnostics(state: Mapping[str, object]) -> dict[str, object]:
    """Apply registered provider schemas even when capture setup returned no chat."""
    return {
        key: value
        for site in get_all_sites()
        for key, value in site._MANIFEST_FIELDS.select(state).items()
    }


class _SiteSessionOwner(Protocol):
    """Narrow seam required to acquire a provider session."""

    _request_diagnostics: dict[str, object]

    def create_session(
        self,
        chat_downloader_class: type[BaseChatDownloader],
        *,
        overwrite: bool = ...,
    ) -> BaseChatDownloader: ...


def _chat_debug_snapshot(chat: Chat) -> dict[str, Any]:
    """Apply ``sanitize_for_log`` to selected chat metadata and optional counts."""
    snapshot: dict[str, Any] = {
        "title": chat.title,
        "duration": chat.duration,
        "status": chat.status,
        "video_type": chat.video_type,
        "start_time": chat.start_time,
        "id": chat.id,
        "site_name": getattr(getattr(chat, "site", None), "_NAME", None),
    }
    output_dispatcher = getattr(chat, "_output_dispatcher", None)
    if output_dispatcher is not None:
        snapshot["writer_count"] = len(getattr(output_dispatcher, "writers", ()))
        snapshot["callback_count"] = len(getattr(output_dispatcher, "callbacks", ()))
    return cast("dict[str, Any]", sanitize_for_log(snapshot))


def _execute_chat_generator(
    site_object: BaseChatDownloader,
    generator_method_name: str,
    match: re.Match[str],
    request: ChatRequest,
    site_name: str,
) -> Chat:
    chat_generator = getattr(site_object, generator_method_name, None)
    if not chat_generator:
        msg = f"{generator_method_name} has not been implemented in {site_name}."
        raise NotImplementedError(msg)
    with handled_chat_request(request):
        chat: Chat | None = chat_generator(match, request)
    log(
        "debug",
        f'Match found: "{match}". Running "{generator_method_name}" '
        f'function in "{site_name}".',
    )
    if chat is None:
        msg = f'No valid generator found in {site_name} for URL "{request.url}"'
        raise ChatGeneratorError(msg)
    return chat


def _create_chat_for_site(
    owner: _SiteSessionOwner,
    setup: dict[str, object],
    site: type[BaseChatDownloader],
    match_info: tuple[str, re.Match[str]],
    request: ChatRequest,
) -> Chat:
    generator_method_name, match = match_info
    preflight_debug_samples()
    site_object = owner.create_session(site)
    resolved_request = request.resolved_for_site(site_object)
    log("info", f"Site: {site_object._NAME}")
    log(
        "debug",
        f"Program parameters: {sanitize_for_log(resolved_request.as_dict())}",
    )
    with request_diagnostics_scope(
        site_object, resolved_request, CaptureDiagnostics(setup), handoff=True
    ):
        chat = _execute_chat_generator(
            site_object,
            generator_method_name,
            match,
            resolved_request,
            site.__name__,
        )
    chat._owns_capture_diagnostics = True
    try:
        configure_chat(chat, resolved_request, site_object)
        log("debug", f"Chat information: {_chat_debug_snapshot(chat)}")
        log("info", f'Retrieving chat for "{chat.title}".')
    except BaseException:
        try:
            chat.close()
        except Exception as error:  # noqa: BLE001 — preserve the setup failure
            log("debug", f"Error closing partially configured chat: {error}")
        raise
    return chat


def dispatch_chat(owner: _SiteSessionOwner, request: ChatRequest) -> Chat:
    """Resolve one request into a fully configured provider chat."""
    setup: dict[str, object] = {}
    owner._request_diagnostics = setup
    if not request.url:
        msg = "No URL provided."
        raise URLNotProvided(msg)
    # Match writer setup even when a list subclass is false with entries.
    if names := requested_output_names(request.output):
        for name in names:
            validate_output_extension(name)

    effective_request = request
    parsed = urlparse(request.url)
    if request.url.startswith("//"):
        effective_request = request.with_updates(url="https:" + request.url)
    elif not parsed.scheme:
        effective_request = request.with_updates(url="https://" + request.url)

    for site in get_all_sites():
        match_info = site.matches(effective_request.url)
        if match_info:
            return _create_chat_for_site(
                owner, setup, site, match_info, effective_request
            )

    parsed = urlparse(effective_request.url)
    if parsed.netloc:
        msg = f"Site not supported: {parsed.netloc}"
        raise SiteNotSupported(msg)
    msg = f'Invalid URL: "{effective_request.url}"'
    raise InvalidURL(msg)
