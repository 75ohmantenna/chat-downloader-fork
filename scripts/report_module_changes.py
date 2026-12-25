# SPDX-License-Identifier: MIT

"""Report how the staged source modules differ from HEAD.

The report covers module size and uses of ``typing.Any``. Both sections are for
the reviewer: the exit status is zero whatever they contain, and two when Git or
a staged module cannot be read.
"""

from __future__ import annotations

import ast
import copy
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass

REVIEW_LINES = 400
_SOURCES = ":(top,glob)src/**/*.py"
_TYPING_MODULES = {"typing", "typing_extensions"}


class ReportError(Exception):
    """The staged changes could not be read."""


@dataclass(frozen=True, slots=True)
class ModuleChange:
    """One staged module. A missing side means it was added or deleted."""

    path: str
    old_path: str
    before: bytes | None
    after: bytes | None


@dataclass(frozen=True, slots=True)
class AnyUse:
    """One type expression containing ``Any``, spelled without import aliases."""

    scope: str
    slot: str
    expression: str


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


class _TypingNames:
    """Resolve typing members imported directly or through a module alias."""

    def __init__(self, tree: ast.Module) -> None:
        self.modules: set[str] = set()
        self.members: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.modules.update(
                    item.asname or item.name
                    for item in node.names
                    if item.name in _TYPING_MODULES
                )
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module in _TYPING_MODULES
            ):
                self.members.update(
                    (item.asname or item.name, item.name) for item in node.names
                )

    def member(self, node: ast.AST | None) -> str | None:
        """Return the typing name that an expression refers to."""
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            return self.members.get(node.id)
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and isinstance(node.value, ast.Name)
            and node.value.id in self.modules
        ):
            return node.attr
        return None


class _Normalizer(ast.NodeTransformer):
    """Spell typing names without aliases and note whether ``Any`` occurs."""

    def __init__(self, names: _TypingNames, *, quoted: bool) -> None:
        self.names = names
        self.quoted = quoted
        self.found = False

    def _reference(self, node: ast.Name | ast.Attribute) -> ast.AST:
        member = self.names.member(node)
        if member is None:
            return self.generic_visit(node)
        self.found = self.found or member == "Any"
        return ast.Name(member, ast.Load())

    visit_Name = _reference  # noqa: N815 - NodeTransformer dispatch name
    visit_Attribute = _reference  # noqa: N815 - NodeTransformer dispatch name

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        """Read a quoted type like the type it names."""
        if not self.quoted or not isinstance(node.value, str):
            return node
        try:
            quoted = ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return node
        return self.visit(quoted)

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        """Leave strings that are data inside Literal and Annotated alone."""
        member = self.names.member(node.value)
        if member == "Literal":
            return ast.Subscript(ast.Name(member, ast.Load()), node.slice, node.ctx)
        if member != "Annotated" or not isinstance(node.slice, ast.Tuple):
            return self.generic_visit(node)
        quoted = self.quoted
        elements = [self.visit(node.slice.elts[0])]
        self.quoted = False
        elements += [self.visit(item) for item in node.slice.elts[1:]]
        self.quoted = quoted
        return ast.Subscript(
            ast.Name(member, ast.Load()), ast.Tuple(elements, ast.Load()), node.ctx
        )


class _AnyUses(ast.NodeVisitor):
    """Collect the outermost type expressions that contain ``Any``."""

    def __init__(self, tree: ast.Module) -> None:
        self.names = _TypingNames(tree)
        self.uses: list[tuple[AnyUse, int]] = []
        self._scope = "module"
        self._slot = "expression"
        self.visit(tree)

    def _record(self, slot: str, node: ast.expr, *, quoted: bool = True) -> bool:
        normalizer = _Normalizer(self.names, quoted=quoted)
        expression = normalizer.visit(copy.deepcopy(node))
        if normalizer.found:
            use = AnyUse(self._scope, slot, ast.unparse(expression))
            self.uses.append((use, node.lineno))
        return normalizer.found

    def _definition(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    ) -> None:
        outer = self._scope, self._slot
        self._scope, self._slot = node.name, "expression"
        if not isinstance(node, ast.ClassDef) and node.returns is not None:
            self._record("return", node.returns)
            node.returns = None
        self.generic_visit(node)
        self._scope, self._slot = outer

    visit_FunctionDef = _definition  # noqa: N815 - NodeVisitor dispatch name
    visit_AsyncFunctionDef = _definition  # noqa: N815 - NodeVisitor dispatch name
    visit_ClassDef = _definition  # noqa: N815 - NodeVisitor dispatch name

    def visit_arg(self, node: ast.arg) -> None:
        """Record a parameter annotation."""
        if node.annotation is not None:
            self._record(node.arg, node.annotation)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Record a variable annotation and the value of an explicit alias."""
        slot = ast.unparse(node.target)
        self._record(slot, node.annotation)
        self.visit(node.target)
        if node.value is None:
            return
        if self.names.member(node.annotation) == "TypeAlias":
            self._record(slot, node.value)
        else:
            self._visit_value(slot, node.value)

    def visit_Assign(self, node: ast.Assign) -> None:
        """Name an implicit alias after its target."""
        for target in node.targets:
            self.visit(target)
        self._visit_value(", ".join(map(ast.unparse, node.targets)), node.value)

    def _visit_value(self, slot: str, value: ast.expr) -> None:
        outer, self._slot = self._slot, slot
        self.visit(value)
        self._slot = outer

    def visit_TypeAlias(self, node: ast.TypeAlias) -> None:
        """Record a ``type`` statement."""
        self._record(ast.unparse(node.name), node.value)
        for parameter in node.type_params:
            self.visit(parameter)

    def visit_Call(self, node: ast.Call) -> None:
        """Record the target type of a cast and look inside other calls."""
        if self.names.member(node.func) == "cast":
            targets = node.args[:1] or [
                item.value for item in node.keywords if item.arg == "typ"
            ]
            for target in targets:
                self._record("cast", target)
            for child in (*node.args, *(item.value for item in node.keywords)):
                if child not in targets:
                    self.visit(child)
        else:
            self.generic_visit(node)

    def _expression(self, node: ast.expr) -> None:
        calls = any(isinstance(part, ast.Call) for part in ast.walk(node))
        if calls or not self._record(self._slot, node, quoted=False):
            self.generic_visit(node)

    visit_Name = _expression  # noqa: N815 - NodeVisitor dispatch name
    visit_Attribute = _expression  # noqa: N815 - NodeVisitor dispatch name
    visit_Subscript = _expression  # noqa: N815 - NodeVisitor dispatch name

    def visit_BinOp(self, node: ast.BinOp) -> None:
        """Treat a union as one type expression."""
        if isinstance(node.op, ast.BitOr):
            self._expression(node)
        else:
            self.generic_visit(node)


def any_uses(source: bytes | None, label: str) -> list[tuple[AnyUse, int]]:
    """Return each use of ``Any`` in a module with its line number."""
    try:
        uses = _AnyUses(ast.parse(source or b"")).uses
    except SyntaxError as error:
        msg = f"{label} does not parse: {error}"
        raise ReportError(msg) from error
    return sorted(uses, key=lambda use: use[1])


def any_lines(changes: list[ModuleChange]) -> tuple[list[str], list[str]]:
    """Separate new uses of ``Any`` from uses that left another place."""
    added: list[tuple[str, int, AnyUse]] = []
    removed: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
    for change in changes:
        before = any_uses(change.before, f"HEAD version of {change.old_path}")
        unmatched = Counter(use for use, _ in before)
        for use, line in any_uses(change.after, f"staged {change.path}"):
            if unmatched[use]:
                unmatched[use] -= 1
            else:
                added.append((change.path, line, use))
        for use in unmatched.elements():
            removed[use.slot, use.expression].append(f"{change.old_path} {use.scope}")
    new, moved = [], []
    for path, line, use in added:
        text = f"{path}:{line}: {use.scope}, {use.slot}: {use.expression}"
        origins = removed[use.slot, use.expression]
        if origins:
            moved.append(f"{text} (from {origins.pop(0)})")
        else:
            new.append(text)
    return new, moved


def _print_section(title: str, lines: list[str]) -> None:
    print(f"{title}:")
    for line in lines or ["none"]:
        print(f"  {line}")


def main() -> int:
    """Print the report for the repository that contains the current directory."""
    try:
        changes = staged_changes()
        _print_section("Module size in lines (advisory)", size_lines(changes))
        new, moved = any_lines(changes)
    except ReportError as error:
        print(f"module report failed: {error}", file=sys.stderr)
        return 2
    _print_section("New uses of Any (justify each one)", new)
    _print_section("Moved uses of Any", moved)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
