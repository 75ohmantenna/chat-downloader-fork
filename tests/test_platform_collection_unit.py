# SPDX-License-Identifier: MIT

"""Collect the tests as on a system that cannot run the MCP server."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Block what Windows or macOS lacks. A made-up name selects neither of them, because
# their own branches in the standard library need modules that Linux lacks.
COLLECT = """\
import os, sys, sysconfig
import pytest
sysconfig.get_config_vars()  # It loads a file that is named after the platform.
for name in ("fcntl", "grp", "pwd", "resource"):
    sys.modules[name] = None
del os.O_PATH
sys.platform = "other"
arguments = ["--collect-only", "-q", "-p", "no:cacheprovider", "tests"]
raise SystemExit(pytest.main(arguments))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="other systems show it themselves")
def test_every_other_test_can_be_collected_without_linux() -> None:
    result = subprocess.run(  # noqa: S603 — fixed program
        [sys.executable, "-c", COLLECT],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-2000:]
    collected = {line.partition("::")[0] for line in result.stdout.splitlines()}
    files = {f"tests/{path.name}" for path in (ROOT / "tests").glob("test_*.py")}
    left_out = files - collected
    assert left_out
    assert all(name.startswith("tests/test_mcp_") for name in left_out), left_out
    assert "tests/test_mcp_launcher_unit.py" in collected
