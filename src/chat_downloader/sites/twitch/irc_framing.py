# SPDX-License-Identifier: MIT

"""Frame Twitch IRC socket bytes before decoding them."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from chat_downloader.debugging import log
from chat_downloader.utils.retrieval_policy import (
    active_policy,
    observe_live,
    report_loss,
)

from .constants import ACTION_TYPE_REMAPPING, IRC_ANONYMOUS_NICK

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping


class DamagedLine(str):
    """A line in which a policy made the framer replace bytes that are no text."""

    __slots__ = ()


class _IrcFramer:
    """Assemble bounded CRLF-delimited lines for one IRC connection."""

    def __init__(self, max_frame_bytes: int) -> None:
        self._max_frame_bytes = max_frame_bytes
        self._line = bytearray()
        self._pending_cr = False
        self._discarding = False

    def inside_line(self) -> bool:
        """Report whether the input so far ends before the end of a line."""
        return bool(self._line) or self._pending_cr or self._discarding

    def feed(self, chunk: bytes) -> Iterator[str | None]:
        """Yield decoded lines, or None for each oversized line's delimiter."""
        # A trailing CR is payload only if the next byte is not LF.
        if self._pending_cr:
            chunk = b"\r" + chunk
        self._pending_cr = chunk.endswith(b"\r")
        if self._pending_cr:
            chunk = chunk[:-1]

        start = 0
        while start < len(chunk):
            boundary = chunk.find(b"\r\n", start)
            stop = len(chunk) if boundary == -1 else boundary
            self._append(chunk, start, stop)
            if boundary == -1:
                break

            frame = None if self._discarding else self._decoded()
            self._line.clear()
            self._discarding = False
            yield frame
            start = boundary + 2

    def _decoded(self) -> str:
        if active_policy() is None:
            return self._line.decode("utf-8", "ignore")
        try:
            return self._line.decode("utf-8")
        except UnicodeDecodeError:
            report_loss()
            # Leave the damage visible: a shortened name could match another one.
            return DamagedLine(self._line.decode("utf-8", "replace"))

    def _append(self, chunk: bytes, start: int, stop: int) -> None:
        if self._discarding:
            return
        if len(self._line) + stop - start > self._max_frame_bytes:
            self._line.clear()
            self._discarding = True
            report_loss()
            log(
                "warning",
                f"IRC line exceeded {self._max_frame_bytes} bytes; "
                "discarding through its next CRLF.",
            )
            return
        self._line.extend(chunk[start:stop])


def is_reconnect(match: re.Match[str]) -> bool:
    """Report whether a matched line asks the client to reconnect."""
    return bool(match["reconnect"]) or match[2] == "RECONNECT"


def _is_moved(match: re.Match[str]) -> bool:
    """Whether the parser moves the item of this line behind the others."""
    action = match[2] or ""
    return is_reconnect(match) or (
        ACTION_TYPE_REMAPPING.get(action, action) == "reconnect"
    )


def _departure_from(channel: str) -> re.Pattern[str]:
    """Match the line that takes this client out of its channel."""
    return re.compile(
        rf"(?:@\S+ +)?:{IRC_ANONYMOUS_NICK}(?:!\S*)? +PART +"
        rf":?#{re.escape(channel)}(?!\S)",
        re.IGNORECASE,
    )


class _ObservationStart:
    """Report the live source once the read that confirmed it is delivered.

    That read can end inside a line. The line then belongs to it, although only
    the next read completes the line. The source is lost when the server removes
    this client from the channel. Without a policy nothing is tracked.
    """

    def __init__(self, framer: _IrcFramer, channel: str) -> None:
        self._framer = framer
        self._observing = active_policy() is None
        self._confirmed = self._line_completed = self._departed = False
        self._early_line: str | None = None
        self._departure = None if self._observing else _departure_from(channel)

    def lines(self, frames: Iterator[str | None]) -> Iterator[str | None]:
        """Pass on all lines, noting the ones that decide about the source."""
        return frames if active_policy() is None else self._watch(frames)

    def _watch(self, frames: Iterator[str | None]) -> Iterator[str | None]:
        for frame in frames:
            if self._confirmed and not self._line_completed:
                self._early_line, self._line_completed = frame, True
            if frame and self._departure and self._departure.match(frame):
                self._departed = True
            yield frame

    def require_channel(self) -> None:
        """End the connection if one of the lines removed it from the channel."""
        if self._departed:
            msg = "Twitch IRC left the channel; reconnecting."
            raise ConnectionError(msg)

    def deliver[T: Mapping[str, object]](
        self, items: list[T], matches: list[re.Match[str]]
    ) -> Iterable[T]:
        """Return the items of one read, with the report behind an early one."""
        if self._observing or not self._line_completed:
            return items
        early = matches[0].string is self._early_line and not _is_moved(matches[0])
        return self._report_before(items, int(early))

    def _report_before[T: Mapping[str, object]](
        self, items: list[T], first: int
    ) -> Iterator[T]:
        for index, item in enumerate(items):
            # A reconnect request ends the connection, so nothing starts with it.
            if index == first and item.get("action_type") != "reconnect":
                self._report()
            yield item

    def read_delivered(self, *, confirmed: bool) -> None:
        """Note the confirmation, which holds from the next complete line on."""
        self._confirmed = confirmed
        if confirmed and not self._framer.inside_line():
            self._line_completed = True
        self._report()

    def _report(self) -> None:
        if self._line_completed and not (self._observing or self._departed):
            self._observing = True
            self._early_line = None
            observe_live(active=True)
