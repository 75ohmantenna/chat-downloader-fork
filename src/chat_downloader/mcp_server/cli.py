# SPDX-License-Identifier: MIT

"""Command line of the MCP server. Only ``serve`` needs the optional SDK."""

from __future__ import annotations

import argparse
import importlib.metadata
import os
from typing import TYPE_CHECKING, NoReturn

from chat_downloader.metadata import __version__

from .archive_files import ArchiveRefusedError, open_archives
from .diagnostics import PROGRAM, Diagnostics, silence

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_SDK_MAJOR = "2"
_SOURCE = "git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>"
_INSTALL_HELP = f"""\
The MCP server needs the optional MCP SDK, version {_SDK_MAJOR}. Install the extra:
  uv tool install --force 'chat-downloader[mcp] @ {_SOURCE}'
  pipx install --force 'chat-downloader[mcp] @ {_SOURCE}'
Replace <tag> with a release that includes the extra. The chat_downloader command
works without it."""
_DESCRIPTION = """\
Serve read-only chat tools to a local MCP client over standard input and output.
An MCP client starts this command. It needs Linux or WSL 2."""


class _Parser(argparse.ArgumentParser):
    """Print help on the private stdout and never repeat rejected arguments."""

    def __init__(self, stdout: int) -> None:
        super().__init__(prog=PROGRAM, description=_DESCRIPTION, allow_abbrev=False)
        self._stdout = stdout

    def _print_message(self, message: str, file: object = None) -> None:  # noqa: ARG002
        os.write(self._stdout, message.encode())

    def error(self, message: str) -> NoReturn:  # noqa: ARG002
        raise SystemExit(2)


def _parse(argv: Sequence[str], stdout: int) -> list[str]:
    parser = _Parser(stdout)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--archive",
        action="append",
        default=[],
        metavar="FILE.jsonl",
        help="let analyze_archive read this file; repeat it for more files",
    )
    return parser.parse_args(argv).archive


def _load_server() -> Callable[..., None] | None:
    """Import the SDK, or return None if it is missing, broken or too new."""
    try:
        if importlib.metadata.version("mcp").split(".")[0] != _SDK_MAJOR:
            return None
        from .server import serve
    except Exception:  # noqa: BLE001 — a broken SDK gets the same install help
        return None
    return serve


def run(argv: Sequence[str], stdin: int, stdout: int, stderr: int) -> int:
    """Run the command on private descriptors and return its exit status."""
    silence()
    diagnostics = Diagnostics(stderr)
    diagnostics.install_hooks()
    try:
        paths = _parse(argv, stdout)
    except SystemExit as stop:
        if stop.code:
            diagnostics.event("invalid arguments; see --help")
        return 1 if stop.code else 0
    serve = _load_server()
    if serve is None:
        diagnostics.event(_INSTALL_HELP)
        return 1
    try:
        archives = open_archives(paths)
    except ArchiveRefusedError as error:
        diagnostics.event(str(error))
        return 1
    serve(stdin, stdout, diagnostics, archives)
    return 0
