# SPDX-License-Identifier: MIT

"""The smoke check of the MCP command must fail whenever the command is wrong."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import chat_downloader_mcp

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_installed_mcp.py"

PLATFORM_REFUSAL = """\
cat >&2 <<'END'
chat_downloader_mcp: The MCP server runs on Linux only. On Windows, use it inside \
WSL 2. The chat_downloader command works on this system.
END
exit 1"""
INSTALL_HELP = """\
cat >&2 <<'END'
chat_downloader_mcp: The MCP server needs the optional MCP SDK, version 2. Install \
the extra:
  uv tool install --force 'chat-downloader[mcp] @ git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>'
  pipx install --force 'chat-downloader[mcp] @ git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>'
Replace <tag> with a release that includes the extra. The chat_downloader command
works without it.
END
exit 1"""
TALKATIVE = f"echo text; {PLATFORM_REFUSAL}"
WARNING = "echo private-marker >&2;"
SILENT = "exit 1"
SUCCESS = "exit 0"

if sys.platform == "win32":
    pytest.skip("the fake commands are shell scripts", allow_module_level=True)


@pytest.fixture
def script() -> Any:
    spec = importlib.util.spec_from_file_location("check_installed_mcp", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def check(script: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def run(environment: str, platform: str, commands: str) -> None:
        command = tmp_path / "chat_downloader_mcp"
        command.write_text(f"#!/bin/sh\n{commands}\n", encoding="utf-8")
        command.chmod(0o700)
        installed = object() if environment == "mcp" else None
        monkeypatch.setattr(script, "find_spec", lambda _name: installed)
        system = SimpleNamespace(platform=platform, executable=tmp_path / "python")
        monkeypatch.setattr(script, "sys", system)
        script.main([environment])

    return run


@pytest.mark.parametrize(
    ("environment", "platform", "commands"),
    [
        ("base", "linux", INSTALL_HELP),
        ("base", "win32", PLATFORM_REFUSAL),
        ("mcp", "win32", PLATFORM_REFUSAL),
        ("mcp", "darwin", PLATFORM_REFUSAL),
    ],
)
def test_the_expected_refusal_passes(
    check: Any, environment: str, platform: str, commands: str
) -> None:
    check(environment, platform, commands)


@pytest.mark.parametrize(
    ("environment", "platform", "commands"),
    [
        *[
            (environment, "win32", commands)
            for environment in ("base", "mcp")
            for commands in (
                INSTALL_HELP,
                TALKATIVE,
                f"{WARNING} {PLATFORM_REFUSAL}",
                SILENT,
                SUCCESS,
            )
        ],
        *[
            ("base", "linux", commands)
            for commands in (
                PLATFORM_REFUSAL,
                f"{WARNING} {INSTALL_HELP}",
                SILENT,
                SUCCESS,
            )
        ],
    ],
)
def test_any_other_answer_fails(
    check: Any, environment: str, platform: str, commands: str
) -> None:
    with pytest.raises(SystemExit, match="Expected a refusal") as caught:
        check(environment, platform, commands)
    assert "private-marker" not in str(caught.value)


def test_the_expected_refusal_is_that_of_the_command(script: Any) -> None:
    text = chat_downloader_mcp._UNSUPPORTED
    assert f"chat_downloader_mcp: {text}\n" == script.PLATFORM_REFUSAL


@pytest.mark.skipif(sys.platform != "linux", reason="the MCP server needs Linux")
def test_the_expected_help_is_that_of_the_command(script: Any) -> None:
    from chat_downloader.mcp_server import cli

    assert f"chat_downloader_mcp: {cli._INSTALL_HELP}\n" == script.INSTALL_HELP


def test_the_environment_must_be_of_the_named_kind(
    script: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for environment, installed in (("base", object()), ("mcp", None)):
        monkeypatch.setattr(script, "find_spec", lambda _name, found=installed: found)
        with pytest.raises(SystemExit, match="not an environment"):
            script.main([environment])
    for arguments in ([], ["other"], ["base", "mcp"]):
        with pytest.raises(SystemExit, match="usage"):
            script.main(arguments)


def test_a_wheel_without_the_command_fails(
    script: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    system = SimpleNamespace(executable=tmp_path / "python")
    monkeypatch.setattr(script, "sys", system)
    with pytest.raises(SystemExit, match="installed no"):
        script.main(["mcp"])


@pytest.mark.skipif(sys.platform != "linux", reason="the MCP server needs Linux")
def test_on_linux_only_a_working_server_passes(check: Any) -> None:
    subprocess.run(  # noqa: S603 — fixed program
        [sys.executable, "-I", str(SCRIPT), "mcp"], check=True, timeout=120
    )
    for commands in (PLATFORM_REFUSAL, INSTALL_HELP, SUCCESS):
        with pytest.raises((SystemExit, Exception)):
            check("mcp", "linux", commands)
