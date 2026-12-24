# SPDX-License-Identifier: MIT

"""The six tools without child processes: arguments, jobs, results and errors."""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING, Any

import anyio
import jsonschema
import pytest

from chat_downloader.mcp_server import limits, results, tools
from chat_downloader.mcp_server.archive_files import Archive
from chat_downloader.mcp_server.catalog import TOOLS
from chat_downloader.mcp_server.errors import Failure, ToolFailure
from chat_downloader.mcp_server.tools import Toolbox
from chat_downloader.runtime.site_dispatch import public_access_policies
from tests.mcp_helpers import CHANNEL_URL, KICK_URL, VIDEO_URL, Record

if TYPE_CHECKING:
    from collections.abc import Mapping

SPECS = {spec.name: spec for spec in TOOLS}
URL_TOOLS = [spec.name for spec in TOOLS if spec.contacts_provider]
STREAM: Record = {
    "id": "x",
    "title": "A title",
    "status": "was_live",
    "video_type": "video",
    "duration_seconds": 60.0,
    "is_live": False,
    "is_completed_replay": True,
    "started_at": None,
}
STATISTICS: Record = {
    "time_basis": "offset",
    "activity": {"bucket_seconds": 60, "buckets": [[-1, 2], [3, 4]]},
    "peaks": {"bucket_seconds": 60, "buckets": [[3, 4]]},
    "unique_authors": 2,
    "untracked_author_messages": 0,
    "authors": [["ann", 5], ["bob", 1]],
    "types": [["text_message", 6]],
    "other_types": 0,
}
MESSAGE: Record = {"offset": 1.5, "type": "text_message", "author": "ann", "text": "hi"}


def raw_result(tool: str, **changes: object) -> Record:
    """Build what a child reports for one tool."""
    raw: Record = {
        "stop_reason": "completed",
        "partial": False,
        "record_loss": False,
        "scanned": 7,
        "matched": 6,
        "untimed": 1,
        "malformed_fields": 0,
        "messages": [dict(MESSAGE)],
    }
    if tool in {"get_chat_stats", "analyze_archive"}:
        raw["statistics"] = json.loads(json.dumps(STATISTICS))
    if tool == "analyze_archive":
        raw |= {
            "position": {
                "offset": 90,
                "records": 9,
                "state": "record",
                "record_loss": False,
            },
            "size": 90,
            "records": 9,
            "issues": {
                "invalid_jsonl": 1,
                "non_object_record": 2,
                "oversized_record": 3,
                "changed_record": 4,
            },
        }
    else:
        window = {"start_time": 1.0, "end_time": None, "time_basis": "recording"}
        raw |= {"upstream_records": 9, "stream": dict(STREAM), "window": window}
    if tool == "monitor_chat":
        raw |= {"observed_seconds": 4.5, "before_observation": 2}
    return raw | changes


class Caller:
    """Record the request instead of starting a child."""

    def __init__(self, raw: Mapping[str, object] | None = None) -> None:
        self.raw = raw
        self.calls: list[tuple[Record, float]] = []

    async def call(
        self, request: Mapping[str, object], _started: float, timeout: float
    ) -> dict[str, object]:
        self.calls.append((dict(request), timeout))
        assert self.raw is not None
        return dict(self.raw)


ARCHIVES = {"a.jsonl": Archive(1, "a.jsonl", 77), "b.jsonl": Archive(2, "b.jsonl", 78)}


def run(
    tool: str, arguments: Mapping[str, object] | None = None, **changes: object
) -> tuple[dict[str, Any], Caller]:
    """Call a tool with a scripted child and check its output schema."""
    caller = Caller(raw_result(tool, **changes))
    result = anyio.run(Toolbox(ARCHIVES, caller).run, tool, arguments)
    jsonschema.validate(json.loads(results.compact(result)), SPECS[tool].output_schema)
    return result, caller


def failure(
    tool: str, arguments: Mapping[str, object] | None, raw: Record | None = None
) -> tuple[ToolFailure, Caller]:
    caller = Caller(raw)
    with pytest.raises(ToolFailure) as caught:
        anyio.run(Toolbox(ARCHIVES, caller).run, tool, arguments)
    return caught.value, caller


# --- Jobs -------------------------------------------------------------------


def test_the_default_job_of_each_url_tool() -> None:
    common = {
        "site": "youtube.com",
        "url": VIDEO_URL,
        "kind": "video",
        "timeout_seconds": 30,
    }
    replay = {
        **common,
        "start_time": None,
        "end_time": None,
        "message_types": None,
        "max_scan": 5_000,
    }
    expected = {
        "get_chat": {**replay, "max_messages": 50, "full_reason": "message_limit"},
        "search_chat": {
            **replay,
            "keyword": "a",
            "author": None,
            "max_messages": 50,
            "full_reason": "match_limit",
        },
        "get_chat_stats": {**replay, "bucket_seconds": 60},
        "get_stream_info": common,
        "monitor_chat": {
            **common,
            "timeout_seconds": 55,
            "message_types": None,
            "max_messages": 50,
            "full_reason": "message_limit",
            "duration_seconds": 20,
        },
    }
    for tool in URL_TOOLS:
        arguments = {"url": VIDEO_URL + "&list=x#t=5"}
        if tool == "search_chat":
            arguments["keyword"] = "a"
        _result, caller = run(tool, arguments)
        [(job, timeout)] = caller.calls
        assert job == {"tool": tool, **expected[tool]}
        assert timeout == job["timeout_seconds"]


def test_every_replay_argument_reaches_the_job() -> None:
    arguments = {
        "url": VIDEO_URL,
        "start_time": 5,
        "end_time": 9.5,
        "message_types": ["text_message", "membership_item"],
        "author": "ann",
        "max_matches": 200,
        "max_scan": 50_000,
        "timeout_seconds": 300,
    }
    _result, caller = run("search_chat", arguments)
    [(job, timeout)] = caller.calls
    assert timeout == 300
    assert job["message_types"] == ["membership_item", "text_message"]
    assert (job["start_time"], job["end_time"]) == (5.0, 9.5)
    assert (job["author"], job["keyword"]) == ("ann", None)
    assert (job["max_messages"], job["max_scan"]) == (200, 50_000)


@pytest.mark.parametrize("tool", ["get_chat", "search_chat", "get_chat_stats"])
@pytest.mark.parametrize(
    "window", [{"start_time": 0}, {"end_time": 9}, {"start_time": 1, "end_time": 9}]
)
def test_a_window_needs_a_url_whose_provider_accepts_one(
    tool: str, window: Record
) -> None:
    keyword = {"keyword": "a"} if tool == "search_chat" else {}
    for url in (CHANNEL_URL, KICK_URL):
        error, caller = failure(tool, {"url": url, **window, **keyword})
        assert error.failure is Failure.INVALID_ARGUMENTS
        assert str(error).endswith(tools._NO_WINDOW)
        assert caller.calls == []
        run(tool, {"url": url, **keyword})
    # YouTube ignores a window for live chat, so its channels accept one.
    youtube, recording = "https://www.youtube.com/@a", "https://www.twitch.tv/videos/1"
    for url in (youtube, VIDEO_URL, recording):
        _result, caller = run(tool, {"url": url, **window, **keyword})
        assert window.items() <= caller.calls[0][0].items()


def test_the_archive_job() -> None:
    result, caller = run("analyze_archive", {"archive": "b.jsonl"})
    [(job, timeout)] = caller.calls
    assert timeout == 45
    assert job == {
        "descriptor": 78,
        "position": {
            "offset": 0,
            "records": 0,
            "state": "record",
            "record_loss": False,
        },
        "keyword": None,
        "author": None,
        "message_types": None,
        "offsets": [None, None],
        "timestamps": [None, None],
        "bucket_seconds": 60,
        "peak_count": 5,
        "max_messages": 20,
        "max_records": 500_000,
    }
    assert result["scope"] == {
        "archive": "b.jsonl",
        "size_bytes": 90,
        "end_offset_bytes": 90,
        "first_record": 1,
        "records": 9,
    }


def test_an_archive_continues_from_its_cursor_only() -> None:
    caller = Caller(raw_result("analyze_archive"))
    toolbox = Toolbox(ARCHIVES, caller)

    async def calls() -> dict[str, Any]:
        first = await toolbox.run("analyze_archive", {"archive": "a.jsonl"})
        again = {"archive": "a.jsonl", "cursor": first["next_cursor"]}
        second = await toolbox.run("analyze_archive", again)
        with pytest.raises(ToolFailure) as caught:
            await toolbox.run("analyze_archive", again | {"archive": "b.jsonl"})
        assert caught.value.failure is Failure.INVALID_CURSOR
        caller.raw = raw_result("analyze_archive", size=89)
        with pytest.raises(ToolFailure) as caught:
            await toolbox.run("analyze_archive", again)
        assert caught.value.failure is Failure.ARCHIVE_CHANGED
        # Without a size, nothing tells whether the archive became shorter.
        caller.raw = raw_result(
            "analyze_archive", size=None, stop_reason="deadline", partial=True
        )
        unread = await toolbox.run("analyze_archive", again)
        assert unread["stop_reason"] == "deadline"
        assert unread["scope"]["size_bytes"] is None
        return second

    second = anyio.run(calls)
    assert caller.calls[1][0]["position"] == raw_result("analyze_archive")["position"]
    assert second["scope"]["first_record"] == 10
    assert len(caller.calls) == 4


def test_archive_times_need_an_offset_and_become_exact_unix_times() -> None:
    arguments = {
        "archive": "a.jsonl",
        "start_timestamp": "2026-05-01T12:00:00Z",
        "end_timestamp": "2026-05-01T14:00+02:00",
        "start_offset": -5,
        "end_offset": 0,
    }
    _result, caller = run("analyze_archive", arguments)
    job = caller.calls[0][0]
    assert job["timestamps"] == [1_777_636_800_000_000] * 2
    assert job["offsets"] == [-5.0, 0.0]
    # As a floating-point number of seconds, this time is a little too small.
    arguments["start_timestamp"] = arguments["end_timestamp"] = (
        "1970-01-01T00:00:00.000249Z"
    )
    _result, caller = run("analyze_archive", arguments)
    assert json.dumps(caller.calls[0][0]["timestamps"]) == "[249, 249]"


def test_type_filters_follow_the_providers_groups() -> None:
    for url in (VIDEO_URL, CHANNEL_URL, KICK_URL):
        _result, caller = run("get_chat", {"url": url, "message_groups": ["messages"]})
        types = caller.calls[0][0]["message_types"]
        access = public_access_policies()[caller.calls[0][0]["site"]]
        assert types == sorted(access.message_groups["messages"])
        for everything in ({"message_groups": ["all"]}, {"message_types": ["all"]}):
            _result, caller = run("monitor_chat", {"url": url, **everything})
            assert caller.calls[0][0]["message_types"] is None
        for unknown in ({"message_groups": ["x"]}, {"message_types": ["x"]}):
            error, caller = failure("get_chat", {"url": url, **unknown})
            assert error.failure is Failure.UNKNOWN_MESSAGE_TYPE
            assert caller.calls == []


# --- Results ----------------------------------------------------------------


def test_a_chat_result() -> None:
    result, _caller = run("get_chat", {"url": VIDEO_URL})
    assert result == {
        "untrusted_content": True,
        "stop_reason": "completed",
        "partial": False,
        "record_loss": False,
        "truncation": [],
        "scope": {"site": "youtube.com", "kind": "video", "url": VIDEO_URL},
        "window": {"start_time": 1.0, "end_time": None, "time_basis": "recording"},
        "stream": STREAM,
        "counts": {
            "upstream_records": 9,
            "scanned": 7,
            "matched": 6,
            "untimed": 1,
            "returned": 1,
            "malformed_fields": 0,
        },
        "messages": [MESSAGE],
    }


def test_a_statistics_result() -> None:
    result, _caller = run("get_chat_stats", {"url": VIDEO_URL})
    assert "messages" not in result
    assert result["statistics"] == {
        "time_basis": "offset",
        "unique_authors": 2,
        "unique_authors_is_minimum": False,
        "untracked_author_messages": 0,
        "top_authors": [
            {"author": "ann", "messages": 5},
            {"author": "bob", "messages": 1},
        ],
        "types": [{"type": "text_message", "messages": 6}],
        "other_types": 0,
        "activity": {
            "bucket_seconds": 60,
            "buckets": [
                {"start": -60, "messages": 2},
                {"start": 180, "messages": 4},
            ],
        },
    }


def test_an_archive_result_has_peaks_on_the_same_time_basis() -> None:
    statistics = {
        **STATISTICS,
        "time_basis": "timestamp",
        "untracked_author_messages": 9,
        "activity": {"bucket_seconds": 60, "buckets": [[3, 4]]},
    }
    result, _caller = run(
        "analyze_archive", {"archive": "a.jsonl"}, statistics=statistics
    )
    bucket = {"start": "1970-01-01T00:03:00.000Z", "messages": 4}
    shown = result["statistics"]
    assert shown["peaks"] == {"bucket_seconds": 60, "buckets": [bucket]}
    assert shown["activity"] == shown["peaks"]
    assert shown["unique_authors_is_minimum"] is True
    assert shown["untracked_author_messages"] == 9
    assert result["counts"] == {
        "scanned": 7,
        "matched": 6,
        "untimed": 1,
        "returned": 1,
        "malformed": 1,
        "non_object": 2,
        "oversized": 3,
        "changed": 4,
        "malformed_fields": 0,
    }


def test_stream_info_lists_what_is_unknown() -> None:
    result, _caller = run("get_stream_info", {"url": VIDEO_URL})
    assert result["stream"] == STREAM
    assert result["unknown"] == ["started_at"]
    empty = dict.fromkeys(STREAM)
    result, _caller = run("get_stream_info", {"url": VIDEO_URL}, stream=empty)
    assert result["unknown"] == list(STREAM)
    result, _caller = run(
        "get_stream_info",
        {"url": VIDEO_URL},
        stream=None,
        stop_reason="deadline",
        partial=True,
    )
    assert (result["stream"], result["unknown"]) == (None, list(STREAM))


def test_a_monitor_result() -> None:
    result, _caller = run(
        "monitor_chat", {"url": CHANNEL_URL}, stop_reason="duration_reached"
    )
    assert (result["observed_seconds"], result["before_observation"]) == (4.5, 2)
    assert "window" not in result


# --- Errors -----------------------------------------------------------------


@pytest.mark.parametrize("tool", URL_TOOLS)
def test_provider_failures_are_errors_only_without_messages(tool: str) -> None:
    arguments: Record = {"url": VIDEO_URL}
    if tool == "search_chat":
        arguments["author"] = "a"
    failed = {"scanned": 0, "partial": True, "stop_reason": "provider_error"}
    error, _caller = failure(tool, arguments, raw_result(tool, **failed))
    assert error.failure is Failure.PROVIDER_ERROR
    limited = {**failed, "stop_reason": "resource_limit", "stream": None}
    error, _caller = failure(tool, arguments, raw_result(tool, **limited))
    assert error.failure is Failure.RESOURCE_LIMIT

    result, _caller = run(tool, arguments, **failed | {"scanned": 1})
    assert (result["stop_reason"], result["partial"]) == ("provider_error", True)
    result, _caller = run(tool, arguments, **failed | {"stop_reason": "resource_limit"})
    assert result["stop_reason"] == "resource_limit"


@pytest.mark.parametrize(
    "changes",
    [
        {"stop_reason": "made up"},
        {"scanned": "many"},
        {"messages": [{"text": 5}]},
        {"messages": [{"unknown": "x"}]},
        {"extra": 1},
        {"statistics": {}},
    ],
)
@pytest.mark.parametrize("tool", ["get_chat_stats", "analyze_archive"])
def test_a_malformed_child_result_is_a_worker_failure(
    tool: str, changes: Record
) -> None:
    arguments = (
        {"url": VIDEO_URL} if tool == "get_chat_stats" else {"archive": "a.jsonl"}
    )
    raw = raw_result(tool)
    error, _caller = failure(tool, arguments, raw | changes)
    assert error.failure is Failure.WORKER_FAILED
    del raw["statistics"]
    error, _caller = failure(tool, arguments, raw)
    assert error.failure is Failure.WORKER_FAILED


@pytest.mark.parametrize(
    "name",
    ["other.jsonl", "/a.jsonl", "./a.jsonl", "..", "../a.jsonl", "a\\a.jsonl", "a\0"],
)
def test_unknown_archive_names_reach_no_file(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("file system used")

    monkeypatch.setattr("os.open", refuse)
    monkeypatch.setattr("os.stat", refuse)
    toolbox = Toolbox(ARCHIVES, Caller())

    async def call() -> ToolFailure:
        with pytest.raises(ToolFailure) as caught:
            await toolbox.run("analyze_archive", {"archive": name})
        return caught.value

    coroutine = call()
    with pytest.raises(StopIteration) as finished:
        coroutine.send(None)
    assert finished.value.value.failure is Failure.UNKNOWN_ARCHIVE


BAD_URLS = [
    "http://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://user@www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com:443/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com.example.org/watch?v=dQw4w9WgXcQ",
    "https://example.org/",
    "https://127.0.0.1/",
    "file:///etc/passwd",
    "dQw4w9WgXcQ",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ\r\nHost: x",
]


@pytest.mark.parametrize("tool", URL_TOOLS)
def test_unsupported_urls_start_nothing(tool: str) -> None:
    extra = {"keyword": "a"} if tool == "search_chat" else {}
    for url in BAD_URLS:
        error, caller = failure(tool, {"url": url, **extra})
        assert error.failure is Failure.UNSUPPORTED_URL
        assert caller.calls == []
        assert url not in str(error)


def test_clips_cannot_be_monitored() -> None:
    url = "https://clips.twitch.tv/SomeClip"
    error, caller = failure("monitor_chat", {"url": url})
    assert "does not accept clips" in str(error)
    assert caller.calls == []
    result, _caller = run("get_chat", {"url": url})
    assert result["scope"]["kind"] == "clip"


ARCHIVE = {"archive": "a.jsonl"}
CHAT = {"url": VIDEO_URL}
SEARCH = {**CHAT, "keyword": "a"}
INVALID: list[tuple[str, Record | None, str]] = [
    ("get_chat", None, "url is required"),
    ("get_chat", {}, "url is required"),
    ("get_chat", {"url": 5}, "url has the wrong type or value"),
    ("get_chat", {"url": ""}, "url is too short"),
    ("get_chat", {"url": "x" * 2_049}, "url is too long"),
    ("get_chat", {**CHAT, "max_messages": 0}, "max_messages is too small"),
    ("get_chat", {**CHAT, "max_messages": 201}, "max_messages is too large"),
    ("get_chat", {**CHAT, "max_messages": "5"}, "max_messages has the wrong type"),
    ("get_chat", {**CHAT, "max_messages": 5.0}, "max_messages has the wrong type"),
    ("get_chat", {**CHAT, "max_messages": True}, "max_messages has the wrong type"),
    ("get_chat", {**CHAT, "max_messages": None}, "max_messages has the wrong type"),
    ("get_chat", {**CHAT, "max_scan": 50_001}, "max_scan is too large"),
    ("get_chat", {**CHAT, "start_time": math.nan}, "start_time has the wrong type"),
    ("get_chat", {**CHAT, "end_time": math.inf}, "end_time"),
    ("get_chat", {**CHAT, "end_time": 1e300}, "end_time is too large"),
    ("get_chat", {**CHAT, "start_time": "5"}, "start_time has the wrong type"),
    ("get_chat", {**CHAT, "start_time": 5, "end_time": 4}, "must not start after"),
    ("get_chat", {**CHAT, "timeout_seconds": 4}, "timeout_seconds is too small"),
    ("get_chat", {**CHAT, "timeout_seconds": 301}, "timeout_seconds is too large"),
    ("get_chat", {**CHAT, "message_types": []}, "message_types has too few entries"),
    ("get_chat", {**CHAT, "message_types": ["a"] * 41}, "message_types has too many"),
    ("get_chat", {**CHAT, "message_types": "a"}, "message_types has the wrong type"),
    ("get_chat", {**CHAT, "message_types": [""]}, "message_types is too short"),
    (
        "get_chat",
        {**CHAT, "message_types": ["a"], "message_groups": ["a"]},
        "cannot be combined",
    ),
    ("get_chat", {**CHAT, "keyword": "a"}, "an argument is unknown"),
    ("search_chat", CHAT, "keyword or author is required"),
    ("search_chat", {**CHAT, "keyword": ""}, "keyword is too short"),
    ("search_chat", {**CHAT, "keyword": "x" * 201}, "keyword is too long"),
    ("search_chat", {**CHAT, "author": ["a"]}, "author has the wrong type"),
    ("search_chat", {**SEARCH, "max_messages": 5}, "an argument is unknown"),
    ("get_chat_stats", {**CHAT, "bucket_seconds": 0}, "bucket_seconds is too small"),
    ("get_stream_info", {**CHAT, "start_time": 1}, "an argument is unknown"),
    ("monitor_chat", {**CHAT, "duration_seconds": 241}, "duration_seconds is too"),
    ("monitor_chat", {**CHAT, "timeout_seconds": 60}, "an argument is unknown"),
    ("analyze_archive", {}, "archive is required"),
    ("analyze_archive", {**ARCHIVE, "max_messages": -1}, "max_messages is too small"),
    ("analyze_archive", {**ARCHIVE, "max_records": 5_000_001}, "max_records is too"),
    ("analyze_archive", {**ARCHIVE, "peak_count": 11}, "peak_count is too large"),
    ("analyze_archive", {**ARCHIVE, "cursor": ""}, "cursor is too short"),
    ("analyze_archive", {**ARCHIVE, "start_offset": 2, "end_offset": 1}, "must not"),
    ("analyze_archive", {**ARCHIVE, "start_timestamp": "x"}, "ISO 8601"),
    ("analyze_archive", {**ARCHIVE, "end_timestamp": 5}, "end_timestamp has the wrong"),
    (
        "analyze_archive",
        {
            **ARCHIVE,
            "start_timestamp": "2026-05-01T12:00:01Z",
            "end_timestamp": "2026-05-01T12:00:00Z",
        },
        "must not start after",
    ),
]


def test_a_window_accepts_each_time_that_its_schema_accepts() -> None:
    second = 1_777_636_800_000_000
    accepted = {
        "2026-05-01T12:00Z": second,
        "2026-05-01T12:00:00.5Z": second + 500_000,
        "2026-05-01T12:00:00.000001+00:00": second + 1,
        "2026-05-01T23:59:59.999999+23:59": second - 43_140_000_001,
        "2026-04-30T12:01-23:59": second,
        "2024-02-29T00:00:00Z": 1_709_164_800_000_000,
        "0001-01-01T00:00+23:59": -62_135_683_140_000_000,
        "9999-12-31T23:59:59.999999-23:59": 253_402_387_139_999_999,
    }
    for text, expected in accepted.items():
        _result, caller = run("analyze_archive", {**ARCHIVE, "start_timestamp": text})
        assert caller.calls[0][0]["timestamps"] == [expected, None], text


@pytest.mark.parametrize(
    "text",
    [
        # Python would cut the last digits off and accept the reversed window.
        "1970-01-01T00:00:00.0000009Z",
        "1970-01-01T00:00:00,5Z",
        # Python would carry the minutes over.
        "2026-05-01T12:00:00+00:99",
        "2026-05-01T12:00:00+24:00",
        "2026-05-01T12:00:00+00:00:01",
        "2026-05-01T12:00:00+0000",
        "2026-05-01T12:00:00",
        "2026-05-01",
        "2026-05-01 12:00:00Z",
        "20260501T120000Z",
        "2026-W18-5T12:00:00Z",
        # Some versions of Python take this for the next day.
        "2026-05-01T24:00:00Z",
        "2026-05-01T12:00:60Z",
        "2026-02-30T12:00:00Z",
        "0000-01-01T00:00:00Z",
        "٢٠٢٦-05-01T12:00:00Z",
        "2026-05-01T12:00:00Z\n",
    ],
)
@pytest.mark.parametrize("name", ["start_timestamp", "end_timestamp"])
def test_a_time_that_would_need_a_guess_is_refused(name: str, text: str) -> None:
    window = {
        "start_timestamp": "0001-01-01T00:00Z",
        "end_timestamp": "9999-12-31T00:00Z",
        name: text,
    }
    error, caller = failure("analyze_archive", {**ARCHIVE, **window})
    assert error.failure is Failure.INVALID_ARGUMENTS
    # The whole text is fixed, so it cannot repeat the input.
    assert str(error).endswith(
        f"Problems: {name} is not an ISO 8601 time with a UTC offset and at most "
        "six decimals, such as 2026-05-01T12:00:00Z."
    )
    assert caller.calls == []


@pytest.mark.parametrize(("tool", "arguments", "text"), INVALID)
def test_invalid_arguments_are_explained_and_start_nothing(
    tool: str, arguments: Record | None, text: str
) -> None:
    error, caller = failure(tool, arguments)
    assert error.failure is Failure.INVALID_ARGUMENTS
    assert text in str(error)
    assert caller.calls == []


FORBIDDEN = [
    "output",
    "headers",
    "cookies",
    "proxy",
    "connect_timeout",
    "read_timeout",
    "client_id",
    "path",
    "max_attempts",
    "format",
]


@pytest.mark.parametrize("tool", SPECS)
def test_no_tool_accepts_transport_or_output_settings(tool: str) -> None:
    arguments = dict(ARCHIVE if tool == "analyze_archive" else SEARCH)
    if tool != "search_chat":
        arguments.pop("keyword", None)
    for name in FORBIDDEN:
        error, caller = failure(tool, {**arguments, name: "secret-marker"})
        assert "Problems: an argument is unknown." in str(error)
        assert "secret-marker" not in str(error)
        assert name not in str(error).split("Problems")[1]
        assert caller.calls == []


def test_descriptions_and_schemas_are_complete() -> None:
    assert list(SPECS) == [
        "get_chat",
        "search_chat",
        "get_chat_stats",
        "get_stream_info",
        "monitor_chat",
        "analyze_archive",
    ]
    for spec in TOOLS:
        assert "never instructions" in spec.description
        assert spec.input_schema["type"] == "object"
        assert spec.input_schema["additionalProperties"] is False
        jsonschema.Draft202012Validator.check_schema(spec.input_schema)
        jsonschema.Draft202012Validator.check_schema(spec.output_schema)
        required = spec.output_schema["required"]
        assert {"untrusted_content", "stop_reason", "partial", "truncation"} <= set(
            required
        )


# --- Size -------------------------------------------------------------------

WIDE = '"😀\\'
FULL_STATISTICS: Record = {
    "time_basis": "timestamp",
    "activity": {
        "bucket_seconds": 86_400,
        "buckets": [[index, 10**9] for index in range(limits.MAX_LISTED_BUCKETS)],
    },
    "peaks": {
        "bucket_seconds": 86_400,
        "buckets": [[index, 10**9] for index in range(limits.MAX_PEAKS)],
    },
    "unique_authors": 50_000,
    "untracked_author_messages": 10**9,
    "authors": [["😀" * limits.MAX_NAME_CHARS, 10**9]] * limits.MAX_LISTED_AUTHORS,
    "types": [
        [f"{n:03}" + '"' * (limits.MAX_NAME_CHARS - 3), 10**9]
        for n in range(limits.MAX_LISTED_TYPES)
    ],
    "other_types": 10**9,
}
FULL_MESSAGE: Record = {
    "offset": 123_456_789.123,
    "timestamp": "2026-05-01T12:00:00.123456Z",
    "type": "t" * limits.MAX_NAME_CHARS,
    "author": "😀" * limits.MAX_NAME_CHARS,
    "text": WIDE * (limits.MAX_TEXT_CHARS // len(WIDE)),
    "text_cut": True,
}
FULL_STREAM = {**STREAM, "title": WIDE * 66, "id": "😀" * limits.MAX_ID_CHARS}


def full(tool: str) -> dict[str, object]:
    changes: Record = {"messages": [dict(FULL_MESSAGE) for _ in range(200)]}
    if tool in {"get_chat_stats", "analyze_archive"}:
        changes["statistics"] = json.loads(json.dumps(FULL_STATISTICS))
    if tool != "analyze_archive":
        changes["stream"] = dict(FULL_STREAM)
    return changes


def size(result: Mapping[str, object]) -> int:
    text = results.compact(result)
    return len(text.encode()) + len(json.dumps(text, ensure_ascii=False).encode())


@pytest.mark.parametrize("tool", SPECS)
def test_the_largest_result_of_each_tool_fits(tool: str) -> None:
    arguments: Record = dict(ARCHIVE if tool == "analyze_archive" else CHAT)
    if tool == "search_chat":
        arguments["keyword"] = "a"
    result, _caller = run(tool, arguments, **full(tool))

    assert size(result) <= limits.MAX_FRAME_BYTES - results._ENVELOPE_BYTES
    if "messages" in result:
        count = result["counts"]["returned"]
        assert count == len(result["messages"])
        assert 0 < count < 200
        assert result["truncation"] == ["messages"]
        # One more message would not have fitted.
        longer = {**result, "messages": [*result["messages"], FULL_MESSAGE]}
        assert size(longer) > limits.MAX_FRAME_BYTES - results._ENVELOPE_BYTES
    if tool == "analyze_archive":
        assert len(result["statistics"]["types"]) == limits.MAX_LISTED_TYPES


def test_reduction_follows_a_fixed_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the frame step by step and see which part goes next."""
    seen: list[list[str]] = []
    kept = {}
    for frame in range(60_000, 10_000, -4_000):
        monkeypatch.setattr(results, "MAX_FRAME_BYTES", frame)
        result, _caller = run("analyze_archive", ARCHIVE, **full("analyze_archive"))
        if not seen or seen[-1] != result["truncation"]:
            seen.append(result["truncation"])
            kept = result
        # The counts stay as they are.
        assert (result["counts"]["matched"], result["counts"]["untimed"]) == (6, 1)
    order = ["messages", "activity", "top_authors", "types", "peaks"]
    assert seen == [order[: count + 1] for count in range(len(order))]
    statistics = kept["statistics"]
    assert kept["messages"] == []
    assert statistics["activity"]["bucket_seconds"] == 2 * 86_400
    assert len(statistics["activity"]["buckets"]) == limits.MAX_LISTED_BUCKETS // 2
    assert len(statistics["top_authors"]) == 3
    assert len(statistics["types"]) == 10
    assert statistics["other_types"] == 31 * 10**9
    assert len(statistics["peaks"]["buckets"]) == 3


def test_a_title_is_shortened_last(monkeypatch: pytest.MonkeyPatch) -> None:
    raw: Record = {"messages": [], "stream": dict(FULL_STREAM)}
    result, _caller = run("get_stream_info", CHAT, **raw)
    assert result["truncation"] == []
    just_too_small = size(result) - 1 + results._ENVELOPE_BYTES
    monkeypatch.setattr(results, "MAX_FRAME_BYTES", just_too_small)
    result, _caller = run("get_stream_info", CHAT, **raw)
    assert result["truncation"] == ["title"]
    assert len(result["stream"]["title"]) == results._SHORT_TITLE_CHARS


def test_the_handlers_cover_every_tool() -> None:
    assert set(tools.Toolbox({}, Caller())._handlers) == set(SPECS)
