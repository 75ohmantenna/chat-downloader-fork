# SPDX-License-Identifier: MIT

"""Collect one call's bounded result and freeze it at the first stop cause."""

from __future__ import annotations

from contextlib import contextmanager
from threading import Event, RLock
from typing import TYPE_CHECKING

from .query import project

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from .query import ChatQuery, ChatRow
    from .stats import ChatStatistics


class Collector:
    """Share one result between the working thread and the supervising thread.

    The first ``finish`` decides the stop reason and builds the result under the
    lock. Later messages and causes change nothing. Without memory for the result,
    the next ``finish`` builds it, still with the first reason.
    """

    def __init__(
        self,
        query: ChatQuery,
        *,
        max_messages: int,
        statistics: ChatStatistics | None = None,
        full_reason: str | None = None,
        describe: Callable[[str], dict[str, object]],
    ) -> None:
        """Prepare a call.

        ``full_reason`` stops the call at ``max_messages``; without it, scanning
        goes on for the statistics. ``describe`` adds the source's own fields at
        the moment the result is frozen.
        """
        self._lock = RLock()
        self._reason: str | None = None
        self._broken: Exception | None = None
        self.done = Event()
        self.result: dict[str, object] = {}
        self.scanned = 0
        self._matched = 0
        self._with_offset = 0
        self._with_timestamp = 0
        self._malformed_fields = 0
        self._messages: list[dict[str, object]] = []
        self._query = query
        self._max_messages = max_messages
        self._statistics = statistics
        self._full_reason = full_reason
        self._describe = describe

    @contextmanager
    def changing(self) -> Generator[None]:
        """Make one change that a result contains either whole or not at all.

        A change that fails halfway leaves counts that disagree with each other.
        No result can be built from them, so ``finish`` then raises the error.
        """
        with self._lock:
            try:
                yield
            except Exception as error:
                self._broken = error
                raise

    def add(self, row: ChatRow) -> None:
        """Count one message unless the result is already frozen."""
        with self.changing():
            if self.done.is_set():
                return
            self.scanned += 1
            self._malformed_fields += row.malformed
            if not self._query.matches(row):
                return
            self._matched += 1
            self._with_offset += row.offset is not None
            self._with_timestamp += row.timestamp is not None
            if self._statistics is not None:
                self._statistics.add(row)
            if len(self._messages) < self._max_messages:
                self._messages.append(project(row))
            if (
                self._full_reason is not None
                and len(self._messages) >= self._max_messages
            ):
                self.finish(self._full_reason)

    def finish(self, reason: str) -> None:
        """Freeze the result, if no other cause came first."""
        with self._lock:
            if self.done.is_set():
                return
            if self._broken is not None:
                raise self._broken
            reason = self._reason = self._reason or reason
            result: dict[str, object] = {
                "stop_reason": reason,
                "messages": self._messages,
                "scanned": self.scanned,
                "matched": self._matched,
                "untimed": self._matched - max(self._with_offset, self._with_timestamp),
                "malformed_fields": self._malformed_fields,
                **self._describe(reason),
            }
            if self._statistics is not None:
                result["statistics"] = self._statistics.summary()
            self.result = result
            self.done.set()
