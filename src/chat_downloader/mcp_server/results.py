# SPDX-License-Identifier: MIT

"""Turn a child's raw result into output that always fits one protocol frame."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, ValidationError

from .cursors import Position  # noqa: TC001 — pydantic reads it at run time
from .errors import Failure, ToolFailure
from .limits import MAX_FRAME_BYTES
from .outputs import (
    Activity,
    AuthorCount,
    Bucket,
    Message,
    Outcome,
    Statistics,
    StopReason,
    Stream,
    TypeCount,
    Window,
)
from .query import MICROSECONDS, iso_time, shorten
from .stats import halve

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

# Room for the envelope and for the longest accepted request ID.
_ENVELOPE_BYTES = 2048
_SHORT_TITLE_CHARS = 40
_FEW_AUTHORS = 3
_FEW_TYPES = 10
_FEW_PEAKS = 3


class Raw(BaseModel):
    """Data from a child process, which must have exactly the expected form."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class RawHistogram(Raw):
    """Counts by bucket index."""

    bucket_seconds: int
    buckets: list[tuple[int, int]]


class RawStatistics(Raw):
    """Statistics of one call."""

    time_basis: Literal["offset", "timestamp"] | None
    activity: RawHistogram
    peaks: RawHistogram
    unique_authors: int
    untracked_author_messages: int
    authors: list[tuple[str, int]]
    types: list[tuple[str, int]]
    other_types: int


class RawResult(Raw):
    """What both kinds of child report."""

    stop_reason: StopReason
    partial: bool
    record_loss: bool
    scanned: int
    matched: int
    untimed: int
    malformed_fields: int
    messages: list[Message]
    statistics: RawStatistics | None = None


class RawRetrieval(RawResult):
    """The result of one provider request."""

    upstream_records: int
    stream: Stream | None
    window: Window | None
    observed_seconds: float = 0.0
    before_observation: int = 0


class RawIssues(Raw):
    """Unreadable archive records by cause."""

    invalid_jsonl: int
    non_object_record: int
    oversized_record: int
    changed_record: int


class RawArchive(RawResult):
    """The result of one archive scan."""

    position: Position
    size: int | None
    records: int
    issues: RawIssues


class Header(TypedDict):
    """The fields of ``Outcome``, which every result starts with."""

    untrusted_content: Literal[True]
    stop_reason: StopReason
    partial: bool
    record_loss: bool
    truncation: list[str]


def parse_raw[R: RawResult](model: type[R], raw: Mapping[str, object]) -> R:
    """Check a child's result, because the child handled untrusted data."""
    try:
        return model.model_validate(raw)
    except ValidationError:
        raise ToolFailure(Failure.WORKER_FAILED) from None


def compact(value: Mapping[str, object]) -> str:
    """Serialize a result without spaces."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _fits(result: Mapping[str, object]) -> bool:
    """Whether a result, sent as data and again as text, fits into one frame."""
    text = compact(result)
    quoted = json.dumps(text, ensure_ascii=False)
    size = len(text.encode()) + len(quoted.encode())
    return size <= MAX_FRAME_BYTES - _ENVELOPE_BYTES


def shape(raw: RawResult, assemble: Callable[[Header], Outcome]) -> dict[str, object]:
    """Build a result, and shrink one part after another until it fits.

    ``assemble`` adds the fields of one tool to the header that all tools share.
    """
    truncation: list[str] = []

    def render() -> dict[str, object]:
        header: Header = {
            "untrusted_content": True,
            "stop_reason": raw.stop_reason,
            "partial": raw.partial,
            "record_loss": raw.record_loss,
            "truncation": truncation,
        }
        return assemble(header).model_dump(mode="json", exclude_unset=True)

    result = render()
    if _fits(result):
        return result
    for part in _reductions(raw, lambda: _fits(render()), truncation):
        if part not in truncation:
            truncation.append(part)
        result = render()
        if _fits(result):
            break
    return result


def _reductions(
    raw: RawResult, fitting: Callable[[], bool], truncation: list[str]
) -> Iterator[str]:
    """Shrink one part at a time and name it."""
    if raw.messages:
        truncation.append("messages")
        _drop_messages(raw, fitting)
        yield "messages"
    if raw.statistics is not None:
        yield from _reduce_statistics(raw.statistics)
    stream = raw.stream if isinstance(raw, RawRetrieval) else None
    if stream is not None and stream.title is not None:
        stream.title = shorten(stream.title, _SHORT_TITLE_CHARS)
        yield "title"


def _drop_messages(raw: RawResult, fitting: Callable[[], bool]) -> None:
    """Keep the longest run of messages, from the first one on, that fits."""
    messages = raw.messages
    low, high = 0, len(messages) - 1
    while low < high:
        middle = (low + high + 1) // 2
        raw.messages = messages[:middle]
        if fitting():
            low = middle
        else:
            high = middle - 1
    raw.messages = messages[:low]


def _reduce_statistics(statistics: RawStatistics) -> Iterator[str]:
    activity = statistics.activity
    activity.bucket_seconds *= 2
    activity.buckets = sorted(halve(dict(activity.buckets)).items())
    yield "activity"
    statistics.authors = statistics.authors[:_FEW_AUTHORS]
    yield "top_authors"
    dropped = statistics.types[_FEW_TYPES:]
    statistics.types = statistics.types[:_FEW_TYPES]
    statistics.other_types += sum(count for _kind, count in dropped)
    yield "types"
    statistics.peaks.buckets = statistics.peaks.buckets[:_FEW_PEAKS]
    yield "peaks"


def public_statistics(raw: RawStatistics) -> Statistics:
    """Show statistics with real interval starts instead of bucket indexes."""
    return Statistics(
        time_basis=raw.time_basis,
        unique_authors=raw.unique_authors,
        unique_authors_is_minimum=raw.untracked_author_messages > 0,
        untracked_author_messages=raw.untracked_author_messages,
        top_authors=[
            AuthorCount(author=name, messages=count) for name, count in raw.authors
        ],
        types=[TypeCount(type=kind, messages=count) for kind, count in raw.types],
        other_types=raw.other_types,
        activity=public_activity(raw.time_basis, raw.activity),
    )


def public_activity(basis: str | None, raw: RawHistogram) -> Activity:
    """Convert bucket indexes to seconds or to ISO 8601 times."""
    width = raw.bucket_seconds
    return Activity(
        bucket_seconds=width,
        buckets=[
            Bucket(
                start=iso_time(index * width * MICROSECONDS)
                if basis == "timestamp"
                else index * width,
                messages=count,
            )
            for index, count in raw.buckets
        ],
    )
