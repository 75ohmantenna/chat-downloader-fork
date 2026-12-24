# SPDX-License-Identifier: MIT

"""Strict argument models. Clients see their JSON schemas."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, LiteralString, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)
from pydantic_core import PydanticCustomError

from . import limits

_OWN_ERROR = "chat_downloader"
# Python accepts more forms. It cuts further decimals off and carries over the
# minutes of an impossible offset, which would silently move a window.
_TIME_PATTERN = (
    "^[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"T([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9](\.[0-9]{1,6})?)?"
    "(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$"
)
_TIME_REASON = (
    "is not an ISO 8601 time with a UTC offset and at most six decimals, "
    "such as 2026-05-01T12:00:00Z"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _fail(text: LiteralString) -> PydanticCustomError:
    """Build an error whose text is safe to show, because it is ours."""
    return PydanticCustomError(_OWN_ERROR, text)


def _existing_time(value: str) -> str:
    """Refuse days that no month has."""
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise _fail(_TIME_REASON) from None
    return value


Query = Annotated[str, Field(min_length=1, max_length=limits.MAX_QUERY_CHARS)]
TypeName = Annotated[str, Field(min_length=1, max_length=limits.MAX_NAME_CHARS)]
TypeNames = Annotated[
    list[TypeName], Field(min_length=1, max_length=limits.MAX_TYPE_FILTERS)
]
Seconds = Annotated[
    float, Field(ge=-limits.MAX_OFFSET_SECONDS, le=limits.MAX_OFFSET_SECONDS)
]
Moment = Annotated[
    str,
    Field(max_length=40, pattern=_TIME_PATTERN),
    AfterValidator(_existing_time),
]
Timeout = Annotated[
    int,
    Field(
        ge=limits.MIN_TIMEOUT_SECONDS,
        le=limits.MAX_TIMEOUT_SECONDS,
        description="Total time for this call, including setup and retries.",
    ),
]
MaxMessages = Annotated[int, Field(ge=1, le=limits.MAX_MESSAGES)]
MaxScan = Annotated[
    int,
    Field(ge=1, le=limits.MAX_SCAN, description="Stop after this many messages."),
]
BucketSeconds = Annotated[
    int,
    Field(
        ge=1,
        le=limits.MAX_BUCKET_SECONDS,
        description="Smallest activity interval. It doubles if there are too many.",
    ),
]


class Arguments(BaseModel):
    """Reject unknown arguments, conversions and non-finite numbers."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class UrlArguments(Arguments):
    """Arguments of every tool that contacts a provider."""

    url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=2048,
            description=(
                "Public HTTPS URL of a YouTube, Twitch or Kick channel, video or clip."
            ),
        ),
    ]


class TypedArguments(UrlArguments):
    """Message filters by provider type or by group."""

    message_types: Annotated[
        TypeNames | None,
        Field(description="Provider types, such as text_message. Default: all."),
    ] = None
    message_groups: Annotated[
        TypeNames | None,
        Field(description="Provider groups, such as messages, instead of types."),
    ] = None

    @model_validator(mode="after")
    def _one_filter(self) -> Self:
        if self.message_types is not None and self.message_groups is not None:
            msg = "message_types and message_groups cannot be combined"
            raise _fail(msg)
        return self


class ReplayArguments(TypedArguments):
    """A replay window and the limits of one retrieval."""

    start_time: Annotated[
        Seconds | None,
        Field(description="Seconds from the start of the recording or clip."),
    ] = None
    end_time: Annotated[
        Seconds | None,
        Field(description="Seconds from the start of the recording or clip."),
    ] = None
    max_scan: MaxScan = limits.DEFAULT_SCAN
    timeout_seconds: Timeout = limits.DEFAULT_TIMEOUT_SECONDS

    @model_validator(mode="after")
    def _ordered_window(self) -> Self:
        _check_order(self.start_time, self.end_time)
        return self


def _check_order(start: float | None, end: float | None) -> None:
    if start is not None and end is not None and start > end:
        msg = "a window must not start after its end"
        raise _fail(msg)


class GetChatArguments(ReplayArguments):
    """Input of get_chat."""

    max_messages: MaxMessages = limits.DEFAULT_MESSAGES


class SearchChatArguments(ReplayArguments):
    """Input of search_chat."""

    keyword: Annotated[
        Query | None,
        Field(description="Literal text to find in messages; ignores case."),
    ] = None
    author: Annotated[
        Query | None,
        Field(description="Exact author name, display name or ID; ignores case."),
    ] = None
    max_matches: MaxMessages = limits.DEFAULT_MESSAGES

    @model_validator(mode="after")
    def _has_criterion(self) -> Self:
        if self.keyword is None and self.author is None:
            msg = "keyword or author is required"
            raise _fail(msg)
        return self


class GetChatStatsArguments(ReplayArguments):
    """Input of get_chat_stats."""

    bucket_seconds: BucketSeconds = limits.DEFAULT_BUCKET_SECONDS


class GetStreamInfoArguments(UrlArguments):
    """Input of get_stream_info."""

    timeout_seconds: Timeout = limits.DEFAULT_TIMEOUT_SECONDS


class MonitorChatArguments(TypedArguments):
    """Input of monitor_chat."""

    duration_seconds: Annotated[
        int,
        Field(
            ge=1,
            le=limits.MAX_DURATION_SECONDS,
            description="Length of the sample, counted from the live connection.",
        ),
    ] = limits.DEFAULT_DURATION_SECONDS
    max_messages: MaxMessages = limits.DEFAULT_MESSAGES


_TIME_FIELD = Field(
    description="ISO 8601 time with a UTC offset and at most six decimals, "
    "such as 2026-05-01T12:00:00Z."
)


class AnalyzeArchiveArguments(Arguments):
    """Input of analyze_archive."""

    archive: Annotated[
        str,
        Field(
            min_length=1,
            max_length=255,
            description="File name of an archive that the operator selected.",
        ),
    ]
    keyword: Annotated[
        Query | None,
        Field(description="Literal text to find in messages; ignores case."),
    ] = None
    author: Annotated[
        Query | None,
        Field(description="Exact author name, display name or ID; ignores case."),
    ] = None
    message_types: TypeNames | None = None
    start_offset: Annotated[
        Seconds | None,
        Field(description="Seconds that are compared with message offsets."),
    ] = None
    end_offset: Annotated[
        Seconds | None,
        Field(description="Seconds that are compared with message offsets."),
    ] = None
    start_timestamp: Annotated[Moment | None, _TIME_FIELD] = None
    end_timestamp: Annotated[Moment | None, _TIME_FIELD] = None
    bucket_seconds: BucketSeconds = limits.DEFAULT_BUCKET_SECONDS
    peak_count: Annotated[int, Field(ge=0, le=limits.MAX_PEAKS)] = limits.DEFAULT_PEAKS
    max_messages: Annotated[
        int,
        Field(
            ge=0,
            le=limits.MAX_MESSAGES,
            description="Matched messages to return. Statistics cover all matches.",
        ),
    ] = limits.DEFAULT_ARCHIVE_MESSAGES
    max_records: Annotated[
        int,
        Field(
            ge=1,
            le=limits.MAX_ARCHIVE_RECORDS,
            description="Stop after this many lines and return a cursor.",
        ),
    ] = limits.DEFAULT_ARCHIVE_RECORDS
    cursor: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=200,
            description="next_cursor of an earlier call, to continue behind it.",
        ),
    ] = None
    timeout_seconds: Timeout = limits.DEFAULT_ARCHIVE_TIMEOUT_SECONDS

    @property
    def timestamps(self) -> list[int | None]:
        """Return the time window in Unix microseconds, like archives store time."""
        return [
            None
            if bound is None
            else (datetime.fromisoformat(bound) - _EPOCH) // timedelta(microseconds=1)
            for bound in (self.start_timestamp, self.end_timestamp)
        ]

    @model_validator(mode="after")
    def _ordered_windows(self) -> Self:
        _check_order(self.start_offset, self.end_offset)
        _check_order(*self.timestamps)
        return self


_REASONS = {
    "missing": "is required",
    "greater_than_equal": "is too small",
    "less_than_equal": "is too large",
    "string_too_short": "is too short",
    "string_too_long": "is too long",
    "string_pattern_mismatch": _TIME_REASON,
    "too_short": "has too few entries",
    "too_long": "has too many entries",
}


def describe_problems(error: ValidationError, model: type[Arguments]) -> str:
    """Explain a rejection with names from our schema and fixed reasons only."""
    problems: list[str] = []
    for entry in error.errors(include_url=False, include_input=False)[:5]:
        kind, location = entry["type"], entry["loc"]
        if kind == "extra_forbidden":
            problems.append("an argument is unknown")
            continue
        reason = (
            entry["msg"]
            if kind == _OWN_ERROR
            else _REASONS.get(kind, "has the wrong type or value")
        )
        field = location[0] if location else None
        known = isinstance(field, str) and field in model.model_fields
        problems.append(f"{field} {reason}" if known else reason)
    return "Problems: " + "; ".join(dict.fromkeys(problems)) + "."
