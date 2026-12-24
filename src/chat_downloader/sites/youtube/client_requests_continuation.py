# SPDX-License-Identifier: MIT

"""Continuation request handling for YouTube chat polling."""

from __future__ import annotations

from json.decoder import JSONDecodeError
from typing import TYPE_CHECKING, Any, cast

from requests.exceptions import RequestException

from chat_downloader.debugging import log
from chat_downloader.errors import RetriesExceeded
from chat_downloader.sites.proxy import PROXY_CONNECTION_HINT, is_http_proxy_failure
from chat_downloader.sites.session import reject_redirect
from chat_downloader.utils.retry_utils import (
    RetryPolicy,
    get_retry_after,
    parse_retry_after,
)

from .client_requests_errors import (
    _apply_retry_or_raise,
    _handle_http_error,
    _validate_continuation_body,
)
from .parsing.actions_router import charge_actions

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

    from chat_downloader.models import ChatRequest
    from chat_downloader.utils.json_types import JSONDict


def _decode_body(response: requests.Response) -> object:
    """Decode a page and count its actions before an error can reject it.

    The caller must not keep a second reference: a rejected page would then stay
    in memory while the next one is decoded.
    """
    body: object = response.json()
    if response.status_code < 400:
        # The HTTP error handler has already counted the others.
        charge_actions(body)
    return body


def _get_continuation_info(
    continuation_url: str,
    session_post: Callable[..., requests.Response],
    program_params: ChatRequest | dict[str, Any],
    *,
    require_live_chat_continuation: bool = True,
    diagnostics: dict[str, object] | None = None,
    **post_kwargs: object,
) -> JSONDict:
    """Get continuation information from YouTube API with retry handling."""
    from chat_downloader.models import ChatRequest

    request = (
        program_params
        if isinstance(program_params, ChatRequest)
        else ChatRequest.from_kwargs(**program_params)
    )
    max_attempts = request.max_attempts
    retry_timeout = request.retry_timeout
    retry_policy = RetryPolicy(
        max_attempts=max_attempts,
        retry_timeout=retry_timeout,
        interruptible_retry=False,
    )

    counters = diagnostics if diagnostics is not None else {}
    for key in (
        "continuation_request_count",
        "continuation_retry_count",
        "http_error_count",
        "network_error_count",
        "json_error_count",
    ):
        counters.setdefault(key, 0)
    post_kwargs["allow_redirects"] = False
    for attempt_number in range(1, max_attempts + 1):
        counters["continuation_request_count"] = (
            cast("int", counters["continuation_request_count"]) + 1
        )
        counters["continuation_retry_count"] = cast(
            "int", counters["continuation_retry_count"]
        ) + int(attempt_number > 1)
        response_text = ""
        server_minimum = None
        try:
            response = session_post(continuation_url, **post_kwargs)
            reject_redirect(response)
            server_minimum = parse_retry_after(getattr(response, "headers", None))
            response_text = getattr(response, "text", "")
            counters["http_error_count"] = cast(
                "int", counters["http_error_count"]
            ) + int(response.status_code >= 400)

            if response.status_code >= 400 and _handle_http_error(
                response,
                continuation_url,
                attempt_number,
                max_attempts,
                retry_policy,
                allow_terminal_error=require_live_chat_continuation,
            ):
                continue

            json_response = _validate_continuation_body(
                _decode_body(response),
                require_live_chat_continuation=require_live_chat_continuation,
                attempt_number=attempt_number,
                max_attempts=max_attempts,
                retry_policy=retry_policy,
                continuation_url=continuation_url,
                server_minimum=server_minimum,
            )
            if json_response is None:
                continue

        except JSONDecodeError:
            counters["json_error_count"] = cast("int", counters["json_error_count"]) + 1
            log(
                "error",
                f"Unable to parse JSON (attempt {attempt_number}/"
                f"{max_attempts}); response length={len(response_text)} characters.",
            )
            _apply_retry_or_raise(
                retry_policy,
                attempt_number,
                continuation_url,
                "Unable to parse JSON; "
                f"response length={len(response_text)} characters",
                RetriesExceeded,
                server_minimum=server_minimum,
            )
            continue

        except (RequestException, OSError) as exc:
            counters["network_error_count"] = (
                cast("int", counters["network_error_count"]) + 1
            )
            detail = (
                PROXY_CONNECTION_HINT
                if is_http_proxy_failure(exc)
                else f"{type(exc).__name__}: {exc}"
            )
            log(
                "error",
                f"Network error (attempt {attempt_number}/{max_attempts}): {detail}",
            )
            _apply_retry_or_raise(
                retry_policy,
                attempt_number,
                continuation_url,
                detail,
                RetriesExceeded,
                server_minimum=get_retry_after(exc),
            )
            continue

        else:
            return json_response

    # Unreachable: all loop paths either return, raise, or continue.
    msg = (
        f"Retries exhausted after {max_attempts} attempt(s). "
        f"Endpoint: {continuation_url}"
    )  # pragma: no cover
    raise RetriesExceeded(msg)  # pragma: no cover
