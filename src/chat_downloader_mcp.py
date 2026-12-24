# SPDX-License-Identifier: MIT

"""Start the optional MCP server with protected standard streams.

Importing any part of ``chat_downloader`` imports every provider. This module
stays outside the package and uses only the standard library, so that the
environment and the descriptors are safe before any other code runs.
"""

from __future__ import annotations

import os
import sys
from contextlib import suppress
from pathlib import Path

_PROGRAM = "chat_downloader_mcp"
_UNSUPPORTED = (
    "The MCP server runs on Linux only. On Windows, use it inside WSL 2. "
    "The chat_downloader command works on this system."
)
_FAILED = "The MCP server could not start."
_DROPPED_VARIABLES = frozenset(
    {"SSLKEYLOGFILE", "ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}
)


def _clean_environment() -> None:
    """Remove settings that make retrieval write files or use a proxy."""
    for name in list(os.environ):
        if name.startswith("CHAT_DOWNLOADER_") or name.upper() in _DROPPED_VARIABLES:
            del os.environ[name]


def _claim_streams() -> tuple[int, int, int]:
    """Keep private stream duplicates and point the originals at the null device."""
    for descriptor in range(3):
        # A duplicate would take the number of a stream that is not open.
        os.fstat(descriptor)
    private = (os.dup(0), os.dup(1), os.dup(2))
    null = os.open(os.devnull, os.O_RDWR)
    for descriptor in range(3):
        os.dup2(null, descriptor)
    os.close(null)
    return private


def _platform_supported() -> bool:
    """Whether every kernel feature that the safety rules need is available."""
    if sys.platform != "linux" or not hasattr(os, "O_PATH"):
        return False
    try:
        import resource
    except ImportError:
        return False
    return hasattr(resource, "RLIMIT_AS") and Path("/proc/self/fd/0").exists()


def _refuse(stderr: int, text: str) -> int:
    with suppress(OSError):
        os.write(stderr, f"{_PROGRAM}: {text}\n".encode())
    return 1


def main() -> int:
    """Protect the process, then hand the private streams to the server."""
    _clean_environment()
    try:
        stdin, stdout, stderr = _claim_streams()
    except OSError:
        # Without three open streams there is no client and no place to report.
        return 1
    if not _platform_supported():
        return _refuse(stderr, _UNSUPPORTED)
    try:
        from chat_downloader.mcp_server.cli import run

        return run(sys.argv[1:], stdin, stdout, stderr)
    except Exception:  # noqa: BLE001 — error text could hold private data
        return _refuse(stderr, _FAILED)
