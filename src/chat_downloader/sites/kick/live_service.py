# SPDX-License-Identifier: MIT

"""Fetch Kick metadata and emit history, negotiated live events, and snapshots.

Deduplicate sources and filter requested message groups/types. Injectable
Pusher/Centrifugo transports allow testing without Kick. Offline channels retain
chat capture; startup and reconnect recovery retrieve bounded history.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import islice
from threading import Lock
from time import time, time_ns
from typing import TYPE_CHECKING, Any

from requests.exceptions import RequestException

from chat_downloader.debugging import log, logger
from chat_downloader.errors import (
    CaptchaChallengeRequired,
    InvalidParameter,
    ParsingError,
    RetriesExceeded,
)
from chat_downloader.redaction import BoundedSampleCapture, capture_debug_sample
from chat_downloader.sites._seen_cache import _SeenMessageCache
from chat_downloader.sites.filters import MessageFilter
from chat_downloader.sites.models import Chat
from chat_downloader.sites.retry import _attempt_numbers, wait_for_reconnect
from chat_downloader.utils.json_types import get_dict, get_list
from chat_downloader.utils.retrieval_policy import (
    counting,
    live_only,
    loss_reporter,
    observe_live,
    report_loss,
)

from .capture_inspection import inspect_capture
from .constants import (
    KICK_DEBUG_SAMPLE_LIMIT,
    MESSAGE_GROUPS,
    is_numeric_id,
)
from .deleted_message_cache import _DeletedMessageCache
from .errors import (
    KickError,
    KickRealtimeRejected,
    KickResourceLimit,
    KickServerError,
    disconnect_details,
)
from .history import iter_reverse_history
from .live_counters import DELIVERY_COUNTERS, LIVE_COUNTER_DEFAULTS, LIVE_OUTCOMES
from .live_iterator import KickLiveIterator
from .live_recovery import LiveHistoryRecovery, provider_timestamp
from .parsing.events import (
    MALFORMED_EVENT_TYPE_DIAGNOSTIC_PREFIX,
    dispatch_event,
)
from .parsing.messages import iter_preloaded_messages
from .parsing.pins import parse_pinned_message_created_event
from .public_state import PublicSnapshotRetry
from .public_transport import KickPublicTransport
from .websocket_transport import (
    _MIN_RECEIVE_TIMEOUT_SECONDS,
    read_frames,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from threading import Event

    from chat_downloader.models import ChatRequest
    from chat_downloader.utils.json_types import JSONDict

    from .api_client import PreloadedChatState
    from .extractor import KickChatDownloader
    from .live_recovery import HistoryWindow
    from .websocket_transport import _KickTransport

_KICK_LIVE_SEEN_MESSAGE_LIMIT = 10_000
_SUCCESSFUL_FRAME_CAPTURE_ENV = "CHAT_DOWNLOADER_CAPTURE_KICK_FRAMES"
_SUCCESSFUL_FRAME_CAPTURE_LIMIT = 3
_RECONNECT_BACKFILL_RECORD_LIMIT = _KICK_LIVE_SEEN_MESSAGE_LIMIT
_RECONNECT_BACKFILL_PAGE_LIMIT = 100
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _stream_start_time(value: object) -> int | None:
    """Return UTC epoch microseconds for a usable stream start, else None."""
    if not isinstance(value, str) or len(value) < 19 or value[10] not in {"T", " "}:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        delta = parsed.astimezone(UTC) - _EPOCH
    except (ValueError, OverflowError):
        return None
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _successful_frame_labels(message: JSONDict) -> list[str]:
    """Return bounded capture categories without provider text in labels."""
    message_type = message.get("message_type")
    if not isinstance(message_type, str):
        return []
    labels = [message_type.replace("_", "-")]
    if message_type == "text_message":
        labels.extend(
            "text-shape-" + field.replace("_", "-")
            for field in ("in_reply_to", "emotes")
            if message.get(field)
        )
        badges = get_list(get_dict(message, "author"), "badges")
        if badges:
            labels.append("text-shape-badges")
    return labels


class _KickLiveDiagnostics:
    """Mutable counters shared by Kick live orchestration and run summaries."""

    def __init__(self) -> None:
        self._counter_lock = Lock()
        self.summary: dict[str, object] = {}
        for name in (*LIVE_COUNTER_DEFAULTS, *DELIVERY_COUNTERS):
            self.summary[name] = 0
            if name == "malformed_event_count":
                self.summary["malformed_event_type_counts"] = {}
        self.summary["last_websocket_frame_timestamp"] = None
        self.summary["last_rest_snapshot_timestamp"] = None
        self._last_received_timestamp = -1

    def increment(self, name: str) -> None:
        """Increment one integer counter by name."""
        counting()
        with self._counter_lock:
            if name.startswith(MALFORMED_EVENT_TYPE_DIAGNOSTIC_PREFIX):
                message_type = name.removeprefix(MALFORMED_EVENT_TYPE_DIAGNOSTIC_PREFIX)
                counts = self.summary["malformed_event_type_counts"]
                if isinstance(counts, dict):
                    count = counts.get(message_type, 0)
                    counts[message_type] = count + 1 if isinstance(count, int) else 1
                return
            value = self.summary.get(name)
            if isinstance(value, int):
                self.summary[name] = value + 1
                # A confirming frame can trigger history yields before its own
                # delivery decision. A limit or cancellation can stop us there.
                if name == "parsed_event_count":
                    self.summary["live_pending_count"] = 1
                elif name in LIVE_OUTCOMES:
                    self.summary["live_pending_count"] = 0

    def record_backfill_gap(self, microseconds: int) -> None:
        """Record the interval between chat progress and the recovery window."""
        if not microseconds:
            return
        self.increment("reconnect_backfill_truncated_count")
        previous = self.summary["reconnect_backfill_truncated_microseconds"]
        if isinstance(previous, int):
            self.summary["reconnect_backfill_truncated_microseconds"] = (
                previous + microseconds
            )

    def record_frame(self, *, synthetic: bool = False) -> int:
        """Keep receipt times strictly increasing across socket and REST frames."""
        received_timestamp = max(time_ns() // 1_000, self._last_received_timestamp + 1)
        self._last_received_timestamp = received_timestamp
        self.increment(
            "synthetic_frame_count" if synthetic else "websocket_frame_count"
        )
        timestamp_key = (
            "last_rest_snapshot_timestamp"
            if synthetic
            else "last_websocket_frame_timestamp"
        )
        self.summary[timestamp_key] = received_timestamp
        return received_timestamp


def _fetch_channel_with_retry(
    downloader: KickChatDownloader,
    username: str,
    request: ChatRequest,
) -> JSONDict:
    """Fetch decoded channel metadata using the request's retry policy.

    Retry only transient server/network/JSON errors; missing channels and
    Cloudflare challenges propagate immediately. ``username`` is the channel slug.
    """
    for attempt_number in _attempt_numbers(request.max_attempts):
        try:
            return downloader._kick_client.fetch_channel(username)
        except (KickServerError, RequestException, OSError) as error:
            downloader.retry(attempt_number, error=error, request=request)
    msg = "unreachable: retry should have raised RetriesExceeded"
    raise RuntimeError(msg)


def _resolve_channel(
    data: JSONDict,
    username: str,
) -> tuple[str, str, str]:
    """Return ``(channel_id, chatroom_id, title)`` from channel metadata.

    Offline chatrooms remain active; their title falls back to ``username`` (slug).

    Raises:
        KickError: Missing channel or chatroom id prevents chat retrieval.
    """
    raw_channel_id = data.get("id")
    if raw_channel_id is None:
        msg = f"Kick channel {username!r} metadata was missing a channel id."
        raise KickError(msg)

    chatroom = data.get("chatroom")
    raw_chatroom_id = chatroom.get("id") if isinstance(chatroom, dict) else None
    if raw_chatroom_id is None:
        msg = f"Kick channel {username!r} metadata was missing a chatroom id."
        raise KickError(msg)

    channel_id, chatroom_id = str(raw_channel_id), str(raw_chatroom_id)
    if not is_numeric_id(channel_id) or not is_numeric_id(chatroom_id):
        msg = f"Kick channel {username!r} returned a non-numeric channel/chatroom id."
        raise KickError(msg)

    livestream = data.get("livestream")
    if not isinstance(livestream, dict):
        log("info", f'Kick channel "{username}" is offline; chatroom is still active.')
        title = username
    else:
        raw_title = livestream.get("session_title")
        title = str(raw_title) if raw_title else username

    return channel_id, chatroom_id, title


def get_chat_by_channel(
    downloader: KickChatDownloader,
    username: str,
    request: ChatRequest,
    *,
    transport_factory: Callable[[], _KickTransport] | None = None,
    frame_iterator: Callable[[_KickTransport], Generator[JSONDict, None, None]]
    | None = None,
) -> Chat:
    """Build a Chat yielding normalized messages for a channel username/slug.

    Chatrooms remain active offline. Tests may inject a WebSocket
    ``transport_factory`` and finite ``frame_iterator`` in place of live frames.
    """
    if request.start_time is not None or request.end_time is not None:
        msg = (
            "Kick live chat does not support --start_time or --end_time. "
            "Use a Kick VOD or clip URL to retrieve a bounded replay."
        )
        raise InvalidParameter(msg)

    data = _fetch_channel_with_retry(downloader, username, request)
    channel_id, chatroom_id, title = _resolve_channel(data, username)
    status = "live" if isinstance(data.get("livestream"), dict) else "idle"
    diagnostics = _KickLiveDiagnostics()

    control = KickLiveIterator()
    source = _iter_chat_messages(
        downloader,
        username,
        channel_id,
        chatroom_id,
        request,
        diagnostics,
        transport_factory=transport_factory,
        frame_iterator=frame_iterator,
        control=control,
    )
    control.source = source
    chat = Chat(
        control,
        title=title,
        status=status,
        start_time=_stream_start_time(get_dict(data, "livestream").get("start_time")),
        video_type="video",
        id=username,
        diagnostics=diagnostics.summary,
    )
    chat._capture_inspector = lambda path, summary: inspect_capture(
        path, run_summary=summary
    )
    return chat


def _open_subscribed_transport(  # noqa: C901 — retry, cancellation, and cleanup share one transport lifecycle
    downloader: KickChatDownloader,
    chatroom_id: str,
    request: ChatRequest,
    transport_factory: Callable[[], _KickTransport],
    *,
    force_discover: bool = False,
    control: KickLiveIterator | None = None,
) -> _KickTransport:
    """Open and subscribe a fresh transport using request retry/recv settings.

    Args:
        downloader: Downloader supplying connect timeout and retry behavior.
        chatroom_id: Numeric chatroom identifier to subscribe to.
        request: Chat request carrying retry and receive-timeout settings.
        transport_factory: Factory producing a fresh transport.
        force_discover: Bypass the cached key on the legacy Pusher transport.
            The public transport always negotiates fresh connection descriptors.
        control: Optional owner for interrupting an active receive on cancellation.
    """
    for attempt_number in _attempt_numbers(request.max_attempts):
        transport = transport_factory()
        if control is not None:
            control.transport = transport
            if control.close_if_stopped(transport):
                return transport
        try:
            transport.connect(
                downloader._http_timeout[0], force_discover=force_discover
            )
            if control is not None and control.close_if_stopped(transport):
                return transport
            transport.subscribe(chatroom_id)
            if control is not None and control.close_if_stopped(transport):
                return transport
            effective_receive_timeout = max(
                request.message_receive_timeout,
                _MIN_RECEIVE_TIMEOUT_SECONDS,
            )
            applied_timeout = transport.set_timeout(effective_receive_timeout)
            if applied_timeout is not None:
                effective_receive_timeout = applied_timeout
            log(
                "debug",
                "Kick WebSocket receive timeout: "
                f"requested={request.message_receive_timeout}s, "
                f"effective={effective_receive_timeout}s.",
            )
        except ConnectionError as error:
            transport.close()
            if control is not None and control.stopped.is_set():
                return transport
            try:
                downloader.retry(attempt_number, error=error, request=request)
            except RetriesExceeded as exhausted:
                msg = f"{exhausted} Last Kick WebSocket error: {error}"
                raise RetriesExceeded(msg) from error
        except BaseException:
            transport.close()
            raise
        else:
            return transport
    msg = "unreachable: retry should have raised RetriesExceeded"
    raise RuntimeError(msg)


def _fetch_preloaded_state(
    downloader: KickChatDownloader,
    channel_id: str,
    username: str,
) -> PreloadedChatState | None:
    """Fetch recent live state, tolerating ordinary refresh failures."""
    try:
        return downloader._kick_client.fetch_preloaded_chat_state(
            channel_id,
            username,
        )
    except KickResourceLimit:
        raise
    except (
        CaptchaChallengeRequired,
        KickError,
        RequestException,
        OSError,
    ) as error:
        logger.debug("Kick preloaded-state fetch failed (non-fatal): %s", error)
        return None


def _parse_current_pin(preloaded: PreloadedChatState) -> JSONDict | None:
    """Parse current pin state while preserving best-effort diagnostics."""
    pinned_message = preloaded.pinned_message
    if pinned_message is None:
        if preloaded.malformed_pin and not live_only():
            report_loss()
        return None
    try:
        pin = parse_pinned_message_created_event(pinned_message)
    except (ParsingError, ValueError, TypeError, KeyError, IndexError) as error:
        capture_debug_sample(
            "kick-malformed-preloaded-pin",
            {"raw": pinned_message, "error": str(error)},
            sample_limit=KICK_DEBUG_SAMPLE_LIMIT,
        )
        logger.debug("Skipping malformed Kick current pin: %s", error)
        if not live_only():
            report_loss()
        return None
    if "timestamp" not in pin:
        pin["received_timestamp"] = time_ns() // 1_000
    return pin


def _recent_messages(
    preloaded: PreloadedChatState,
    on_malformed: Callable[[], None] | None,
    *,
    timed: bool = False,
) -> list[JSONDict]:
    """Normalize the refreshed messages and report any that are unusable.

    ``timed`` means that the caller cannot use messages without a timestamp.
    """
    messages = list(iter_preloaded_messages(preloaded.messages, on_malformed))
    if on_malformed is not None and (
        preloaded.malformed_messages
        or (timed and any(provider_timestamp(message) is None for message in messages))
    ):
        on_malformed()
    return messages


def _iter_preloaded_chat(
    downloader: KickChatDownloader,
    channel_id: str,
    username: str,
) -> Generator[JSONDict, None, None]:
    """Yield recent messages in reverse response order, then the current pin."""
    preloaded = _fetch_preloaded_state(downloader, channel_id, username)
    if preloaded is None:
        return
    pinned_message = _parse_current_pin(preloaded)
    # A live-only retrieval leaves this history out, so none of it can be lost.
    on_malformed = None if live_only() else loss_reporter()
    yield from reversed(_recent_messages(preloaded, on_malformed))
    if pinned_message is not None:
        yield pinned_message


def _datetime_from_microseconds(timestamp: int) -> datetime:
    """Convert an integer Unix-microsecond timestamp without float loss."""
    return _EPOCH + timedelta(microseconds=timestamp)


def _is_in_timestamp_window(
    message: JSONDict,
    start_timestamp: int,
    end_timestamp: int,
) -> bool:
    """Return whether a parsed fallback record is inside the inclusive window."""
    timestamp = provider_timestamp(message)
    return timestamp is not None and start_timestamp <= timestamp <= end_timestamp


def _timestamp_sort_key(message: JSONDict) -> int:
    """Return a sortable timestamp for an already normalized history record."""
    timestamp = provider_timestamp(message)
    return timestamp if timestamp is not None else -1


def _iter_reconnect_backfill(
    downloader: KickChatDownloader,
    channel_id: str,
    username: str,
    window: HistoryWindow,
    request: ChatRequest,
    *,
    record_diagnostic: Callable[[str], None] | None = None,
    cancelled: Event | None = None,
) -> Generator[JSONDict, None, None]:
    """Yield recovered history in time order, then any refreshed current pin."""
    start_dt = _datetime_from_microseconds(window.start_timestamp)
    end_dt = _datetime_from_microseconds(window.end_timestamp)
    log(
        "debug",
        "Kick subscription confirmed; recovering missed messages from "
        f"{start_dt.isoformat()} to {end_dt.isoformat()} "
        f"(provider clock offset={window.clock_offset / 1_000_000:.3f}s, "
        f"at most {_RECONNECT_BACKFILL_PAGE_LIMIT} history pages).",
    )
    on_loss = None if window.startup and live_only() else loss_reporter()
    recovered_messages: list[JSONDict] = []
    raw_history = iter_reverse_history(
        downloader._kick_client,
        channel_id,
        start_dt,
        end_dt,
        request,
        max_pages=_RECONNECT_BACKFILL_PAGE_LIMIT,
        max_records=_RECONNECT_BACKFILL_RECORD_LIMIT,
        cancelled=cancelled,
        on_malformed=on_loss,
    )
    try:
        try:
            for raw_message in raw_history:
                recovered_messages.extend(
                    iter_preloaded_messages((raw_message,), on_loss)
                )
        finally:
            raw_history.close()
    except KickResourceLimit:
        raise
    except (
        CaptchaChallengeRequired,
        KickError,
        RequestException,
        OSError,
        RetriesExceeded,
    ) as error:
        if record_diagnostic is not None:
            record_diagnostic("history_recovery_failure_count")
        logger.warning("Kick history recovery is incomplete: %s", error)

    if cancelled is not None and cancelled.is_set():
        return

    preloaded = _fetch_preloaded_state(downloader, channel_id, username)
    if cancelled is not None and cancelled.is_set():
        return
    pinned_message = _parse_current_pin(preloaded) if preloaded is not None else None
    if preloaded is not None:
        recovered_ids = {
            message_id
            for message in recovered_messages
            if isinstance((message_id := message.get("message_id")), str) and message_id
        }
        fallback_messages = (
            message
            for message in reversed(_recent_messages(preloaded, on_loss, timed=True))
            if _is_in_timestamp_window(
                message,
                window.start_timestamp,
                window.end_timestamp,
            )
            and message.get("message_id") not in recovered_ids
        )
        remaining_capacity = max(
            0,
            _RECONNECT_BACKFILL_RECORD_LIMIT - len(recovered_messages),
        )
        recovered_messages.extend(islice(fallback_messages, remaining_capacity))
        if on_loss is not None and next(fallback_messages, None) is not None:
            on_loss()
    recovered_messages.sort(key=_timestamp_sort_key)
    yield from recovered_messages

    if pinned_message is not None:
        yield pinned_message


def _iter_chat_messages(  # noqa: C901 — live reconnect and key-refresh paths are intrinsic to the stream loop
    downloader: KickChatDownloader,
    username: str,
    channel_id: str,
    chatroom_id: str,
    request: ChatRequest,
    diagnostics: _KickLiveDiagnostics,
    *,
    transport_factory: Callable[[], _KickTransport] | None = None,
    frame_iterator: Callable[[_KickTransport], Generator[JSONDict, None, None]]
    | None = None,
    control: KickLiveIterator | None = None,
) -> Generator[dict[str, Any], None, None]:
    """Yield normalized live chat messages for a channel."""
    msg_filter = MessageFilter.from_request(MESSAGE_GROUPS, request)
    recovery = LiveHistoryRecovery(
        chatroom_id, allow_untagged=transport_factory is not None
    )
    if transport_factory is None:
        public_events = any(
            kind != "text_message" and msg_filter.should_add({"message_type": kind})
            for kinds in MESSAGE_GROUPS.values()
            for kind in kinds
        )
        transport_factory = partial(
            KickPublicTransport,
            public_events=public_events,
            username=username,
            channel_id=channel_id,
            trust_env=getattr(getattr(downloader, "session", None), "trust_env", True),
            http_timeout=downloader._http_timeout,
            proxy=dict(
                getattr(getattr(downloader, "session", None), "proxies", {}) or {}
            )
            or None,
            diagnostic_callback=diagnostics.increment,
            snapshot_retry=PublicSnapshotRetry() if public_events else None,
        )
    frame_iterator = frame_iterator or read_frames

    seen_message_cache = _SeenMessageCache(limit=_KICK_LIVE_SEEN_MESSAGE_LIMIT)
    deleted_message_cache = _DeletedMessageCache()
    successful_frame_capture = BoundedSampleCapture(
        _SUCCESSFUL_FRAME_CAPTURE_ENV, _SUCCESSFUL_FRAME_CAPTURE_LIMIT
    )
    started_timestamp = int(time() * 1_000_000)

    def emit(message: JSONDict, *, source: str, before_live: bool = False) -> bool:
        # Live progress belongs to observe_frame. History advances even for
        # duplicates and filtered messages.
        if source != "live":
            recovery.observe_history(message)
        if live_only() and (before_live or recovery.precedes_sample(message, source)):
            # A live-only retrieval learns from history that it must not deliver.
            # Its ID stays unseen: the same message may still arrive live.
            deleted_message_cache.observe(message)
            diagnostics.increment(f"{source}_filtered_count")
            return False
        if seen_message_cache.is_duplicate_live_id(message.get("message_id")):
            diagnostics.increment(f"{source}_duplicate_count")
            return False
        deleted_message_cache.observe(message)
        if not msg_filter.should_add(message):
            diagnostics.increment(f"{source}_filtered_count")
            return False
        diagnostics.increment(f"{source}_emitted_count")
        return True

    # Ordinary preload failures are best-effort; resource failures are terminal.
    try:
        yield from (
            message
            for message in _iter_preloaded_chat(downloader, channel_id, username)
            if emit(message, source="preloaded")
        )
    except KickResourceLimit:
        diagnostics.summary["history_complete"] = False
        raise

    if control is not None and control.stopped.is_set():
        return

    recovery.prepare_startup(started_timestamp)

    # Live WebSocket feed with reconnect.
    open_transport = partial(
        _open_subscribed_transport,
        downloader,
        chatroom_id,
        request,
        transport_factory,
        control=control,
    )
    transport = open_transport()
    consecutive_connection_failures = 0
    pusher_error_recoveries = 0
    try:
        while True:
            if control is not None and control.stopped.is_set():
                return
            try:
                for frame in frame_iterator(transport):
                    if control is not None and control.stopped.is_set():
                        return
                    rest_snapshot = frame.get("source") == "public_rest"
                    # A decoded application frame proves this connection made
                    # progress, even when it is not a chat-message event.
                    if (
                        not str(frame.get("event", "")).startswith("pusher")
                        and not rest_snapshot
                    ):
                        consecutive_connection_failures = 0
                    received_timestamp = diagnostics.record_frame(
                        synthetic=rest_snapshot
                    )
                    live_message = dispatch_event(
                        frame,
                        record_diagnostic=diagnostics.increment,
                        received_timestamp=received_timestamp,
                    )
                    if recovery.confirms_chat(frame) and observe_live(
                        active=True, source=transport
                    ):
                        recovery.begin_sample()
                    window = recovery.observe_frame(
                        frame, live_message, received_timestamp
                    )
                    if window is not None:
                        gap = window.uncovered_microseconds
                        diagnostics.record_backfill_gap(gap)
                        if gap:
                            log(
                                "warning",
                                "Kick reconnect backfill starts "
                                f"{gap / 1_000_000:.3f}s after the last chat "
                                "checkpoint. Messages in that interval may be missing.",
                            )
                        source = (
                            "startup_backfill"
                            if window.startup
                            else "reconnect_backfill"
                        )
                        for backfilled_message in _iter_reconnect_backfill(
                            downloader,
                            channel_id,
                            username,
                            window,
                            request,
                            record_diagnostic=diagnostics.increment,
                            cancelled=control.stopped if control is not None else None,
                        ):
                            if emit(backfilled_message, source=source):
                                yield backfilled_message
                    if live_message is not None:
                        if "timestamp" not in live_message:
                            live_message.setdefault(
                                "received_timestamp",
                                received_timestamp,
                            )
                        if successful_frame_capture.enabled:
                            prefix = (
                                "kick-rest-snapshot-"
                                if rest_snapshot
                                else "kick-websocket-frame-"
                            )
                            for label in _successful_frame_labels(live_message):
                                successful_frame_capture.capture(prefix + label, frame)
                        if not rest_snapshot:
                            pusher_error_recoveries = 0
                        # A bounded live-only retrieval marks setup snapshots.
                        before_live = rest_snapshot and "before_live" in frame
                        if emit(live_message, source="live", before_live=before_live):
                            yield live_message
            except (ConnectionError, KickError) as error:
                observe_live(active=False, source=transport)
                transport.close()
                if control is not None and control.stopped.is_set():
                    return
                if isinstance(error, (KickRealtimeRejected, KickResourceLimit)):
                    diagnostics.summary["history_complete"] = False
                    raise
                force_discover = isinstance(error, KickError)
                if force_discover:
                    pusher_error_recoveries += 1
                    if pusher_error_recoveries > 1:
                        raise
                    failure_count = pusher_error_recoveries
                    provider = "Kick realtime"
                    counter = "pusher_key_recovery_count"
                else:
                    # Shutdown returned above; only unexpected disconnects reach here.
                    logger.debug(
                        "Kick WebSocket disconnected unexpectedly (%s); "
                        "reconnecting: %s",
                        disconnect_details(error),
                        error,
                    )
                    consecutive_connection_failures += 1
                    failure_count = consecutive_connection_failures
                    provider = "Kick WebSocket"
                    counter = "websocket_reconnect_count"
                wait_for_reconnect(
                    failure_count, error=error, request=request, provider=provider
                )
                transport = open_transport(force_discover=force_discover)
                if force_discover:
                    log(
                        "warning",
                        "Reopened the Kick realtime transport after a provider error.",
                    )
                diagnostics.increment(counter)
                recovery.expect_reconnect()
            else:
                break
    finally:
        observe_live(active=False, source=transport)
        transport.close()
