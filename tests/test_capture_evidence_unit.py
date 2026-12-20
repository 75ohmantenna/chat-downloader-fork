# SPDX-License-Identifier: MIT

"""Check real outputs when a capture changes during a group scan."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from chat_downloader.output._artifact_hash import _ArtifactHash
from chat_downloader.runtime import capture_evidence
from chat_downloader.runtime.runner import execute_run
from chat_downloader.utils.interrupts import raise_or_defer_interrupt
from tests.test_capture_checkpoint_unit import Downloader, load_json, parameters


def _change_output(path, change):
    original = path.read_bytes()
    before = path.stat()
    if change == "replace":
        path.rename(path.with_suffix(".original"))
        path.write_bytes(original)
        # Only the file identity changes.
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == "remove":
        path.unlink()
    elif change == "hardlink":
        os.link(path, path.with_suffix(".alias"))
    elif change == "symlink":
        saved = path.rename(path.with_suffix(".original"))
        path.symlink_to(saved)
    elif change == "resize":
        path.write_bytes(original + b"extra")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    else:
        edited = original.replace(b"Record 1", b"Edited 1")
        assert edited != original
        assert len(edited) == len(original)
        path.write_bytes(edited)
        # Force a visible timestamp change on coarse filesystems.
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000_000))


@pytest.mark.parametrize("stage", ["initialization", "verification", "manifest"])
@pytest.mark.parametrize(
    "change", ["replace", "remove", "hardlink", "symlink", "resize", "edit"]
)
def test_recheck_earlier_outputs_after_hashing_the_group(
    tmp_path, monkeypatch, stage, change
):
    params = parameters(tmp_path)
    params["verify_output"] = False
    first, second = map(Path, params["output"])
    checkpoint = Path(params["resume"])
    manifest = tmp_path / "run.json"
    if stage == "manifest":
        params.pop("resume")
        params["run_manifest"] = str(manifest)
    else:
        assert execute_run(Downloader, **params, max_messages=1).success
        previous = checkpoint.read_bytes()

    ready = stage == "initialization"
    changed = False
    expected = None

    class Capture(Downloader):
        def close(self):
            nonlocal ready
            ready = True

    def change_first_while_opening_second(path, flags, *args, **kwargs):
        nonlocal changed, expected
        if ready and path == second and not changed:
            changed = True
            _change_output(first, change)
            expected = first.read_bytes() if first.exists() else None
        return os.open(path, flags, *args, **kwargs)

    monkeypatch.setattr(
        capture_evidence,
        "os",
        SimpleNamespace(**(vars(os) | {"open": change_first_while_opening_second})),
    )
    result = execute_run(Capture, **params)

    assert changed
    assert not result.success
    assert result.failure_stage == stage
    assert "changed while hashing" in result.error_message
    if stage == "initialization":
        assert result.message_count == 0
        assert len(second.read_bytes().splitlines()) == 1
    assert (first.read_bytes() if first.exists() else None) == expected
    assert not manifest.exists()
    if stage != "manifest":
        assert checkpoint.read_bytes() == previous


@pytest.mark.parametrize("stage", ["initialization", "verification"])
def test_checkpoint_rechecks_missing_files_as_a_group(tmp_path, monkeypatch, stage):
    params = parameters(tmp_path)
    params["verify_output"] = False
    first, second = map(Path, params["output"])
    ready = stage == "initialization"
    lstat = Path.lstat

    class Empty(Downloader):
        records = ()

        def close(self):
            nonlocal ready
            ready = True

    def arrive_while_checking_second(path):
        if ready and path == second and not first.exists():
            first.write_bytes(b"unrelated")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", arrive_while_checking_second)
    result = execute_run(Empty, **params)
    assert not result.success
    assert result.failure_stage == stage
    assert "changed while hashing" in result.error_message
    assert not Path(params["resume"]).exists()
    assert first.read_bytes() == b"unrelated"


@pytest.mark.parametrize("failed", [False, True])
def test_manifest_detects_an_edit_after_eof(tmp_path, monkeypatch, failed):
    output = tmp_path / "chat.jsonl"
    manifest = tmp_path / "run.json"
    require_match = _ArtifactHash.require_match
    if failed:
        monkeypatch.setattr(Downloader, "failure", ValueError("capture failed"))

    def edit_after_read(artifact_hash):
        digest = require_match(artifact_hash)
        _change_output(output, "edit")
        return digest

    monkeypatch.setattr(_ArtifactHash, "require_match", edit_after_read)
    result = execute_run(
        Downloader, output=str(output), run_manifest=str(manifest), quiet=True
    )
    assert not result.success
    if failed:
        assert result.failure_stage == "capture"
        assert result.error_message == "capture failed"
    else:
        assert result.failure_stage == "manifest"
        assert "changed while hashing" in result.error_message
    assert not manifest.exists()


@pytest.mark.parametrize("idle_resume", [False, True])
def test_touch_between_scans_preserves_the_checkpoint_signature(
    tmp_path, monkeypatch, idle_resume
):
    params = parameters(tmp_path)
    output = Path(params["output"][0])
    manifest = tmp_path / "run.json"
    if idle_resume:
        assert execute_run(Downloader, **params).success

    touched = False

    def bump_timestamp():
        nonlocal touched
        before = output.stat()
        os.utime(output, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000_000))
        touched = True

    class Capture(Downloader):
        def close(self):
            if idle_resume:
                bump_timestamp()

    def touch_before_manifest(path, flags, *args, **kwargs):
        if not idle_resume and path == output and Path(params["resume"]).exists():
            bump_timestamp()
        return os.open(path, flags, *args, **kwargs)

    monkeypatch.setattr(
        capture_evidence,
        "os",
        SimpleNamespace(**(vars(os) | {"open": touch_before_manifest})),
    )
    result = execute_run(Capture, **params, run_manifest=str(manifest))
    assert touched
    assert result.success
    if idle_resume:
        assert result.message_count == 0
    assert (
        load_json(manifest)["outputs"][0]["sha256"]
        == hashlib.sha256(output.read_bytes()).hexdigest()
    )


def test_signal_during_manifest_recheck_reports_interruption(tmp_path, monkeypatch):
    output = tmp_path / "capture.jsonl"
    manifest = tmp_path / "report.json"
    lstat = Path.lstat
    hashed = False
    require_match = _ArtifactHash.require_match

    def finish_read(artifact_hash):
        nonlocal hashed
        hashed = True
        return require_match(artifact_hash)

    def interrupt_recheck(path):
        if hashed and path == output:
            raise_or_defer_interrupt()
        return lstat(path)

    monkeypatch.setattr(_ArtifactHash, "require_match", finish_read)
    monkeypatch.setattr(Path, "lstat", interrupt_recheck)
    result = execute_run(
        Downloader, output=str(output), run_manifest=str(manifest), quiet=True
    )
    assert result.interrupted
    report = load_json(manifest)
    assert not report["success"]
    assert report["failure_stage"] == "manifest"
    assert (
        report["outputs"][0]["sha256"]
        == hashlib.sha256(output.read_bytes()).hexdigest()
    )
