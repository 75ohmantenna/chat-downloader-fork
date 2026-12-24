# SPDX-License-Identifier: MIT

"""Run YouTube continuation requests and message iteration.

Per-run downloader/context/progress state, setup, request/response handling,
and iteration belong to _ContinuationLoop.
State/timing helpers and response parsing live in .continuation_helpers and
.continuations. Module-level helpers here also log diagnostics and update state;
the loop owns request and session orchestration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from chat_downloader.debugging import debug_log, log
from chat_downloader.errors import (
    ChatDownloaderError,
    IncompleteContinuationError,
    NoChatReplay,
    NoContinuation,
)
from chat_downloader.redaction import BoundedSampleCapture, capture_debug_sample
from chat_downloader.request_profiles import get_next_request_profile
from chat_downloader.sites.base import CaptureDiagnostics, get_request_diagnostics
from chat_downloader.utils.dict_utils import multi_get
from chat_downloader.utils.json_types import get_dict, get_int, get_str
from chat_downloader.utils.retrieval_policy import (
    active_policy,
    observe_live,
    outstanding_delivery,
    stream_resolved,
)
from chat_downloader.utils.time_utils import ensure_seconds
from chat_downloader.utils.timed_generator import polling_sleep

from .client_context import (
    _MANAGED_API_HEADER_NAMES,
    _auth_headers,
    _generate_headers,
    _get_innertube_context,
    apply_request_profile_to_ytcfg,
)
from .client_requests_continuation import _get_continuation_info
from .constants_patterns import (
    _YT_MAX_NO_PROGRESS_POLLS,
    _YT_MAX_PROFILE_FALLBACKS,
    YOUTUBE_DEBUG_SAMPLE_GROUP_LIMIT,
    YOUTUBE_DEBUG_SAMPLE_LIMIT,
)
from .continuation_helpers import (
    ContinuationLoopState,
    _build_continuation_urls,
    _build_message_filters,
    _resolve_poll_delay_ms,
    _select_initial_continuation,
    build_continuation_params,
    extract_visitor_data,
    get_live_start_time_ms,
    update_state_from_result,
)
from .continuations import (
    UnknownContinuation,
    find_unknown_continuations,
    parse_continuation_response,
    summarize_continuation_payload,
)
from .delivery_recovery import ReplayPageHistory
from .helpers import require_innertube_api_key
from .live_timing import LiveTimingDiagnostics
from .message_pipeline import _process_actions
from .paid_events import PaidEventCache
from .parsing.actions_router import replay_offset_milliseconds
from .video_initialization import bootstrap_video
from .video_status_models import REPLAY_STATUSES

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from chat_downloader.models import ChatRequest
    from chat_downloader.sites.filters import MessageFilter, TimeRangeFilter
    from chat_downloader.sites.youtube._protocols import YouTubeDownloaderProto
    from chat_downloader.utils.json_types import JSONAny, JSONDict

    from .continuations import ContinuationParseResult

_MS_PER_SECOND = 1000
_SUCCESSFUL_RESPONSE_CAPTURE_ENV = "CHAT_DOWNLOADER_CAPTURE_YOUTUBE_RESPONSES"
_SUCCESSFUL_RESPONSE_CAPTURE_LIMIT = 3
# Distinct unfamiliar continuation keys reported per chat run.
_UNKNOWN_CONTINUATION_KEY_LIMIT = YOUTUBE_DEBUG_SAMPLE_LIMIT


@dataclass
class _ChatContext:
    """Build chat state before polling and rebuild it on initial profile recovery."""

    continuation_url: str
    innertube_context: JSONDict
    msg_filter: MessageFilter
    time_filter: TimeRangeFilter | None
    loop_state: ContinuationLoopState
    live_start_time_ms: int
    is_replay: bool
    offset: float | None
    replay_poll_interval: float | None


@dataclass(slots=True)
class _ContinuationProgress:
    """Track consecutive polls without progress and cumulative fallback attempts."""

    max_no_progress_polls: int
    max_profile_fallbacks: int
    no_progress_count: int = field(default=0)
    fallback_count: int = field(default=0)
    latest_replay_offset_milliseconds: float | None = field(default=None)

    def register_fallback(self) -> bool:
        """Count a profile fallback attempt and report whether it exceeds the cap."""
        self.fallback_count += 1
        return self.fallback_count > self.max_profile_fallbacks

    def record_poll(
        self,
        actions: Sequence[JSONAny],
        *,
        token_changed: bool,
        is_replay: bool,
        repeated_page: bool,
    ) -> None:
        """Record a nonterminal poll and raise NoContinuation at the stall limit."""
        # Redelivery counts as a stall even when the tokens alternate.
        if not repeated_page and self._response_advanced(
            actions, token_changed=token_changed, is_replay=is_replay
        ):
            self.no_progress_count = 0
            return

        self.no_progress_count += 1
        if self.no_progress_count >= self.max_no_progress_polls:
            msg = (
                "No progress on YouTube continuation: "
                f"{self.max_no_progress_polls} consecutive polls "
                "without continuation-token or replay-offset advancement. "
                "The live chat may have ended without a terminator, or the "
                "token is stale."
            )
            raise NoContinuation(msg)

    def _response_advanced(
        self,
        actions: Sequence[JSONAny],
        *,
        token_changed: bool,
        is_replay: bool,
    ) -> bool:
        """Check for a changed token, a live action dict or a later replay offset.

        Record each new replay maximum even when the token also changes.
        """
        if not is_replay:
            return token_changed or any(isinstance(action, dict) for action in actions)

        latest_offset = _latest_replay_action_offset_milliseconds(actions)
        offset_advanced = latest_offset is not None and (
            self.latest_replay_offset_milliseconds is None
            or latest_offset > self.latest_replay_offset_milliseconds
        )
        if offset_advanced:
            self.latest_replay_offset_milliseconds = latest_offset
        return token_changed or offset_advanced


# ---------------------------------------------------------------------------
# Module-level helpers without a downloader dependency, kept here so they stay
# independently unit-testable. Some log diagnostics or record reported keys.
# ---------------------------------------------------------------------------


def _latest_replay_action_offset_milliseconds(
    actions: Sequence[JSONAny],
) -> float | None:
    """Return the greatest valid replay-wrapper offset in an action page."""
    latest_offset: float | None = None
    for action in actions:
        if not isinstance(action, dict):
            continue
        replay_action = get_dict(action, "replayChatItemAction")
        offset = replay_offset_milliseconds(replay_action)
        if offset is not None:
            latest_offset = max(latest_offset or 0, offset)
    return latest_offset


def _raise_if_api_error(yt_info: JSONDict) -> None:
    """Raise a typed exception when the YouTube API returns an error payload."""
    if "error" not in yt_info:
        return

    error_info = yt_info.get("error")
    if isinstance(error_info, dict):
        error_message = error_info.get("message", "Unknown error")
        error_code = error_info.get("code", "")
    else:
        error_message = str(error_info) if error_info else "Unknown error"
        error_code = ""
    log("debug", f"API error response: {error_info}")

    if str(error_code) == "400":
        detail = str(error_message).casefold().rstrip(".")
        if detail in {
            "replay disabled",
            "chat replay is disabled",
            "live chat replay is disabled",
        }:
            raise NoChatReplay(str(error_message))
        msg = (
            f"YouTube rejected the chat continuation (HTTP 400): {error_message}. "
            "Try a fresh retrieval with --request_profile youtube_android or "
            "youtube_ios. If overriding --user-agent or --header, retry without "
            "those overrides so the profile supplies a consistent fingerprint. "
            "This response does not establish replay availability."
        )
        raise ChatDownloaderError(msg)
    msg = f"YouTube API error ({error_code}): {error_message}"
    raise ChatDownloaderError(msg)


def _report_unknown_continuation(
    unknown: UnknownContinuation, payload_summary: dict[str, object]
) -> None:
    """Log and sample one unfamiliar continuation entry with redaction."""
    details = {
        "entry_index": unknown.index,
        "usable": unknown.usable,
        "selected": unknown.selected,
        "payload_summary": payload_summary,
    }
    capture_debug_sample(
        f"youtube-unknown-continuation-{unknown.key}",
        {
            "continuation_key": unknown.key,
            "continuation_entry": unknown.entry,
            **details,
        },
        sample_limit=YOUTUBE_DEBUG_SAMPLE_LIMIT,
        sample_group="youtube-unknown-continuation",
        group_limit=YOUTUBE_DEBUG_SAMPLE_GROUP_LIMIT,
    )
    debug_log(
        # Avoid "continuation: value" wording, which log redaction hides.
        f"Unknown YouTube continuation key {unknown.key!r}",
        {unknown.key: unknown.entry},
        details,
    )


def _report_unknown_continuations(payload: JSONDict, reported: set[str]) -> None:
    """Report each unfamiliar continuation key once per run, within a bound."""
    pending = [
        unknown
        for unknown in find_unknown_continuations(payload)
        if unknown.key not in reported
    ][: max(0, _UNKNOWN_CONTINUATION_KEY_LIMIT - len(reported))]
    if not pending:
        return
    payload_summary = summarize_continuation_payload(payload)
    for unknown in pending:
        reported.add(unknown.key)
        _report_unknown_continuation(unknown, payload_summary)


def _log_continuation_debug_info(cont_result: ContinuationParseResult) -> None:
    """Log parsed continuation details without cluttering the main loop."""
    if not cont_result.debug_info:
        return
    log(
        "debug",
        f"Continuation info: type={cont_result.debug_info.get('continuation_key')}, "
        f"timeout_ms={cont_result.timeout_ms}, "
        f"click_tracking_present={bool(cont_result.click_tracking_params)}",
    )


def _advance_continuation_loop(
    ctx: _ChatContext,
    yt_info: JSONDict,
    cont_result: ContinuationParseResult | None = None,
) -> bool:
    """Advance continuation state and return True when iteration should stop."""
    if cont_result is None:
        cont_result = parse_continuation_response(yt_info)
    _log_continuation_debug_info(cont_result)
    ctx.loop_state = update_state_from_result(ctx.loop_state, cont_result)

    if cont_result.is_end:
        return True

    poll_delay_ms = _resolve_poll_delay_ms(
        cont_result.timeout_ms,
        is_replay=ctx.is_replay,
        replay_poll_interval=ctx.replay_poll_interval,
    )
    log("debug", f"Sleeping for {poll_delay_ms}ms.")
    polling_sleep(poll_delay_ms / _MS_PER_SECOND)

    if ctx.time_filter is not None:
        ctx.time_filter.end_page()
    return False


# ---------------------------------------------------------------------------
# The loop itself
# ---------------------------------------------------------------------------


class _ContinuationLoop:
    """Manage setup, profile recovery, progress and iteration for one run.

    The supplied downloader provides session access for headers and requests.
    """

    def __init__(
        self,
        downloader: YouTubeDownloaderProto,
        initial_info: dict[str, Any],
        ytcfg: JSONDict,
        params: ChatRequest,
        diagnostics: dict[str, object] | None = None,
    ) -> None:
        self.downloader = downloader
        self.initial_info = initial_info
        self.ytcfg = ytcfg
        self.params = params
        self.diagnostics = diagnostics if diagnostics is not None else {}
        self.capture_diagnostics = get_request_diagnostics(
            downloader, params
        ) or CaptureDiagnostics(self.diagnostics)
        self.paid_events = PaidEventCache()
        self.replay_pages = ReplayPageHistory()
        self._accepted_response = False
        self._initial_recovery_pending = False
        self.ctx: _ChatContext
        self.live_timing: LiveTimingDiagnostics | None = None
        self.progress = _ContinuationProgress(
            _YT_MAX_NO_PROGRESS_POLLS, _YT_MAX_PROFILE_FALLBACKS
        )
        self._reported_unknown_continuations: set[str] = set()
        self._capture = BoundedSampleCapture(
            _SUCCESSFUL_RESPONSE_CAPTURE_ENV,
            _SUCCESSFUL_RESPONSE_CAPTURE_LIMIT,
        )

    # -- setup --------------------------------------------------------------

    def _replace_api_headers(self) -> None:
        """Replace managed headers for the active profile and current cookies."""
        self.downloader.replace_session_headers(
            _generate_headers(self.ytcfg, self.downloader),
            _MANAGED_API_HEADER_NAMES,
        )

    def _apply_session_headers(self, init_page: str) -> None:
        """Install the API headers and the initial page's request headers."""
        self._replace_api_headers()
        self.downloader.update_session_headers(
            {"content-type": "application/json", "referer": init_page},
        )

    def _build_context(self) -> _ChatContext:
        """Validate message groups/types and update session headers for setup.

        Return per-run context while retaining downloader ownership on the loop.

        Raises:
            NoContinuation: The requested chat view has no continuation token.
            InvalidParameter: Unknown message group or explicit message type.
        """
        initial_info = self.initial_info
        self.ytcfg = apply_request_profile_to_ytcfg(
            self.ytcfg,
            getattr(self.downloader, "_request_profile", None),
        )
        ytcfg = self.ytcfg
        params = self.params

        initial_continuation_info = get_dict(initial_info, "continuation_info")

        status = initial_info.get("status")
        offset = initial_info.get("offset")  # Clips

        start_time = ensure_seconds(params.start_time)
        end_time = ensure_seconds(params.end_time)

        is_replay = status in REPLAY_STATUSES
        chat_type = params.chat_type
        continuation_label, continuation = _select_initial_continuation(
            initial_continuation_info,
            chat_type=chat_type,
            is_replay=is_replay,
        )
        log("debug", f"Getting {chat_type.title()} chat ({continuation_label}).")
        self.diagnostics["chat_view"] = (
            f"{continuation_label} replay"
            if is_replay and not continuation_label.endswith(" replay")
            else continuation_label
        )
        self.diagnostics["active_request_profile"] = (
            getattr(self.downloader, "_request_profile", None) or "youtube_web"
        )

        api_key = require_innertube_api_key(ytcfg)
        init_page, continuation_url = _build_continuation_urls(
            continuation, api_key, is_replay=is_replay
        )

        msg_filter, time_filter = _build_message_filters(
            params,
            is_replay=is_replay,
            start_time=start_time,
            end_time=end_time,
            offset=offset,
        )

        self._apply_session_headers(init_page)

        innertube_context = _get_innertube_context(
            ytcfg,
            getattr(self.downloader, "_request_profile", None),
        )
        # Live polling ignores replay bounds; chat_streams warns about them.
        offset_milliseconds = (
            max(start_time, 0) * _MS_PER_SECOND
            if is_replay and isinstance(start_time, (float, int))
            else None
        )
        loop_state = ContinuationLoopState(
            continuation=continuation,
            offset_milliseconds=offset_milliseconds,
        )
        live_start_time_ms = get_live_start_time_ms()

        return _ChatContext(
            continuation_url=continuation_url,
            innertube_context=innertube_context,
            msg_filter=msg_filter,
            time_filter=time_filter,
            loop_state=loop_state,
            live_start_time_ms=live_start_time_ms,
            is_replay=is_replay,
            offset=offset,
            replay_poll_interval=(
                params.youtube_replay_poll_interval if is_replay else None
            ),
        )

    # -- response handling --------------------------------------------------

    def _refresh_continuation_auth(self) -> None:
        """Refresh cookie-derived headers before a continuation request."""
        self.downloader.replace_session_headers(
            _auth_headers(self.ytcfg, self.downloader), {"authorization", "x-origin"}
        )

    def _handle_continuation_response(
        self,
        yt_info: JSONDict,
        continuation_params: JSONDict,
        *,
        continuation_has_tracking: bool,
    ) -> None:
        """Refresh visitor data, log request context, and surface API errors."""
        visitor_data = extract_visitor_data(yt_info)
        if visitor_data:
            self.downloader.update_session_headers({"x-goog-visitor-id": visitor_data})
            log("debug", "Updated visitor data")

        has_click_tracking = bool(
            multi_get(
                continuation_params, "context", "clickTracking", "clickTrackingParams"
            )
        )
        click_tracking_source = "none"
        if has_click_tracking:
            click_tracking_source = (
                "continuation" if continuation_has_tracking else "bootstrap"
            )
        log(
            "debug",
            [
                (
                    "Continuation request: "
                    f"click_tracking_present={has_click_tracking}, "
                    f"click_tracking_source={click_tracking_source}"
                ),
                f"Session headers: {', '.join(self.downloader.session.headers.keys())}",
            ],
        )

        logged_in_info = multi_get(
            yt_info,
            "responseContext",
            "serviceTrackingParams",
            1,
            "params",
            0,
        )
        log("debug", f"Logged-in info: {logged_in_info}")
        _raise_if_api_error(yt_info)

    # -- profile fallback ---------------------------------------------------

    def _attempt_profile_fallback(
        self, reason: str = "repeated incomplete continuation responses"
    ) -> bool:
        """Return whether a new profile was applied for a continuation retry."""
        downloader = self.downloader
        if not downloader._auto_profile_fallback:
            return False
        next_profile = get_next_request_profile(
            downloader._request_profile,
            site="youtube",
        )
        if next_profile is None or not downloader.apply_request_profile(next_profile):
            return False
        self.diagnostics["continuation_profile_switch_count"] = (
            get_int(self.diagnostics, "continuation_profile_switch_count") + 1
        )
        self.diagnostics["active_request_profile"] = next_profile
        self.capture_diagnostics.publish()
        log(
            "warning",
            f"Switching YouTube request profile after {reason}: {next_profile}",
        )
        return True

    def _recover_incomplete_continuation(
        self, reason: str = "repeated incomplete continuation responses"
    ) -> bool:
        """Try profile recovery for incomplete data or an initial rejection.

        Return False to let the caller surface the underlying error.
        """
        previous_profile = getattr(self.downloader, "_request_profile", None)
        if self.progress.register_fallback():
            log(
                "warning",
                f"Profile fallback limit ({self.progress.max_profile_fallbacks}) "
                f"reached. Cannot retry after {reason}.",
            )
            return False
        if not self._attempt_profile_fallback(reason):
            return False
        active_profile = getattr(self.downloader, "_request_profile", None)
        self.ytcfg = apply_request_profile_to_ytcfg(
            self.ytcfg,
            active_profile,
        )
        self.ctx.innertube_context = _get_innertube_context(self.ytcfg, active_profile)
        if active_profile == previous_profile:
            return True
        self._replace_api_headers()
        return True

    def _parse_continuation(self, yt_info: JSONDict) -> ContinuationParseResult:
        """Parse a response, reporting unfamiliar keys before a rejection."""
        try:
            return parse_continuation_response(yt_info)
        except IncompleteContinuationError:
            _report_unknown_continuations(yt_info, self._reported_unknown_continuations)
            raise

    def _retry_rejected_initial_request(self, response: JSONDict) -> bool:
        """Try the next profile for an initial chat INVALID_ARGUMENT error.

        Obtain a fresh token for the new profile, preserving seek bounds. Never
        restart or switch on this terminal error after an accepted response.
        """
        error = get_dict(response, "error")
        if (
            self._accepted_response
            or (
                not self.ctx.is_replay
                and self.initial_info.get("status") not in {"live", "upcoming"}
            )
            or str(error.get("code")) != "400"
            or get_str(error, "status") != "INVALID_ARGUMENT"
            or not get_str(self.initial_info, "original_video_id")
        ):
            return False
        kind = "replay" if self.ctx.is_replay else "live"
        rejected_profile = self.downloader._request_profile or "youtube_web"
        if not self._recover_incomplete_continuation(
            f"a rejected initial {kind} request"
        ):
            return False
        self._initial_recovery_pending = True
        counter = f"initial_{kind}_recovery_attempt_count"
        self.diagnostics[counter] = get_int(self.diagnostics, counter) + 1
        log(
            "info",
            f"Initial YouTube {kind} profile {rejected_profile} was rejected "
            "(HTTP 400); refreshing with profile: "
            f"{self.downloader._request_profile}",
        )
        details, ytcfg = bootstrap_video(
            self.downloader,
            get_str(self.initial_info, "original_video_id"),
            self.params,
            self.capture_diagnostics,
        )
        status = details.get("status")
        stream_resolved(status)
        if status in REPLAY_STATUSES | {"live", "upcoming"} and (
            (status in REPLAY_STATUSES) != self.ctx.is_replay
        ):
            msg = (
                "YouTube broadcast changed between live and replay during "
                "initial profile recovery; start a fresh retrieval."
            )
            raise ChatDownloaderError(msg)
        self.initial_info = {
            **self.initial_info,
            "continuation_info": details["continuation_info"],
        }
        self.ytcfg = ytcfg
        live_start_time_ms = self.ctx.live_start_time_ms
        self.ctx = self._build_context()
        self.ctx.live_start_time_ms = live_start_time_ms
        return True

    def _record_accepted_response(self) -> None:
        """Mark recovery successful only after a structurally valid response."""
        self._accepted_response = True
        if self._initial_recovery_pending:
            self._initial_recovery_pending = False
            kind = "replay" if self.ctx.is_replay else "live"
            counter = f"initial_{kind}_recovery_success_count"
            self.diagnostics[counter] = get_int(self.diagnostics, counter) + 1
            log(
                "info",
                f"YouTube initial {kind} recovery succeeded with profile: "
                f"{self.downloader._request_profile}",
            )

    def _repeated_replay_page(
        self,
        request_token: str,
        cont_result: ContinuationParseResult,
        info: JSONDict,
    ) -> bool:
        """Recognize stale delivery before action parsing and retain its count."""
        if not self.ctx.is_replay or not self.replay_pages.repeated(
            request_token, cont_result.next_continuation, info
        ):
            return False
        self.diagnostics["replay_repeated_page_count"] = (
            get_int(self.diagnostics, "replay_repeated_page_count") + 1
        )
        return True

    def _record_poll(
        self,
        cont_result: ContinuationParseResult,
        request_token: str,
        *,
        repeated_page: bool,
    ) -> None:
        """Count a poll without progress, and end a source that has stalled."""
        self.progress.record_poll(
            cont_result.actions,
            token_changed=cont_result.next_continuation not in {None, request_token},
            is_replay=self.ctx.is_replay,
            repeated_page=repeated_page,
        )

    # -- main loop ----------------------------------------------------------

    def _next_page(self) -> tuple[JSONDict, ContinuationParseResult]:
        """Request the current continuation until a response is accepted."""
        # Nothing keeps a rejected response while the next one is decoded.
        while (page := self._request_page()) is None:
            pass
        return page

    def _request_page(self) -> tuple[JSONDict, ContinuationParseResult] | None:
        """Request one page; None means that the request must be made again."""
        ctx = self.ctx
        continuation_params = build_continuation_params(
            ctx.innertube_context,
            ctx.loop_state,
            is_replay=ctx.is_replay,
        )
        self._refresh_continuation_auth()
        try:
            yt_info = _get_continuation_info(
                ctx.continuation_url,
                self.downloader._session_post,
                self.params,
                diagnostics=self.diagnostics,
                json=continuation_params,
            )
            if self._retry_rejected_initial_request(yt_info):
                return None
            self._handle_continuation_response(
                yt_info,
                continuation_params,
                continuation_has_tracking=bool(ctx.loop_state.click_tracking_params),
            )
            return yt_info, self._parse_continuation(yt_info)
        except IncompleteContinuationError:
            if not self._recover_incomplete_continuation():
                raise
            return None

    def run(
        self,
    ) -> Generator[JSONDict, None, None]:
        """Yield chat messages from a YouTube continuation endpoint."""
        self.ctx = self._build_context()
        if not self.ctx.is_replay:
            self.live_timing = LiveTimingDiagnostics(
                self.diagnostics, self.ctx.live_start_time_ms
            )
        while True:
            # YouTube may have collected messages for a request that is under way.
            with outstanding_delivery(accepted=False):
                yt_info, cont_result = self._next_page()
                ctx = self.ctx
                token_before_request = ctx.loop_state.continuation
                info = get_dict(
                    get_dict(yt_info, "continuationContents"), "liveChatContinuation"
                )
                with outstanding_delivery():
                    self._record_accepted_response()
                    self._capture.capture("youtube-continuation-response", yt_info)
                    repeated_page = self._repeated_replay_page(
                        token_before_request, cont_result, info
                    )
                    stop_requested: bool = yield from _process_actions(
                        [] if repeated_page else cont_result.actions,
                        ctx.offset,
                        ctx.msg_filter,
                        ctx.time_filter,
                        ctx.loop_state,
                        ctx.live_start_time_ms,
                        diagnostics=self.diagnostics,
                        is_replay=ctx.is_replay,
                        paid_events=self.paid_events,
                        live_timing=self.live_timing,
                    )
                if stop_requested:
                    return
                bounded = active_policy() is not None
                if bounded and not cont_result.is_end:
                    # A stalled source ends before the delay, not behind it.
                    self._record_poll(
                        cont_result, token_before_request, repeated_page=repeated_page
                    )
                if not ctx.is_replay:
                    # The first live response carries messages from before this call.
                    # One without a continuation is the end of the source, but the
                    # event that says so still follows.
                    observe_live(active=not cont_result.is_end, delivered=False)

            _report_unknown_continuations(yt_info, self._reported_unknown_continuations)
            if _advance_continuation_loop(ctx, yt_info, cont_result):
                break

            if not bounded:
                self._record_poll(
                    cont_result, token_before_request, repeated_page=repeated_page
                )
            # Free this page before the next one arrives.
            del yt_info, cont_result, info

        end_msg: JSONDict = {
            "message_type": "chat_ended",
            "action_type": "chat_ended",
            "message": None,
        }
        if ctx.msg_filter.should_add(end_msg):
            yield end_msg
        observe_live(active=False)
