# SPDX-License-Identifier: MIT

"""Behavior of the staged module report, run as reviewers run it."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPORT = Path(__file__).resolve().parents[1] / "scripts" / "report_module_changes.py"
_GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(_GIT is None, reason="Git is required")


class _Repository:
    """A disposable repository without the user's Git configuration."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        }
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="Report Test",
            GIT_AUTHOR_EMAIL="report@example.invalid",
            GIT_COMMITTER_NAME="Report Test",
            GIT_COMMITTER_EMAIL="report@example.invalid",
        )
        self.git("init", "--quiet", "--template=")

    def git(self, *args: str) -> None:
        subprocess.run(  # noqa: S603 - resolved local Git and test-owned arguments
            [str(_GIT), *args],
            cwd=self.root,
            env=self.env,
            check=True,
            capture_output=True,
        )

    def stage(self, files: dict[str, str | None]) -> None:
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        self.git("add", "--all")

    def commit(self, files: dict[str, str | None]) -> None:
        self.stage(files)
        self.git("commit", "--quiet", "--allow-empty", "--message", "Baseline")

    def run(self, directory: str = ".") -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - fixed local interpreter and script
            [sys.executable, str(REPORT)],
            cwd=self.root / directory,
            env=self.env,
            check=False,
            capture_output=True,
            text=True,
        )

    def size(self) -> list[str]:
        """Return the size lines of a successful report."""
        result = self.run()
        assert (result.returncode, result.stderr) == (0, "")
        _, *lines = result.stdout.splitlines()
        return [line.strip() for line in lines]


@pytest.fixture
def repository(tmp_path: Path) -> _Repository:
    return _Repository(tmp_path)


def test_size_reports_growth_renames_and_net_change(repository) -> None:
    body = "".join(f"value_{number} = {number}\n" for number in range(30))
    repository.commit(
        {
            "src/grown.py": "a = 1\n",
            "src/pkg/gone.py": "a = 1\nb = 2\n",
            "src/pkg/old.py": body,
            "tests/test_other.py": "",
        }
    )
    repository.stage(
        {
            "src/grown.py": "a = 1\n\n# note\n",
            "src/pkg/gone.py": None,
            "src/pkg/old.py": None,
            "src/pkg/renamed.py": body + "extra = 1\n",
            "src/pkg/fresh.py": "from __future__ import annotations\n",
            "src/pkg/data.json": "{}\n",
            "tests/test_other.py": "a = 1\n",
        }
    )
    size = repository.size()

    assert size == [
        "src/grown.py: 1 -> 3 (+2)",
        "src/pkg/fresh.py: new, 1",
        "src/pkg/gone.py: deleted, was 2",
        "src/pkg/renamed.py: 30 -> 31 (+1), renamed from src/pkg/old.py",
        "net change: +2",
    ]


def test_size_marks_400_lines_without_failing_or_exempting_modules(repository) -> None:
    limit = "a = 1\n" * 400
    # The previous gate exempted this module by name.
    exempt = "src/chat_downloader/redaction.py"
    repository.commit(
        {"src/comments.py": limit, exempt: limit * 2, "src/shrunk.py": limit + "b = 2"}
    )
    repository.stage(
        {
            "src/comments.py": limit + "# Only a comment\n",
            exempt: limit * 2 + "b = 2\n",
            "src/shrunk.py": limit,
        }
    )
    size = repository.size()

    assert size == [
        f"{exempt}: 800 -> 801 (+1), over 400",
        "src/comments.py: 400 -> 401 (+1), now over 400",
        "src/shrunk.py: 401 -> 400 (-1)",
        "net change: +1",
    ]


def test_report_reads_the_index_from_any_directory(repository) -> None:
    repository.commit({"src/pkg/a.py": "a = 1\n"})
    repository.stage({"src/pkg/a.py": "a = 1\nb = 2\n"})
    (repository.root / "src/pkg/a.py").write_text("broken(\n", encoding="utf-8")
    (repository.root / "src/untracked.py").write_text("a = 1\n", encoding="utf-8")

    result = repository.run("src/pkg")

    assert result.returncode == 0
    assert "src/pkg/a.py: 1 -> 2 (+1)" in result.stdout
    assert "untracked" not in result.stdout


def test_report_without_staged_modules_is_empty(repository) -> None:
    repository.commit({"src/a.py": "a = 1\n"})

    assert repository.size() == ["none"]


def test_unreadable_changes_exit_two_without_a_traceback(repository) -> None:
    result = repository.run()

    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("module report failed: ")
    assert "Traceback" not in result.stderr
