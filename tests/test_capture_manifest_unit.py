# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chat_downloader.models import ChatRequest
from chat_downloader.output.continuous_write import ContinuousWriter
from chat_downloader.runtime.capture_checkpoint import checkpoint_lock
from chat_downloader.runtime.capture_manifest import RunManifest, is_completed_replay
from chat_downloader.runtime.chat_pipeline import configure_chat
from chat_downloader.runtime.runner import RunResult, execute_run
from chat_downloader.sites.models import Chat
from chat_downloader.sites.twitch.irc_diagnostics import _TwitchLiveDiagnostics
from chat_downloader.utils import atomic_files
from chat_downloader.utils.interrupts import raise_or_defer_interrupt
from tests.test_capture_checkpoint_unit import (
    Downloader,
    capture_params,  # noqa: F401 - pytest discovers this imported fixture
    load_json,
    message,
)


def _intercept_manifest_open(monkeypatch, replacement):
    original_write = RunManifest.write

    def write(manifest, *args, **kwargs):
        with monkeypatch.context() as scoped:
            scoped.setattr(
                "chat_downloader.runtime.capture_evidence.os",
                SimpleNamespace(**(vars(os) | {"open": replacement})),
            )
            return original_write(manifest, *args, **kwargs)

    monkeypatch.setattr(RunManifest, "write", write)


@pytest.fixture
def chat_state(monkeypatch):
    original = Downloader.get_chat
    diagnostics = {}

    def get_chat(self, **kwargs):
        chat = original(self, **kwargs)
        chat.diagnostics.update(diagnostics)
        chat.site._NAME = "Twitch.tv"
        return chat

    monkeypatch.setattr(Downloader, "get_chat", get_chat)
    return diagnostics


@pytest.fixture
def manifest(tmp_path):
    path = tmp_path / "run.json"

    def run(downloader=Downloader, **kwargs):
        result = execute_run(downloader, run_manifest=str(path), **kwargs)
        return result, load_json(path)

    return run


@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "exhausted-resume"])
def test_manifest_certifies_closed_files_and_completed_run(
    tmp_path, resumed, manifest, chat_state, params
):
    if resumed:
        assert execute_run(Downloader, **params).success
    result, report = manifest(**params, require_complete=True)
    assert result.success
    assert report["replay_complete"]
    assert report["parity_status"] == "passed"
    assert report["format_names"] == ([] if resumed else ["kick"])
    assert report["message_count"] == (0 if resumed else 4)
    assert report["prior_message_count"] == (4 if resumed else 0)
    assert report["recording"]["id"] == "video"
    assert report["recording"]["site_name"] == "Twitch.tv"
    for item in report["outputs"]:
        artifact = tmp_path / item["file_name"].split("/")[-1]
        assert item["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert "Record 1" not in (tmp_path / "run.json").read_text()


def test_manifest_keeps_presets_rendered_before_metadata_changes(tmp_path, manifest):
    class StatusChangingDownloader(Downloader):
        def get_chat(self, **kwargs):
            def source():
                chat.status = "live"
                yield message(1, 10)
                chat.status = "was_live"
                yield message(2, 11)
                chat.status = None

            chat = Chat(source(), id="video")
            configure_chat(
                chat,
                ChatRequest.from_kwargs(**kwargs),
                Mock(
                    spec_set=["is_live_status", "resolve_live_format"],
                    is_live_status=lambda status: status == "live",
                    resolve_live_format=lambda _: "youtube_live_default",
                ),
            )
            return chat

    result, report = manifest(
        StatusChangingDownloader,
        url="https://example.invalid/video",
        format="youtube",
        output=str(tmp_path / "chat.txt"),
        quiet=True,
    )
    assert result.success
    assert report["recording"]["status"] is None
    assert report["format_names"] == ["youtube", "youtube_live_default"]


@pytest.mark.parametrize("sensitive_name", [False, True])
def test_manifest_reports_only_safe_custom_preset_names(
    tmp_path, manifest, sensitive_name
):
    key = "AIza" + "A" * 35
    name = f"https://example.invalid/?key={key}." if sensitive_name else "my_preset"
    formats = tmp_path / "private-presets.json"
    formats.write_text(json.dumps({name: {"template": "Custom {message}"}}))
    output = tmp_path / "chat.txt"

    result, report = manifest(
        url="https://example.invalid/video",
        format=name,
        format_file=str(formats),
        output=str(output),
        quiet=True,
    )
    assert result.success
    assert output.read_text().splitlines()[0] == "Custom Record 1"
    assert report["format_names"] == ([] if sensitive_name else [name])
    content = (tmp_path / "run.json").read_text()
    assert key not in content
    assert formats.name not in content


@pytest.mark.parametrize("boundary", ["hash", "publish"])
@pytest.mark.parametrize(
    "outcome", ["complete", "capture-error", "interrupt", "close-error"]
)
def test_checkpoint_lease_excludes_competing_capture_through_manifest(
    tmp_path, monkeypatch, params, boundary, outcome
):
    path = tmp_path / "run.json"
    outputs = [Path(name) for name in params["output"]]
    attempts = []
    entered = False
    prefixes = {}
    original_open = os.open
    original_link = os.link

    class PrefixDownloader(Downloader):
        records = Downloader.records[:2]

        def close(self):
            if outcome == "close-error":
                raise OSError("close failed")
            super().close()

    if outcome == "capture-error":
        monkeypatch.setattr(PrefixDownloader, "failure", ValueError("capture failed"))
    elif outcome == "interrupt":
        monkeypatch.setattr(PrefixDownloader, "failure", KeyboardInterrupt())

    def compete():
        nonlocal entered
        entered = True
        prefixes.update((output, output.read_bytes()) for output in outputs)
        attempts.append(execute_run(Downloader, **params))

    def open_artifact(name, flags, *args, **kwargs):
        if (
            boundary == "hash"
            and not entered
            and Path(name) in outputs
            and flags & os.O_ACCMODE == os.O_RDONLY
        ):
            compete()
        return original_open(name, flags, *args, **kwargs)

    def publish_report(source, destination, *args, **kwargs):
        if Path(destination).name == path.name and boundary == "publish":
            compete()
        return original_link(source, destination, *args, **kwargs)

    _intercept_manifest_open(monkeypatch, open_artifact)
    monkeypatch.setattr(
        atomic_files, "os", SimpleNamespace(**(vars(os) | {"link": publish_report}))
    )

    result = execute_run(PrefixDownloader, **params, run_manifest=str(path))

    assert result.success is (outcome == "complete")
    assert result.message_count == 2
    assert len(attempts) == 1
    assert not attempts[0].success
    assert attempts[0].message_count == 0
    assert "checkpoint.json.lock" in attempts[0].error_message
    report = load_json(path)
    assert report["message_count"] == 2
    for item in report["outputs"]:
        output = Path(item["file_name"])
        assert item["records_written"] == 2
        assert item["sha256"] == hashlib.sha256(prefixes[output]).hexdigest()
        assert output.read_bytes() == prefixes[output]
    with checkpoint_lock(params["resume"]):
        assert (tmp_path / "checkpoint.json.lock").exists()
    assert not (tmp_path / "checkpoint.json.lock").exists()


@pytest.mark.parametrize("boundary", ["hash", "publish"])
@pytest.mark.parametrize(
    "failure",
    [
        OSError("manifest failed"),
        ValueError("manifest failed"),
        RuntimeError("manifest failed"),
        KeyboardInterrupt(),
    ],
    ids=["os-error", "value-error", "unexpected-error", "interrupt"],
)
def test_checkpoint_lease_covers_failed_manifest_and_is_released(
    tmp_path, monkeypatch, params, boundary, failure
):
    path = tmp_path / "run.json"
    outputs = [Path(name) for name in params["output"]]
    attempts = []
    original_open = os.open
    original_link = os.link

    def fail_manifest():
        attempts.append(boundary)
        with pytest.raises(FileExistsError), checkpoint_lock(params["resume"]):
            pass
        raise failure

    def open_artifact(name, flags, *args, **kwargs):
        if (
            boundary == "hash"
            and Path(name) in outputs
            and flags & os.O_ACCMODE == os.O_RDONLY
        ):
            fail_manifest()
        return original_open(name, flags, *args, **kwargs)

    def publish_report(source, destination, *args, **kwargs):
        if Path(destination).name == path.name and boundary == "publish":
            fail_manifest()
        return original_link(source, destination, *args, **kwargs)

    _intercept_manifest_open(monkeypatch, open_artifact)
    monkeypatch.setattr(
        atomic_files, "os", SimpleNamespace(**(vars(os) | {"link": publish_report}))
    )

    if isinstance(failure, (OSError, ValueError)):
        result = execute_run(Downloader, **params, run_manifest=str(path))
        assert not result.success
        assert result.failure_stage == "manifest"
        assert result.error_message == f"Unable to write run manifest: {failure}"
    else:
        with pytest.raises(type(failure)):
            execute_run(Downloader, **params, run_manifest=str(path))
    assert attempts == [boundary]
    assert not path.exists()
    with checkpoint_lock(params["resume"]):
        assert (tmp_path / "checkpoint.json.lock").exists()
    assert not (tmp_path / "checkpoint.json.lock").exists()


@pytest.mark.parametrize("reasons", [{"invalid messages": 2, "PRIVATE": 1}, "PRIVATE"])
def test_manifest_keeps_bounded_metrics_and_measured_duration(
    monkeypatch, manifest, chat_state, params, reasons
):
    ticks = iter([10.0, 12.5])
    monkeypatch.setattr("chat_downloader.runtime.runner.monotonic", lambda: next(ticks))
    chat_state.update(
        poll_count=3,
        continuation_request_count=4,
        continuation_retry_count=1,
        initial_live_recovery_attempt_count=1,
        initial_live_recovery_success_count=1,
        non_emission_counts=reasons,
        json_error_count="PRIVATE",
        http_error_count=False,
        private_message="PRIVATE",
    )
    result, report = manifest(**params)
    assert result.success
    assert result.elapsed_seconds == report["elapsed_seconds"] == 2.5
    expected = {
        "poll_count": 3,
        "continuation_request_count": 4,
        "continuation_retry_count": 1,
        "initial_live_recovery_attempt_count": 1,
        "initial_live_recovery_success_count": 1,
    }
    if isinstance(reasons, dict):
        expected["non_emission_counts"] = {"invalid messages": 2}
    assert report["provider_diagnostics"] == expected
    assert "PRIVATE" not in json.dumps(report)
    assert report["prefetched_after_deadline_count"] == 0
    assert report["deadline_prefetch_count_complete"] is True


def test_manifest_preserves_incomplete_deadline_accounting(tmp_path):
    chat = Chat()
    path = tmp_path / "run.json"
    result = RunResult(
        prefetched_after_deadline_count=2, deadline_prefetch_count_complete=False
    )
    result.observe_provider(chat, None)
    RunManifest(str(path), None).write(chat, result)
    report = load_json(path)
    assert report["prefetched_after_deadline_count"] == 2
    assert report["deadline_prefetch_count_complete"] is False


@pytest.mark.parametrize("observe", [False, True], ids=["empty-result", "observed"])
def test_direct_manifest_write_uses_only_the_result_provider_observation(
    tmp_path, observe
):
    reasons = {"invalid messages": 0}
    chat = Chat(
        status="completed",
        diagnostics={
            "parse_error": 0,
            "prior_message_count": 3,
            "history_complete": True,
            "non_emission_counts": reasons,
        },
    )
    result = RunResult(success=True, termination_reason="completed")
    if observe:
        result.observe_provider(chat, None)
    reasons["invalid messages"] = 1
    chat.diagnostics.update(
        parse_error=1, prior_message_count=9, history_complete=False
    )
    path = tmp_path / "run.json"

    RunManifest(str(path), None).write(chat, result)

    report = load_json(path)
    assert report["replay_complete"] is True
    assert report["prior_message_count"] == (3 if observe else 0)
    assert report["provider_diagnostics"] == (
        {"parse_error": 0, "non_emission_counts": {"invalid messages": 0}}
        if observe
        else {}
    )


@pytest.mark.parametrize("failure", [None, KeyboardInterrupt(), ValueError("failed")])
def test_manifest_retains_full_twitch_counter_schema_on_shutdown(
    monkeypatch, manifest, chat_state, params, failure
):
    expected = {
        key: index for index, key in enumerate(_TwitchLiveDiagnostics().summary)
    }
    chat_state.update(expected)
    chat_state.update(private_message="PRIVATE", unknown_counter=42)
    monkeypatch.setattr(Downloader, "failure", failure)
    result, report = manifest(**params)
    assert result.success is (failure is None)
    assert report["provider_diagnostics"] == expected
    assert "PRIVATE" not in json.dumps(report)


@pytest.mark.parametrize("invalid", [True, False, -1, 1.5, "PRIVATE", None])
def test_manifest_rejects_invalid_twitch_counters(manifest, chat_state, invalid):
    chat_state.update(dict.fromkeys(_TwitchLiveDiagnostics().summary, invalid))
    result, report = manifest(quiet=True)
    assert result.success
    assert report["provider_diagnostics"] == {}


def test_manifest_retains_zero_twitch_counters(manifest, chat_state):
    expected = _TwitchLiveDiagnostics().summary
    chat_state.update(expected)
    result, report = manifest(quiet=True)
    assert result.success
    assert report["provider_diagnostics"] == expected


@pytest.mark.parametrize("invalid", [-1, True, "PRIVATE", None])
def test_manifest_rejects_invalid_skipped_action_counts(manifest, chat_state, invalid):
    chat_state["non_emission_counts"] = {
        "invalid messages": invalid,
        "time-range filtered": 0,
        "PRIVATE": 3,
    }
    result, report = manifest(quiet=True)
    assert result.success
    assert report["provider_diagnostics"] == {
        "non_emission_counts": {"time-range filtered": 0}
    }


@pytest.mark.parametrize("primary_failure", [False, True])
def test_deadline_observation_failure_preserves_artifacts_and_primary_error(
    tmp_path, params, manifest, primary_failure
):
    class FailedObservation(Downloader):
        def get_chat(self, **kwargs):
            chat = super().get_chat(**kwargs)
            source = chat.chat

            class Source:
                def __iter__(self):
                    return self

                def __next__(self):
                    try:
                        return next(source)
                    except StopIteration:
                        if primary_failure:
                            raise RuntimeError("primary capture failure") from None
                        raise

                def close(self):
                    source.close()

                def deadline_prefetch_summary(self):
                    raise OSError("observation failed")

            chat.chat = Source()
            return chat

    result, report = manifest(FailedObservation, **params)
    assert not result.success
    assert result.message_count == report["message_count"] == 4
    assert load_json(tmp_path / "checkpoint.json")["total"] == 4
    assert result.error_message == (
        "primary capture failure"
        if primary_failure
        else "Unable to observe deadline accounting: observation failed"
    )
    assert report["prefetched_after_deadline_count"] == 0
    assert report["deadline_prefetch_count_complete"] is False


def test_manifest_reports_missing_parent_before_capture(tmp_path, params):
    missing = tmp_path / "missing"

    result = execute_run(Downloader, **params, run_manifest=str(missing / "run.json"))

    assert not result.success
    assert result.error_message == (
        f"Run manifest parent directory must already exist: {missing}"
    )
    assert not missing.exists()
    assert not (tmp_path / "chat.jsonl").exists()
    assert not (tmp_path / "checkpoint.json.lock").exists()


def test_provider_completed_status_enables_resume_and_certification(
    tmp_path, monkeypatch, params
):
    original = Downloader.get_chat

    def get_chat(self, **kwargs):
        chat = original(self, **kwargs)
        chat.status = "was_live"
        chat.site = SimpleNamespace(
            _NAME="youtube.com",
            is_live_status=lambda _status: False,
            is_completed_replay_status=lambda status: status in {"past", "was_live"},
        )
        return chat

    monkeypatch.setattr(Downloader, "get_chat", get_chat)
    first = execute_run(Downloader, **params, max_messages=2)
    assert first.success

    manifest = tmp_path / "run.json"
    second = execute_run(
        Downloader,
        **params,
        require_complete=True,
        run_manifest=str(manifest),
    )
    assert second.success
    report = json.loads(manifest.read_text())
    assert report["replay_complete"] is True
    assert report["recording"]["status"] == "was_live"


def test_completed_replay_preserves_legacy_adapter_fallback() -> None:
    assert is_completed_replay(None) is False

    chat = Chat(status="completed")
    assert is_completed_replay(chat) is True

    chat.site = Mock(spec_set=[])
    assert is_completed_replay(chat) is True

    chat.status = "was_live"
    assert is_completed_replay(chat) is False


@pytest.mark.parametrize("checkpoint", [False, True], ids=["plain", "checkpointed"])
def test_require_complete_rejects_limit_but_preserves_resume(
    tmp_path, checkpoint, params
):
    if not checkpoint:
        params.pop("resume")
    count = 2 if checkpoint else 4
    result = execute_run(
        Downloader, **params, max_messages=count, require_complete=True
    )
    assert not result.success
    assert result.parity_status == "passed"
    assert result.termination_reason == "message_limit"
    if checkpoint:
        assert load_json(tmp_path / "checkpoint.json")["total"] == count
        assert execute_run(Downloader, **params, require_complete=True).success


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("termination_reason", "timeout"),
        ("termination_reason", "inactivity_timeout"),
        ("history_complete", False),
        ("parse_error", 1),
        ("malformed_timestamp", 1),
        ("malformed_object", 1),
    ],
)
def test_completeness_does_not_certify_partial_or_lossy_replay(
    params, chat_state, key, value
):
    chat_state[key] = value
    result = execute_run(Downloader, **params, require_complete=True)
    assert not result.success
    assert result.parity_status == "passed"
    assert not load_json(Path(params["resume"]))["completed"]


@pytest.mark.parametrize("history_complete", [True, False])
def test_empty_resume_keeps_saved_boundary_and_checks_history(
    monkeypatch, params, chat_state, manifest, history_complete
):
    assert execute_run(Downloader, **params, max_messages=1).success
    checkpoint = Path(params["resume"])
    before = load_json(checkpoint)
    monkeypatch.setattr(Downloader, "records", [])
    chat_state.update(
        termination_reason="empty_window", history_complete=history_complete
    )

    result, report = manifest(**params, require_complete=True)
    assert result.success is history_complete
    assert report["replay_complete"] is history_complete
    assert load_json(checkpoint) == {**before, "completed": history_complete}


def test_empty_manifest_does_not_hash_stale_outputs(tmp_path, monkeypatch, manifest):
    monkeypatch.setattr(Downloader, "records", [])
    old = tmp_path / "chat.jsonl"
    old.write_text("old capture")
    result, report = manifest(output=str(old), format="kick", quiet=True)
    assert result.success
    assert report["outputs"][0]["sha256"] is None
    assert old.read_text() == "old capture"


@pytest.mark.parametrize(
    "target",
    ["chat.jsonl", "checkpoint.json", "checkpoint.json.lock", "video.jsonl"],
)
def test_manifest_cannot_alias_outputs_or_checkpoint(tmp_path, target, params):
    if target == "video.jsonl":
        params.pop("resume")
        params.pop("verify_output")
        params["output"] = str(tmp_path / "{id}.jsonl")
    assert not execute_run(
        Downloader, **params, run_manifest=str(tmp_path / target)
    ).success
    if target == "video.jsonl":
        assert not (tmp_path / target).exists()
    assert not (tmp_path / "chat.jsonl").exists()


def test_manifest_collision_keeps_primary_error(tmp_path, params) -> None:
    params.pop("resume")
    params.pop("verify_output")
    params["output"] = str(tmp_path / "{id}.jsonl")
    result = execute_run(
        Downloader, **params, run_manifest=str(tmp_path / "video.jsonl")
    )
    assert not result.success
    assert result.error_message == "Run manifest must be distinct from chat outputs."


def test_unbound_manifest_refuses_direct_write(tmp_path) -> None:
    manifest = RunManifest(str(tmp_path / "run.json"), None)
    manifest.valid = False
    with pytest.raises(ValueError, match="not validated"):
        manifest.write(None, RunResult())


@pytest.mark.parametrize("timing", ["existing", "dangling-link", "close-race"])
def test_manifest_creation_never_clobbers_files(tmp_path, monkeypatch, timing):
    path = tmp_path / "run.json"
    absent = tmp_path / "absent"
    if timing == "dangling-link":
        path.symlink_to(absent)
    elif timing == "existing":
        path.write_text("preserve")
    else:
        monkeypatch.setattr(
            Downloader, "close", lambda self: path.write_text("preserve")
        )
    assert not execute_run(Downloader, quiet=True, run_manifest=str(path)).success
    if timing == "dangling-link":
        assert not absent.exists()
    else:
        assert path.read_text() == "preserve"


def test_failed_metadata_still_has_failure_manifest(monkeypatch, manifest):
    def fail(self, **kwargs):
        raise ValueError("metadata failed")

    monkeypatch.setattr(Downloader, "get_chat", fail)
    result, report = manifest()
    assert not result.success
    assert not report["success"]
    assert not report["replay_complete"]
    assert report["outputs"] == []


def test_interrupted_manifest_reports_failure_and_written_prefix(
    tmp_path, monkeypatch, manifest, params
):
    monkeypatch.setattr(Downloader, "records", [message(1, 10)])
    monkeypatch.setattr(Downloader, "failure", KeyboardInterrupt())
    result, report = manifest(**params)
    assert not result.success
    assert load_json(tmp_path / "checkpoint.json")["total"] == 1
    monkeypatch.undo()
    assert execute_run(Downloader, **params).message_count == 3
    assert result.interrupted
    assert report["termination_reason"] == "interrupted"
    assert not report["replay_complete"]
    assert report["outputs"][0]["records_written"] == 1


@pytest.mark.parametrize("counter", ["parse_error", "malformed_timestamp"])
def test_known_loss_survives_resume_without_reappearing_in_later_pages(
    tmp_path, chat_state, params, counter
):
    chat_state[counter] = 1
    first = execute_run(Downloader, **params, max_messages=2)
    assert first.success
    state = load_json(tmp_path / "checkpoint.json")
    assert state["record_loss"]
    assert not state["completed"]
    chat_state.clear()
    second = execute_run(Downloader, **params, require_complete=True)
    assert not second.success
    assert second.parity_status == "passed"
    assert load_json(tmp_path / "checkpoint.json")["record_loss"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX special-file contract")
def test_manifest_hash_rejects_replaced_fifo_without_blocking(tmp_path):
    output = tmp_path / "chat.jsonl"

    class Replaced(Downloader):
        def close(self):
            output.unlink()
            os.mkfifo(output)

    manifest = tmp_path / "run.json"
    result = execute_run(
        Replaced,
        output=str(output),
        run_manifest=str(manifest),
        format="kick",
        quiet=True,
    )
    assert not result.success
    assert result.error_message is not None
    assert "regular files" in result.error_message
    assert not manifest.exists()


@pytest.mark.parametrize("replacement", ["symlink", "regular", "hardlink"])
def test_manifest_does_not_certify_replaced_output(tmp_path, replacement):
    output = tmp_path / "chat.jsonl"
    victim = tmp_path / "private.txt"
    victim.write_text("PRIVATE_SENTINEL", encoding="utf-8")
    original = tmp_path / "original.jsonl"

    class Replaced(Downloader):
        def close(self):
            output.rename(original)
            if replacement == "symlink":
                output.symlink_to(victim)
            elif replacement == "hardlink":
                os.link(victim, output)
            else:
                output.write_text("OTHER_CAPTURE", encoding="utf-8")

    manifest = tmp_path / "run.json"
    result = execute_run(
        Replaced,
        output=str(output),
        run_manifest=str(manifest),
        format="kick",
        quiet=True,
    )
    assert not result.success
    assert result.failure_stage == "manifest"
    assert not manifest.exists()
    assert victim.read_text(encoding="utf-8") == "PRIVATE_SENTINEL"
    assert (
        json.loads(original.read_text(encoding="utf-8").splitlines()[0])
        == (Downloader.records[0])
    )


@pytest.mark.parametrize("edited", [False, True], ids=["unchanged", "edited"])
def test_manifest_checks_appended_bytes_after_consuming_a_partial_terminator(
    tmp_path, edited
):
    output = tmp_path / "capture.txt"
    output.write_bytes(b"previous\r\nunterminated\r")
    manifest = tmp_path / "run.json"

    class Appended(Downloader):
        def close(self):
            if edited:
                data = output.read_bytes()
                output.write_bytes(data.replace(b"Record 2", b"Edited 2"))

    result = execute_run(
        Appended,
        output=str(output),
        overwrite=False,
        format="kick",
        quiet=True,
        run_manifest=str(manifest),
    )

    assert result.success is not edited
    written = output.read_bytes()
    assert written.startswith(b"previous\r\nunterminated\r\n")
    if edited:
        assert result.error_message is not None
        assert "bytes differ" in result.error_message
        assert not manifest.exists()
    else:
        (output_info,) = load_json(manifest)["outputs"]
        assert output_info["sha256"] == hashlib.sha256(written).hexdigest()


def test_manifest_checks_bytes_again_after_parity(tmp_path, params, monkeypatch):
    from chat_downloader.runtime.capture_verification import verify_capture

    params.pop("resume")
    manifest = tmp_path / "run.json"

    def edit_after_verification(*args, **kwargs):
        verify_capture(*args, **kwargs)
        for name in params["output"]:
            output = Path(name)
            data = output.read_bytes()
            output.write_bytes(data.replace(b"Record 2", b"Edited 2"))

    monkeypatch.setattr(
        "chat_downloader.runtime.runner.verify_capture", edit_after_verification
    )
    result = execute_run(Downloader, **params, run_manifest=str(manifest))

    assert result.parity_status == "passed"
    assert not result.success
    assert result.failure_stage == "manifest"
    assert result.error_message is not None
    assert "bytes differ" in result.error_message
    assert not manifest.exists()


@pytest.mark.parametrize("failure", ["shutdown", "publication"])
@pytest.mark.parametrize("edit", [None, "prefix", "suffix"])
def test_failure_manifest_checks_resumed_bytes(
    tmp_path, monkeypatch, params, failure, edit
):
    assert execute_run(Downloader, **params, max_messages=1).success
    checkpoint = Path(params["resume"])
    previous = checkpoint.read_bytes()
    manifest = tmp_path / "run.json"
    raw, text = map(Path, params["output"])
    replace = Path.replace

    def fail():
        if edit:
            number = b"1" if edit == "prefix" else b"2"
            original = raw.read_bytes()
            changed = original.replace(b"Record " + number, b"Edited " + number)
            assert changed != original
            raw.write_bytes(changed)
        raise OSError(f"{failure} failed")

    class Capture(Downloader):
        def close(self):
            if failure == "shutdown":
                fail()

    def refuse_publication(path, target):
        if target == checkpoint:
            fail()
        return replace(path, target)

    if failure == "publication":
        monkeypatch.setattr(Path, "replace", refuse_publication)
    result = execute_run(Capture, **params, run_manifest=str(manifest))

    assert not result.success
    assert result.error_message == f"{failure} failed"
    assert result.message_count == 3
    assert result.failure_stage == (
        "verification" if failure == "publication" else "shutdown"
    )
    assert result.parity_status == ("passed" if failure == "publication" else "not_run")
    assert checkpoint.read_bytes() == previous
    assert not Path(params["resume"] + ".lock").exists()
    if failure == "publication" and edit == "prefix":
        # The complete file changed after successful group verification.
        assert not manifest.exists()
    else:
        report = load_json(manifest)
        assert not report["success"]
        assert report["failure_stage"] == result.failure_stage
        assert report["prior_message_count"] == 1
        assert report["message_count"] == 3
        first, second = report["outputs"]
        assert first["sha256"] == (
            None if edit else hashlib.sha256(raw.read_bytes()).hexdigest()
        )
        assert second["sha256"] == hashlib.sha256(text.read_bytes()).hexdigest()

    retry = execute_run(Downloader, **params)
    assert not retry.success
    assert retry.error_message is not None
    assert "changed since the checkpoint" in retry.error_message


@pytest.mark.parametrize("case", ["idle", "idle-edit", "offset", "replace", "rename"])
def test_failed_shutdown_requires_the_bound_checkpoint_files(tmp_path, params, case):
    idle = case.startswith("idle")
    options = {} if idle else {"max_messages": 1}
    assert execute_run(Downloader, **params, **options).success
    checkpoint = Path(params["resume"])
    previous = checkpoint.read_bytes()
    raw, text = map(Path, params["output"])
    manifest = tmp_path / "run.json"

    class Capture(Downloader):
        def get_chat(self, **kwargs):
            self.chat = super().get_chat(**kwargs)
            if case == "offset":
                # The writer will start beyond the verified prefix.
                with raw.open("ab") as target:
                    target.write(b"{}\n")
            return self.chat

        def close(self):
            if case == "idle-edit":
                raw.write_bytes(raw.read_bytes().replace(b"Record 1", b"Edited 1"))
            elif case == "replace":
                raw.write_bytes(raw.rename(tmp_path / "original").read_bytes())
            elif case == "rename":
                moved = raw.rename(tmp_path / "moved.jsonl")
                moved.write_bytes(moved.read_bytes().replace(b"Record 1", b"Edited 1"))
                self.chat._output_dispatcher.writers[0].file_name = str(moved)
            raise OSError("shutdown failed")

    result = execute_run(Capture, **params, run_manifest=str(manifest))
    assert not result.success
    assert result.failure_stage == "shutdown"
    assert result.error_message == "shutdown failed"
    assert result.message_count == (0 if idle else 3)
    assert checkpoint.read_bytes() == previous
    if case in {"idle-edit", "replace", "rename"}:
        assert not manifest.exists()
    else:
        report = load_json(manifest)
        assert not report["success"]
        first, second = report["outputs"]
        assert first["sha256"] == (
            None if case == "offset" else hashlib.sha256(raw.read_bytes()).hexdigest()
        )
        assert second["sha256"] == hashlib.sha256(text.read_bytes()).hexdigest()


def test_manifest_checks_the_whole_resumed_file_after_checkpoint_save(
    tmp_path, params, monkeypatch
):
    assert execute_run(Downloader, **params, max_messages=1).success
    manifest = tmp_path / "run.json"
    output = Path(params["output"][0])
    write = RunManifest.write

    def change_prefix(*args, **kwargs):
        original = output.read_bytes()
        assert load_json(Path(params["resume"]))["artifacts"][0] == (
            hashlib.sha256(original).hexdigest()
        )
        edited = original.replace(b"Record 1", b"Edited 1")
        assert edited != original
        output.write_bytes(edited)
        return write(*args, **kwargs)

    monkeypatch.setattr(RunManifest, "write", change_prefix)
    result = execute_run(Downloader, **params, run_manifest=str(manifest))

    assert result.parity_status == "passed"
    assert not result.success
    assert result.failure_stage == "manifest"
    assert result.error_message is not None
    assert "Manifest artifact changed after checkpoint verification" in (
        result.error_message
    )
    assert not manifest.exists()


def test_manifest_uses_interrupted_outcome_for_later_hashes(
    params, manifest, monkeypatch
):
    params.pop("resume")
    raw, text = map(Path, params["output"])

    def interrupt_first_hash(path, flags, *args, **kwargs):
        if path == raw:
            raise_or_defer_interrupt()
            text.write_bytes(b"unaccepted bytes")
        return os.open(path, flags, *args, **kwargs)

    _intercept_manifest_open(monkeypatch, interrupt_first_hash)
    result, report = manifest(**params)
    assert result.interrupted
    assert not report["success"]
    assert report["failure_stage"] == "manifest"
    first, second = report["outputs"]
    assert first["sha256"] == hashlib.sha256(raw.read_bytes()).hexdigest()
    assert second["sha256"] is None


def test_manifest_refuses_to_certify_an_output_without_byte_evidence(tmp_path):
    output = tmp_path / "capture.jsonl"
    output.write_text("{}\n")
    manifest = RunManifest(str(tmp_path / "run.json"), None)
    with Chat(iter(())) as chat:
        chat.attach_writer(
            Mock(
                spec_set=["file_name", "is_initialised", "close"],
                file_name=str(output),
                is_initialised=lambda: True,
            )
        )
        with pytest.raises(ValueError, match="requires recorded byte evidence"):
            manifest.write(chat, RunResult())
    assert not manifest.path.exists()


@pytest.mark.parametrize(
    "provenance",
    [
        {
            "initial_request_profile": "youtube_web",
            "active_request_profile": "youtube_android",
            "chat_view": "Live chat",
        },
        {
            "initial_request_profile": "PRIVATE",
            "active_request_profile": ["PRIVATE"],
            "chat_view": {"PRIVATE": True},
        },
    ],
)
def test_manifest_preserves_safe_bootstrap_metrics_and_provenance(
    manifest, chat_state, params, provenance
):
    counters = {
        "bootstrap_request_count": 6,
        "bootstrap_http_error_count": 2,
        "bootstrap_network_error_count": 1,
        "bootstrap_fallback_count": 2,
        "bootstrap_profile_switch_count": 1,
        "continuation_profile_switch_count": 1,
    }
    chat_state.update(counters | provenance)
    result, report = manifest(**params)
    assert result.success
    expected = counters | (
        provenance if provenance["initial_request_profile"] == "youtube_web" else {}
    )
    assert report["provider_diagnostics"] == expected
    assert "PRIVATE" not in json.dumps(report)


@pytest.mark.parametrize(
    "counter",
    [
        "replay_repeated_page_count",
        "channel_overlap_suppressed_count",
        "last_websocket_frame_timestamp",
        "last_rest_snapshot_timestamp",
    ],
)
@pytest.mark.parametrize("value", [2, -1, True, None, "PRIVATE"])
def test_manifest_retains_only_valid_diagnostic_integers(
    manifest, chat_state, params, counter, value
):
    chat_state[counter] = value
    result, report = manifest(**params)
    assert result.success
    expected = {counter: value} if type(value) is int and value >= 0 else {}
    assert report["provider_diagnostics"] == expected


def test_manifest_observes_eager_literal_filename(tmp_path):
    output = tmp_path / "literal-{field}.jsonl"
    manifest = RunManifest(str(tmp_path / "run.json"), None)
    with Chat(iter([{"message": "hello"}])) as chat:
        chat.attach_writer(ContinuousWriter(str(output)))
        manifest.bind(chat)
        assert list(chat) == [{"message": "hello"}]
    manifest.write(chat, RunResult())
    report = load_json(tmp_path / "run.json")
    assert report["outputs"][0]["file_name"] == str(output)
    assert (
        report["outputs"][0]["sha256"]
        == hashlib.sha256(output.read_bytes()).hexdigest()
    )


def test_manifest_observes_final_name_after_writer_open_fails(tmp_path, monkeypatch):
    output = tmp_path / "literal-{field}.jsonl"
    manifest = RunManifest(str(tmp_path / "run.json"), None)
    with Chat(iter([{}]), title="literal-{field}") as chat:
        chat.attach_writer(
            ContinuousWriter(str(tmp_path / "{title}.jsonl"), lazy_initialise=True)
        )
        manifest.bind(chat)

        def fail_open(_writer):
            raise OSError("unavailable output")

        monkeypatch.setattr(ContinuousWriter, "_prepare_output", fail_open)
        with pytest.raises(OSError, match="unavailable output"):
            list(chat)
    manifest.write(chat, RunResult())
    assert load_json(tmp_path / "run.json")["outputs"] == [
        {
            "file_name": str(output),
            "file_created": False,
            "records_written": 0,
            "sha256": None,
        }
    ]
    assert not output.exists()
