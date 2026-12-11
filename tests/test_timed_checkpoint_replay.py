# SPDX-License-Identifier: MIT

"""Timed checkpoint limits keep provider emission counts aligned with output."""

from __future__ import annotations

import ast
import time
from types import SimpleNamespace

import pytest

from chat_downloader.models import ChatRequest
from chat_downloader.runtime.capture_checkpoint import CaptureCheckpoint
from chat_downloader.runtime.chat_pipeline import configure_chat
from chat_downloader.runtime.runner import execute_run
from chat_downloader.sites.kick.capture_inspection import inspect_capture
from chat_downloader.sites.models import Chat
from chat_downloader.utils.timed_generator import TimedGenerator

_RECORDS = 9


def _record(number: int) -> dict[str, object]:
    return {
        "message_id": f"id-{number}",
        "message_type": "text_message",
        "message": f"Record {number}",
        "author": {"id": "author", "name": "viewer"},
        "time_in_seconds": float(number),
        "time_text": f"0:{number:02d}",
        "timestamp": 1_000_000 * number,
    }


class _ReplayDownloader:
    """Kick-like reverse replay that counts each record when it is yielded."""

    numbers: tuple[int, ...] = tuple(range(1, _RECORDS + 1))

    def __init__(self, **_kwargs: object) -> None:
        pass

    def get_chat(self, **kwargs: object) -> Chat:
        request = ChatRequest.from_kwargs(**kwargs)
        start = float(request.start_time) if request.start_time is not None else None
        records = [_record(number) for number in self.numbers]
        selected = [
            item
            for item in records
            if start is None or float(str(item["time_in_seconds"])) >= start
        ]
        state: dict[str, object] = {
            "protocol": "reverse",
            "pages": 1,
            "raw_records": len(records),
            "selected_records": len(selected),
            "skipped_records": len(records) - len(selected),
            "emitted_records": 0,
            "history_complete": True,
            "requested_start": "1970-01-01T00:00:00+00:00",
            "requested_end": "1970-01-01T00:01:00+00:00",
            "transport": {"http_status_counts": {"200": 1}},
        }

        def source():
            for item in selected:
                state["emitted_records"] = int(str(state["emitted_records"])) + 1
                yield dict(item)
            state["termination_reason"] = "completed"

        chat = Chat(source(), id="video", status="completed")
        chat.diagnostics.update(state)
        state = chat.diagnostics
        configure_chat(
            chat,
            request,
            SimpleNamespace(
                is_live_status=lambda _: False,
                is_completed_replay_status=lambda status: status == "completed",
            ),
        )
        return chat

    def close(self) -> None:
        pass


def _parameters(directory, **changes):
    directory.mkdir(exist_ok=True)
    return {
        "url": "https://kick.com/example/videos/example",
        "output": [str(directory / "chat.jsonl"), str(directory / "chat.txt")],
        "resume": str(directory / "checkpoint.json"),
        "format": "kick",
        "quiet": True,
        "verify_output": True,
        "timeout": 60,
        **changes,
    }


def _chat_parameters(directory):
    """Return only request fields, as the runner passes to the checkpoint."""
    parameters = _parameters(directory)
    for key in ("resume", "quiet", "verify_output"):
        del parameters[key]
    return parameters


def _run(monkeypatch, log_path, **parameters):
    """Run one capture and save its debug summary as the CLI log would."""
    lines: list[str] = []
    monkeypatch.setattr(
        "chat_downloader.runtime.runner.log",
        lambda level, text: lines.append(f"[{level.upper()}] {text}"),
    )
    result = execute_run(_ReplayDownloader, **parameters)
    log_path.write_text(
        "".join(line + "\n" for line in lines if "Run summary: " in line),
        encoding="utf-8",
    )
    return result


@pytest.fixture(name="timed_resume")
def timed_resume_fixture(tmp_path, monkeypatch):
    resumed = tmp_path / "resumed"
    logs = [tmp_path / "first.log", tmp_path / "second.log"]
    first = _run(monkeypatch, logs[0], **_parameters(resumed, max_messages=5))
    second = _run(monkeypatch, logs[1], **_parameters(resumed))
    return SimpleNamespace(
        directory=resumed, logs=logs, results=(first, second), tmp_path=tmp_path
    )


def test_timed_limit_resume_matches_fresh_capture_and_inspects_clean(
    timed_resume, monkeypatch
) -> None:
    first, second = timed_resume.results
    assert first.success
    assert first.termination_reason == "message_limit"
    assert first.message_count == 5
    # The timer wraps the checkpoint limit, so its worker cannot read past it.
    assert first.provider_diagnostics["emitted_records"] == 5
    assert first.prefetched_after_deadline_count == 0
    assert first.deadline_prefetch_count_complete is True
    assert second.success
    assert second.termination_reason == "completed"
    assert second.message_count == _RECORDS - 5

    fresh = timed_resume.tmp_path / "fresh"
    fresh_result = _run(
        monkeypatch, timed_resume.tmp_path / "fresh.log", **_parameters(fresh)
    )
    assert fresh_result.success
    for name in ("chat.jsonl", "chat.txt"):
        assert (timed_resume.directory / name).read_bytes() == (
            fresh / name
        ).read_bytes()

    report = inspect_capture(timed_resume.directory / "chat.jsonl", timed_resume.logs)
    accounting = report["replay_accounting"]
    assert report["status"] == "ok", report["review_reasons"]
    assert accounting["emitted_minus_written"] == 0
    assert accounting["message_count"] == _RECORDS


def _rewrite_summary(path, **changes):
    text = path.read_text(encoding="utf-8")
    prefix, literal = text.split("Run summary: ", 1)
    summary = ast.literal_eval(literal)
    provider = changes.pop("provider_diagnostics", {})
    summary.update(changes)
    summary["provider_diagnostics"].update(provider)
    path.write_text(f"{prefix}Run summary: {summary!r}\n", encoding="utf-8")


@pytest.mark.parametrize(
    "changes",
    [
        # Two provider emissions with no deadline or overlap explanation.
        {"provider_diagnostics": {"emitted_records": 7}},
        # A deadline count frozen while the worker still ran is a lower bound.
        {
            "provider_diagnostics": {"emitted_records": 7},
            "prefetched_after_deadline_count": 2,
            "deadline_prefetch_count_complete": False,
        },
        {"deadline_prefetch_count_complete": False},
        # Only a deadline stop can exclude records the provider emitted.
        {
            "provider_diagnostics": {"emitted_records": 7},
            "prefetched_after_deadline_count": 2,
        },
    ],
)
def test_timed_resume_with_unexplained_gap_requires_review(
    timed_resume, changes
) -> None:
    _rewrite_summary(timed_resume.logs[0], **changes)

    report = inspect_capture(timed_resume.directory / "chat.jsonl", timed_resume.logs)

    assert report["status"] == "review"
    assert report["review_reasons"] == ["replay_incomplete_or_inconsistent"]


def test_final_deadline_prefetch_reconciles_replay_emissions(timed_resume) -> None:
    # A deadline stop that excluded two already-emitted records stays clean
    # when the final count explains the whole gap.
    _rewrite_summary(
        timed_resume.logs[0],
        termination_reason="timeout",
        provider_diagnostics={"emitted_records": 7},
        prefetched_after_deadline_count=2,
        deadline_prefetch_count_complete=True,
    )

    report = inspect_capture(timed_resume.directory / "chat.jsonl", timed_resume.logs)

    assert report["status"] == "ok", report["review_reasons"]
    accounting = report["replay_accounting"]
    assert accounting["prefetched_after_deadline_count"] == 2
    assert accounting["emitted_minus_written"] == 0


def test_timed_checkpoint_completes_only_after_consumer_sees_exhaustion(
    tmp_path,
) -> None:
    parameters = _chat_parameters(tmp_path)
    checkpoint = CaptureCheckpoint(str(tmp_path / "checkpoint.json"), parameters)
    assert parameters["timeout"] is None
    chat = _ReplayDownloader().get_chat(**parameters)
    checkpoint.bind(chat)
    assert isinstance(chat.chat, TimedGenerator)
    counter = SimpleNamespace(message_count=0)
    try:
        for _ in range(_RECORDS - 1):
            checkpoint.advance(chat, counter)
        deadline = time.monotonic() + 5
        while not checkpoint._source_exhausted and time.monotonic() < deadline:
            time.sleep(0.01)
        # The worker reached the end, but the last record is still queued.
        assert checkpoint._source_exhausted
        assert not checkpoint.completed
        checkpoint.advance(chat, counter)
        with pytest.raises(StopIteration):
            checkpoint.advance(chat, counter)
        assert checkpoint.completed
    finally:
        chat.close()


def test_timed_backwards_offset_fails_once_without_checkpoint(
    tmp_path, monkeypatch
) -> None:
    class Backwards(_ReplayDownloader):
        numbers = (1, 2, 4, 3, 5)

    errors: list[str] = []
    monkeypatch.setattr(
        "chat_downloader.runtime.runner.log",
        lambda level, text: errors.append(text) if level == "error" else None,
    )

    result = execute_run(Backwards, **_parameters(tmp_path))

    assert not result.success
    assert result.error_message == (
        "Replay offsets moved backwards; checkpoint not advanced."
    )
    assert errors == [result.error_message]
    assert not (tmp_path / "checkpoint.json").exists()


def test_worker_ordering_failure_prevents_silent_checkpoint_skip(tmp_path) -> None:
    parameters = _chat_parameters(tmp_path)
    checkpoint = CaptureCheckpoint(str(tmp_path / "checkpoint.json"), parameters)
    chat = _ReplayDownloader().get_chat(**parameters)
    checkpoint.bind(chat)
    chat.close()
    # A deadline can exclude the prefetched record whose offset failed.
    checkpoint.ordering_failed = True

    with pytest.raises(ValueError, match="moved backwards; checkpoint not advanced"):
        checkpoint.save(chat, 0)

    assert not (tmp_path / "checkpoint.json").exists()


def test_checkpoint_forwards_timer_stop_requests(tmp_path) -> None:
    stops: list[bool] = []

    class Source:
        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration

        def request_stop(self):
            stops.append(True)

    parameters = _chat_parameters(tmp_path)
    checkpoint = CaptureCheckpoint(str(tmp_path / "checkpoint.json"), parameters)
    chat = Chat(Source(), id="video", status="completed")
    checkpoint.bind(chat)
    chat.chat.close()
    assert stops == [True]
