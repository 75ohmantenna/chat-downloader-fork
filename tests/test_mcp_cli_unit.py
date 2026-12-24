# SPDX-License-Identifier: MIT

"""Command line: SDK, archives and help, and the installed command."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

import pytest

from chat_downloader.mcp_server import cli
from chat_downloader.metadata import __version__
from tests.mcp_helpers import MARKER, Streams, chat_record, lines

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

ROOT = Path(__file__).resolve().parent.parent
COMMAND = Path(sys.executable).parent / "chat_downloader_mcp"


@pytest.fixture
def streams() -> Iterator[Streams]:
    pipes = Streams()
    yield pipes
    pipes.close()


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Replace the server by a recorder, and keep this process's hooks."""
    calls: list[Any] = []
    module = ModuleType("chat_downloader.mcp_server.server")
    module.serve = lambda *arguments: calls.append(arguments)  # ty: ignore[unresolved-attribute]
    monkeypatch.setitem(sys.modules, "chat_downloader.mcp_server.server", module)
    monkeypatch.setattr(cli, "silence", lambda: None)
    monkeypatch.setattr(cli.Diagnostics, "install_hooks", lambda _self: None)
    return calls


@pytest.fixture
def private_dir(tmp_path: Path) -> Path:
    """Return a directory that only this user can change."""
    directory = tmp_path / "home"
    directory.mkdir(mode=0o700)
    return directory


def run(streams: Streams, *argv: str) -> tuple[int, str, str]:
    status = cli.run(argv, streams.stdin, streams.stdout, streams.stderr)
    return (status, *streams.read())


# --- Command line -----------------------------------------------------------


def test_help_and_version_use_the_clients_output(
    streams: Streams, served: list[Any]
) -> None:
    status, out, err = run(streams, "--version")
    assert (status, out, err) == (0, f"{__version__}\n", "")
    status, out, err = run(streams, "--help")
    assert status == 0
    assert "--archive FILE.jsonl" in out
    assert "WSL 2" in out
    assert err == ""
    assert served == []


@pytest.mark.parametrize(
    "argv",
    [[MARKER], [f"--{MARKER}"], ["--archive"], ["--arch", "x"], ["--archive="]],
)
def test_wrong_arguments_are_not_repeated(
    streams: Streams, served: list[Any], argv: Sequence[str]
) -> None:
    status, out, err = run(streams, *argv)
    assert status == 1
    assert out == ""
    assert err.startswith("chat_downloader_mcp: ")
    assert err.count("\n") == 1
    assert MARKER not in err
    assert served == []


def test_selected_archives_are_opened_before_the_server_starts(
    streams: Streams, served: list[Any], private_dir: Path
) -> None:
    paths = [private_dir / "a.jsonl", private_dir / "b.jsonl"]
    for path in paths:
        path.write_bytes(lines([chat_record()]))
    argv = [part for path in paths for part in ("--archive", str(path))]
    assert run(streams, *argv) == (0, "", "")
    ((stdin, stdout, diagnostics, archives),) = served
    assert (stdin, stdout) == (streams.stdin, streams.stdout)
    assert set(archives) == {"a.jsonl", "b.jsonl"}
    diagnostics.event("text")
    assert streams.read()[1] == "chat_downloader_mcp: text\n"
    for archive in archives.values():
        os.close(archive.descriptor)


def test_a_refused_archive_ends_the_start(
    streams: Streams, served: list[Any], private_dir: Path
) -> None:
    status, out, err = run(streams, "--archive", str(private_dir / f"{MARKER}.jsonl"))
    assert (status, out) == (1, "")
    assert err.startswith("chat_downloader_mcp: ")
    assert MARKER not in err
    assert served == []


@pytest.mark.parametrize("problem", ["missing", "major", "broken", "unusable"])
def test_only_this_command_needs_the_sdk(
    monkeypatch: pytest.MonkeyPatch, streams: Streams, served: list[Any], problem: str
) -> None:
    def version(name: str) -> str:
        if problem == "missing":
            raise importlib.metadata.PackageNotFoundError(name)
        return {"major": "3.0.0", "broken": "junk"}.get(problem, "2.4.1")

    monkeypatch.setattr(cli.importlib.metadata, "version", version)
    if problem == "unusable":
        # An import of None fails like a module that is not installed.
        name = "chat_downloader.mcp_server.server"
        monkeypatch.setitem(sys.modules, name, None)  # ty: ignore[invalid-argument-type]
    status, out, err = run(streams)
    assert (status, out) == (1, "")
    assert "uv tool install --force 'chat-downloader[mcp] @ git+https://" in err
    assert "pipx install --force 'chat-downloader[mcp] @ git+https://" in err
    assert "@<tag>'" in err
    assert served == []


# --- As a program -----------------------------------------------------------


def execute(*command: object, **options: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — fixed programs
        [str(part) for part in command],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        stdin=subprocess.DEVNULL,
        **options,
    )


def test_the_installed_command_answers_and_ends() -> None:
    result = execute(COMMAND, "--version")
    assert (result.returncode, result.stdout, result.stderr) == (
        0,
        f"{__version__}\n",
        "",
    )
    # Without input there is no client, and the server ends.
    result = execute(COMMAND)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.parametrize("closed", ["<&-", ">&-", "2>&-"])
def test_the_installed_command_needs_all_three_streams(closed: str) -> None:
    result = execute("/bin/sh", "-c", f'exec "$0" {closed}', COMMAND)
    assert (result.returncode, result.stdout, result.stderr) == (1, "", "")


def test_the_base_command_loads_neither_the_sdk_nor_pydantic() -> None:
    code = (
        "import sys, runpy, json\n"
        "import chat_downloader\n"
        "sys.argv = ['chat_downloader', '--version']\n"
        "try:\n    runpy.run_module('chat_downloader', run_name='__main__')\n"
        "except SystemExit:\n    pass\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    result = execute(sys.executable, "-c", code, cwd=ROOT)
    loaded = json.loads(result.stdout.splitlines()[-1])
    assert "chat_downloader.sites.kick.extractor" in loaded
    unwanted = ("mcp", "mcp_types", "pydantic", "anyio", "chat_downloader.mcp_server")
    assert [
        name for name in loaded if name in unwanted or name.startswith(unwanted[-1])
    ] == []
