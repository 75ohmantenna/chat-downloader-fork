"""Process-level timeout and signal contracts for resumable CLI captures."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

import pytest

from chat_downloader import cli
from chat_downloader.sites.base import BaseChatDownloader
from chat_downloader.sites.models import Chat

CLI_SIGNALS = (signal.SIGINT, signal.SIGTERM)
UV_RUN = ("uv", "run", "--locked", "--no-sync")
CAPTURE_SCRIPT = (
    "import sys; from tests.test_cli_timeout_wrapper_unit import _run_capture; "
    "_run_capture(sys.argv[1], block_cleanup=sys.argv[2] == 'block')"
)


def _run_capture(directory: str, *, block_cleanup: bool) -> None:
    """Run the CLI in this process and mark each point the parent waits for."""
    root = Path(directory)
    handlers = [signal.getsignal(sig) for sig in CLI_SIGNALS]
    exit_for_signal = cli._exit_for_signal

    def mark_restored_handlers() -> None:
        if [signal.getsignal(sig) for sig in CLI_SIGNALS] == handlers:
            (root / "handlers-restored").touch()

    def exit_after_check(signum: int) -> None:
        mark_restored_handlers()
        exit_for_signal(signum)

    class FakeSite(BaseChatDownloader):
        _NAME = "fake.test"
        _VALID_URLS: ClassVar[dict[str, str]] = {
            "_get_chat": r"https://fake\.test/(?P<id>\w+)"
        }

        def _get_chat(self, match, request):
            def source():
                try:
                    yield {
                        "message_id": "first",
                        "message_type": "text_message",
                        "message": "first",
                        "time_in_seconds": 1,
                    }
                    (root / "ready").touch()
                    threading.Event().wait(timeout=60)
                    raise AssertionError("no signal interrupted the provider read")
                finally:
                    (root / "source-closed").touch()

            return Chat(source(), id=match.group("id"), status="completed")

        def close(self):
            if block_cleanup:
                (root / "cleanup-blocked").touch()
                threading.Event().wait(timeout=60)
                raise AssertionError("no signal interrupted the blocked cleanup")
            super().close()
            (root / "session-closed").touch()

    # Under a timeout wrapper, this is the process that owns the time limit.
    (root / "parent-pid").write_text(str(os.getppid()))
    with (
        patch(
            "chat_downloader.runtime.site_dispatch.get_all_sites",
            return_value=[FakeSite],
        ),
        patch.object(cli, "_exit_for_signal", exit_after_check),
    ):
        try:
            cli.main(
                [
                    "https://fake.test/replay",
                    "--quiet",
                    "--output",
                    str(root / "chat.jsonl"),
                    "--output",
                    str(root / "chat.txt"),
                    "--resume",
                    str(root / "checkpoint.json"),
                    "--verify_output",
                    "--run_manifest",
                    str(root / "manifest.json"),
                ]
            )
        finally:
            mark_restored_handlers()


@contextmanager
def _capture(root: Path, *launcher: str, block_cleanup: bool = False):
    """Start a capture in its own process group and leave no process behind."""
    process = subprocess.Popen(  # noqa: S603 - resolved local tools and fixed offline feed
        [
            *launcher,
            sys.executable,
            "-c",
            CAPTURE_SCRIPT,
            str(root),
            "block" if block_cleanup else "finish",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()


def _wait_for(marker: Path, process: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 60
    while not marker.exists():
        if process.poll() is not None:
            _, stderr = process.communicate()
            pytest.fail(f"capture exited before {marker.name}:\n{stderr}")
        if time.monotonic() > deadline:
            pytest.fail(f"capture did not reach {marker.name} within 60s")
        time.sleep(0.05)


def _assert_finalized(root: Path, stderr: str) -> None:
    """Check the complete result of one graceful interruption after one record."""
    assert (root / "source-closed").exists()
    assert (root / "session-closed").exists()
    assert (root / "handlers-restored").exists()
    assert "Second signal" not in stderr
    assert "Traceback" not in stderr
    checkpoint = json.loads((root / "checkpoint.json").read_text())
    assert checkpoint["total"] == 1
    report = json.loads((root / "manifest.json").read_text())
    assert report["termination_reason"] == "interrupted"
    assert report["parity_status"] == "passed"
    assert report["message_count"] == 1
    assert report["message_type_counts"] == {"text_message": 1}
    records = (root / "chat.jsonl").read_text().splitlines()
    assert [json.loads(record)["message_id"] for record in records] == ["first"]
    assert len((root / "chat.txt").read_text().splitlines()) == 1


@pytest.mark.skipif(
    sys.platform != "linux" or not shutil.which("timeout") or not shutil.which("uv"),
    reason="GNU timeout and uv integration requires Linux launch tools",
)
@pytest.mark.parametrize("prefix", [(), UV_RUN], ids=["direct", "uv-run"])
def test_foreground_timeout_finalizes_checkpoint(tmp_path, prefix):
    # The limit only backstops a broken signal path. GNU timeout treats SIGALRM
    # as its own timer expiring, so the test sends it once the first record is
    # committed instead of racing interpreter startup on a loaded host.
    with _capture(tmp_path, *prefix, "timeout", "--foreground", "120s") as process:
        _wait_for(tmp_path / "ready", process)
        wrapper = int((tmp_path / "parent-pid").read_text())
        assert Path(f"/proc/{wrapper}/comm").read_text().strip() == "timeout"
        os.kill(wrapper, signal.SIGALRM)
        _, stderr = process.communicate(timeout=90)
    assert process.returncode == 124, stderr
    _assert_finalized(tmp_path, stderr)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
@pytest.mark.parametrize("signum", CLI_SIGNALS)
def test_first_signal_finalizes_checkpoint(tmp_path, signum):
    with _capture(tmp_path) as process:
        _wait_for(tmp_path / "ready", process)
        process.send_signal(signum)
        _, stderr = process.communicate(timeout=90)
    assert process.returncode == 1, stderr
    _assert_finalized(tmp_path, stderr)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
@pytest.mark.parametrize("second", CLI_SIGNALS)
@pytest.mark.parametrize("first", CLI_SIGNALS)
def test_second_signal_during_cleanup_ends_process_by_signal(tmp_path, first, second):
    with _capture(tmp_path, block_cleanup=True) as process:
        _wait_for(tmp_path / "ready", process)
        process.send_signal(first)
        _wait_for(tmp_path / "cleanup-blocked", process)
        process.send_signal(second)
        _, stderr = process.communicate(timeout=90)
    assert process.returncode == -second, stderr
    assert stderr.count("Second signal received; interrupting cleanup.") == 1
    assert "Traceback" not in stderr
    assert (tmp_path / "source-closed").exists()
    assert (tmp_path / "handlers-restored").exists()
    assert not (tmp_path / "checkpoint.json").exists()
    assert not (tmp_path / "manifest.json").exists()
