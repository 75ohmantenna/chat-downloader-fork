# SPDX-License-Identifier: MIT

"""Check the MCP command of the installed wheel, used by make smoke.

``base`` names an environment without the ``[mcp]`` extra, ``mcp`` one with it.
The script finds out by itself what must work on this system, so a server that
wrongly refuses to run on Linux fails the check.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from importlib.util import find_spec
from pathlib import Path

ENVIRONMENTS = ("base", "mcp")
PLATFORM_REFUSAL = """\
chat_downloader_mcp: The MCP server runs on Linux only. On Windows, use it inside \
WSL 2. The chat_downloader command works on this system.
"""
SOURCE = "git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>"
INSTALL_HELP = f"""\
chat_downloader_mcp: The MCP server needs the optional MCP SDK, version 2. Install \
the extra:
  uv tool install --force 'chat-downloader[mcp] @ {SOURCE}'
  pipx install --force 'chat-downloader[mcp] @ {SOURCE}'
Replace <tag> with a release that includes the extra. The chat_downloader command
works without it.
"""
TOOLS = {
    "analyze_archive",
    "get_chat",
    "get_chat_stats",
    "get_stream_info",
    "monitor_chat",
    "search_chat",
}
RECORDS = 3


def _command() -> str:
    """Return the console script that belongs to this interpreter."""
    directory = str(Path(sys.executable).parent)
    command = shutil.which("chat_downloader_mcp", path=directory)
    if command is None:
        msg = "The wheel installed no chat_downloader_mcp command"
        raise SystemExit(msg)
    return command


def _expect_refusal(command: str, text: str) -> None:
    """Require a failed start with only this text on stderr, and an empty stdout."""
    result = subprocess.run(  # noqa: S603 — the installed command
        [command],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 1 or result.stdout or result.stderr != text:
        # The output could hold private data, so only its size is shown.
        msg = (
            f"Expected a refusal with {text!r}. Got status {result.returncode}, "
            f"{len(result.stdout)} characters on stdout and {len(result.stderr)} on "
            f"stderr"
        )
        raise SystemExit(msg)


async def _analyze(command: str, archive: Path) -> tuple[set[str], object]:
    """Use the server through the SDK and return its tools and one result."""
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = StdioServerParameters(command=command, args=["--archive", str(archive)])
    with anyio.fail_after(60):
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            listed = await session.list_tools()
            result = await session.call_tool(
                "analyze_archive", {"archive": archive.name}
            )
    return {tool.name for tool in listed.tools}, result.structured_content


def _expect_service(command: str) -> None:
    """Require discovery and a successful offline call."""
    import anyio

    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory).resolve() / "chat.jsonl"
        record = {"message_type": "text_message", "message": "hello"}
        archive.write_text(f"{json.dumps(record)}\n" * RECORDS, encoding="utf-8")
        tools, result = anyio.run(_analyze, command, archive)
    scanned = result["counts"]["scanned"] if isinstance(result, dict) else None
    if tools != TOOLS or scanned != RECORDS:
        msg = f"Unexpected answer of the MCP server: {sorted(tools)}, {result!r}"
        raise SystemExit(msg)


def main(arguments: list[str]) -> None:
    """Check the environment that the caller names."""
    if len(arguments) != 1 or arguments[0] not in ENVIRONMENTS:
        msg = f"usage: check_installed_mcp.py {{{','.join(ENVIRONMENTS)}}}"
        raise SystemExit(msg)
    has_extra = arguments[0] == "mcp"
    if (find_spec("mcp") is not None) is not has_extra:
        msg = f"This is not an environment of the kind {arguments[0]!r}"
        raise SystemExit(msg)
    command = _command()
    if sys.platform != "linux":
        _expect_refusal(command, PLATFORM_REFUSAL)
    elif has_extra:
        _expect_service(command)
    else:
        _expect_refusal(command, INSTALL_HELP)


if __name__ == "__main__":
    main(sys.argv[1:])
