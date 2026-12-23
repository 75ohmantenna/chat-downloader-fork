# SPDX-License-Identifier: MIT

"""Context and header helpers for YouTube requests."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from chat_downloader.request_profiles import (
    get_request_profile_innertube_client_id,
    get_request_profile_innertube_context,
)
from chat_downloader.utils.dict_utils import multi_get
from chat_downloader.utils.json_types import get_dict, get_str

if TYPE_CHECKING:
    from chat_downloader.sites.base import BaseChatDownloader
    from chat_downloader.utils.json_types import JSONDict

    from ._protocols import YouTubeDownloaderProto

from .client_auth import _generate_sapisidhash_header, _parse_data_sync_id
from .constants_patterns import _YT_HOME

_MANAGED_API_HEADER_NAMES = frozenset(
    {
        "authorization",
        "origin",
        "x-goog-authuser",
        "x-goog-pageid",
        "x-origin",
        "x-youtube-bootstrap-logged-in",
        "x-youtube-client-name",
        "x-youtube-client-version",
        "x-youtube-identity-token",
    }
)


def _extract_account_syncid(ytcfg: JSONDict) -> str | None:
    """Extract account sync ID from YouTube config."""
    explicit_delegated_session_id = get_str(ytcfg, "DELEGATED_SESSION_ID")
    if explicit_delegated_session_id:
        return explicit_delegated_session_id
    datasync_id = get_str(ytcfg, "DATASYNC_ID")
    if datasync_id:
        delegated_session_id, _ = _parse_data_sync_id(datasync_id)
        if delegated_session_id:
            return delegated_session_id
    return None


def _extract_visitor_data(ytcfg: JSONDict) -> str:
    """Prefer the active context token, then config and response fallbacks."""
    return (
        get_str(get_dict(get_dict(ytcfg, "INNERTUBE_CONTEXT"), "client"), "visitorData")
        or get_str(ytcfg, "VISITOR_DATA")
        or get_str(get_dict(ytcfg, "responseContext"), "visitorData")
    )


def _auth_headers(
    ytcfg: JSONDict, session: BaseChatDownloader | YouTubeDownloaderProto
) -> dict[str, str]:
    """Build the two headers that follow the current cookie selection."""
    auth = _generate_sapisidhash_header(session, _YT_HOME, ytcfg)
    return {"authorization": auth, "x-origin": _YT_HOME} if auth else {}


def _generate_headers(
    ytcfg: JSONDict, session: BaseChatDownloader | YouTubeDownloaderProto
) -> dict[str, str]:
    """Generate headers for YouTube API requests."""
    headers = {"origin": _YT_HOME}

    client_name = ytcfg.get("INNERTUBE_CONTEXT_CLIENT_NAME")
    if isinstance(client_name, (str, int)) and not isinstance(client_name, bool):
        headers["x-youtube-client-name"] = str(client_name)

    client_version = get_str(ytcfg, "INNERTUBE_CLIENT_VERSION")
    if client_version:
        headers["x-youtube-client-version"] = client_version

    account_syncid = _extract_account_syncid(ytcfg)
    if account_syncid:
        headers["x-goog-pageid"] = account_syncid

    session_index = ytcfg.get("SESSION_INDEX")
    if account_syncid or session_index is not None:
        headers["x-goog-authuser"] = str(session_index or 0)

    visitor_data = _extract_visitor_data(ytcfg)
    if visitor_data:
        headers["x-goog-visitor-id"] = visitor_data

    user_agent = multi_get(ytcfg, "INNERTUBE_CONTEXT", "client", "userAgent")
    if user_agent:
        headers["user-agent"] = str(user_agent)

    if ytcfg.get("LOGGED_IN"):
        headers["x-youtube-bootstrap-logged-in"] = "true"

    headers.update(_auth_headers(ytcfg, session))
    return headers


def _profile_client(profile_name: object) -> JSONDict | None:
    """Return a detached client preset, if the profile has one."""
    if profile_name is None:
        return None
    client = get_request_profile_innertube_context(profile_name).get("client")
    return client if isinstance(client, dict) else None


def _update_client(context: JSONDict, fields: JSONDict) -> None:
    """Merge fields into an owned context and give the fixed locale priority."""
    client = get_dict(context, "client")
    client.update(fields)
    client.update({"hl": "en", "timeZone": "UTC", "utcOffsetMinutes": 0})
    context["client"] = client


def _get_innertube_context(ytcfg: JSONDict, profile_name: object = None) -> JSONDict:
    """Return a normalized InnerTube context for the active request."""
    context = copy.deepcopy(ytcfg.get("INNERTUBE_CONTEXT") or {})
    if isinstance(context, dict):
        visitor_data = _extract_visitor_data(ytcfg)
        _update_client(context, {"visitorData": visitor_data} if visitor_data else {})
    else:
        context = {}

    profile_client = _profile_client(profile_name)
    if profile_client is not None:
        _update_client(context, profile_client)
    return context


def apply_request_profile_to_innertube_context(
    context: JSONDict,
    profile_name: object,
) -> JSONDict:
    """Apply the profile's client preset to a deep copy of the context.

    Return the original context if the profile has no client preset.
    """
    profile_client = _profile_client(profile_name)
    if profile_client is None:
        return context

    updated_context = copy.deepcopy(context)
    _update_client(updated_context, profile_client)
    return updated_context


def apply_request_profile_to_ytcfg(
    ytcfg: JSONDict,
    profile_name: object,
) -> JSONDict:
    """Return ytcfg with matching profile context and API header metadata."""
    profile_client = _profile_client(profile_name)
    client_id = get_request_profile_innertube_client_id(profile_name)
    updated_ytcfg = copy.deepcopy(ytcfg)
    if profile_client is None or client_id is None:
        return updated_ytcfg

    updated_context = _get_innertube_context(updated_ytcfg)
    _update_client(updated_context, profile_client)
    updated_ytcfg["INNERTUBE_CONTEXT"] = updated_context
    updated_ytcfg["INNERTUBE_CONTEXT_CLIENT_NAME"] = client_id
    client_version = profile_client.get("clientVersion")
    if isinstance(client_version, str):
        updated_ytcfg["INNERTUBE_CLIENT_VERSION"] = client_version
    return updated_ytcfg
