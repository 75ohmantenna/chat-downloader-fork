# SPDX-License-Identifier: MIT

"""Run one URL request inside a child process.

The working thread owns the downloader and the chat. It closes the chat first
and then the downloader. The supervising thread only reads state, stops the source
and sends the result, so a blocked provider call never delays a reply.
"""

from __future__ import annotations

import resource
import time
from contextlib import closing, suppress
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING, Any

from chat_downloader.chat_downloader import ChatDownloader
from chat_downloader.models import ChatRequest
from chat_downloader.runtime.capture_manifest import (
    effective_window,
    has_record_loss,
    is_completed_replay,
    replay_history_complete,
)
from chat_downloader.runtime.site_dispatch import public_access_policies
from chat_downloader.utils.retrieval_policy import (
    RetrievalLimits,
    RetrievalPolicy,
    install_policy,
)
from chat_downloader.utils.timed_generator import (
    _POLLING_STOP_EVENT,
    _PollingCancelled,
)

from . import limits
from .collector import Collector
from .query import MICROSECONDS, ChatQuery, clean_text, iso_time, read_row
from .stats import ChatStatistics

if TYPE_CHECKING:
    from collections.abc import Mapping

    from chat_downloader.sites.models import Chat

# Smaller start times are seconds from the start of a recording.
_FIRST_EPOCH_START = 1_000_000 * MICROSECONDS
_EXHAUSTED_SHARE = 0.95


def _address_space_was_exhausted() -> bool:
    """Whether this process ever came close to the limit that its bootstrap set."""
    ceiling, _hard = resource.getrlimit(resource.RLIMIT_AS)
    if ceiling == resource.RLIM_INFINITY:
        return False
    status = Path("/proc/self/status").read_text(encoding="ascii")
    peak = status.partition("VmPeak:")[2].split(maxsplit=1)[0]
    return int(peak) * limits.KIB > ceiling * _EXHAUSTED_SHARE


class LiveSample:
    """Time one live sample from the moment its source is established."""

    def __init__(self, setup_ends: float, duration: float) -> None:
        """Require a start before ``setup_ends`` on the monotonic clock."""
        self._duration = duration
        self._lock = Lock()
        self._setup_ends = setup_ends
        self._ends: float | None = None
        self._since: float | None = None
        self._observed = 0.0
        self.interrupted = False

    def observing(self, active: bool) -> None:  # noqa: FBT001 — policy callback
        """Record that the live source was established or lost; may repeat.

        A report after the setup time, or after the end of the sample, is late.
        """
        now = time.monotonic()
        with self._lock:
            if now >= (self._setup_ends if self._ends is None else self._ends):
                return
            if active and self._since is None:
                self._since = now
                if self._ends is None:
                    self._ends = now + self._duration
            elif not active and self._since is not None:
                self._observed += now - self._since
                self._since = None
                self.interrupted = True

    def observed_seconds(self) -> float:
        """Return the time spent connected within the sample, without gaps."""
        with self._lock:
            observed = self._observed
            if self._ends is not None and self._since is not None:
                observed += min(time.monotonic(), self._ends) - self._since
            return round(observed, 1)

    def outcome(self) -> str | None:
        """Return why the sample is over, or None while it runs."""
        now = time.monotonic()
        if self._ends is None:
            return "not_connected" if now >= self._setup_ends else None
        return "duration_reached" if now >= self._ends else None


class Retrieval:
    """One request to a provider, bounded by a process-wide policy."""

    def __init__(self, job: Mapping[str, Any]) -> None:
        """Prepare the request that the server has already validated."""
        self._setup_only = job["tool"] == "get_stream_info"
        self._is_clip = job["kind"] == "clip"
        self._access = public_access_policies()[job["site"]]
        self._sample: LiveSample | None = None
        if (duration := job.get("duration_seconds")) is not None:
            # The time that this process needed to start counts as setup.
            started = job["deadline"] - job["timeout_seconds"]
            self._sample = LiveSample(started + limits.MONITOR_SETUP_SECONDS, duration)
        self._before_observation = 0
        self._chat: Chat | None = None
        self._stop = Event()
        self._timeout = job["timeout_seconds"]
        self._max_scan = job.get("max_scan")
        self._request = ChatRequest(
            url=job["url"],
            start_time=job.get("start_time"),
            end_time=job.get("end_time"),
            max_attempts=limits.MAX_ATTEMPTS,
            retry_timeout=None,
            interruptible_retry=False,
            message_groups=["all"],
        )
        types = job.get("message_types")
        bucket_seconds = job.get("bucket_seconds")
        self.collector = Collector(
            ChatQuery(
                keyword=job.get("keyword"),
                author=job.get("author"),
                types=None if types is None else frozenset(types),
            ),
            max_messages=job.get("max_messages", 0),
            statistics=(
                None
                if bucket_seconds is None
                else ChatStatistics(
                    bucket_seconds, peaks=0, filters=self._access.message_types
                )
            ),
            full_reason=job.get("full_reason"),
            describe=self._describe,
        )
        self._policy = RetrievalPolicy(
            RetrievalLimits(
                records=limits.MAX_UPSTREAM_RECORDS,
                received_bytes=limits.MAX_RECEIVED_BYTES,
                body_bytes=limits.MAX_BODY_BYTES,
                replay_bytes=limits.MAX_REPLAY_BYTES,
            ),
            stop=self._finish,
            live_only=self._sample is not None,
            monitor_statuses=(
                None if self._sample is None else self._access.monitor_statuses
            ),
            observing=None if self._sample is None else self._sample.observing,
            before_change=None if self._sample is None else self._end_sample,
        )

    def run(self) -> None:
        """Retrieve until a cause stops the call, then close chat and downloader."""
        _POLLING_STOP_EVENT.set(self._stop)
        install_policy(self._policy)
        with closing(
            ChatDownloader(
                proxy="",
                connect_timeout=min(limits.CONNECT_TIMEOUT_SECONDS, self._timeout),
                read_timeout=min(limits.READ_TIMEOUT_SECONDS, self._timeout),
            )
        ) as downloader:
            try:
                chat = downloader.get_chat_request(self._request)
            except (Exception, _PollingCancelled) as error:  # noqa: BLE001 — reported as a fixed reason
                self._fail(error)
                return
            with closing(chat):
                try:
                    self._consume(chat)
                except (Exception, _PollingCancelled) as error:  # noqa: BLE001 — reported as a fixed reason
                    self._fail(error)

    def _finish(self, reason: str) -> None:
        """Stop for a cause in the provider, unless the sample was over before."""
        self.tick()
        self.collector.finish(reason)

    def _fail(self, error: BaseException) -> None:
        limited = isinstance(error, MemoryError)
        # Without memory, a provider can also fail to start a thread, for example.
        limited = limited or _address_space_was_exhausted()
        self._finish("resource_limit" if limited else "provider_error")

    def _consume(self, chat: Chat) -> None:
        self._chat = chat
        if self._setup_only:
            self.collector.finish("completed")
        # A stream that cannot be sampled must not be read at all, nor may a clip
        # without a recording: its chat would be that of the running stream.
        self.tick()
        if self._is_clip and chat.status not in self._access.replay_statuses:
            self.collector.finish("replay_unavailable")
        if self.collector.done.is_set() or self._stop.is_set():
            return
        for message in chat:
            self._accept(chat, message)
            if self.collector.done.is_set():
                return
        self._finish(self._exhausted(chat))

    def _accept(self, chat: Chat, message: Mapping[str, object]) -> None:
        self.tick()
        if self._sample is not None and not self._policy.delivering:
            self._before_observation += 1
            return
        row = read_row(message)
        if row.offset is not None and chat.status not in self._access.replay_statuses:
            # Without a recording, this time counts from the start of the call.
            row = replace(row, offset=None)
        self.collector.add(row)
        if self._max_scan is not None and self.collector.scanned >= self._max_scan:
            self.collector.finish("scan_limit")

    def tick(self) -> None:
        """End a live sample that is over or that follows no live stream."""
        if self._sample is None:
            return
        chat = self._chat
        reason = self._sample.outcome()
        if chat is not None:
            if chat._metadata_pending:
                if reason == "not_connected":
                    reason = "discovery_unresolved"
            elif reason is None and chat.status not in self._access.monitor_statuses:
                reason = "not_live"
        if reason is not None:
            self.collector.finish(reason)

    def _end_sample(self) -> None:
        """Freeze a sample that is over before its provider changes anything.

        The supervising thread notices the end a little later. What happens until
        then must not count, whether it makes the sample better or worse.
        """
        if self._sample is not None and self._sample.outcome() is not None:
            self.tick()

    def cancel(self) -> None:
        """Stop the provider's waits from the supervising thread."""
        self._stop.set()
        source = None if self._chat is None else self._chat.chat
        request_stop = getattr(source, "request_stop", None)
        if callable(request_stop):
            with suppress(OSError, RuntimeError, ValueError):
                request_stop()

    def _exhausted(self, chat: Chat) -> str:
        """Say why a provider had no more messages."""
        reason = chat.diagnostics.get("termination_reason", "completed")
        if not replay_history_complete(reason, chat.diagnostics):
            stalled = reason == "pagination_stalled"
            return "pagination_stalled" if stalled else "incomplete_history"
        if is_completed_replay(chat):
            return "completed"
        live = chat._metadata_pending or chat.status in self._access.monitor_statuses
        return "stream_ended" if live else "replay_not_final"

    def _describe(self, reason: str) -> dict[str, object]:
        """Add source, metadata and completeness when the result is frozen."""
        # Read this first: a provider reports lost input before it releases it.
        caught_up = self._policy.caught_up
        chat = self._chat
        diagnostics = {} if chat is None else chat.diagnostics
        record_loss = (
            self._policy.record_loss
            or has_record_loss(diagnostics)
            or any(diagnostics.get(name) for name in self._access.live_loss_fields)
        )
        described: dict[str, object] = {
            "record_loss": record_loss,
            "partial": reason != "completed" or record_loss,
            "upstream_records": self._policy.records,
            "stream": None if chat is None else self._metadata(chat),
            "window": (
                None
                if reason == "replay_unavailable"
                else effective_window(chat, self._request.as_dict())
            ),
        }
        if self._setup_only:
            described["partial"] = reason != "completed"
        if self._sample is not None:
            described |= {
                "partial": (
                    reason != "duration_reached"
                    or record_loss
                    or self._sample.interrupted
                    or not caught_up
                ),
                "observed_seconds": self._sample.observed_seconds(),
                "before_observation": self._before_observation,
            }
        return described

    def _metadata(self, chat: Chat) -> dict[str, object] | None:
        """Return the fields of a stream, or None if a channel search has found none.

        A field without a value is unknown.
        """
        duration = chat._recording_duration
        fields: dict[str, object] = {
            "id": _identifier(chat.id),
            "title": _text(chat.title, limits.MAX_TITLE_CHARS),
            "status": _text(chat.status),
            "video_type": _text(chat.video_type),
            "duration_seconds": _seconds(
                chat.duration if duration is None else duration
            ),
            "is_live": chat.status in self._access.broadcasting_statuses,
            "is_completed_replay": is_completed_replay(chat),
            "started_at": _started_at(chat),
        }
        # A channel search may drop its stream while these fields are read.
        return None if chat._metadata_pending else fields


def _text(value: object, limit: int = limits.MAX_NAME_CHARS) -> str | None:
    return clean_text(value, limit) if isinstance(value, str) and value else None


def _identifier(value: object) -> str | None:
    """Return an ID as it is, or None: a changed one would name something else."""
    limit = limits.MAX_ID_CHARS
    return value if isinstance(value, str) and _text(value, limit) == value else None


def _seconds(value: float | None) -> float | None:
    """Return a duration, or None for a number that cannot be one."""
    if value is None or not 0 <= value <= limits.MAX_OFFSET_SECONDS:
        return None
    return value


def _started_at(chat: Chat) -> str | None:
    start = chat._recording_start_time
    if start is None:
        start = chat.start_time
    if start is None or not _FIRST_EPOCH_START <= start < 253_402_300_800_000_000:
        return None
    return iso_time(int(start))
