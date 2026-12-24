# SPDX-License-Identifier: MIT

"""Count participation, types and activity in bounded memory."""

from __future__ import annotations

import hashlib
import heapq
import math
from typing import TYPE_CHECKING

from .limits import (
    MAX_LISTED_AUTHORS,
    MAX_LISTED_BUCKETS,
    MAX_LISTED_TYPES,
    MAX_NAME_CHARS,
    MAX_TRACKED_AUTHORS,
    MAX_TRACKED_BUCKETS,
    MAX_TRACKED_TYPES,
)
from .query import MICROSECONDS, clean_text

if TYPE_CHECKING:
    from .query import ChatRow


def halve(buckets: dict[int, int]) -> dict[int, int]:
    """Merge neighbours, which equals counting again at twice the width."""
    merged: dict[int, int] = {}
    for index, count in buckets.items():
        merged[index // 2] = merged.get(index // 2, 0) + count
    return merged


class Histogram:
    """Count events in buckets whose width doubles when there are too many."""

    def __init__(self, width: int) -> None:
        """Start with buckets of ``width`` seconds."""
        self.width = width
        self.total = 0
        self.buckets: dict[int, int] = {}

    def add(self, index: int) -> None:
        """Count one event by its bucket index at the current width."""
        self.total += 1
        self.buckets[index] = self.buckets.get(index, 0) + 1
        while len(self.buckets) > MAX_TRACKED_BUCKETS:
            self.buckets = halve(self.buckets)
            self.width *= 2

    def activity(self) -> dict[str, object]:
        """Return non-empty buckets, merged until few enough for a result."""
        width, buckets = self.width, self.buckets
        while len(buckets) > MAX_LISTED_BUCKETS:
            width, buckets = width * 2, halve(buckets)
        return {"bucket_seconds": width, "buckets": sorted(buckets.items())}

    def peaks(self, count: int) -> dict[str, object]:
        """Return the busiest buckets, earlier ones first among equals."""
        busiest = heapq.nsmallest(
            count, self.buckets.items(), key=lambda item: (-item[1], item[0])
        )
        return {"bucket_seconds": self.width, "buckets": busiest}


class ChatStatistics:
    """Accumulate the statistics of all matched messages of one call."""

    def __init__(
        self, bucket_seconds: int, peaks: int, filters: frozenset[str] | None = None
    ) -> None:
        """Count by offset and by timestamp until one proves better.

        ``filters`` has the types that a filter accepts, or None if it takes any.
        """
        self._offsets = Histogram(bucket_seconds)
        self._timestamps = Histogram(bucket_seconds)
        self._peaks = peaks
        self._filters = filters
        self._types: dict[str, int] = {}
        self._other_type_messages = 0
        self._authors: dict[bytes, int] = {}
        self._names: dict[bytes, str] = {}
        self._untracked_author_messages = 0

    def add(self, row: ChatRow) -> None:
        """Count one matched message."""
        if row.offset is not None:
            self._offsets.add(math.floor(row.offset / self._offsets.width))
        if row.timestamp is not None:
            width = self._timestamps.width * MICROSECONDS
            self._timestamps.add(row.timestamp // width)
        # A count needs a name that a client can use as a filter again.
        kind = row.kind if row.kind == row.shown_kind else None
        if (
            kind is not None
            and (self._filters is None or kind in self._filters)
            and (kind in self._types or len(self._types) < MAX_TRACKED_TYPES)
        ):
            self._types[kind] = self._types.get(kind, 0) + 1
        else:
            self._other_type_messages += 1
        self._add_author(row)

    def _add_author(self, row: ChatRow) -> None:
        identity = row.author_id or row.author
        if identity is None:
            return
        # The name of one author can look like the ID of another.
        source = b"id" if row.author_id else b"name"
        # A digest bounds the memory that one long identity can use.
        key = hashlib.blake2b(
            identity.encode("utf-8", "surrogatepass"), digest_size=16, person=source
        ).digest()
        if key in self._authors:
            self._authors[key] += 1
        elif len(self._authors) < MAX_TRACKED_AUTHORS:
            self._authors[key] = 1
            self._names[key] = clean_text(row.author or identity, MAX_NAME_CHARS)
        else:
            self._untracked_author_messages += 1

    def summary(self) -> dict[str, object]:
        """Return bounded statistics for a result."""
        use_offsets = self._offsets.total >= self._timestamps.total
        histogram = self._offsets if use_offsets else self._timestamps
        basis = "offset" if use_offsets else "timestamp"
        types = sorted(self._types.items(), key=lambda item: (-item[1], item[0]))
        listed = types[:MAX_LISTED_TYPES]
        authors = heapq.nlargest(
            MAX_LISTED_AUTHORS, self._authors.items(), key=lambda item: item[1]
        )
        return {
            "time_basis": basis if histogram.total else None,
            "activity": histogram.activity(),
            "peaks": histogram.peaks(self._peaks),
            "unique_authors": len(self._authors),
            "untracked_author_messages": self._untracked_author_messages,
            "authors": [(self._names[key], count) for key, count in authors],
            "types": listed,
            "other_types": self._other_type_messages
            + sum(count for _kind, count in types[MAX_LISTED_TYPES:]),
        }
