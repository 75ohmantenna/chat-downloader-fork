# SPDX-License-Identifier: MIT

"""Report how the staged source modules differ from HEAD.

Module size is advice for the reviewer. The exit status is zero whatever the
report contains, and two when Git cannot read the staged changes.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass

REVIEW_LINES = 400
_SOURCES = ":(top,glob)src/**/*.py"


class ReportError(Exception):
    """The staged changes could not be read."""


@dataclass(frozen=True, slots=True)
class ModuleChange:
    """One staged module. A missing side means it was added or deleted."""

    path: str
    old_path: str
    before: bytes | None
    after: bytes | None


def _git(*args: str) -> bytes:
    git = shutil.which("git")
    if git is None:
        msg = "Git is required to read the staged changes"
        raise ReportError(msg)
    result = subprocess.run(  # noqa: S603 - fixed local Git commands
        [git, *args], check=False, capture_output=True
    )
    if result.returncode:
        raise ReportError(result.stderr.decode("utf-8", "replace").strip())
    return result.stdout


def staged_changes() -> list[ModuleChange]:
    """Pair each staged module with its HEAD version, following renames."""
    listing = _git(
        "diff-index", "--cached", "-M", "-z", "--name-status", "HEAD", "--", _SOURCES
    )
    fields = iter(listing.decode("utf-8", "surrogateescape").split("\0")[:-1])
    changes = []
    for status in fields:
        old_path = next(fields)
        path = next(fields) if status.startswith("R") else old_path
        changes.append(
            ModuleChange(
                path,
                old_path,
                None if status == "A" else _git("cat-file", "blob", f"HEAD:{old_path}"),
                None if status == "D" else _git("cat-file", "blob", f":0:{path}"),
            )
        )
    return changes


def size_lines(changes: list[ModuleChange]) -> list[str]:
    """Describe physical line counts, including comments and blank lines."""
    lines = []
    net = 0
    for change in changes:
        before = len((change.before or b"").splitlines())
        after = len((change.after or b"").splitlines())
        net += after - before
        if change.before is None:
            text = f"{change.path}: new, {after}"
        elif change.after is None:
            text = f"{change.path}: deleted, was {before}"
        else:
            text = f"{change.path}: {before} -> {after} ({after - before:+d})"
        if change.path != change.old_path:
            text += f", renamed from {change.old_path}"
        if after > REVIEW_LINES:
            crossed = before <= REVIEW_LINES
            text += f", {'now ' if crossed else ''}over {REVIEW_LINES}"
        lines.append(text)
    if changes:
        lines.append(f"net change: {net:+d}")
    return lines


def _print_section(title: str, lines: list[str]) -> None:
    print(f"{title}:")
    for line in lines or ["none"]:
        print(f"  {line}")


def main() -> int:
    """Print the report for the repository that contains the current directory."""
    try:
        changes = staged_changes()
    except ReportError as error:
        print(f"module report failed: {error}", file=sys.stderr)
        return 2
    _print_section("Module size in lines (advisory)", size_lines(changes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
