# SPDX-License-Identifier: MIT

"""The MCP server guide names the same limits, tools and values as the code."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, get_args

import pytest

from chat_downloader.mcp_server import limits, outputs
from chat_downloader.mcp_server.catalog import TOOLS
from chat_downloader.mcp_server.errors import Failure
from chat_downloader.metadata import __url__

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "mcp-server-guide.md"
TEXT = GUIDE.read_text(encoding="utf-8")
COMMAND = "chat_downloader_mcp"
ARCHIVE = ["--archive", "/home/you/captures/stream.jsonl"]
ENTRY = {"type": "stdio", "command": COMMAND, "args": ARCHIVE}
SPECS = {spec.name: spec for spec in TOOLS}
UNITS = {"KIB", "MIB", "GIB"}


def section(heading: str) -> str:
    """Return one section, up to the next heading of its level or above."""
    level = len(heading.split(" ", 1)[0])
    match = re.search(
        rf"^{re.escape(heading)}$.*?(?=^#{{2,{level}}} |\Z)",
        TEXT,
        flags=re.DOTALL | re.MULTILINE,
    )
    assert match is not None, heading
    return match.group()


def first_cells(text: str) -> list[str]:
    """Return the code words in the first column of the tables of a section."""
    rows = [line for line in text.splitlines() if line.startswith("| `")]
    return [name for row in rows for name in re.findall(r"`([^`]+)`", cells(row)[0])]


def cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip("|").split("|")]


def blocks(text: str, language: str) -> list[str]:
    return re.findall(rf"^```{language}\n(.*?)^```$", text, re.DOTALL | re.MULTILINE)


def shown(name: str) -> str:
    """Write a limit as the guide does."""
    value = getattr(limits, name)
    if name.endswith("_BYTES"):
        # Only a unit that divides the value shows it completely.
        units = {"GiB": limits.GIB, "MiB": limits.MIB, "KiB": limits.KIB, "bytes": 1}
        unit = next(unit for unit, size in units.items() if value % size == 0)
        return f"{value // units[unit]} {unit}"
    text = f"{value:,}"
    return text.removesuffix(".0") + " s" if name.endswith("_SECONDS") else text


def test_the_guide_lists_every_limit_with_its_value() -> None:
    names = [name for name in vars(limits) if name.isupper() and name not in UNITS]
    rows = [cells(row) for row in section("## Limits").splitlines() if "| `" in row]
    assert [(row[0], row[1]) for row in rows] == [
        (f"`{name}`", shown(name)) for name in names
    ]


def test_the_guide_lists_every_tool_and_argument() -> None:
    tools = section("## Tools").split("### ")[0]
    assert first_cells(tools) == list(SPECS)
    arguments = {name for spec in TOOLS for name in spec.arguments.model_fields}
    listed = first_cells(section("### Arguments"))
    assert sorted(listed) == sorted(arguments)


@pytest.mark.parametrize(
    "row", [r for r in section("### Arguments").splitlines() if r.startswith("| `")]
)
def test_the_guide_assigns_each_argument_to_its_tools(row: str) -> None:
    names, tools, _meaning = cells(row)
    online = {spec.name for spec in TOOLS if spec.contacts_provider}
    named = set(re.findall(r"`([^`]+)`", tools))
    if tools == "All online tools":
        named = online
    elif tools.startswith("All but"):
        first = re.findall(r"`([^`]+)`", tools)[0]
        named = set(SPECS) - {first}
    for name in re.findall(r"`([^`]+)`", names):
        using = {spec.name for spec in TOOLS if name in spec.arguments.model_fields}
        assert named == using, name


def test_the_guide_explains_every_stop_reason_and_failure() -> None:
    text = section("## Read a result")
    fields, reasons = text.split("| `stop_reason` | Meaning |")
    assert sorted(first_cells(reasons)) == sorted(get_args(outputs.StopReason))
    failures = reasons.split("fails with a code")[1].split("The texts never")[0]
    named = re.findall(r"`([^`]+)`", failures)
    assert named == sorted(failure.code for failure in Failure)
    listed = first_cells(fields)
    for spec in TOOLS:
        missing = set(listed) - set(spec.output.model_fields)
        # The sentence above the table names this exception.
        assert missing == ({"counts"} if spec.name == "get_stream_info" else set())
    shared = set.intersection(*(set(spec.output.model_fields) for spec in TOOLS))
    assert sorted(listed) == sorted({*shared, "counts"})


def test_the_examples_are_valid_calls() -> None:
    examples = section("### Examples")
    tools = re.findall(r"with `(\w+)`:", examples)
    calls = [json.loads(block) for block in blocks(examples, "json")]
    assert len(tools) == len(calls) - 1
    for name, arguments in zip([*tools, "analyze_archive"], calls, strict=True):
        SPECS[name].arguments.model_validate(arguments)
    assert set(tools) == set(SPECS)


def test_the_client_entries_start_the_server() -> None:
    (codex,) = blocks(section("### Codex"), "toml")
    server: dict[str, Any] = tomllib.loads(codex)["mcp_servers"]["chat"]
    assert server.pop("tool_timeout_sec") > limits.MAX_TIMEOUT_SECONDS
    assert server == {"command": COMMAND, "args": ARCHIVE}
    for client in ("### Claude Code", "### Oh My Pi"):
        (entry,) = blocks(section(client), "json")
        assert json.loads(entry)["mcpServers"] == {"chat": ENTRY}


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        (
            "### Codex",
            (
                f"codex mcp add chat -- {COMMAND} {' '.join(ARCHIVE)}",
                "codex mcp list",
                "codex mcp remove chat",
                "~/.codex/config.toml",
                "`.codex/config.toml`",
            ),
        ),
        (
            "### Claude Code",
            (
                (
                    "claude mcp add --transport stdio --scope user chat -- "
                    f"{COMMAND} {' '.join(ARCHIVE)}"
                ),
                "claude mcp list",
                "claude mcp remove chat --scope user",
                "`~/.claude.json`",
                "`.mcp.json`",
            ),
        ),
        (
            "### Oh My Pi",
            (
                f"/mcp add chat --scope project -- {COMMAND} {' '.join(ARCHIVE)}",
                "/mcp test chat",
                "/mcp remove chat --scope project",
                "`.omp/mcp.json`",
                "`~/.omp/agent/mcp.json`",
            ),
        ),
    ],
)
def test_each_client_has_setup_scopes_check_and_removal(
    client: str, expected: tuple[str, ...]
) -> None:
    text = section(client)
    for part in expected:
        assert part in text


def test_install_commands_use_the_placeholder_tag() -> None:
    package = f"'chat-downloader[mcp] @ git+{__url__}.git@<tag>'"
    assert [line for line in TEXT.splitlines() if __url__ in line] == [
        f"uv tool install {package}",
        f"pipx install {package}",
        f"uv tool install --force {package}",
        f"pipx install --force {package}",
        f"uvx --from {package} {COMMAND}",
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="The server needs Linux")
def test_the_documented_check_is_silent_if_the_server_can_start() -> None:
    assert f"{COMMAND} < /dev/null" in section("## Install")
    command = Path(sys.executable).parent / COMMAND
    result = subprocess.run(  # noqa: S603 — fixed command
        [command],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
