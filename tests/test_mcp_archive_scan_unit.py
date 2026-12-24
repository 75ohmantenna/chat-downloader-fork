# SPDX-License-Identifier: MIT

"""Scanning archives: every physical record counts once, whatever ends a call."""

from __future__ import annotations

import json
import os
import tracemalloc
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest

from chat_downloader.mcp_server import archive_scan, limits
from chat_downloader.mcp_server.archive_scan import ArchiveScan
from chat_downloader.mcp_server.cursors import CursorSigner
from chat_downloader.mcp_server.errors import Failure, ToolFailure
from chat_downloader.mcp_server.inputs import AnalyzeArchiveArguments
from chat_downloader.mcp_server.query import ChatQuery
from chat_downloader.mcp_server.results import RawArchive, public_statistics
from chat_downloader.mcp_server.stats import ChatStatistics
from tests.mcp_helpers import Record, archive_job, chat_record, lines

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

LIMIT = 100  # Bytes of one record in the tests that shrink the real limit.
START = {"offset": 0, "records": 0, "state": "record", "record_loss": False}


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "chat.jsonl"


@pytest.fixture
def small_records(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limits, "MAX_ARCHIVE_RECORD_BYTES", LIMIT)
    monkeypatch.setattr(limits, "ARCHIVE_SKIP_BYTES", 64)


@contextmanager
def prepared(
    path: Path, position: Record | None = None, **changes: Any
) -> Iterator[ArchiveScan]:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        job = archive_job(descriptor, **{"position": position or START, **changes})
        yield ArchiveScan(job)
    finally:
        os.close(descriptor)


def scan(path: Path, position: Record | None = None, **changes: Any) -> RawArchive:
    """Run one call and check the form of its result."""
    with prepared(path, position, **changes) as job:
        job.run()
    return RawArchive.model_validate(job.collector.result)


def after(result: RawArchive) -> Record:
    """Return the position from which the next call continues."""
    position = result.position
    return {name: getattr(position, name) for name in START}


def texts(result: RawArchive) -> list[str | None]:
    return [message.text for message in result.messages]


def record_of(size: int) -> bytes:
    """Build one valid record of an exact size without its line ending."""
    base = json.dumps({"message": ""}).encode()
    return json.dumps({"message": "x" * (size - len(base))}).encode()


def test_a_complete_scan_filters_counts_and_ends_at_the_file_size(path: Path) -> None:
    path.write_bytes(
        lines(
            [
                chat_record(n, message=f"{'Hello' if n % 3 else 'bye'} {n}")
                for n in range(90)
            ]
        )
    )

    result = scan(path, keyword="hello", max_messages=2, bucket_seconds=30)

    assert (result.stop_reason, result.partial, result.record_loss) == (
        "completed",
        False,
        False,
    )
    assert (result.records, result.scanned, result.matched) == (90, 90, 60)
    assert texts(result) == ["Hello 1", "Hello 2"]
    assert result.position.offset == result.size == path.stat().st_size
    assert result.statistics is not None
    assert result.statistics.activity.buckets == [(0, 20), (1, 20), (2, 20)]
    assert result.statistics.unique_authors == 5


def test_every_filter_applies(path: Path) -> None:
    path.write_bytes(
        lines([chat_record(n) for n in range(20)] + [chat_record(5, message_type="x")])
    )

    assert scan(path, author="NAME-3").matched == 4
    assert scan(path, message_types=["x"]).matched == 1
    assert scan(path, offsets=[3, 5]).matched == 4
    window = [1_700_000_018_000_000, None]
    assert scan(path, timestamps=window).matched == 2
    assert scan(path, timestamps=[window[0] + 1, None]).matched == 1
    assert scan(path, timestamps=[window[0], window[0]]).matched == 1
    assert scan(path, max_messages=0).messages == []


def test_unreadable_records_are_counted_and_reported_as_loss(
    path: Path, small_records: None
) -> None:
    valid = lines([{"message": "a"}])
    path.write_bytes(
        valid
        + b"not json\n\n[1]\n5\n"
        + b"x" * 300
        + b"\n"
        + b'{"a":1,"a":2}\n'
        + valid
    )

    result = scan(path)

    assert result.stop_reason == "completed"
    assert result.partial
    assert result.record_loss
    assert result.issues.model_dump() == {
        "invalid_jsonl": 3,
        "non_object_record": 2,
        "oversized_record": 1,
        "changed_record": 0,
    }
    assert (result.records, result.scanned, result.matched) == (8, 2, 2)


def test_malformed_fields_are_not_a_loss(path: Path) -> None:
    records = [
        chat_record(),
        {"message": 5, "author": "x"},
        {"author": {"id": 1, "name": [], "display_name": {}}, "message_type": 2},
        {"timestamp": "x", "time_in_seconds": True, "message": None},
    ]
    path.write_bytes(lines(records))

    result = scan(path)

    assert (result.malformed_fields, result.scanned) == (2 + 4 + 2, 4)
    assert not result.record_loss
    assert not result.partial


@pytest.mark.parametrize("start", [0, 40])
@pytest.mark.parametrize("cause", ["deadline", "read_error"])
def test_a_call_that_ends_before_the_size_is_known_keeps_its_position(
    path: Path, monkeypatch: pytest.MonkeyPatch, start: int, cause: str
) -> None:
    path.write_bytes(lines([chat_record()]))

    def stop(_descriptor: int) -> None:
        if cause == "deadline":
            job.collector.finish(cause)
        raise OSError

    with (
        prepared(path, {**START, "offset": start}) as job,
        monkeypatch.context() as patch,
    ):
        patch.setattr(archive_scan.os, "fstat", stop)
        job.run()
    result = RawArchive.model_validate(job.collector.result)

    assert (result.stop_reason, result.size) == (cause, None)
    assert after(result) == {**START, "offset": start}


@pytest.mark.parametrize(
    ("owner", "name"), [(ChatQuery, "matches"), (ChatStatistics, "add")]
)
def test_a_record_that_exhausts_memory_halfway_leaves_no_result(
    path: Path, monkeypatch: pytest.MonkeyPatch, owner: type, name: str
) -> None:
    """The position is behind the record, but its counts are not complete."""
    path.write_bytes(lines([chat_record(number) for number in range(3)]))
    monkeypatch.setattr(owner, name, exhausted_at(2, getattr(owner, name)))

    with prepared(path) as job, pytest.raises(MemoryError):
        job.run()

    for reason in ("resource_limit", "deadline"):
        with pytest.raises(MemoryError):
            job.collector.finish(reason)
    assert not job.collector.done.is_set()


@pytest.mark.parametrize("name", ["decode_capture_line", "read_row"])
def test_memory_that_ends_before_a_record_counts_leaves_a_usable_position(
    path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    path.write_bytes(lines([chat_record(number) for number in range(3)]))
    with monkeypatch.context() as patch, prepared(path) as job:
        patch.setattr(archive_scan, name, exhausted_at(2, getattr(archive_scan, name)))
        with pytest.raises(MemoryError):
            job.run()
    job.collector.finish("resource_limit")
    first = RawArchive.model_validate(job.collector.result)

    assert (first.stop_reason, first.records, first.scanned) == ("resource_limit", 1, 1)
    assert scan(path, after(first)).scanned == 2


def exhausted_at(call: int, function: Callable[..., Any]) -> Callable[..., Any]:
    """Let one call of a function run out of memory."""
    calls: list[object] = []

    def run(*arguments: Any) -> Any:
        calls.append(None)
        if len(calls) == call:
            raise MemoryError
        return function(*arguments)

    return run


def test_a_loss_stays_known_in_later_calls(path: Path) -> None:
    path.write_bytes(b"bad\n" + lines([{"message": "a"}]))

    first = scan(path, max_records=1)
    second = scan(path, after(first))

    assert (first.stop_reason, first.partial) == ("scan_limit", True)
    assert second.stop_reason == "completed"
    assert second.record_loss
    assert second.partial
    assert second.issues.invalid_jsonl == 0


@pytest.mark.parametrize("content", [b"", b"\n\n"])
def test_archives_without_messages(path: Path, content: bytes) -> None:
    path.write_bytes(content)

    result = scan(path)

    assert result.stop_reason == "completed"
    assert result.records == len(content)
    assert result.record_loss is bool(content)
    assert result.statistics is not None
    assert result.statistics.time_basis is None


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
@pytest.mark.parametrize("extra", [0, 1, 2])
def test_the_record_limit_is_exact(
    path: Path, small_records: None, ending: bytes, extra: int
) -> None:
    content = record_of(LIMIT + extra) + ending + lines([{"message": "next"}])
    path.write_bytes(content)

    result = scan(path)

    assert result.issues.oversized_record == (extra > 0)
    assert result.records == 2
    assert result.position.offset == len(content)
    assert texts(result)[-1] == "next"


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
def test_calls_of_one_record_equal_one_pass(
    path: Path, small_records: None, ending: bytes
) -> None:
    pieces = [
        b'{"message":"a"}',
        b"bad",
        record_of(LIMIT - 1),
        record_of(LIMIT),
        record_of(LIMIT + 1),
        b"y" * 500,
        b"",
        b"[]",
        b'{"message":"last"}',
    ]
    path.write_bytes(b"".join(piece + ending for piece in pieces))
    whole = scan(path)

    position, parts = START, []
    while True:
        part = scan(path, position, max_records=1)
        parts.append(part)
        position = after(part)
        if part.stop_reason == "completed":
            break
        assert part.records == 1

    assert sum(part.records for part in parts) == whole.records == len(pieces)
    assert position == after(whole)
    for name in ("scanned", "matched"):
        assert sum(getattr(part, name) for part in parts) == getattr(whole, name)
    for name, count in whole.issues.model_dump().items():
        assert sum(getattr(part.issues, name) for part in parts) == count


def test_a_continuation_seeks_to_its_position(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.write_bytes(lines([chat_record(n) for n in range(2_000)]))
    first = scan(path, max_records=1_999)
    read = 0

    class CountingFile(archive_scan.FileIO):
        def readinto(self, buffer: Any) -> int | None:
            nonlocal read
            size = super().readinto(buffer)
            read += size or 0
            return size

    monkeypatch.setattr(archive_scan, "FileIO", CountingFile)
    second = scan(path, after(first))

    assert (second.records, second.stop_reason) == (1, "completed")
    assert read < 1_000


def test_the_byte_budget_ends_a_call_between_records(
    path: Path, small_records: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(limits, "MAX_ARCHIVE_CALL_BYTES", 150)
    content = (record_of(99) + b"\n") * 3
    path.write_bytes(content)

    first = scan(path)
    second = scan(path, after(first))

    assert (first.stop_reason, first.records, first.position.offset) == (
        "byte_limit",
        2,
        200,
    )
    assert (second.stop_reason, second.records) == ("completed", 1)


def test_an_oversized_record_over_several_calls_counts_once(
    path: Path, small_records: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(limits, "MAX_ARCHIVE_CALL_BYTES", 100)
    path.write_bytes(b"x" * 1_000 + b"\n" + lines([{"message": "next"}]))

    position, oversized, records, states, messages = START, 0, 0, set(), []
    for _ in range(30):
        result = scan(path, position)
        assert result.position.offset > position["offset"]
        position = after(result)
        oversized += result.issues.oversized_record
        records += result.records
        states.add(position["state"])
        messages += texts(result)
        if result.stop_reason == "completed":
            break

    assert (oversized, records, messages) == (1, 2, ["next"])
    assert states == {"skip", "record"}


def test_a_growing_file_ends_at_the_first_size(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.write_bytes(lines([{"message": "a"}, {"message": "b"}]))
    decode = archive_scan.decode_capture_line

    def append_and_decode(number: int, line: bytes) -> Any:
        with path.open("ab") as stream:
            stream.write(lines([{"message": "later"}]))
        return decode(number, line)

    monkeypatch.setattr(archive_scan, "decode_capture_line", append_and_decode)
    result = scan(path)

    assert texts(result) == ["a", "b"]
    assert result.stop_reason == "completed"
    monkeypatch.undo()
    assert texts(scan(path, after(result))) == ["later", "later"]


def test_a_torn_last_record_waits_for_its_writer(path: Path) -> None:
    whole = lines([{"message": "a"}, {"message": "b"}])
    path.write_bytes(whole[:-5])

    first = scan(path)
    again = scan(path, after(first))
    path.write_bytes(whole)
    last = scan(path, after(again))

    assert (first.stop_reason, first.partial, texts(first)) == (
        "unfinished_record",
        True,
        ["a"],
    )
    assert (again.stop_reason, again.records) == ("unfinished_record", 0)
    assert after(again) == after(first)
    assert (last.stop_reason, texts(last), last.record_loss) == (
        "completed",
        ["b"],
        False,
    )


def test_a_last_record_without_a_newline_counts_once(path: Path) -> None:
    path.write_bytes(b'{"message":"a"}')
    first = scan(path)
    assert (first.stop_reason, first.records, first.position.state) == (
        "completed",
        1,
        "open",
    )

    for ending in (b"\n", b"\r\n"):
        path.write_bytes(b'{"message":"a"}' + ending + lines([{"message": "b"}]))
        second = scan(path, after(first))
        assert (texts(second), second.records) == (["b"], 1)
        assert (second.stop_reason, second.record_loss) == ("completed", False)


def test_a_counted_record_that_gains_other_bytes_is_reported(path: Path) -> None:
    path.write_bytes(b'{"message":"a"}')
    position = after(scan(path))
    path.write_bytes(b'{"message":"a"}   more\n' + lines([{"message": "b"}]))

    result = scan(path, position)

    assert result.issues.changed_record == 1
    assert result.record_loss
    assert (texts(result), result.records) == (["b"], 1)
    assert result.position.offset == path.stat().st_size


def test_a_lone_cr_after_a_counted_record_is_left_undecided(path: Path) -> None:
    path.write_bytes(b'{"message":"a"}')
    first = after(scan(path))

    path.write_bytes(b'{"message":"a"}\r')
    waiting = scan(path, first)
    assert (waiting.stop_reason, after(waiting)) == ("completed", first)

    path.write_bytes(b'{"message":"a"}\r\n' + lines([{"message": "b"}]))
    result = scan(path, after(waiting))
    assert (texts(result), result.record_loss) == (["b"], False)

    path.write_bytes(b'{"message":"a"}\rx\n')
    result = scan(path, after(waiting))
    assert (result.issues.changed_record, result.records) == (1, 0)


@pytest.mark.parametrize("size", [LIMIT - 1, LIMIT, LIMIT + 1])
def test_a_cr_at_the_end_may_be_half_of_a_line_ending(
    path: Path, small_records: None, size: int
) -> None:
    record = record_of(size)
    path.write_bytes(record + b"\r")
    first = scan(path)
    assert (first.stop_reason, first.records) == ("unfinished_record", 0)
    # Beyond the limit the CR no longer matters: the record is oversized.
    assert first.position.state == ("skip" if size > LIMIT else "record")

    path.write_bytes(record + b"\r\n" + lines([{"message": "next"}]))
    result = scan(path, after(first))
    assert result.records == 2
    assert result.issues.oversized_record == (size > LIMIT)
    assert texts(result)[-1] == "next"

    path.write_bytes(record + b"\rx\n")
    result = scan(path, after(first))
    # The CR was payload, which makes the record one or two bytes longer.
    assert result.issues.invalid_jsonl + result.issues.oversized_record == 1


def test_an_oversized_last_record_counts_when_its_newline_arrives(
    path: Path, small_records: None
) -> None:
    path.write_bytes(b"x" * 500)
    position = START
    for _ in range(2):
        result = scan(path, position)
        position = after(result)
        assert (result.stop_reason, result.records) == ("unfinished_record", 0)
        assert (position["state"], position["offset"]) == ("skip", 500)

    path.write_bytes(b"x" * 500 + b"\n" + lines([{"message": "next"}]))
    result = scan(path, position)

    assert (result.issues.oversized_record, result.records) == (1, 2)
    assert (texts(result), result.stop_reason) == (["next"], "completed")


def test_draining_a_counted_record_counts_nothing_more(
    path: Path, small_records: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.write_bytes(b'{"message":"a"}')
    position = after(scan(path))
    path.write_bytes(b'{"message":"a"}' + b"y" * 500 + b"\n")
    monkeypatch.setattr(limits, "MAX_ARCHIVE_CALL_BYTES", 100)

    records = changed = 0
    states = []
    for _ in range(20):
        result = scan(path, position)
        position = after(result)
        states.append(position["state"])
        records += result.records
        changed += result.issues.changed_record
        if result.stop_reason == "completed":
            break

    assert (records, changed) == (0, 1)
    assert states[0] == "drain"
    assert states[-1] == "record"


@pytest.mark.parametrize(
    ("state", "counts"),
    [("record", (12, 0, 0)), ("skip", (13, 1, 0)), ("drain", (6, 0, 1))],
)
def test_a_result_frozen_at_any_step_agrees_with_its_position(
    path: Path,
    small_records: None,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    counts: tuple[int, int, int],
) -> None:
    good = lines([{"message": str(n)} for n in range(6)])
    long = b"" if state == "record" else b"x" * 400 + b"\n"
    start, content = START, good + long + good
    if state == "drain":
        # An earlier call counted the last record before its line went on.
        earlier = good.removesuffix(b"\n")
        path.write_bytes(earlier)
        start, content = after(scan(path)), earlier + long + good
    path.write_bytes(content)
    whole = scan(path, start)
    issues = whole.issues
    assert (whole.records, issues.oversized_record, issues.changed_record) == counts
    states = set()
    step = ArchiveScan._step
    for stop_at in range(20):
        steps = 0

        def stopping(self: ArchiveScan, stream: Any, stop: int = stop_at) -> str | None:
            nonlocal steps
            if steps == stop:
                self.collector.finish("deadline")
            steps += 1
            return step(self, stream)

        with monkeypatch.context() as patch, prepared(path, start) as scanner:
            patch.setattr(ArchiveScan, "_step", stopping)
            scanner.run()
        first = RawArchive.model_validate(scanner.collector.result)
        rest = scan(path, after(first))
        for name in ("records", "scanned", "matched"):
            total = getattr(first, name) + getattr(rest, name)
            assert total == getattr(whole, name)
        for name in ("oversized_record", "changed_record"):
            total = getattr(first.issues, name) + getattr(rest.issues, name)
            assert total == getattr(issues, name)
        assert rest.record_loss == whole.record_loss
        assert (texts(first) + texts(rest))[:12] == texts(whole)
        if first.stop_reason == "deadline":
            states.add(first.position.state)
    assert state in states


def test_a_file_that_shrinks_ends_the_call(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.write_bytes(lines([chat_record(n) for n in range(5)]))
    decode = archive_scan.decode_capture_line

    def truncate_and_decode(number: int, line: bytes) -> Any:
        os.truncate(path, 0)
        return decode(number, line)

    monkeypatch.setattr(limits, "ARCHIVE_SKIP_BYTES", 16)
    monkeypatch.setattr(archive_scan, "decode_capture_line", truncate_and_decode)

    result = scan(path)

    assert (result.stop_reason, result.partial) == ("archive_changed", True)
    assert result.records < 5


@pytest.mark.parametrize("state", ["skip", "drain", "open", "record"])
def test_data_that_vanishes_before_a_read_is_a_changed_archive(
    path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    path.write_bytes(b"{}")
    status = Mock(st_size=50)
    monkeypatch.setattr(archive_scan.os, "fstat", lambda _descriptor: status)

    result = scan(path, {**START, "offset": 2, "state": state})

    assert (result.stop_reason, result.records) == ("archive_changed", 0)
    assert result.position.offset == 2


def test_half_of_a_line_ending_is_no_change_of_its_record(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second half was there when the call began, but is gone at the read."""
    path.write_bytes(b"{}")
    first = scan(path)
    assert (first.position.state, first.records) == ("open", 1)
    path.write_bytes(b"{}\r")
    with monkeypatch.context() as patch:
        status = Mock(st_size=4)
        patch.setattr(archive_scan.os, "fstat", lambda _descriptor: status)
        short = scan(path, after(first))
    assert (short.stop_reason, short.partial) == ("archive_changed", True)
    assert short.position == first.position
    assert not short.record_loss

    path.write_bytes(b"{}\r\n{}\n")
    rest = scan(path, after(short))
    assert (rest.stop_reason, rest.record_loss) == ("completed", False)
    assert (rest.records, rest.issues.changed_record) == (1, 0)


def test_a_position_beyond_the_file_reads_nothing(path: Path) -> None:
    path.write_bytes(b"{}\n")
    result = scan(path, {**START, "offset": 50, "records": 7})
    assert (result.size, result.records) == (3, 0)


def test_a_failing_read_ends_the_call_with_its_counts(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.write_bytes(lines([chat_record(n) for n in range(5)]))
    monkeypatch.setattr(limits, "ARCHIVE_SKIP_BYTES", 16)
    reads = 0

    class FailingFile(archive_scan.FileIO):
        def readinto(self, buffer: Any) -> int | None:
            nonlocal reads
            reads += 1
            if reads > 20:
                raise OSError("private detail")
            return super().readinto(buffer)

    monkeypatch.setattr(archive_scan, "FileIO", FailingFile)
    result = scan(path)

    assert (result.stop_reason, result.partial) == ("read_error", True)
    assert 0 < result.records < 5


def test_waiting_and_cancelling_need_nothing_from_a_scan(path: Path) -> None:
    path.write_bytes(b"")
    with prepared(path) as scanner:
        scanner.tick()
        scanner.cancel()
    assert not scanner.collector.done.is_set()


def test_a_record_of_the_largest_size_is_parsed(path: Path) -> None:
    numbers = "1," * 1_000_000 + "1"
    path.write_bytes(b'{"message":"big","n":[%s]}\n{}\n' % numbers.encode())
    assert path.stat().st_size < limits.MAX_ARCHIVE_RECORD_BYTES

    result = scan(path)

    assert (texts(result), result.records) == (["big", None], 2)


def test_deep_nesting_and_extreme_numbers_do_not_stop_a_scan(path: Path) -> None:
    path.write_bytes(
        b'{"message":' + b"[" * 100_000 + b"]" * 100_000 + b"}\n"
        b'{"time_in_seconds":1e999,"timestamp":-1e400}\n'
        b'{"time_in_seconds":' + b"9" * 5_000 + b"}\n" + lines([{"message": "ok"}])
    )

    result = scan(path)

    assert result.stop_reason == "completed"
    assert result.records == 4
    assert texts(result)[-1] == "ok"


def test_a_shortened_type_selects_only_itself(path: Path) -> None:
    kinds = ["t" * 79 + "…", "t" * 81, "t" * 79 + "other"]
    path.write_bytes(lines([chat_record(message_type=kind) for kind in kinds]))

    result = scan(path, message_types=kinds[:1])

    assert (result.scanned, result.matched, len(result.messages)) == (3, 1, 1)
    assert result.statistics is not None
    assert result.statistics.types == [(kinds[0], 1)]
    assert scan(path).statistics.other_types == 2


def test_each_listed_type_selects_the_messages_that_it_counts(path: Path) -> None:
    """In an archive, ``all`` is a type like any other."""
    kinds = ["a b", "all", "a\nb", "a\nb"]
    path.write_bytes(lines([chat_record(message_type=kind) for kind in kinds]))

    each = [("a b", 1), ("all", 1)]
    for kind, listed in (
        (None, each),
        ("a b", each[:1]),
        ("all", each[1:]),
        ("a\nb", []),
    ):
        result = scan(path, message_types=None if kind is None else [kind])
        assert result.matched == (4 if kind is None else kinds.count(kind))
        assert result.statistics.types == listed
        assert result.statistics.other_types == result.matched - len(listed)


def test_the_time_of_a_message_selects_it_again(path: Path) -> None:
    first = 1_777_636_800_123_456
    path.write_bytes(lines([chat_record(n, timestamp=first + n - 1) for n in range(3)]))
    shown = scan(path).messages[1].timestamp
    arguments = AnalyzeArchiveArguments(
        archive=path.name, start_timestamp=shown, end_timestamp=shown
    )

    result = scan(path, timestamps=arguments.timestamps)

    assert [message.timestamp for message in result.messages] == [shown]


def test_a_large_archive_is_counted_completely(path: Path) -> None:
    with path.open("wb") as stream:
        for number in range(60_000):
            second = 5_000 if 30_000 <= number < 35_000 else number
            stream.write(
                b'{"message":"m","time_in_seconds":%d,"author":{"id":"%d"}}\n'
                % (second, number)
            )
        stream.write(b'{"message":"m","author":{"id":"late","name":"late"}}\n' * 10_000)

    result = scan(path)

    assert (result.records, result.matched) == (70_000, 70_000)
    statistics = result.statistics
    assert statistics is not None
    # The busiest author came too late to be tracked, and the result says so.
    shown = public_statistics(statistics)
    assert shown.unique_authors == limits.MAX_TRACKED_AUTHORS
    assert shown.unique_authors_is_minimum
    assert shown.untracked_author_messages == 70_000 - limits.MAX_TRACKED_AUTHORS
    assert {author.messages for author in shown.top_authors} == {1}
    assert result.untimed == 10_000
    index, count = statistics.peaks.buckets[0]
    assert index == 5_000 // statistics.peaks.bucket_seconds
    assert count == 5_000 + statistics.peaks.bucket_seconds


def test_a_scan_does_not_load_the_archive(path: Path) -> None:
    line = lines([chat_record(1, message="x" * 50_000)])
    path.write_bytes(line * 1_000)
    tracemalloc.start()
    try:
        result = scan(path)
        _size, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.records == 1_000
    assert path.stat().st_size > 50_000_000
    assert peak < 3_000_000


# --- Cursors ----------------------------------------------------------------


def test_cursors_return_the_signed_position() -> None:
    signer = CursorSigner()
    for state in ("record", "skip", "open", "drain"):
        position = archive_scan.Position(2**40, 123, state, record_loss=True)
        assert signer.read(3, signer.issue(3, position)) == position


def test_a_position_has_only_one_cursor() -> None:
    signer = CursorSigner()
    spelled = 0
    for offset in range(50):
        cursor = signer.issue(1, archive_scan.Position(offset, 2))
        other = cursor.replace("-", "+").replace("_", "/")
        if other != cursor:
            spelled += 1
            with pytest.raises(ToolFailure) as caught:
                signer.read(1, other)
            assert caught.value.failure is Failure.INVALID_CURSOR
        assert signer.read(1, cursor).offset == offset
    assert spelled


def test_cursors_are_refused_unless_this_server_issued_them_for_the_archive() -> None:
    signer = CursorSigner()
    cursor = signer.issue(1, archive_scan.Position(10, 2))
    changed = [
        cursor[:index] + ("A" if cursor[index] != "A" else "B") + cursor[index + 1 :]
        for index in range(len(cursor) - 1)
    ]
    others = [
        "",
        "x",
        "é" * 68,
        cursor[:-4],
        cursor + "AAAA",
        CursorSigner().issue(1, archive_scan.Position(10, 2)),
        signer.issue(2, archive_scan.Position(10, 2)),
    ]
    for bad in changed + others:
        with pytest.raises(ToolFailure) as caught:
            signer.read(1, bad)
        assert caught.value.failure is Failure.INVALID_CURSOR
        assert not bad or bad not in str(caught.value) or bad == "x"
