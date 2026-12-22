# SPDX-License-Identifier: MIT

"""Content-free YouTube live timing diagnostics across assembled live polling."""

from __future__ import annotations

import ast
import base64
import json
import re
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from chat_downloader import run
from chat_downloader.models import ChatRequest
from chat_downloader.runtime.site_dispatch import select_manifest_diagnostics
from chat_downloader.sites.youtube.capture_inspection import inspect_capture
from chat_downloader.sites.youtube.continuation import _ContinuationLoop
from chat_downloader.sites.youtube.delivery_recovery import ChildDiagnostics
from chat_downloader.sites.youtube.extractor import YouTubeChatDownloader
from chat_downloader.sites.youtube.live_timing import (
    LIVE_TIMING_FIELDS,
    LiveTimingDiagnostics,
)
from tests.youtube_third_helpers import http_response, response, returns, video_info

_FIXTURES = Path(__file__).parent / "fixtures/youtube/live_events"
_START_MS = 1_780_978_150_000
_START_US = _START_MS * 1000
_TWO_DAYS_US = 2 * 86_400 * 1_000_000
# The captured first batch delivers one source timestamp out of order.
_FIXTURE_BACKSTEP_US = 1_780_978_071_376_051 - 1_780_978_071_205_410


def _live_actions() -> list[dict[str, Any]]:
    payload = json.loads(
        (_FIXTURES / "youtube-IzopCEgh2G8-live-chat-first.json").read_text()
    )
    return payload["continuationContents"]["liveChatContinuation"]["actions"]


def _old_banner(timestamp: int) -> dict[str, Any]:
    """Promote the captured web pinned banner into a live startup action."""
    payload = json.loads(
        (_FIXTURES / "youtube-replay-pinned-banner-timing.json").read_text()
    )
    wrapper = payload["continuationContents"]["liveChatContinuation"]["actions"][1]
    banner = deepcopy(wrapper["replayChatItemAction"]["actions"][0])
    renderer = banner["addBannerToLiveChatCommand"]["bannerRenderer"][
        "liveChatBannerRenderer"
    ]["contents"]["liveChatTextMessageRenderer"]
    renderer["timestampUsec"] = str(timestamp)
    return banner


def _source_timestamps(actions: list[dict[str, Any]]) -> list[int | None]:
    timestamps = []
    for action in actions:
        found = re.search(r'"timestampUsec": "(\d+)"', json.dumps(action))
        timestamps.append(int(found.group(1)) if found else None)
    return timestamps


def _next(token: str) -> list[dict[str, Any]]:
    return [{"invalidationContinuationData": {"continuation": token, "timeoutMs": 1}}]


class _Downloader:
    def __init__(self) -> None:
        self.session = SimpleNamespace(headers={})
        self._session_post = object()
        self._request_profile = "youtube_web"
        self._auto_profile_fallback = True

    def update_session_headers(self, headers: dict[str, str]) -> None:
        self.session.headers.update(headers)

    def replace_session_headers(self, headers, managed_names) -> None:
        for name in managed_names:
            self.session.headers.pop(name, None)
        self.update_session_headers(headers)

    def apply_request_profile(self, profile_name: str) -> bool:
        self._request_profile = profile_name
        return True


def _loop(**request: Any) -> _ContinuationLoop:
    return _ContinuationLoop(
        cast("Any", _Downloader()),
        {"continuation_info": {"Live chat": "first-token"}, "status": "live"},
        {"INNERTUBE_API_KEY": "key"},
        ChatRequest(
            url="https://www.youtube.com/watch?v=abc",
            chat_type="live",
            message_groups=["all"],
            **request,
        ),
    )


@pytest.fixture
def serve(monkeypatch):
    """Serve controlled responses and receipt clocks through the real loop."""
    returns(monkeypatch, "client_context._generate_sapisidhash_header", None)
    for name, value in {
        "_generate_headers": lambda *_a, **_k: {},
        "_get_innertube_context": lambda _ytcfg: {"client": {}},
        "polling_sleep": lambda _seconds: None,
        "get_live_start_time_ms": lambda: _START_MS,
    }.items():
        monkeypatch.setattr(f"chat_downloader.sites.youtube.continuation.{name}", value)
    requests: list[dict[str, Any]] = []

    def install(responses: list[dict[str, Any]], receipts_us: list[int]) -> list:
        replies, clocks = iter(responses), iter(receipts_us)

        def fetch(*_args, **kwargs):
            requests.append(deepcopy(kwargs["json"]))
            return next(replies)

        monkeypatch.setattr(
            "chat_downloader.sites.youtube.continuation._get_continuation_info", fetch
        )
        monkeypatch.setattr(
            "chat_downloader.sites.youtube.live_timing.time_ns",
            lambda: next(clocks) * 1000,
        )
        return requests

    return install


def _zeroed(**values: int) -> dict[str, int]:
    """Return a complete group with the startup fields of an accepted batch."""
    group = dict.fromkeys(LIVE_TIMING_FIELDS, 0)
    group["stream_count"] = 1
    group.update(values)
    return group


def test_old_startup_banner_and_backlog_count_before_capture_start(serve) -> None:
    banner_timestamp = _START_US - _TWO_DAYS_US - 1_000_000
    actions = [_old_banner(banner_timestamp), *_live_actions()]
    first_receipt, end_receipt = _START_US + 1_000_000, _START_US + 2_000_000
    serve(
        [response(deepcopy(actions), continuations=_next("next-sentinel")), response()],
        [first_receipt, end_receipt],
    )
    loop = _loop()

    messages = list(loop.run())

    records = messages[:-1]
    assert messages[-1]["message_type"] == "chat_ended"
    # Provider order and source timestamps are retained unchanged.
    assert [m.get("timestamp") for m in records] == _source_timestamps(actions)
    assert records[0]["message_type"] == "banner"
    assert records[0]["timestamp"] == banner_timestamp
    assert records[-1]["message_type"] == "banner_chat_summary"
    assert records[-1]["received_timestamp"] == first_receipt
    assert all("received_timestamp" not in m for m in records[:-1])
    assert loop.diagnostics["live_timing"] == _zeroed(
        capture_start_timestamp=_START_US,
        batch_count=2,
        first_batch_received_timestamp=first_receipt,
        last_batch_received_timestamp=end_receipt,
        initial_batch_emitted_count=len(records),
        initial_batch_pre_start_source_timestamp_count=len(records) - 1,
        initial_batch_received_timestamp_fallback_count=1,
        pre_start_source_timestamp_count=len(records) - 1,
        received_timestamp_fallback_count=1,
        source_timestamp_backstep_count=1,
        max_pre_start_age_microseconds=_TWO_DAYS_US + 1_000_000,
        max_source_timestamp_backstep_microseconds=_FIXTURE_BACKSTEP_US,
    )
    published = json.dumps(loop.diagnostics)
    assert "first-token" not in published
    assert "next-sentinel" not in published
    assert records[0]["message"] not in published


def test_empty_initial_batch_after_retry_keeps_later_records_out_of_startup(
    serve,
) -> None:
    later = [*_live_actions()[41:43], _live_actions()[-1]]
    receipts = [_START_US + 10, _START_US + 20, _START_US + 30]
    requests = serve(
        [
            {"responseContext": {}},  # incomplete: profile fallback, not a batch
            response(continuations=_next("second")),
            response(deepcopy(later), continuations=_next("third")),
            response(),
        ],
        receipts,
    )
    loop = _loop()

    records = list(loop.run())[:-1]

    assert len(requests) == 4
    assert loop.diagnostics["continuation_profile_switch_count"] == 1
    assert [m.get("timestamp") for m in records] == _source_timestamps(later)
    assert records[-1]["received_timestamp"] == receipts[1]
    oldest_later = min(t for t in _source_timestamps(later) if t is not None)
    # Later records predate startup here too, but they never count as initial.
    assert loop.diagnostics["live_timing"] == _zeroed(
        capture_start_timestamp=_START_US,
        batch_count=3,
        first_batch_received_timestamp=receipts[0],
        last_batch_received_timestamp=receipts[2],
        pre_start_source_timestamp_count=2,
        received_timestamp_fallback_count=1,
        source_timestamp_backstep_count=1,
        max_pre_start_age_microseconds=_START_US - oldest_later,
        max_later_pre_start_age_microseconds=_START_US - oldest_later,
        max_source_timestamp_backstep_microseconds=_FIXTURE_BACKSTEP_US,
    )


def test_missing_source_timestamps_use_batch_receipt_without_source_counts(
    serve,
) -> None:
    summary = _live_actions()[-1]
    serve([response([summary, deepcopy(summary)]), response()], [7, 8])
    loop = _loop()

    records = list(loop.run())[:-1]

    assert [m["received_timestamp"] for m in records] == [7, 7]
    assert all("timestamp" not in m for m in records)
    timing = loop.diagnostics["live_timing"]
    assert timing["received_timestamp_fallback_count"] == 2
    assert timing["initial_batch_received_timestamp_fallback_count"] == 2
    assert timing["initial_batch_emitted_count"] == 2
    assert timing["pre_start_source_timestamp_count"] == 0
    assert timing["source_timestamp_backstep_count"] == 0


def _client_id_time(client_id: str) -> int:
    """Decode the leading protobuf varint of a YouTube chat client ID."""
    data = base64.urlsafe_b64decode(client_id + "=" * (-len(client_id) % 4))
    assert data[0] == 0x08
    value = shift = 0
    for byte in data[1:]:
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value
    raise AssertionError


def test_web_gift_client_id_time_never_becomes_a_source_timestamp(serve) -> None:
    payload = json.loads((_FIXTURES / "youtube-DxgDeW-gIcU-web-gift.json").read_text())
    gift = payload["continuationContents"]["liveChatContinuation"]["actions"][0]
    client_id = gift["addChatItemAction"]["clientId"]
    # The fixture's synthetic client ID embeds a microsecond time as YouTube's do.
    assert _client_id_time(client_id) == 1_700_000_000_000_000
    serve([response([gift]), response()], [_START_US + 5, _START_US + 6])
    loop = _loop()

    records = list(loop.run())[:-1]

    assert [r["message_type"] for r in records] == ["gift_message_view_model"]
    assert "timestamp" not in records[0]
    assert records[0]["received_timestamp"] == _START_US + 5
    assert loop.diagnostics["live_timing"]["pre_start_source_timestamp_count"] == 0
    assert (
        loop.diagnostics["live_timing"][
            "initial_batch_received_timestamp_fallback_count"
        ]
        == 1
    )


def test_backsteps_over_one_second_are_counted_separately() -> None:
    diagnostics: dict[str, object] = {}
    timing = LiveTimingDiagnostics(diagnostics, _START_MS)
    timing.begin_batch(_START_US)
    for timestamp in (10_000_000, 9_500_000, 8_500_000, 7_000_000, 7_000_000):
        timing.record({"timestamp": _START_US + timestamp})

    group = cast("dict[str, int]", diagnostics["live_timing"])
    assert group["source_timestamp_backstep_count"] == 3
    # Exactly one second is ordinary; only the 1.5-second step is large.
    assert group["source_timestamp_backstep_over_1s_count"] == 1
    assert group["max_source_timestamp_backstep_microseconds"] == 1_500_000


def test_response_time_notice_does_not_create_a_startup_backstep() -> None:
    diagnostics: dict[str, object] = {}
    timing = LiveTimingDiagnostics(diagnostics, _START_MS)
    timing.begin_batch(_START_US)
    timing.record({"message_type": "text_message", "timestamp": _START_US - 9})
    # YouTube stamps the welcome notice with the response time, after backlog.
    timing.record({"message_type": "viewer_engagement_message", "timestamp": _START_US})
    timing.begin_batch(_START_US + 1)
    timing.record({"message_type": "text_message", "timestamp": _START_US - 5})
    timing.record({"message_type": "text_message", "timestamp": _START_US - 7})

    group = cast("dict[str, int]", diagnostics["live_timing"])
    assert group["source_timestamp_backstep_count"] == 1
    assert group["max_source_timestamp_backstep_microseconds"] == 2
    assert group["pre_start_source_timestamp_count"] == 3


def test_each_change_publishes_a_fresh_consistent_group() -> None:
    diagnostics: dict[str, object] = {}
    timing = LiveTimingDiagnostics(diagnostics, _START_MS)
    before = diagnostics["live_timing"]
    snapshot = dict(cast("dict[str, int]", before))

    timing.begin_batch(_START_US + 1)
    timing.record({"received_timestamp": _START_US + 1})

    assert before == snapshot
    assert "first_batch_received_timestamp" not in before
    after = cast("dict[str, int]", diagnostics["live_timing"])
    assert after is not before
    assert after["batch_count"] == 1
    assert after["initial_batch_received_timestamp_fallback_count"] == 1


def test_live_start_time_does_not_seed_the_polling_offset(serve) -> None:
    requests = serve([response()], [1])

    list(_loop(start_time=600, end_time=900).run())

    assert "currentPlayerState" not in requests[0]


def test_replay_captures_publish_no_live_timing(serve) -> None:
    serve([response()], [1])
    loop = _ContinuationLoop(
        cast("Any", _Downloader()),
        {"continuation_info": {"Live chat replay": "token"}, "status": "past"},
        {"INNERTUBE_API_KEY": "key"},
        ChatRequest(url="https://www.youtube.com/watch?v=abc", start_time=10),
    )

    list(loop.run())

    assert "live_timing" not in loop.diagnostics


def test_channel_streams_merge_timing_with_one_startup_stream() -> None:
    target: dict[str, object] = {}
    unstarted = {"capture_start_timestamp": 10, "stream_count": 1, "batch_count": 0}
    first = _zeroed(
        capture_start_timestamp=20,
        batch_count=2,
        first_batch_received_timestamp=21,
        last_batch_received_timestamp=25,
        initial_batch_emitted_count=3,
        initial_batch_pre_start_source_timestamp_count=1,
        initial_batch_received_timestamp_fallback_count=1,
        pre_start_source_timestamp_count=1,
        received_timestamp_fallback_count=1,
        source_timestamp_backstep_count=1,
        source_timestamp_backstep_over_1s_count=1,
        max_pre_start_age_microseconds=5,
        max_source_timestamp_backstep_microseconds=7,
    )
    second = _zeroed(
        capture_start_timestamp=30,
        batch_count=1,
        first_batch_received_timestamp=31,
        last_batch_received_timestamp=31,
        initial_batch_emitted_count=4,
        pre_start_source_timestamp_count=2,
        max_pre_start_age_microseconds=9,
        max_later_pre_start_age_microseconds=4,
    )
    for stream in (unstarted, first, second):
        child = ChildDiagnostics(target)
        child.update({"live_timing": stream})
        child.update({"live_timing": stream})  # repeated refresh is idempotent

    assert target["live_timing"] == _zeroed(
        stream_count=3,
        capture_start_timestamp=20,
        first_batch_received_timestamp=21,
        initial_batch_emitted_count=3,
        initial_batch_pre_start_source_timestamp_count=1,
        initial_batch_received_timestamp_fallback_count=1,
        last_batch_received_timestamp=31,
        batch_count=3,
        pre_start_source_timestamp_count=3,
        received_timestamp_fallback_count=1,
        source_timestamp_backstep_count=1,
        source_timestamp_backstep_over_1s_count=1,
        max_pre_start_age_microseconds=9,
        max_later_pre_start_age_microseconds=4,
        max_source_timestamp_backstep_microseconds=7,
    )


def test_manifest_selects_only_bounded_live_timing_fields() -> None:
    selected = select_manifest_diagnostics(
        {
            "live_timing": {
                "batch_count": 2,
                "first_batch_received_timestamp": 5,
                "last_batch_received_timestamp": -1,
                "initial_batch_emitted_count": True,
                "message": "content",
                "continuation": "token",
            }
        }
    )

    assert selected["live_timing"] == {
        "batch_count": 2,
        "first_batch_received_timestamp": 5,
    }


def _run_live(monkeypatch, tmp_path, actions, **options):
    """Run one assembled live capture with controlled clocks and responses."""
    monkeypatch.setattr(
        YouTubeChatDownloader,
        "_get_initial_video_info",
        lambda *_: (video_info("live"), {"INNERTUBE_API_KEY": "fixture"}),
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.get_live_start_time_ms",
        lambda: _START_MS,
    )
    replies = iter([response(actions, continuations=_next("n")), response()])
    monkeypatch.setattr(
        YouTubeChatDownloader,
        "_session_post",
        lambda *_a, **_k: http_response(payload=next(replies)),
    )
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.continuation.polling_sleep", lambda _s: None
    )
    clocks = iter([_START_US + 1, _START_US + 2])
    monkeypatch.setattr(
        "chat_downloader.sites.youtube.live_timing.time_ns",
        lambda: next(clocks) * 1000,
    )
    lines: list[str] = []
    monkeypatch.setattr(
        "chat_downloader.runtime.runner.log",
        lambda _level, text: lines.append(text),
    )
    result = run(
        url="https://www.youtube.com/watch?v=abcdefghijk",
        message_groups=["all"],
        quiet=True,
        run_manifest=str(tmp_path / "run.json"),
        **options,
    )
    return result, lines


def test_run_summary_and_manifest_report_live_timing_without_verification(
    monkeypatch, tmp_path
) -> None:
    banner_timestamp = _START_US - _TWO_DAYS_US
    result, lines = _run_live(
        monkeypatch,
        tmp_path,
        [_old_banner(banner_timestamp)],
        output=[str(tmp_path / "chat.jsonl")],
    )

    assert result.success
    assert result.provider_inspection is None
    expected = _zeroed(
        capture_start_timestamp=_START_US,
        batch_count=2,
        first_batch_received_timestamp=_START_US + 1,
        last_batch_received_timestamp=_START_US + 2,
        initial_batch_emitted_count=1,
        initial_batch_pre_start_source_timestamp_count=1,
        pre_start_source_timestamp_count=1,
        max_pre_start_age_microseconds=_TWO_DAYS_US,
    )
    report = json.loads((tmp_path / "run.json").read_text())
    assert report["provider_diagnostics"]["live_timing"] == expected
    summary_line = next(line for line in lines if line.startswith("Run summary: "))
    summary = ast.literal_eval(summary_line.removeprefix("Run summary: "))
    assert summary["provider_diagnostics"]["live_timing"] == expected
    record = json.loads((tmp_path / "chat.jsonl").read_text().splitlines()[0])
    assert record["timestamp"] == banner_timestamp


def _verified_capture(monkeypatch, tmp_path):
    actions = [_old_banner(_START_US - _TWO_DAYS_US), *_live_actions()]
    jsonl, txt = tmp_path / "chat.jsonl", tmp_path / "chat.txt"
    result, _lines = _run_live(
        monkeypatch,
        tmp_path,
        actions,
        output=[str(jsonl), str(txt)],
        verify_output=True,
    )
    return result, jsonl


def test_verified_capture_cross_checks_live_timing_against_the_file(
    monkeypatch, tmp_path
) -> None:
    result, _jsonl = _verified_capture(monkeypatch, tmp_path)

    assert result.success
    inspection = result.provider_inspection
    assert inspection["status"] == "ok"
    assert inspection["run_accounting"]["live_timing_mismatches"] == []
    assert inspection["source_timestamp_backsteps"] == 1
    assert inspection["received_timestamp_fallbacks"] == 1


def test_offline_inspection_reports_live_timing_that_disagrees_with_the_file(
    monkeypatch, tmp_path
) -> None:
    _result, jsonl = _verified_capture(monkeypatch, tmp_path)
    manifest = json.loads((tmp_path / "run.json").read_text())
    lines = jsonl.read_text().splitlines()
    # Swap two adjacent source-timed records, as a reordering writer would.
    lines[1], lines[2] = lines[2], lines[1]
    jsonl.write_text("\n".join(lines) + "\n")

    report = inspect_capture(jsonl, run_summary=manifest)

    assert report["status"] == "review"
    assert report["run_accounting"]["live_timing_mismatches"] == [
        "max_source_timestamp_backstep_microseconds",
        "source_timestamp_backstep_count",
        "source_timestamp_backstep_over_1s_count",
    ]


@pytest.mark.parametrize(
    "change",
    ["prior", "emitted", "overlap", "streams", "absent"],
)
def test_live_timing_cross_check_is_skipped_when_the_file_can_differ(
    monkeypatch, tmp_path, change
) -> None:
    _result, jsonl = _verified_capture(monkeypatch, tmp_path)
    manifest = json.loads((tmp_path / "run.json").read_text())
    diagnostics = manifest["provider_diagnostics"]
    diagnostics["live_timing"]["source_timestamp_backstep_count"] = 99
    if change == "prior":
        manifest["prior_message_count"] = 1
    elif change == "emitted":
        diagnostics["emitted_message_count"] += 1  # e.g. deadline prefetch
    elif change == "overlap":
        diagnostics["channel_overlap_suppressed_count"] = 1
    elif change == "streams":
        diagnostics["live_timing"]["stream_count"] = 2  # per-stream baselines
    else:
        del diagnostics["live_timing"]

    report = inspect_capture(jsonl, run_summary=manifest)

    assert report["run_accounting"]["live_timing_mismatches"] is None


@pytest.mark.parametrize("value", [-1, True, "1", None])
def test_invalid_live_timing_summary_is_rejected(monkeypatch, tmp_path, value):
    _result, jsonl = _verified_capture(monkeypatch, tmp_path)
    manifest = json.loads((tmp_path / "run.json").read_text())
    manifest["provider_diagnostics"]["live_timing"]["batch_count"] = value

    with pytest.raises(ValueError, match="invalid_run_summary"):
        inspect_capture(jsonl, run_summary=manifest)
