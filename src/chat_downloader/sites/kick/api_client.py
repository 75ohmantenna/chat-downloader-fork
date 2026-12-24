# SPDX-License-Identifier: MIT

"""Owned Kick JSON client with optional main-origin cookie authentication."""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from json import JSONDecodeError
from time import monotonic
from typing import TYPE_CHECKING, Literal, NoReturn, cast

from chat_downloader.debugging import logger
from chat_downloader.errors import CaptchaChallengeRequired, UserNotFound
from chat_downloader.redaction import is_sensitive_header
from chat_downloader.utils.json_types import (
    JSONAny,
    JSONDict,
    JSONList,
    get_dict,
    get_list,
    get_str,
)
from chat_downloader.utils.retrieval_policy import charge
from chat_downloader.utils.retry_utils import parse_retry_after

from .constants import (
    CHANNEL_API_TEMPLATE,
    CHANNEL_MESSAGES_API,
    CLIP_API_TEMPLATE,
    CLOUDFLARE_MARKERS,
    MESSAGES_API_TEMPLATE,
    MOBILE_CLIP_API_TEMPLATE,
    VIDEO_API_TEMPLATE,
    is_numeric_id,
    is_video_id,
)
from .errors import (
    KickCountryBlocked,
    KickError,
    KickForwardHistoryRejected,
    KickServerError,
    KickVideoNotFound,
    KickVideoRestricted,
)
from .http_response import BodyFailure, fetch_bounded_response
from .http_session import _KickSession, create_kick_session

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

_DEFAULT_TIMEOUT = (10.0, 30.0)
_KICK_COUNTRY_BLOCKED_STATUS = 423
_ResourceKind = Literal["channel", "video", "clip", "messages", "realtime"]


def _is_safe_bearer_token(token: object) -> bool:
    """Return whether ``token`` is non-empty visible ASCII without spaces."""
    return (
        isinstance(token, str)
        and bool(token)
        and all(0x21 <= ord(character) <= 0x7E for character in token)
    )


@dataclass(frozen=True, slots=True)
class PreloadedChatState:
    """Recent messages and the current pin returned by Kick's history API."""

    messages: JSONList
    pinned_message: JSONDict | None
    malformed_messages: bool = False
    malformed_pin: bool = False


class KickApiClient:
    """Own origin-scoped sessions and one response policy for Kick endpoints."""

    def __init__(
        self,
        *,
        proxy: dict[str, str] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: tuple[float, float] = _DEFAULT_TIMEOUT,
        trust_env: bool = True,
        bearer_token_provider: Callable[[], str | None] | None = None,
        session: _KickSession | None = None,
        mobile_session: _KickSession | None = None,
        web_session: _KickSession | None = None,
    ) -> None:
        """Create a client with origin-scoped supplied or new sessions."""
        self._session = session or create_kick_session(
            proxy=dict(proxy) if proxy else None,
            extra_headers=dict(extra_headers) if extra_headers else None,
            trust_env=trust_env,
        )
        self._alternate_sessions = {"mobile": mobile_session, "web": web_session}
        self.diagnostics: dict[str, object] = {"http_requests": 0, "http_seconds": 0.0}
        self._status_counts: dict[str, int] = {}
        self.diagnostics["http_status_counts"] = self._status_counts
        self._mobile_proxy = dict(proxy) if proxy else None
        self._mobile_extra_headers = {
            name: value
            for name, value in (extra_headers or {}).items()
            if not is_sensitive_header(name, value)
        } or None
        self._mobile_trust_env = trust_env
        self._mobile_header_overrides = {
            name: None
            for name, value in (extra_headers or {}).items()
            if is_sensitive_header(name, value)
        }
        self._timeout = tuple(timeout)
        self._bearer_token_provider = bearer_token_provider
        self._has_explicit_authorization = any(
            name.casefold() == "authorization" for name in extra_headers or ()
        )
        self._closed = False

    def fetch_channel(self, username: str) -> JSONDict:
        """Fetch channel metadata by username."""
        return self._request_object(
            CHANNEL_API_TEMPLATE.format(username=username),
            context=username,
            resource="channel",
        )

    def fetch_preloaded_chat_state(
        self,
        channel_id: str,
        username: str,
    ) -> PreloadedChatState:
        """Keep message objects and an optional nonempty pin from the preload."""
        payload = self._request_object(
            MESSAGES_API_TEMPLATE.format(channel_id=channel_id),
            context=username,
            resource="messages",
        )
        data = get_dict(payload, "data")
        # A container of another type could have held messages or a pin.
        unusable = not isinstance(payload.get("data"), dict | None)
        container = data.get("messages")
        messages = get_list(data, "messages")
        objects: JSONList = [item for item in messages if isinstance(item, dict)]
        pin = data.get("pinned_message")
        return PreloadedChatState(
            messages=objects,
            pinned_message=get_dict(data, "pinned_message") or None,
            malformed_messages=unusable
            or not isinstance(container, list | None)
            or len(objects) < len(messages),
            malformed_pin=unusable or not isinstance(pin, dict | None),
        )

    def fetch_video_metadata(self, video_id: str) -> JSONDict:
        """Fetch VOD metadata by UUID."""
        return self._request_object(
            VIDEO_API_TEMPLATE.format(video_id=video_id),
            context=video_id,
            resource="video",
        )

    def fetch_web_video_metadata(self, channel_id: str, video_id: str) -> JSONDict:
        """Fetch current website VOD metadata on its isolated origin."""
        if not is_numeric_id(channel_id) or not is_video_id(video_id):
            msg = "Invalid Kick web video endpoint identity."
            raise ValueError(msg)
        return self._request_object(
            f"https://web.kick.com/api/v1/channels/{channel_id}/videos/{video_id}",
            context=video_id,
            resource="video",
            web=True,
        )

    def fetch_clip_metadata(self, clip_id: str) -> JSONDict:
        """Fetch clip metadata by provider clip ID."""
        return self._request_object(
            CLIP_API_TEMPLATE.format(clip_id=clip_id),
            context=clip_id,
            resource="clip",
        )

    def fetch_mobile_clip_metadata(self, clip_id: str) -> JSONDict:
        """Fetch the anonymous mobile clip-metadata fallback."""
        return self._request_object(
            MOBILE_CLIP_API_TEMPLATE.format(clip_id=clip_id),
            context=clip_id,
            resource="clip",
            mobile=True,
        )

    def fetch_message_page(
        self,
        channel_id: str,
        *,
        cursor: str | None = None,
        start_time: str | None = None,
    ) -> JSONDict:
        """Fetch one message-history page in one pagination direction."""
        if cursor and start_time:
            msg = "Kick message history accepts either cursor or start_time."
            raise ValueError(msg)
        params = None
        if cursor:
            params = {"cursor": cursor}
        elif start_time:
            params = {"start_time": start_time}
        return self._request_object(
            CHANNEL_MESSAGES_API.format(channel_id=channel_id),
            context=channel_id,
            resource="messages",
            params=params,
            forward_history=bool(start_time),
        )

    def _request_object(
        self,
        url: str,
        *,
        context: str,
        resource: _ResourceKind,
        params: dict[str, str] | None = None,
        forward_history: bool = False,
        mobile: bool = False,
        web: bool = False,
    ) -> JSONDict:
        """GET one endpoint and require a JSON-object response."""
        session = self._require_open_session(mobile=mobile, web=web)
        request_kwargs: dict[str, object] = {
            "params": params,
            "timeout": self._timeout,
            "allow_redirects": False,
        }
        if (mobile or web) and self._mobile_header_overrides:
            request_kwargs["headers"] = dict(self._mobile_header_overrides)
        elif not (mobile or web) and not self._has_explicit_authorization:
            token_provider = self._bearer_token_provider
            token = token_provider() if token_provider is not None else None
            if _is_safe_bearer_token(token):
                request_kwargs["headers"] = {"Authorization": f"Bearer {token}"}
        started = monotonic()
        self.diagnostics["http_requests"] = (
            cast("int", self.diagnostics["http_requests"]) + 1
        )
        status_key = "transport_error"
        try:
            response, body_error = fetch_bounded_response(
                session, "GET", url, request_kwargs, history=resource == "messages"
            )
            status_key = str(response.status_code)
        finally:
            self._status_counts[status_key] = self._status_counts.get(status_key, 0) + 1
            self.diagnostics["http_seconds"] = (
                cast("float", self.diagnostics["http_seconds"]) + monotonic() - started
            )
            logger.debug(
                "Kick HTTP resource=%s origin=%s status=%s elapsed=%.3fs",
                resource,
                "web" if web else "mobile" if mobile else "legacy",
                status_key,
                monotonic() - started,
            )
        return _interpret_response(
            response,
            context=context,
            resource=resource,
            forward_history=forward_history,
            body_error=body_error,
        )

    def _require_open_session(
        self, *, mobile: bool = False, web: bool = False
    ) -> _KickSession:
        """Return the owned session or fail deterministically after close."""
        if self._closed:
            msg = "KickApiClient is closed."
            raise RuntimeError(msg)
        if mobile or web:
            origin = "web" if web else "mobile"
            mobile_session = self._alternate_sessions[origin]
            if mobile_session is None:
                mobile_session = create_kick_session(
                    proxy=self._mobile_proxy,
                    extra_headers=self._mobile_extra_headers,
                    trust_env=self._mobile_trust_env,
                )
                self._alternate_sessions[origin] = mobile_session
            return mobile_session
        return self._session

    def close(self) -> None:
        """Attempt every owned session close, preserving the first unexpected error."""
        if self._closed:
            return
        self._closed = True
        sessions = [self._session]
        for alternate in self._alternate_sessions.values():
            if alternate is not None and all(
                alternate is not item for item in sessions
            ):
                sessions.append(alternate)
        first_error: Exception | None = None
        for session in sessions:
            try:
                session.close()
            except (OSError, RuntimeError) as error:
                logger.debug("Error closing Kick API session: %s", error)
            except Exception as error:  # noqa: BLE001 — finish all owned cleanup
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error


def _classify_response(
    response: requests.Response,
    *,
    context: str,
    resource: _ResourceKind,
    forward_history: bool = False,
    body_error: BodyFailure | None = None,
) -> None:
    """Apply Kick's shared redirect, access, history, and status precedence."""
    if 300 <= response.status_code < 400:
        msg = "Unexpected HTTP redirect from Kick API."
        raise KickServerError(msg)
    if response.status_code == _KICK_COUNTRY_BLOCKED_STATUS:
        # Kick's explicit country-block status outranks body heuristics.
        _check_status(response, context=context, resource=resource)
    # Only a bounded overflow prefix can still identify an HTML challenge.
    verified = body_error is None
    prefix = body_error is BodyFailure.LIMIT and bool(response.content)
    if (verified or prefix) and _body_looks_like_challenge(response):
        _raise_for_challenge(response, context)
    if verified and forward_history and _response_rejects_start_time(response):
        msg = f"Kick rejected forward message history for {context!r}."
        raise KickForwardHistoryRejected(msg)
    _check_status(response, context=context, resource=resource, allow_json=verified)
    if body_error is not None:
        raise body_error.exception(history=resource == "messages")


def _interpret_response(
    response: requests.Response,
    *,
    context: str,
    resource: _ResourceKind,
    forward_history: bool,
    body_error: BodyFailure | None,
) -> JSONDict:
    """Classify a response before parsing its bounded JSON object."""
    _classify_response(
        response,
        context=context,
        resource=resource,
        forward_history=forward_history,
        body_error=body_error,
    )
    data = _decode_json(response, context=context, resource=resource)
    if resource == "messages":
        _charge_history(data)
    if not isinstance(data, dict):
        msg = f"Kick {resource} response for {context!r} was not a JSON object."
        raise KickServerError(
            msg, retry_after=parse_retry_after(getattr(response, "headers", None))
        )
    return data


def _charge_history(payload: object) -> None:
    """Count the messages and the pin of one decoded page, whatever its status."""
    if isinstance(payload, dict):
        data = get_dict(payload, "data")
        # An empty object says that there is no pin. Anything else is one record.
        pins = int(data.get("pinned_message") not in (None, {}))
        charge(records=len(get_list(data, "messages")) + pins)


def _response_rejects_start_time(response: requests.Response) -> bool:
    """Return whether a 400/422 response names ``start_time`` as invalid."""
    if response.status_code not in {
        HTTPStatus.BAD_REQUEST,
        HTTPStatus.UNPROCESSABLE_ENTITY,
    }:
        return False
    try:
        payload = response.json()
    except (JSONDecodeError, ValueError):
        return False
    _charge_history(payload)
    if not isinstance(payload, dict):
        return False
    return "start_time" in get_dict(payload, "errors")


def _body_looks_like_challenge(response: requests.Response) -> bool:
    """Return whether a JSON endpoint returned a challenge document."""
    content_type = response.headers.get("Content-Type", "").lower()
    body_start = response.text.lstrip()[:64].lower()
    is_html = "text/html" in content_type or body_start.startswith(
        ("<!doctype html", "<html")
    )
    if not is_html:
        return False
    return any(marker in response.text for marker in CLOUDFLARE_MARKERS) or (
        body_start.startswith(("<!doctype html", "<html"))
    )


def _raise_for_challenge(response: requests.Response, context: str) -> NoReturn:
    """Raise the actionable challenge error without logging credentials."""
    logger.debug(
        "Kick request for %r returned a likely challenge (status=%s, content-type=%s).",
        context,
        response.status_code,
        response.headers.get("Content-Type", ""),
    )
    msg = (
        "Kick denied automated access or returned a Cloudflare challenge. The"
        " configured HTTP transport could not retrieve this resource."
        " Check endpoint availability and access restrictions before changing"
        " IP or proxy settings."
    )
    raise CaptchaChallengeRequired(msg)


def _check_status(
    response: requests.Response,
    *,
    context: str,
    resource: _ResourceKind,
    allow_json: bool = True,
) -> None:
    """Classify endpoint status codes consistently."""
    status = response.status_code
    if status == _KICK_COUNTRY_BLOCKED_STATUS:
        msg = (
            f"Kick reported that access to its {resource} API for {context!r} is "
            "blocked in the request's country or region (HTTP 423)."
        )
        raise KickCountryBlocked(msg)
    if status == HTTPStatus.NOT_FOUND:
        if resource == "channel":
            msg = f'Unable to find Kick channel: "{context}"'
            raise UserNotFound(msg)
        if resource == "video":
            msg_0 = f"Kick video not found: {context}"
            raise KickVideoNotFound(msg_0)
        msg = f"Kick {resource} not found: {context}"
        raise KickError(msg)
    if status == HTTPStatus.FORBIDDEN:
        if (
            allow_json
            and resource == "video"
            and _is_restricted_video(response, context)
        ):
            msg = f"Kick video {context!r} requires a channel subscription (HTTP 403)."
            raise KickVideoRestricted(msg)
        _raise_for_challenge(response, context)
    if (
        status == HTTPStatus.TOO_MANY_REQUESTS
        or status >= HTTPStatus.INTERNAL_SERVER_ERROR
    ):
        msg = f"Kick {resource} API returned HTTP {status} for {context!r}."
        raise KickServerError(msg, retry_after=parse_retry_after(response.headers))
    if status != HTTPStatus.OK:
        msg = f"Kick {resource} API returned unexpected HTTP {status} for {context!r}."
        raise KickError(msg)


def _is_restricted_video(response: requests.Response, video_id: str) -> bool:
    """Recognize only the observed identity-matched subscriber-only contract."""
    try:
        payload = cast("JSONAny", response.json())
    except (JSONDecodeError, ValueError):
        return False
    return (
        isinstance(payload, dict)
        and is_video_id(video_id.casefold())
        and get_str(payload, "uuid").casefold() == video_id.casefold()
        and payload.get("is_private") is True
        and payload.get("status") == "subscriber_only"
    )


def _decode_json(
    response: requests.Response,
    *,
    context: str,
    resource: _ResourceKind,
) -> JSONAny:
    """Decode one successful JSON response or classify malformed content."""
    try:
        return cast("JSONAny", response.json())
    except (JSONDecodeError, ValueError) as error:
        msg = f"Kick {resource} API returned malformed JSON for {context!r}."
        raise KickServerError(
            msg, retry_after=parse_retry_after(getattr(response, "headers", None))
        ) from error
