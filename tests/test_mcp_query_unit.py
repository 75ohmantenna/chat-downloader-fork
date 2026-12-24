# SPDX-License-Identifier: MIT

"""Normalizing, matching, projecting and counting untrusted messages."""

from __future__ import annotations

import math
import random
import tracemalloc

import pytest

from chat_downloader.mcp_server import limits, stats
from chat_downloader.mcp_server.query import (
    MICROSECONDS,
    ChatQuery,
    Window,
    clean_text,
    iso_time,
    project,
    read_row,
)
from chat_downloader.mcp_server.stats import ChatStatistics, Histogram, halve
from chat_downloader.runtime.site_dispatch import public_access_policies
from chat_downloader.sites.filters import MessageFilter
from tests.mcp_helpers import Record, chat_record


def matches(record: Record, **query: object) -> bool:
    return ChatQuery(**query).matches(read_row(record))


def test_a_valid_record_keeps_its_known_fields_only() -> None:
    record = chat_record(
        3, author={"id": "7", "name": "n", "display_name": "D"}, extra={"a": [1]}
    )

    row = read_row(record)

    assert not row.malformed
    assert row.author == "D"
    assert project(row) == {
        "offset": 3.0,
        "timestamp": "2023-11-14T22:13:23.000Z",
        "type": "text_message",
        "author": "D",
        "text": "message 3",
    }
    assert project(read_row({})) == {}
    assert not read_row({}).malformed


@pytest.mark.parametrize(
    "changes",
    [
        {"message_type": ["text_message"]},
        {"message_type": {"a": 1}},
        {"message": ["hello"]},
        {"message": 5},
        {"author": "name"},
        {"author": ["name"]},
        {"author": {"name": 5}},
        {"author": {"display_name": {}}},
        {"author": {"id": 5}},
        {"time_in_seconds": True},
        {"time_in_seconds": "5"},
        {"time_in_seconds": math.inf},
        {"time_in_seconds": math.nan},
        {"timestamp": []},
        {"timestamp": 10**400},
    ],
)
def test_fields_of_a_wrong_type_count_as_missing(changes: Record) -> None:
    row = read_row(chat_record(**changes))

    assert row.malformed
    kept = project(row)
    assert set(kept) <= {"offset", "timestamp", "type", "author", "text"}
    assert all(isinstance(value, (str, float)) for value in kept.values())


@pytest.mark.parametrize(
    "changes",
    [
        {"time_in_seconds": 10.0**10},
        {"time_in_seconds": -(10.0**10)},
        {"timestamp": -1},
        {"timestamp": 253_402_300_800 * MICROSECONDS},
    ],
)
def test_times_outside_the_supported_range_are_missing(changes: Record) -> None:
    row = read_row(chat_record(**changes))

    assert (row.offset is None) is ("time_in_seconds" in changes)
    assert (row.timestamp is None) is ("timestamp" in changes)


def test_the_last_supported_time_is_still_shown() -> None:
    last = 253_402_300_800 * MICROSECONDS - 1
    row = read_row(chat_record(timestamp=last))
    assert (row.timestamp, row.malformed) == (last, 0)
    assert project(row)["timestamp"] == "9999-12-31T23:59:59.999999Z"


def test_text_cannot_mislead_a_reader() -> None:
    text = "a\r\n\tb\u2028c\x00\x1b[2J\u202ed\u2066\u200f\ud800\U000e0041é😀"
    replaced = "\N{REPLACEMENT CHARACTER}"

    assert clean_text(text, 100) == (
        f"a b c{replaced}{replaced}[2J{replaced}d{replaced * 4}é😀"
    )
    assert clean_text("abcdef", 3) == "ab…"
    assert clean_text("abc", 3) == "abc"


def test_long_fields_are_cut_and_marked() -> None:
    record = chat_record(
        message="é" * (limits.MAX_TEXT_CHARS + 1),
        message_type="t" * 2_000_000,
        author={"name": "n" * 1_000},
    )

    message = project(read_row(record))

    assert message["text"] == "é" * (limits.MAX_TEXT_CHARS - 1) + "…"
    assert message["text_cut"] is True
    assert message["type"] == "t" * (limits.MAX_NAME_CHARS - 1) + "…"
    assert message["author"] == "n" * (limits.MAX_NAME_CHARS - 1) + "…"
    # A filter for the visible part must not select a longer type.
    longest = "t" * limits.MAX_NAME_CHARS
    types = ChatQuery(types=frozenset({longest}))
    assert types.matches(read_row({"message_type": longest}))
    assert not types.matches(read_row(record))
    # Nor must one that looks like a shortened type.
    shown = str(message["type"])
    types = ChatQuery(types=frozenset({shown}))
    assert types.matches(read_row({"message_type": shown}))
    assert not types.matches(read_row(record))
    exact = project(read_row(chat_record(message="x" * limits.MAX_TEXT_CHARS)))
    assert "text_cut" not in exact


def test_iso_time_covers_the_supported_range() -> None:
    assert iso_time(0) == "1970-01-01T00:00:00.000Z"
    assert iso_time(1_999_999) == "1970-01-01T00:00:01.999999Z"
    assert iso_time(1_999_000) == "1970-01-01T00:00:01.999Z"
    assert iso_time(1_000_010) == "1970-01-01T00:00:01.000010Z"
    last = 253_402_300_799 * MICROSECONDS
    assert iso_time(last) == "9999-12-31T23:59:59.000Z"


def test_keywords_are_literal_and_ignore_case() -> None:
    record = chat_record(message="Is it (.*) STRASSE?")

    assert matches(record, keyword="(.*)")
    assert matches(record, keyword="straße")
    assert matches(record, keyword="is IT")
    assert not matches(record, keyword="is.it")
    assert not matches(chat_record(message=None), keyword="a")


def test_authors_match_a_whole_name_or_id() -> None:
    record = chat_record(author={"id": "42", "name": "ann", "display_name": "Ann X"})

    for name in ("ANN", "ann x", "42"):
        assert matches(record, author=name)
    for name in ("an", "4", "Ann X "):
        assert not matches(record, author=name)
    assert not matches({}, author="ann")


def test_windows_include_their_ends_and_exclude_untimed_messages() -> None:
    record = chat_record(5)
    for bounds, expected in (
        ((5.0, None), True),
        ((None, 5.0), True),
        ((5.1, None), False),
        ((None, 4.9), False),
        ((None, None), True),
    ):
        assert matches(record, offsets=Window(*bounds)) is expected
    assert not matches({"message": "a"}, offsets=Window(None, 9.0))
    assert matches({"message": "a"})
    moment = record["timestamp"]
    assert matches(record, timestamps=Window(moment, moment))
    assert not matches(record, timestamps=Window(moment + 1, None))


def test_types_match_like_the_providers_filter() -> None:
    for access in public_access_policies().values():
        groups = {name: list(kinds) for name, kinds in access.message_groups.items()}
        kinds = sorted({kind for group in groups.values() for kind in group})
        chosen = MessageFilter(groups, ["messages"])
        allowed = frozenset(k for k in kinds if chosen.should_add({"message_type": k}))
        for kind in (*kinds, None, "other"):
            record = {"message_type": kind}
            assert matches(record, types=allowed) is chosen.should_add(record)


def test_halving_buckets_equals_counting_at_twice_the_width() -> None:
    source = random.Random(5)  # noqa: S311 — test data
    values = [source.uniform(-500, 500) for _ in range(1_000)]

    def count(width: int) -> dict[int, int]:
        buckets: dict[int, int] = {}
        for value in values:
            index = math.floor(value / width)
            buckets[index] = buckets.get(index, 0) + 1
        return buckets

    buckets = count(1)
    for width in (2, 4, 8, 16):
        buckets = halve(buckets)
        assert buckets == count(width)


def test_a_histogram_widens_when_it_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stats, "MAX_TRACKED_BUCKETS", 10)
    statistics = ChatStatistics(1, peaks=2)

    for number in range(-20, 21):
        statistics.add(read_row(chat_record(time_in_seconds=float(number))))

    summary = statistics.summary()
    assert summary["activity"] == {
        "bucket_seconds": 8,
        "buckets": [(-3, 4), (-2, 8), (-1, 8), (0, 8), (1, 8), (2, 5)],
    }
    # Equal counts keep their order in time.
    assert summary["peaks"] == {"bucket_seconds": 8, "buckets": [(-2, 8), (-1, 8)]}


def test_listed_activity_has_few_buckets_but_peaks_stay_exact() -> None:
    histogram = Histogram(1)
    for index in range(200):
        histogram.add(index)
    histogram.add(150)

    activity = histogram.activity()

    assert activity["bucket_seconds"] == 4
    assert len(activity["buckets"]) == 50
    assert histogram.peaks(1) == {"bucket_seconds": 1, "buckets": [(150, 2)]}


def test_the_better_covered_time_basis_wins() -> None:
    def summary(*records: Record) -> dict[str, object]:
        statistics = ChatStatistics(60, peaks=0)
        for record in records:
            statistics.add(read_row(record))
        return statistics.summary()

    timed, stamped = {"time_in_seconds": 1}, {"timestamp": 120 * MICROSECONDS}
    assert summary(timed, stamped)["time_basis"] == "offset"
    better = summary(timed, stamped, stamped, {})
    assert better["time_basis"] == "timestamp"
    assert better["activity"] == {"bucket_seconds": 60, "buckets": [(2, 2)]}
    assert summary({})["time_basis"] is None


def test_authors_and_types_are_counted_within_their_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stats, "MAX_TRACKED_AUTHORS", 3)
    monkeypatch.setattr(stats, "MAX_TRACKED_TYPES", 3)
    monkeypatch.setattr(stats, "MAX_LISTED_TYPES", 2)
    monkeypatch.setattr(stats, "MAX_LISTED_AUTHORS", 2)
    statistics = ChatStatistics(60, peaks=0)
    for number in (0, 1, 1, 2, 2, 2, 3, 4):
        author = {"id": f"id-{number}", "name": f"name\n{number}"}
        kind = f"type-{number}"
        statistics.add(read_row({"message_type": kind, "author": author}))
    statistics.add(read_row({}))

    summary = statistics.summary()

    assert summary["unique_authors"] == 3
    assert summary["untracked_author_messages"] == 2
    assert summary["authors"] == [("name 2", 3), ("name 1", 2)]
    assert summary["types"] == [("type-2", 3), ("type-1", 2)]
    # One listed too low, two that did not fit, and one without a type.
    assert summary["other_types"] == 4


def test_only_complete_types_have_a_count_of_their_own() -> None:
    statistics = ChatStatistics(60, peaks=0)
    shown = "t" * (limits.MAX_NAME_CHARS - 1) + "…"
    long = ("t" * 81, "t" * 79 + "other")
    for kind in (shown, *long, "unknown", None, 7, "a b", "a\nb", "a\nb", "\x00"):
        statistics.add(read_row({"message_type": kind}))

    summary = statistics.summary()
    assert summary["types"] == [("a b", 1), (shown, 1), ("unknown", 1)]
    assert summary["other_types"] == 7


def test_only_types_that_a_filter_accepts_have_a_count_of_their_own() -> None:
    statistics = ChatStatistics(60, peaks=0, filters=frozenset({"a", "b"}))
    for kind in ("a", "b", "b", "new", "all", None):
        statistics.add(read_row({"message_type": kind}))

    summary = statistics.summary()
    assert summary["types"] == [("b", 2), ("a", 1)]
    assert summary["other_types"] == 3


def test_an_author_without_an_id_is_counted_by_name() -> None:
    statistics = ChatStatistics(60, peaks=0)
    statistics.add(read_row({"author": {"name": "ann"}}))
    statistics.add(read_row({"author": {"id": "7"}}))
    statistics.add(read_row({"author": {"id": "7", "name": "Bob"}}))

    summary = statistics.summary()
    assert summary["unique_authors"] == 2
    assert summary["authors"] == [("7", 2), ("ann", 1)]
    assert (summary["types"], summary["other_types"]) == ([], 3)


def test_a_name_that_looks_like_an_id_is_another_author() -> None:
    statistics = ChatStatistics(60, peaks=0)
    statistics.add(read_row({"author": {"id": "42", "name": "ann"}}))
    for _ in range(2):
        statistics.add(read_row({"author": {"name": "42"}}))

    summary = statistics.summary()
    assert summary["unique_authors"] == 2
    assert summary["authors"] == [("42", 2), ("ann", 1)]


def test_long_author_ids_use_bounded_memory() -> None:
    statistics = ChatStatistics(60, peaks=0)
    tracemalloc.start()
    try:
        for number in range(500):
            author = {"id": f"{number}" + "x" * 100_000}
            statistics.add(read_row({"author": author}))
        size, _peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert statistics.summary()["unique_authors"] == 500
    assert size < 1_000_000
