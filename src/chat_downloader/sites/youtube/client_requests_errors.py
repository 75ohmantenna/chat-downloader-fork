# SPDX-License-Identifier: MIT

"""Error and retry handling for YouTube continuation requests."""

from __future__ import annotations

from dataclasses import dataclass
from json.decoder import JSONDecodeError
from typing import TYPE_CHECKING, Any

from chat_downloader.debugging import log
from chat_downloader.errors import (
    CaptchaChallengeRequired,
    ChatDownloaderError,
    IncompleteContinuationError,
    RetriesExceeded,
)
from chat_downloader.utils.dict_utils import multi_get
from chat_downloader.utils.json_types import get_dict

from .client_challenges import contains_challenge_text, is_challenge_response
from .continuations import summarize_continuation_payload
from .parsing.actions_router import charge_actions

if TYPE_CHECKING:
    from chat_downloader.utils.json_types import JSONDict
    from chat_downloader.utils.retry_utils import RetryPolicy

_RETRYABLE_HTTP_STATUS_CODES: frozenset[int] = frozenset({403, 429})


def _captcha_guidance_message(*, endpoint: str, detail: str) -> str:
    return (
        "YouTube is requiring a captcha/challenge before chat requests can "
        "continue. "
        f"{detail}. Endpoint: {endpoint}. "
        "Try fresh cookies, reduce request rate, or change request fingerprint "
        "with --request_profile (youtube_android/youtube_ios)."
    )


def _is_retryable_status(code: int | None) -> bool:
    """Return True for 403, 429 and 5xx status codes."""
    if not isinstance(code, int):
        return False
    return code in _RETRYABLE_HTTP_STATUS_CODES or code // 100 == 5


@dataclass(slots=True)
class _ContinuationAttempt:
    """One numbered request to an endpoint and the retry budget it draws on."""

    url: str
    number: int
    policy: RetryPolicy
    #: Delay that the latest response asked for, in seconds.
    server_minimum: float | None = None

    def wait_or_raise(self, message: str) -> None:
        """Wait for another attempt or raise RetriesExceeded with the endpoint."""
        if not self._wait():
            msg = f"Retries exhausted. {message}. Endpoint: {self.url}"
            raise RetriesExceeded(msg)

    def retry(
        self,
        error_message: str,
        log_label: str,
        exc_cls: type[Exception] = RetriesExceeded,
    ) -> bool:
        """Log, sleep, and return True to retry; raise when budget is gone."""
        max_attempts = self.policy.max_attempts
        log(
            "warning",
            f"Retriable {log_label} "
            f"(attempt {self.number}/{max_attempts}): {error_message}",
        )
        if self._wait():
            return True
        msg = (
            f"Retries exhausted after {max_attempts} attempt(s). "
            f"Endpoint: {self.url}. Last error: {error_message}"
        )
        raise exc_cls(msg)

    def _wait(self) -> bool:
        """Wait if the budget allows another attempt, and report whether it does."""
        if not self.policy.can_retry(self.number):
            return False
        self.policy.wait(
            self.number, interruptible=False, server_minimum=self.server_minimum
        )
        return True


def _handle_http_error(
    response: Any,
    attempt: _ContinuationAttempt,
    *,
    allow_terminal_error: bool = True,
) -> bool:
    """Retry transient HTTP errors; leave terminal JSON errors to the caller."""
    error_message = f"HTTP {response.status_code}"
    try:
        payload = response.json()
        charge_actions(payload)
        yt_error = (
            get_dict(payload, "error").get("message")
            if isinstance(payload, dict)
            else None
        )
        if yt_error:
            error_message = f"{error_message}: {yt_error}"
    except (JSONDecodeError, ValueError):
        pass
    if is_challenge_response(response, error_message=error_message):
        raise CaptchaChallengeRequired(
            _captcha_guidance_message(endpoint=attempt.url, detail=error_message),
        )
    if _is_retryable_status(response.status_code):
        return attempt.retry(error_message, "HTTP/API error")
    if not allow_terminal_error:
        msg = f"YouTube browse request failed: {error_message}. Endpoint: {attempt.url}"
        raise ChatDownloaderError(msg)
    # The continuation owner may recover a rejected initial chat request through a
    # fresh profile. Terminal errors are reported by the run error boundary.
    log("debug", error_message)
    return False


def _handle_json_api_error(error: JSONDict, attempt: _ContinuationAttempt) -> bool:
    """Handle API challenges, transient statuses, and incomplete responses."""
    _raw_code = error.get("code")
    error_code: int | None = (
        _raw_code
        if isinstance(_raw_code, int) and not isinstance(_raw_code, bool)
        else None
    )
    error_message = error.get("message")
    detail = f"YouTube API error ({error_code}): {error_message}"
    if contains_challenge_text(error_message):
        raise CaptchaChallengeRequired(
            _captcha_guidance_message(endpoint=attempt.url, detail=detail),
        )
    if _is_retryable_status(error_code):
        return attempt.retry(detail, "API error")
    if isinstance(error_message, str) and "unknown error" in error_message.lower():
        return attempt.retry(
            detail, "incomplete continuation response", IncompleteContinuationError
        )
    return False


def _handle_missing_live_chat_continuation(
    json_response: JSONDict,
    attempt: _ContinuationAttempt,
    *,
    require_live_chat_continuation: bool,
    error: object,
) -> bool:
    """Retry absent, empty, or wrongly typed required live-chat blocks.

    Disabled validation and already handled API errors bypass this guard.
    A nonempty dictionary, including one with ``actions=[]``, is acceptable.
    """
    if not require_live_chat_continuation or error:
        return False
    info = multi_get(json_response, "continuationContents", "liveChatContinuation")
    if isinstance(info, dict) and info:
        return False
    summary = summarize_continuation_payload(json_response)
    return attempt.retry(
        "Missing continuationContents.liveChatContinuation in response body. "
        f"Summary: {summary}",
        "incomplete continuation response",
        IncompleteContinuationError,
    )


def _validate_continuation_body(
    payload: object,
    attempt: _ContinuationAttempt,
    *,
    require_live_chat_continuation: bool,
) -> JSONDict | None:
    """Validate a decoded page before browse extraction or chat recovery."""
    if not isinstance(payload, dict):
        attempt.retry(
            "Expected a JSON object in continuation response body.",
            "incomplete continuation response",
            IncompleteContinuationError,
        )
        return None
    error = payload.get("error")
    if isinstance(error, dict) and _handle_json_api_error(error, attempt):
        return None
    if not require_live_chat_continuation and "error" in payload:
        msg = (
            "YouTube browse response contains an API error. "
            f"Endpoint: {attempt.url}. Error: {error}"
        )
        raise ChatDownloaderError(msg)
    if _handle_missing_live_chat_continuation(
        payload,
        attempt,
        require_live_chat_continuation=require_live_chat_continuation,
        error=error,
    ):
        return None
    return payload
