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

    def sections(self) -> tuple[list[str], list[str], list[str]]:
        """Return the size, new and moved lines of a successful report."""
        result = self.run()
        assert (result.returncode, result.stderr) == (0, "")
        sections: list[list[str]] = []
        for line in result.stdout.splitlines():
            if line.startswith("  "):
                sections[-1].append(line.strip())
            else:
                sections.append([])
        size, new, moved = sections
        return size, new, moved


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
    size, new, moved = repository.sections()

    assert size == [
        "src/grown.py: 1 -> 3 (+2)",
        "src/pkg/fresh.py: new, 1",
        "src/pkg/gone.py: deleted, was 2",
        "src/pkg/renamed.py: 30 -> 31 (+1), renamed from src/pkg/old.py",
        "net change: +2",
    ]
    assert (new, moved) == (["none"], ["none"])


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
    size, _, _ = repository.sections()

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
    repository.commit({"src/a.py": "from typing import Any\na: Any = 1\n"})

    assert repository.sections() == (["none"], ["none"], ["none"])


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('from typing import Any\n# Any in a comment\ntext = "Any in prose"', []),
        ("from .typing import Any\nvalue: Any", []),
        (
            "from typing import Any as A\nimport typing as t\nvalue: list[A | t.Any]",
            ["3: module, value: list[Any | Any]"],
        ),
        (
            'from typing import Any, cast as c\nvalue = c("dict[str, Any]", value)',
            ["2: module, cast: dict[str, Any]"],
        ),
        (
            'from typing import Any, cast\ncast(typ="Any", val=value)',
            ["2: module, cast: Any"],
        ),
        (
            'from typing import Any, cast\ncast("Any", owner).field = 1',
            ["2: module, cast: Any"],
        ),
        (
            'import typing_extensions as ext\ntype Row = list["ext.Any"]',
            ["2: module, Row: list[Any]"],
        ),
        (
            'from typing import Any, TypeAlias\nX: TypeAlias = "Any"',
            ["2: module, X: Any"],
        ),
        (
            "from typing import Any\nRow = dict[str, Any] | None",
            ["2: module, Row: dict[str, Any] | None"],
        ),
        (
            "from typing import Any\ntype Row[T: Any] = list[T]",
            ["2: module, expression: Any"],
        ),
        (
            'from typing import Any\nasync def f(x: "Any") -> "list[Any]": ...',
            ["2: f, return: list[Any]", "2: f, x: Any"],
        ),
        (
            "from typing import Any\nclass C[T: Any](list[Any]):\n  x: Any | None = 1",
            [
                "2: C, expression: list[Any]",
                "2: C, expression: Any",
                "3: C, x: Any | None",
            ],
        ),
        (
            (
                "from typing import Annotated, Any, Literal\n"
                'a: Literal["Any"]\nb: Annotated["Any", "Any"]'
            ),
            ["3: module, b: Annotated[Any, 'Any']"],
        ),
        (
            'from typing import Any\nx: "not a type" = 1\ny = make(Any)[0] + 1',
            ["3: module, y: Any"],
        ),
    ],
)
def test_added_any_is_found_in_each_type_position(repository, source, expected) -> None:
    repository.commit({})
    repository.stage({"src/a.py": source})
    _, new, moved = repository.sections()

    assert new == ([f"src/a.py:{line}" for line in expected] or ["none"])
    assert moved == ["none"]


def test_respelling_any_in_place_is_not_new(repository) -> None:
    repository.commit(
        {"src/a.py": "from typing import Any\ndef f(x: dict[str, Any]): ...\n"}
    )
    repository.stage(
        {"src/a.py": 'import typing as t\n\n\ndef f(x: "dict[str, t.Any]"): ...\n'}
    )

    assert repository.sections()[1:] == (["none"], ["none"])


def test_moved_any_names_its_origin_and_a_copy_is_new(repository) -> None:
    function = "def load(row: dict[str, Any]) -> None: ...\n"
    source = f"from typing import Any\n{function}"
    # The previous gate capped this module at zero uses.
    capped = "src/chat_downloader/utils/filename_utils.py"
    repository.commit({"src/a.py": source, capped: ""})
    repository.stage({"src/a.py": "", capped: source, "src/b.py": source})
    _, new, moved = repository.sections()

    assert moved == ["src/b.py:2: load, row: dict[str, Any] (from src/a.py load)"]
    assert new == [f"{capped}:2: load, row: dict[str, Any]"]


def test_a_move_that_widens_the_type_is_new(repository) -> None:
    repository.commit(
        {
            "src/a.py": "from typing import Any\ndef load(row: dict[str, Any]): ...\n",
            "src/b.py": "",
        }
    )
    repository.stage(
        {"src/a.py": "", "src/b.py": "import typing\ndef load(row: typing.Any): ...\n"}
    )

    assert repository.sections()[1:] == (["src/b.py:2: load, row: Any"], ["none"])


def test_unreadable_changes_exit_two_without_a_traceback(repository) -> None:
    outside = repository.run()
    assert outside.returncode == 2
    assert outside.stderr.startswith("module report failed: ")

    repository.commit({"src/a.py": "a = 1\n"})
    repository.stage({"src/a.py": "def broken(:\n"})
    result = repository.run()

    assert result.returncode == 2
    assert "src/a.py: 1 -> 1 (+0)" in result.stdout
    assert "module report failed: staged src/a.py does not parse" in result.stderr
    assert "Traceback" not in outside.stderr + result.stderr
