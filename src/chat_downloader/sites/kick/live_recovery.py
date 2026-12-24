# SPDX-License-Identifier: MIT

"""Plan Kick history recovery from observations of the primary chat feed."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from chat_downloader.utils.retrieval_policy import report_loss

from .constants import CHATROOM_CHANNEL_TEMPLATE, PUSHER_SUBSCRIPTION_SUCCEEDED
from .websocket_transport import SubscriptionAck

if TYPE_CHECKING:
    from chat_downloader.utils.json_types import JSONDict

_SECOND_MICROSECONDS = 1_000_000
_RECOVERY_MICROSECONDS = 10 * _SECOND_MICROSECONDS


def provider_timestamp(message: JSONDict) -> int | None:
    """Return a normalized provider timestamp in microseconds when present."""
    timestamp = message.get("timestamp")
    return timestamp if type(timestamp) is int else None


@dataclass(frozen=True, slots=True)
class HistoryWindow:
    """The inclusive interval and diagnostics for one history recovery."""

    start_timestamp: int
    end_timestamp: int
    clock_offset: int = 0
    uncovered_microseconds: int = 0
    startup: bool = False


class LiveHistoryRecovery:
    """Use chat-feed progress to bound startup and reconnect history requests."""

    def __init__(self, chatroom_id: str, *, allow_untagged: bool) -> None:
        """Allow channel-less frames from a legacy single-feed transport."""
        self._primary_channel = CHATROOM_CHANNEL_TEMPLATE.format(
            chatroom_id=chatroom_id
        )
        self._allow_untagged = allow_untagged
        self._provider_timestamp: int | None = None
        self._received_timestamp: int | None = None
        self._clock_offset = 0
        self._startup_checkpoint: int | None = None
        self._reconnect_pending = False
        self._sampling = False
        self._first_live_timestamp: int | None = None

    def _observe_provider_time(self, timestamp: int | None) -> None:
        if timestamp is not None and (
            self._provider_timestamp is None or timestamp > self._provider_timestamp
        ):
            self._provider_timestamp = timestamp

    def observe_history(self, message: JSONDict) -> None:
        """Record chat history progress independently of output filtering."""
        if message.get("message_type") != "pinned_message":
            self._observe_provider_time(provider_timestamp(message))

    def prepare_startup(self, started_timestamp: int) -> None:
        """Keep capture startup and a bounded tail of the preload snapshot."""
        earliest = started_timestamp - _RECOVERY_MICROSECONDS
        observed = self._provider_timestamp
        self._startup_checkpoint = max(
            earliest,
            min(
                started_timestamp,
                observed if observed is not None else started_timestamp,
            ),
        )

    def expect_reconnect(self) -> None:
        """Wait for the replacement primary feed before requesting history."""
        self._reconnect_pending = True
        # Only a confirmed connection may set the boundary, if none did before.
        self._sampling = False

    def confirms_chat(self, frame: JSONDict) -> bool:
        """Whether a socket acknowledged its own subscription to this chatroom."""
        return (
            isinstance(frame, SubscriptionAck)
            and frame.get("channel") == self._primary_channel
        )

    def begin_sample(self) -> None:
        """Let the next live message set the boundary of a live-only sample.

        Call this only for a confirmation that the retrieval accepted. One that
        was queued before its connection broke must not set a boundary.
        """
        self._sampling = True

    def precedes_sample(self, message: JSONDict, source: str) -> bool:
        """Whether recovered chat may be older than the confirmed subscription.

        Only the provider's own clock can order recovered chat. Until the first
        live message sets that boundary, recovered chat counts as unknown. Kick
        rounds most times to seconds, so the whole boundary second is ambiguous.
        """
        if source != "reconnect_backfill":
            return source in {"preloaded", "startup_backfill"}
        if message.get("message_type") == "pinned_message":
            return True
        boundary = self._first_live_timestamp
        timestamp = provider_timestamp(message)
        if boundary is None or timestamp is None:
            report_loss()
            return True
        return timestamp // _SECOND_MICROSECONDS <= boundary // _SECOND_MICROSECONDS

    def observe_frame(
        self,
        frame: JSONDict,
        message: JSONDict | None,
        received_timestamp: int,
    ) -> HistoryWindow | None:
        """Use a confirming frame's clock estimate before advancing chat progress."""
        channel = frame.get("channel")
        if frame.get("source") == "public_rest" or not (
            channel == self._primary_channel
            or (channel is None and self._allow_untagged)
        ):
            return None

        timestamp = provider_timestamp(message) if message is not None else None
        if timestamp is not None:
            offset = timestamp - received_timestamp
            self._clock_offset = offset if abs(offset) <= _RECOVERY_MICROSECONDS else 0

        confirms_chat = frame.get("event") == PUSHER_SUBSCRIPTION_SUCCEEDED or (
            message is not None and message.get("message_type") == "text_message"
        )
        window = self._confirm(received_timestamp) if confirms_chat else None
        if message is not None:
            if confirms_chat and self._sampling and not self._first_live_timestamp:
                self._first_live_timestamp = timestamp
            self._received_timestamp = received_timestamp
            self._observe_provider_time(timestamp)
        return window

    def _confirm(self, received_timestamp: int) -> HistoryWindow | None:
        startup = self._startup_checkpoint is not None
        if not startup and not self._reconnect_pending:
            return None

        provider_estimate = received_timestamp + self._clock_offset
        earlier = min(received_timestamp, provider_estimate)
        floor = earlier - _RECOVERY_MICROSECONDS
        end = max(received_timestamp, provider_estimate)
        checkpoint = self._startup_checkpoint
        if checkpoint is None:
            checkpoint = self._provider_timestamp
            if checkpoint is None:
                checkpoint = self._received_timestamp
            # A checkpoint ahead of either clock cannot narrow this window.
            if checkpoint is None or checkpoint >= earlier:
                start = floor
            else:
                start = max(floor, checkpoint)
        else:
            start = checkpoint

        self._startup_checkpoint = None
        self._reconnect_pending = False
        # The inclusive query recovers the entire boundary second. Measure any
        # gap from the checkpoint to the start we actually request.
        start -= start % _SECOND_MICROSECONDS
        gap = max(0, start - checkpoint) if checkpoint is not None else 0
        return HistoryWindow(
            start_timestamp=start,
            end_timestamp=end,
            clock_offset=self._clock_offset,
            uncovered_microseconds=gap,
            startup=startup,
        )
