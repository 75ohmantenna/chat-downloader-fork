# SPDX-License-Identifier: MIT

"""Normalize untrusted chat records once, then match and project them.

Provider messages and archive records share these rules. A field with the wrong
type counts as missing; it never stops a scan.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .limits import MAX_NAME_CHARS, MAX_OFFSET_SECONDS, MAX_TEXT_CHARS

if TYPE_CHECKING:
    from collections.abc import Mapping

MICROSECONDS = 1_000_000
# The last microsecond of the year 9999, which ISO 8601 output can still show.
_MAX_TIMESTAMP = 253_402_300_800 * MICROSECONDS - 1

_BREAKS = re.compile("[\t\n\r\u2028\u2029]+")
# Control, bidirectional, surrogate and invisible tag characters.
_UNSAFE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"
    "\ud800-\udfff\U000e0000-\U000e007f]"
)


def shorten(text: str, limit: int) -> str:
    """Cut long text and let it end with an ellipsis, so that everybody sees it."""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "\N{HORIZONTAL ELLIPSIS}"


def clean_text(text: str, limit: int) -> str:
    """Shorten untrusted text and replace characters that can mislead a reader."""
    text = _BREAKS.sub(" ", shorten(text, limit))
    return _UNSAFE.sub("\N{REPLACEMENT CHARACTER}", text)


def iso_time(microseconds: int) -> str:
    """Format a Unix time in microseconds as ISO 8601 UTC without any loss.

    A client can use the time of a message as a bound of an archive window.
    """
    moment = datetime.fromtimestamp(microseconds // MICROSECONDS, UTC)
    decimals = f"{microseconds % MICROSECONDS:06d}"
    # Most times have milliseconds only.
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{decimals.removesuffix('000')}Z"


@dataclass(frozen=True, slots=True)
class ChatRow:
    """The fields of one message that queries may use."""

    # Only a complete type, for filters. A longer one matches none.
    kind: str | None
    shown_kind: str | None
    text: str | None
    authors: tuple[str, ...]
    author_id: str | None
    offset: float | None
    timestamp: int | None
    malformed: int

    @property
    def author(self) -> str | None:
        """Return the name to show: the display name if there is one."""
        return self.authors[0] if self.authors else None


class _Fields:
    """Read typed fields and count the ones that had the wrong type."""

    def __init__(self) -> None:
        self.malformed = 0

    def text(self, source: Mapping[str, object], key: str) -> str | None:
        value = source.get(key)
        if value is None or isinstance(value, str):
            return value or None
        self.malformed += 1
        return None

    def number(
        self, source: Mapping[str, object], key: str, low: float, high: float
    ) -> float | None:
        value = source.get(key)
        if value is None:
            return None
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and low <= value <= high
        ):
            return value
        self.malformed += 1
        return None

    def mapping(self, source: Mapping[str, object], key: str) -> Mapping[str, object]:
        value = source.get(key)
        if isinstance(value, dict):
            return value
        self.malformed += value is not None
        return {}


def read_row(record: Mapping[str, object]) -> ChatRow:
    """Normalize one message; numbers outside sane ranges count as missing."""
    fields = _Fields()
    author = fields.mapping(record, "author")
    names = (fields.text(author, "display_name"), fields.text(author, "name"))
    kind = fields.text(record, "message_type") or ""
    timestamp = fields.number(record, "timestamp", 0, _MAX_TIMESTAMP)
    return ChatRow(
        kind=kind if 0 < len(kind) <= MAX_NAME_CHARS else None,
        shown_kind=clean_text(kind, MAX_NAME_CHARS) or None,
        text=fields.text(record, "message"),
        authors=tuple(name for name in names if name),
        author_id=fields.text(author, "id"),
        offset=fields.number(
            record, "time_in_seconds", -MAX_OFFSET_SECONDS, MAX_OFFSET_SECONDS
        ),
        timestamp=None if timestamp is None else math.floor(timestamp),
        malformed=fields.malformed,
    )


@dataclass(frozen=True, slots=True)
class Window:
    """An inclusive range. A bound excludes messages without that time."""

    start: float | None = None
    end: float | None = None

    def accepts(self, value: float | None) -> bool:
        """Whether a time lies inside this window."""
        if self.start is None and self.end is None:
            return True
        return (
            value is not None
            and (self.start is None or value >= self.start)
            and (self.end is None or value <= self.end)
        )


class ChatQuery:
    """Match messages by literal text, author, type and time."""

    def __init__(
        self,
        *,
        keyword: str | None = None,
        author: str | None = None,
        types: frozenset[str] | None = None,
        offsets: Window | None = None,
        timestamps: Window | None = None,
    ) -> None:
        """Prepare a query; None leaves a criterion out."""
        self._keyword = None if keyword is None else keyword.casefold()
        self._author = None if author is None else author.casefold()
        self._types = types
        self._offsets = offsets or Window()
        self._timestamps = timestamps or Window()

    def matches(self, row: ChatRow) -> bool:
        """Whether a message meets every criterion of this query."""
        return (
            (self._types is None or row.kind in self._types)
            and self._offsets.accepts(row.offset)
            and self._timestamps.accepts(row.timestamp)
            and (self._author is None or self._has_author(row))
            and (
                self._keyword is None
                or (row.text is not None and self._keyword in row.text.casefold())
            )
        )

    def _has_author(self, row: ChatRow) -> bool:
        return any(
            name.casefold() == self._author
            for name in (*row.authors, row.author_id)
            if name is not None
        )


def project(row: ChatRow) -> dict[str, object]:
    """Keep the few bounded fields of a message that results contain."""
    message: dict[str, object] = {}
    if row.offset is not None:
        message["offset"] = row.offset
    if row.timestamp is not None:
        message["timestamp"] = iso_time(row.timestamp)
    if row.shown_kind is not None:
        message["type"] = row.shown_kind
    if row.author is not None:
        message["author"] = clean_text(row.author, MAX_NAME_CHARS)
    if row.text is not None:
        message["text"] = clean_text(row.text, MAX_TEXT_CHARS)
        if len(row.text) > MAX_TEXT_CHARS:
            message["text_cut"] = True
    return message
