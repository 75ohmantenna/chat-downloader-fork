# SPDX-License-Identifier: MIT

from __future__ import annotations

import ast
import json
import threading
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from requests.exceptions import (
    ConnectionError,  # noqa: A004 — requests.ConnectionError is intentional here
    ProxyError,
    RequestException,
)

from chat_downloader.debugging import TestingException as RuntimeTestingException
from chat_downloader.debugging import (
    TestingModes as RuntimeTestingModes,
)
from chat_downloader.debugging import get_testing_mode, scoped_testing_mode
from chat_downloader.errors import (
    ChatGeneratorError,
    ParsingError,
    RetriesExceeded,
    SiteNotSupported,
)
from chat_downloader.output.continuous_write import ContinuousWriter
from chat_downloader.runtime.capture_manifest import RunManifest
from chat_downloader.runtime.capture_verification import inspect_provider_capture
from chat_downloader.runtime.chat_pipeline import _configure_timeouts
from chat_downloader.runtime.runner import (
    DEBUG_RERUN_HINT,
    RunResult,
    _log_run_summary,
    create_message_callback,
    execute_run,
)
from chat_downloader.sites.models import Chat
from chat_downloader.sites.youtube.capture_inspection import (
    inspect_capture as inspect_youtube_capture,
)
from chat_downloader.utils.timed_generator import TimedGenerator


class _FakeChat:
    write_error_count: int

    def __init__(self, items=(), *, error=None, close_error=None) -> None:
        self.items = iter(items)
        self.error = error
        self.close_error = close_error
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self.items)
        except StopIteration:
            if self.error is not None:
                raise self.error from None
            raise

    def print_formatted(self, _message) -> None: ...

    def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture
def downloader():
    """Build a downloader around a supplied chat or acquisition failure."""

    def make(chat=None, *, error=None, close_error=None):
        class Downloader(_FakeChat):
            def __init__(self, **kwargs):
                super().__init__(close_error=close_error)
                Downloader.instance = self
                self.get_chat = MagicMock(
                    side_effect=error,
                    return_value=chat if chat is not None else _FakeChat(),
                )

        return Downloader

    return make


def test_verification_requires_the_downloader_to_attach_outputs(downloader, tmp_path):
    def source():
        pytest.fail("Verification should reject missing writers before iteration.")
        yield {}

    result = execute_run(
        downloader(Chat(source())),
        quiet=True,
        verify_output=True,
        output=[str(tmp_path / "chat.jsonl"), str(tmp_path / "chat.txt")],
    )

    assert not result.success
    assert result.failure_stage == "bootstrap"
    assert result.parity_status == "not_run"
    assert (
        result.error_message
        == "Output verification requires one JSONL and one TXT file."
    )


def test_message_accounting_cannot_signal_source_exhaustion(downloader, tmp_path):
    class Record(dict):
        def get(self, key, default=None):
            if key == "message_type":
                raise StopIteration("type lookup failed")
            return super().get(key, default)

    path = tmp_path / "chat.jsonl"
    chat = Chat(iter([Record(message="saved"), {"message": "later"}]))
    chat.attach_writer(ContinuousWriter(str(path)))
    result = execute_run(downloader(chat), quiet=True)

    assert not result.success
    assert result.failure_stage == "capture"
    assert result.error_message == "type lookup failed"
    assert result.message_count == 1
    assert json.loads(path.read_text()) == {"message": "saved"}


@pytest.fixture
def logged(monkeypatch):
    entries = []
    monkeypatch.setattr(
        "chat_downloader.runtime.runner.log",
        lambda level, message: entries.append((level, str(message))),
    )
    return entries


def _summary(logged):
    return ast.literal_eval(
        next(
            message.removeprefix("Run summary: ")
            for level, message in logged
            if level == "debug" and message.startswith("Run summary: ")
        )
    )


def test_run_result_preserves_existing_positional_field_order() -> None:
    result = RunResult(True, 7, True, "stopped")

    assert result.success is True
    assert result.message_count == 7
    assert result.interrupted is True
    assert result.error_message == "stopped"
    assert result.message_type_counts == {}


@pytest.mark.parametrize(
    ("error", "fragment"),
    [
        (ChatGeneratorError("gen"), DEBUG_RERUN_HINT),
        (ParsingError("parse"), DEBUG_RERUN_HINT),
        (RuntimeTestingException("test"), DEBUG_RERUN_HINT),
        (ConnectionError("offline"), "internet connection"),
        (RetriesExceeded("failed"), "failed"),
        (SiteNotSupported("no site"), "no site"),
        (RequestException("timeout"), "timeout"),
        (RequestException(), ""),
        (OSError("disk full"), "disk full"),
        (ValueError("max_attempts must be positive"), "max_attempts"),
        (RuntimeError("unexpected acquisition"), "unexpected acquisition"),
        (KeyboardInterrupt(), "Keyboard Interrupt"),
    ],
)
def test_execute_run_reports_acquisition_errors(downloader, logged, error, fragment):
    factory = downloader(error=error)
    result = execute_run(factory)

    assert result.success is False
    assert result.error_message is not None
    assert fragment in result.error_message
    assert result.interrupted is isinstance(error, KeyboardInterrupt)
    errors = [(level, message) for level, message in logged if level == "error"]
    assert errors == ([] if result.interrupted else [("error", result.error_message)])
    if result.interrupted:
        assert any(
            level == "info" and "interrupted by user" in msg for level, msg in logged
        )
    assert _summary(logged)["success"] is False
    assert factory.instance.closed is True


@pytest.mark.parametrize(
    ("error", "prefix"),
    [
        (
            ParsingError("Provider HTTP decoded response exceeds the 16 MiB limit."),
            "Provider HTTP decoded response exceeds the 16 MiB limit. ",
        ),
        (ChatGeneratorError("Missing generator"), "Missing generator. "),
        (RuntimeTestingException("Missing field!  "), "Missing field! "),
        (ParsingError("Unexpected type?"), "Unexpected type? "),
        (ParsingError("Truncated…"), "Truncated… "),
        (ParsingError(), ""),
        (ParsingError("  "), ""),
    ],
)
def test_execute_run_adds_neutral_debug_hint(downloader, logged, error, prefix):
    result = execute_run(downloader(error=error))

    expected = prefix + "Re-run with --logging debug for details."
    assert result.success is False
    assert result.error_message == expected
    assert ("error", expected) in logged


def test_execute_run_reports_proxy_failure_after_retry_exhaustion(downloader, logged):
    error = RetriesExceeded("generic retry failure")
    error.__cause__ = ProxyError("PRIVATE_PROXY_REPLY")

    result = execute_run(downloader(error=error))

    assert not result.success
    assert "Unable to connect through the proxy" in (result.error_message or "")
    assert "PRIVATE_PROXY_REPLY" not in repr(logged)


_PAID_MESSAGES = [
    ("paid_message", "one"),
    ("ticker_paid_message_item", "one"),
    ("membership_item", "two"),
    ("ticker_sponsor_item", "two"),
    ("paid_message", "one"),
]


@pytest.mark.parametrize(
    ("limit", "messages", "emitted"),
    [
        (
            None,
            [
                ("paid_message", "a"),
                ("ticker_paid_message_item", "a"),
                ("text_message", "a"),
            ],
            [0, 2],
        ),
        (1, _PAID_MESSAGES, [0, 2, 4]),
        (
            0,
            [("paid_message", "dup"), ("text_message", "dup"), ("paid_message", "dup")],
            [0, 1],
        ),
    ],
)
def test_create_message_callback_deduplicates(limit, messages, emitted) -> None:
    chat = MagicMock()
    options = {} if limit is None else {"max_seen_message_ids": limit}
    callback = create_message_callback(quiet=False, chat=chat, **options)
    items = [{"message_type": kind, "message_id": key} for kind, key in messages]

    for item in items:
        callback(item)

    assert [call.args[0] for call in chat.print_formatted.call_args_list] == [
        items[index] for index in emitted
    ]


@pytest.mark.parametrize(
    ("cache_size", "quiet", "emitted", "empty"),
    [
        (1, False, 3, False),
        (2, True, 2, False),
        (2, True, 0, True),
    ],
)
def test_execute_run_logs_final_message_and_writer_counts(
    downloader, logged, tmp_path, capsys, cache_size, quiet, emitted, empty
):
    items = (
        []
        if empty
        else [{"message_type": kind, "message_id": key} for kind, key in _PAID_MESSAGES]
    )
    chat = Chat(iter(items), max_seen_message_ids=cache_size)
    chat.set_formatter(lambda item: item["message_id"])
    paths = [tmp_path / "chat.jsonl", tmp_path / "chat.txt"]
    for path in paths:
        chat.attach_writer(ContinuousWriter(str(path), lazy_initialise=empty))

    factory = downloader(chat)
    result = execute_run(factory, quiet=quiet, max_seen_message_ids=cache_size)
    assert factory.instance.closed is True

    assert result.success is True
    assert result.message_count == len(items)
    assert result.message_type_counts == (
        {}
        if empty
        else {
            "paid_message": 2,
            "ticker_paid_message_item": 1,
            "membership_item": 1,
            "ticker_sponsor_item": 1,
        }
    )
    summary = _summary(logged)
    assert summary["message_count"] == result.message_count
    assert summary["message_type_counts"] == result.message_type_counts
    assert summary["formatted_duplicates_suppressed"] == len(items) - emitted
    assert summary["output_writers"] == [
        {"file_name": str(path), "file_created": not empty, "records_written": count}
        for path, count in zip(paths, [len(items), emitted], strict=True)
    ]
    if empty:
        for path in paths:
            assert not path.exists()
            assert any(
                level == "info" and str(path) in message for level, message in logged
            )
    else:
        assert [json.loads(line) for line in paths[0].read_text().splitlines()] == items
        assert paths[1].read_text().splitlines() == ["one", "two", "one"][:emitted]
    expected = ["one", "two", "one"][:emitted]
    assert capsys.readouterr().out.splitlines() == ([] if quiet else expected)


def test_run_console_cache_limit_leaves_txt_cache_unchanged(
    downloader, tmp_path, capsys
):
    items = [{"message_type": kind, "message_id": key} for kind, key in _PAID_MESSAGES]
    chat = Chat(iter(items))
    chat.set_formatter(lambda item: item["message_id"])
    path = tmp_path / "chat.txt"
    chat.attach_writer(ContinuousWriter(str(path)))
    result = execute_run(downloader(chat), max_seen_message_ids=1)
    assert result.success
    assert capsys.readouterr().out.splitlines() == ["one", "two", "one"]
    assert path.read_text().splitlines() == ["one", "two"]


@pytest.mark.parametrize(
    "complete", [False, True], ids=["still-running", "just-exited"]
)
def test_execute_run_freezes_prefetch_before_provider_counters(
    downloader, logged, monkeypatch, complete
):
    advance_started = threading.Event()
    allow_item = threading.Event()
    non_emission_counts = {"invalid messages": 0}
    malformed_event_type_counts = {"text_message": 0}
    diagnostics: dict[str, object] = {
        "live_emitted_count": 0,
        "non_emission_counts": non_emission_counts,
        "malformed_event_type_counts": malformed_event_type_counts,
    }
    observed = deepcopy(diagnostics)

    def blocked_source():
        advance_started.set()
        allow_item.wait()
        diagnostics["live_emitted_count"] = 1
        non_emission_counts["invalid messages"] = 1
        malformed_event_type_counts["text_message"] = 1
        yield {"message_type": "text_message", "message_id": "late"}

    timed_source = TimedGenerator(blocked_source())
    original_summary = timed_source.deadline_prefetch_summary

    def observe_worker_exit():
        allow_item.set()
        timed_source._worker.join(timeout=5)
        return original_summary()

    if complete:
        monkeypatch.setattr(
            timed_source, "deadline_prefetch_summary", observe_worker_exit
        )
        observed["live_emitted_count"] = 1
        observed["non_emission_counts"] = {"invalid messages": 1}
        observed["malformed_event_type_counts"] = {"text_message": 1}
    try:
        assert advance_started.wait(timeout=5)
        timed_source._timeout_deadline = 0.0
        result = execute_run(
            downloader(Chat(timed_source, diagnostics=diagnostics)), quiet=True
        )
        assert result.success is True
        assert result.message_count == 0
        summary = _summary(logged)
        assert summary["prefetched_after_deadline_count"] == int(complete)
        assert summary["deadline_prefetch_count_complete"] is complete
        assert summary["provider_diagnostics"] == observed
    finally:
        allow_item.set()
        timed_source._worker.join(timeout=5)

    assert not timed_source._worker.is_alive()
    assert original_summary() == (1, True)
    assert diagnostics == {
        "live_emitted_count": 1,
        "non_emission_counts": {"invalid messages": 1},
        "malformed_event_type_counts": {"text_message": 1},
    }
    assert result.provider_diagnostics == observed
    assert result.prefetched_after_deadline_count == int(complete)
    assert result.deadline_prefetch_count_complete is complete
    assert _summary(logged)["provider_diagnostics"] == observed


@pytest.mark.parametrize("release_at", ["inspection", "manifest"])
def test_run_reports_preserve_provider_observation_after_late_source_completion(
    downloader, logged, tmp_path, monkeypatch, release_at
):
    advance_started = threading.Event()
    allow_item = threading.Event()
    diagnostics_changed = threading.Event()
    non_emission_counts = {"invalid messages": 0}
    malformed_event_type_counts = {"text_message": 0}
    diagnostics = {
        "parse_error": 0,
        "prior_message_count": 0,
        "history_complete": True,
        "non_emission_counts": non_emission_counts,
        "malformed_event_type_counts": malformed_event_type_counts,
    }
    observed = deepcopy(diagnostics)
    observed["termination_reason"] = "timeout"

    def blocked_source():
        advance_started.set()
        allow_item.wait()
        non_emission_counts["invalid messages"] = 1
        malformed_event_type_counts["text_message"] = 1
        diagnostics.update(
            parse_error=1,
            prior_message_count=7,
            history_complete=False,
            non_emission_counts=non_emission_counts,
            malformed_event_type_counts=malformed_event_type_counts,
        )
        diagnostics_changed.set()
        yield {"message_type": "text_message", "message_id": "late"}

    chat = Chat(blocked_source(), status="completed", diagnostics=diagnostics)
    _configure_timeouts(chat, timeout=60, inactivity_timeout=None)
    timed_source = chat.chat
    paths = [tmp_path / "chat.jsonl", tmp_path / "chat.txt"]
    for path in paths:
        chat.attach_writer(ContinuousWriter(str(path), lazy_initialise=True))
    chat._capture_inspector = lambda path, summary: inspect_youtube_capture(
        path, run_summary=summary
    )
    original_write = RunManifest.write

    def release_source():
        allow_item.set()
        assert diagnostics_changed.wait(timeout=5)

    def inspect(*args, **kwargs):
        if release_at == "inspection":
            release_source()
        return inspect_provider_capture(*args, **kwargs)

    def write(manifest, *args, **kwargs):
        if release_at == "manifest":
            release_source()
        return original_write(manifest, *args, **kwargs)

    monkeypatch.setattr(
        "chat_downloader.runtime.runner.inspect_provider_capture", inspect
    )
    monkeypatch.setattr(RunManifest, "write", write)
    manifest_path = tmp_path / "run.json"
    try:
        assert advance_started.wait(timeout=5)
        timed_source._timeout_deadline = 0.0
        result = execute_run(
            downloader(chat),
            quiet=True,
            output=[str(path) for path in paths],
            verify_output=True,
            run_manifest=str(manifest_path),
        )
    finally:
        allow_item.set()
        timed_source.close()
        timed_source._worker.join(timeout=5)

    assert not timed_source._worker.is_alive()
    assert timed_source.deadline_prefetch_summary() == (1, True)
    assert result.success is True
    assert result.termination_reason == "timeout"
    assert result.parity_status == "passed"
    assert result.provider_diagnostics == observed
    assert diagnostics["parse_error"] == 1
    manifest = json.loads(manifest_path.read_text())
    summary = _summary(logged)
    assert manifest["replay_complete"] is False
    assert manifest["prior_message_count"] == 0
    assert manifest["provider_diagnostics"] == {
        "parse_error": 0,
        "non_emission_counts": {"invalid messages": 0},
    }
    assert summary["provider_diagnostics"] == observed
    inspection = result.provider_inspection
    assert inspection["status"] == "ok"
    assert inspection["run_accounting"]["counters"]["parse_error"] == 0
    assert inspection["run_accounting"]["summary_minus_records"] == 0
    assert (
        manifest["provider_inspection"] == summary["provider_inspection"] == inspection
    )
    for report in (inspection, manifest, summary):
        assert report["prefetched_after_deadline_count"] == 0
        assert report["deadline_prefetch_count_complete"] is False


def test_run_reports_preserve_an_empty_provider_observation(
    downloader, logged, tmp_path, monkeypatch
):
    allow_update = threading.Event()
    diagnostics_changed = threading.Event()
    diagnostics = {}
    chat = Chat(iter(()), diagnostics=diagnostics)
    paths = [tmp_path / "chat.jsonl", tmp_path / "chat.txt"]
    for path in paths:
        chat.attach_writer(ContinuousWriter(str(path), lazy_initialise=True))
    chat._capture_inspector = lambda path, summary: inspect_youtube_capture(
        path, run_summary=summary
    )

    def late_diagnostics():
        allow_update.wait()
        diagnostics.update(parse_error=1, prior_message_count=7)
        diagnostics_changed.set()

    def inspect(*args, **kwargs):
        allow_update.set()
        assert diagnostics_changed.wait(timeout=5)
        return inspect_provider_capture(*args, **kwargs)

    monkeypatch.setattr(
        "chat_downloader.runtime.runner.inspect_provider_capture", inspect
    )
    worker = threading.Thread(target=late_diagnostics)
    worker.start()
    manifest_path = tmp_path / "run.json"
    try:
        result = execute_run(
            downloader(chat),
            quiet=True,
            output=[str(path) for path in paths],
            verify_output=True,
            run_manifest=str(manifest_path),
        )
    finally:
        allow_update.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert result.success is True
    assert result.parity_status == "passed"
    assert result.provider_diagnostics == {}
    assert diagnostics == {"parse_error": 1, "prior_message_count": 7}
    manifest = json.loads(manifest_path.read_text())
    summary = _summary(logged)
    assert manifest["prior_message_count"] == 0
    assert manifest["provider_diagnostics"] == summary["provider_diagnostics"] == {}
    inspection = result.provider_inspection
    assert inspection["status"] == "ok"
    assert inspection["run_accounting"]["counters"]["parse_error"] == 0
    assert inspection["run_accounting"]["summary_minus_records"] == 0
    assert (
        manifest["provider_inspection"] == summary["provider_inspection"] == inspection
    )


def test_provider_inspector_cannot_change_shutdown_counts_or_nested_diagnostics(
    downloader, logged, tmp_path
):
    class Source(_FakeChat):
        def deadline_prefetch_summary(self):
            return 3, False

    observed = {
        "live_emitted_count": 0,
        "non_emission_counts": {"invalid messages": 0},
        "malformed_event_type_counts": {"text_message": 0},
    }
    chat = Chat(Source(), diagnostics=deepcopy(observed))
    paths = [tmp_path / "chat.jsonl", tmp_path / "chat.txt"]
    for path in paths:
        chat.attach_writer(ContinuousWriter(str(path), lazy_initialise=True))

    def inspect(_path, summary):
        assert summary["prefetched_after_deadline_count"] == 3
        assert summary["deadline_prefetch_count_complete"] is False
        summary["prefetched_after_deadline_count"] = 99
        summary["deadline_prefetch_count_complete"] = True
        diagnostics = summary["provider_diagnostics"]
        diagnostics["live_emitted_count"] = 99
        diagnostics["non_emission_counts"]["invalid messages"] = 99
        diagnostics["malformed_event_type_counts"]["text_message"] = 99
        return {
            "status": "ok",
            "prefetched_after_deadline_count": 99,
            "deadline_prefetch_count_complete": True,
        }

    chat._capture_inspector = inspect
    manifest_path = tmp_path / "run.json"
    result = execute_run(
        downloader(chat),
        quiet=True,
        output=[str(path) for path in paths],
        verify_output=True,
        run_manifest=str(manifest_path),
    )

    assert result.success is True
    assert result.prefetched_after_deadline_count == 3
    assert result.deadline_prefetch_count_complete is False
    assert result.provider_diagnostics == observed
    assert chat.diagnostics == observed
    summary = _summary(logged)
    manifest = json.loads(manifest_path.read_text())
    assert result.provider_inspection is not None
    for report in (result.provider_inspection, manifest, summary):
        assert report["prefetched_after_deadline_count"] == 3
        assert report["deadline_prefetch_count_complete"] is False
    assert summary["provider_diagnostics"] == observed
    assert manifest["provider_diagnostics"] == {
        "live_emitted_count": 0,
        "non_emission_counts": {"invalid messages": 0},
    }


@pytest.mark.parametrize(
    ("failure", "error_message", "parity"),
    [
        (None, None, "passed"),
        (ValueError("primary"), "primary", "not_run"),
        (KeyboardInterrupt(), "Keyboard Interrupt", "passed"),
    ],
)
def test_provider_observation_preserves_opaque_adapter_values_and_run_outcomes(
    downloader, logged, tmp_path, failure, error_message, parity
):
    class CopyProtected:
        def __deepcopy__(self, _memo):
            raise AssertionError("Opaque adapter value must not be copied")

    opaque = CopyProtected()
    lock = threading.Lock()
    containers = {
        "list": [{"count": 0, "opaque": opaque}],
        "tuple": ({"count": 0},),
    }
    chat = Chat(
        _FakeChat(error=failure),
        diagnostics={"lock": lock, "opaque": opaque, "containers": containers},
    )
    paths = [tmp_path / "chat.jsonl", tmp_path / "chat.txt"]
    for path in paths:
        chat.attach_writer(ContinuousWriter(str(path), lazy_initialise=True))

    def inspect(_path, summary):
        state = summary["provider_diagnostics"]
        assert state["lock"] is lock
        assert state["opaque"] is opaque
        assert state["containers"]["list"][0]["opaque"] is opaque
        state["containers"]["list"][0]["count"] = 99
        state["containers"]["tuple"][0]["count"] = 99
        return {"status": "ok"}

    chat._capture_inspector = inspect
    manifest_path = tmp_path / "run.json"
    result = execute_run(
        downloader(chat),
        quiet=True,
        output=[str(path) for path in paths],
        verify_output=True,
        run_manifest=str(manifest_path),
    )

    assert result.success is (failure is None)
    assert result.interrupted is isinstance(failure, KeyboardInterrupt)
    assert result.error_message == error_message
    assert result.parity_status == parity
    assert result.provider_inspection["status"] == "ok"
    assert containers["list"][0]["count"] == containers["tuple"][0]["count"] == 0
    containers["list"][0]["count"] = 1
    containers["tuple"][0]["count"] = 1
    state = result.provider_diagnostics
    assert state["lock"] is lock
    assert state["opaque"] is opaque
    assert state["containers"]["list"][0]["opaque"] is opaque
    assert state["containers"]["list"][0]["count"] == 0
    assert state["containers"]["tuple"][0]["count"] == 0
    manifest = json.loads(manifest_path.read_text())
    assert manifest["success"] is result.success
    assert manifest["parity_status"] == parity
    assert manifest["provider_diagnostics"] == {}
    assert any(message.startswith("Run summary: ") for _level, message in logged)


def test_provider_observation_survives_dictionary_growth_during_copy(
    downloader, logged, tmp_path
):
    advance_started = threading.Event()
    copying = threading.Event()
    changed = threading.Event()
    armed = False

    class ObservedKey(str):
        def __hash__(self):
            if armed and not copying.is_set():
                copying.set()
                assert changed.wait(timeout=5)
            return super().__hash__()

    # Hashing into the detached destination pauses copying while the source
    # inserts a new reason. A live items() iterator would be invalidated.
    reasons = {ObservedKey("invalid messages"): 0, "time-range stop": 0}
    diagnostics = {"parse_error": 0, "non_emission_counts": reasons}

    def source():
        advance_started.set()
        assert copying.wait(timeout=5)
        reasons["time-range filtered"] = 1
        changed.set()
        yield {"message_type": "text_message", "message_id": "late"}

    chat = Chat(source(), diagnostics=diagnostics)
    _configure_timeouts(chat, timeout=60, inactivity_timeout=None)
    timed = chat.chat
    manifest_path = tmp_path / "run.json"
    try:
        assert advance_started.wait(timeout=5)
        timed._timeout_deadline = 0.0
        armed = True
        result = execute_run(
            downloader(chat), quiet=True, run_manifest=str(manifest_path)
        )
    finally:
        copying.set()
        changed.set()
        timed.close()
        timed._worker.join(timeout=5)

    assert not timed._worker.is_alive()
    assert reasons["time-range filtered"] == 1
    expected = {"invalid messages": 0, "time-range stop": 0}
    assert result.success
    assert result.termination_reason == "timeout"
    assert result.provider_diagnostics["non_emission_counts"] == expected
    report = json.loads(manifest_path.read_text())
    assert report["provider_diagnostics"]["non_emission_counts"] == expected
    assert _summary(logged)["provider_diagnostics"]["non_emission_counts"] == expected


def test_log_run_summary_redacts_credentials(logged):
    chat = SimpleNamespace(
        _output_dispatcher=SimpleNamespace(
            formatted_duplicates_suppressed=0,
            writer_summaries=[
                {
                    "file_name": "https://alice:hunter2@example.invalid/chat.jsonl",
                    "file_created": False,
                    "records_written": 0,
                }
            ],
        )
    )
    _log_run_summary(chat, RunResult(success=True, termination_reason="completed"))

    assert {level for level, _message in logged} == {"info", "debug"}
    assert all("hunter2" not in message for _level, message in logged)
    assert all("<redacted>@example.invalid" in message for _level, message in logged)


@pytest.mark.parametrize("success", [False, True])
@pytest.mark.parametrize("exists", [False, True])
def test_empty_output_summary_distinguishes_existing_files_and_errors(
    tmp_path, logged, success, exists
):
    path = tmp_path / "chat.jsonl"
    if exists:
        path.write_text('{"message": "already captured"}\n')
    chat = SimpleNamespace(
        _output_dispatcher=SimpleNamespace(
            writer_summaries=[
                {"file_name": str(path), "file_created": False, "records_written": 0}
            ]
        )
    )
    _log_run_summary(chat, RunResult(success=success))
    info = [msg for level, msg in logged if level == "info"]
    if not success:
        assert info == []
    elif exists:
        assert info == [f"No new records appended to existing output: {path}"]
        assert path.read_text() == '{"message": "already captured"}\n'
    else:
        assert info == [
            (
                "Lazy output file was not created because no records were "
                f"retrieved: {path}"
            )
        ]


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError("long path")])
def test_lazy_output_stat_failure_does_not_replace_success(
    monkeypatch, tmp_path, downloader, logged, error
):
    chat = Chat(iter(()))
    chat.attach_writer(
        ContinuousWriter(str(tmp_path / "chat.jsonl"), lazy_initialise=True)
    )
    monkeypatch.setattr(Path, "exists", MagicMock(side_effect=error))
    result = execute_run(downloader(chat), quiet=True)
    assert result.success
    assert result.message_count == 0
    assert _summary(logged)["success"] is True


@pytest.mark.parametrize("message_count", [0, 1])
@pytest.mark.parametrize("propagate", [False, True])
def test_execute_run_interrupt_closes_real_chat_source(
    downloader, logged, message_count, propagate
):
    source = _FakeChat(
        [{"message_type": "text_message", "message_id": "1"}] * message_count,
        error=KeyboardInterrupt(),
    )
    factory = downloader(Chat(source))
    if propagate:
        with pytest.raises(KeyboardInterrupt):
            execute_run(factory, quiet=True, propagate_interrupt=True)
    else:
        result = execute_run(factory, quiet=True)
        assert result.interrupted is True
        assert result.message_count == message_count
        assert not any(level == "error" for level, _ in logged)
        assert result.termination_reason == "interrupted"

    assert source.closed is True
    assert factory.instance.closed is True
    assert _summary(logged)["message_count"] == message_count


def test_execute_run_propagates_acquisition_interrupt(downloader):
    factory = downloader(error=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        execute_run(factory, propagate_interrupt=True)
    assert factory.instance.closed is True


@pytest.mark.parametrize(
    ("chat_error", "writer_errors", "downloader_error", "expected"),
    [
        (OSError("close failed"), 0, None, "close failed"),
        (RuntimeError("programmer bug"), 0, None, "programmer bug"),
        (
            None,
            0,
            RuntimeError("downloader cleanup failed"),
            "downloader cleanup failed",
        ),
        (RuntimeError("chat"), 1, RuntimeError("session"), "chat"),
        (
            ValueError("chat"),
            1,
            RuntimeError("session"),
            "1 output writer(s) reported errors during close",
        ),
        (OSError("chat"), 0, RuntimeError("session"), "session"),
    ],
)
def test_execute_run_cleanup_without_primary_error(
    downloader, logged, chat_error, writer_errors, downloader_error, expected
):
    chat = _FakeChat(close_error=chat_error)
    chat.write_error_count = writer_errors
    factory = downloader(chat, close_error=downloader_error)
    result = execute_run(factory)

    assert not result.success
    assert result.failure_stage == "shutdown"
    assert result.termination_reason == "error"
    assert result.error_message == expected
    assert ("error", expected) in logged
    warnings = [message for level, message in logged if level == "warning"]
    assert warnings == (
        [f"Error finalizing chat output: {chat_error}"]
        if isinstance(chat_error, (OSError, ValueError))
        else []
    )
    assert factory.instance.closed is True
    assert chat.closed is True


def test_execute_run_preserves_primary_error_when_cleanup_fails(downloader, logged):
    chat = _FakeChat(
        error=ChatGeneratorError("generator failed"),
        close_error=RuntimeError("chat cleanup failed"),
    )
    factory = downloader(chat, close_error=RuntimeError("downloader cleanup failed"))
    result = execute_run(factory)

    assert result.success is False
    assert "generator failed" in result.error_message
    assert DEBUG_RERUN_HINT in result.error_message
    assert ("error", result.error_message) in logged
    for fragment in ("chat cleanup failed", "downloader cleanup failed"):
        assert any(
            level == "warning" and fragment in message for level, message in logged
        )
    assert chat.closed is True
    assert factory.instance.closed is True


def test_unexpected_chat_close_error_still_writes_manifest(
    downloader, monkeypatch, tmp_path
):
    chat = Chat(iter(()), id="video", status="completed")
    close = MagicMock(side_effect=RuntimeError("close failed"))
    monkeypatch.setattr(chat, "close", close)
    factory = downloader(chat)
    manifest = tmp_path / "run.json"
    result = execute_run(factory, run_manifest=str(manifest))
    assert not result.success
    assert result.error_message == "close failed"
    assert factory.instance.closed
    assert json.loads(manifest.read_text())["success"] is False


def test_execute_run_detects_write_errors(downloader, logged):
    chat = _FakeChat()
    chat.write_error_count = 1
    result = execute_run(downloader(chat))

    assert result.success is False
    assert "output writer(s) reported errors" in result.error_message
    assert _summary(logged)["success"] is False


@pytest.mark.parametrize("error_type", [ValueError, LookupError])
def test_unexpected_writer_close_during_exhaustion_fails_run(
    downloader, logged, tmp_path, monkeypatch, error_type
):
    message = {"message": "kept"}
    chat = Chat(iter((message,)))
    first_path = tmp_path / "first.jsonl"
    later_path = tmp_path / "later.jsonl"
    first = ContinuousWriter(str(first_path))
    later = ContinuousWriter(str(later_path))
    assert first.writer is not None
    assert later.writer is not None
    streams = (first.writer.file, later.writer.file)
    close = first.close
    close_calls = []

    def unexpected_close():
        close_calls.append(True)
        close()
        raise error_type("custom writer close failed")

    monkeypatch.setattr(first, "close", unexpected_close)
    chat.attach_writer(first)
    chat.attach_writer(later)
    factory = downloader(chat)

    result = execute_run(factory, quiet=True)

    assert not result.success
    assert result.message_count == 1
    assert "1 output writer(s) reported errors during close" in result.error_message
    assert _summary(logged)["success"] is False
    assert factory.instance.closed
    assert chat.write_error_count == 1
    assert all(stream is not None and stream.closed for stream in streams)
    assert json.loads(first_path.read_text()) == message
    assert json.loads(later_path.read_text()) == message
    chat.close()
    assert close_calls == [True]
    assert chat.write_error_count == 1


@pytest.mark.parametrize(
    ("options", "expected_mode"),
    [
        ({"pause_on_debug": True}, RuntimeTestingModes.PAUSE_ON_DEBUG),
        ({"exit_on_debug": True}, RuntimeTestingModes.EXIT_ON_DEBUG),
        ({}, RuntimeTestingModes.NONE),
    ],
)
def test_execute_run_configures_and_resets_testing_mode(options, expected_mode):
    class Downloader:
        def __init__(self, **kwargs):
            assert get_testing_mode() is expected_mode

        def get_chat(self, **kwargs):
            return _FakeChat()

        def close(self):
            pass

    with scoped_testing_mode(RuntimeTestingModes.EXIT_ON_ERROR):
        assert execute_run(Downloader, **options).success
        assert get_testing_mode() is RuntimeTestingModes.EXIT_ON_ERROR


def test_execute_run_restores_testing_mode_after_interrupt(downloader):
    with (
        scoped_testing_mode(RuntimeTestingModes.EXIT_ON_ERROR),
        pytest.raises(KeyboardInterrupt),
    ):
        try:
            execute_run(
                downloader(error=KeyboardInterrupt()),
                propagate_interrupt=True,
                exit_on_debug=True,
            )
        finally:
            assert get_testing_mode() is RuntimeTestingModes.EXIT_ON_ERROR
