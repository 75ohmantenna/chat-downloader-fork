# SPDX-License-Identifier: MIT

"""Cap references to typing.Any in each source module.

The baselines are frozen: do not raise them. Tighten a cap when related work
removes ``Any`` references; no scheduled lowering cadence is required.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "chat_downloader"
_TYPING_MODULES = {"typing", "typing_extensions"}
DEFAULT_CAP = 1

# Counts are references to the imported type, including quoted type expressions.
# Files omitted here inherit DEFAULT_CAP. Explicit entries may tighten that cap
# below the default. Do not raise values; tighten them alongside typing work.
# See docs/maintenance-decisions.md "Distinguish raw JSON from assembled output".
BASELINE: dict[str, int] = {
    # Format spec objects loaded from JSON config files (dict[str,Any] is the
    # stable boundary between the JSON loader and the formatter internals).
    "formatting/format.py": 17,
    # Shared site infrastructure — heterogeneous field types resist TypedDict.
    "sites/base.py": 9,
    "sites/common.py": 2,
    "sites/models.py": 8,
    # Dispatcher formatting and emission retain heterogeneous chat items.
    "sites/output_dispatch.py": 2,
    "sites/session.py": 6,
    "sites/remap.py": 9,
    "sites/filters.py": 2,
    # Twitch site-specific accumulators and remapping tables. Raw JSON uses the
    # json_types aliases, and injectable transports use Protocols or precise
    # Callable signatures. Remaining Any occurrences belong to badge and IRC-tag
    # accumulators, frozen public parameters, and assembled output dictionaries.
    "sites/twitch/replay_service.py": 0,
    "sites/twitch/extractor.py": 17,
    "sites/twitch/parsing/message_irc_resolve.py": 7,
    "sites/twitch/parsing/messages.py": 11,
    "sites/twitch/graphql_client.py": 0,
    "sites/twitch/discovery.py": 3,
    "sites/twitch/remappings.py": 10,
    "sites/twitch/parsing/badges.py": 8,
    "sites/twitch/irc_transport.py": 5,
    "sites/twitch/replay_transport.py": 0,
    "sites/twitch/types.py": 4,
    "sites/twitch/parsing/message_emotes.py": 4,
    "sites/twitch/live_service.py": 2,
    # YouTube site-specific accumulators and remapping tables.
    "sites/youtube/_protocols.py": 17,
    "sites/youtube/client_requests_bootstrap.py": 2,
    "sites/youtube/parsing/message_content_text_parser.py": 4,
    "sites/youtube/parsing/message_items_content_parser.py": 8,
    "sites/youtube/parsing/actions_router.py": 6,
    "sites/youtube/helpers.py": 0,
    # Discovery's public kwargs/test-item boundary remains heterogeneous; raw
    # provider pages use JSONAny/JSONDict/JSONList internally.
    "sites/youtube/discovery.py": 4,
    "sites/youtube/video_metadata.py": 3,
    "sites/youtube/parsing/message_content_badges.py": 2,
    "sites/youtube/client_context.py": 5,
    "sites/youtube/video_status.py": 5,
    "sites/youtube/discovery_playlists.py": 5,
    # Error/retry helpers retain one heterogeneous assembled-parameter boundary.
    "sites/youtube/client_requests_errors.py": 1,
    "sites/youtube/client_auth.py": 5,
    # Continuation loop: initial_info dict[str,Any] boundary appears in the loop
    # entry points and the _ContinuationLoop constructor.
    "sites/youtube/continuation.py": 1,
    "sites/youtube/parsing/actions_handlers_validation.py": 4,
    "sites/youtube/client_requests_initial.py": 2,
    "sites/youtube/video_status_helpers.py": 5,
    "sites/youtube/chat_streams.py": 3,
    "sites/youtube/message_pipeline.py": 3,
    "sites/youtube/chat_users_router.py": 4,
    "sites/youtube/video_initialization.py": 1,
    "sites/youtube/extractor.py": 2,
    "sites/youtube/constants_message.py": 2,
    "sites/youtube/chat_users_retrieval.py": 2,
    # Output and formatting layers — writers receive heterogeneous items.
    "output/writers.py": 6,
    "output/continuous_write.py": 1,
    # Utilities — generic helpers require Any for cross-type dispatch.
    "utils/dict_utils.py": 18,
    "utils/timed_generator.py": 11,
    "utils/timed_input.py": 2,
    "utils/conversion_utils.py": 11,
    "utils/json_utils.py": 10,
    "utils/console_utils.py": 6,
    "utils/filename_utils.py": 0,
    "utils/string_utils.py": 5,
    "utils/time_utils.py": 2,
    # Runtime layer — orchestration and CLI glue.
    "runtime/session_lifecycle.py": 3,
    "runtime/runner.py": 3,
    "runtime/cli_bridge.py": 4,
    "runtime/chat_pipeline.py": 1,
    "runtime/site_dispatch.py": 3,
    # Models layer.
    "models/_request.py": 4,
    "models/_base.py": 4,
    "models/_runconfig.py": 3,
    # Top-level modules.
    "debugging.py": 2,
    # Redaction-payload boundary — sanitize_for_log/capture_debug_sample accept
    # Any because incoming payloads are untyped.
    "redaction.py": 5,
    "chat_downloader.py": 4,
    "cli_args.py": 3,
    "request_profiles.py": 2,
    # Kick parsing inputs use object/Mapping types, HTTP and WebSocket response
    # boundaries use JSON aliases, and injected transport/service callables use
    # Protocols. http_session.py retains Any at the optional curl-cffi/cloudscraper
    # construction boundary; remaining parser occurrences assemble heterogeneous
    # output dictionaries. extractor.py also retains frozen public dict parameters
    # and heterogeneous class-level data tables.
    "sites/kick/parsing/messages.py": 4,
    "sites/kick/websocket_transport.py": 0,
    "sites/kick/live_service.py": 2,
    "sites/kick/parsing/events.py": 2,
    "sites/kick/http_session.py": 3,
    "sites/kick/parsing/emotes.py": 3,
    "sites/kick/parsing/subscriptions.py": 8,
    "sites/kick/parsing/moderation.py": 12,
    "sites/kick/parsing/pins.py": 5,
    "sites/kick/parsing/hosts.py": 4,
    "sites/kick/replay_service.py": 1,
    "sites/kick/extractor.py": 6,
}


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

    def member(self, node: ast.AST) -> str | None:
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


def _type_expressions(tree, names):
    for node in ast.walk(tree):
        if isinstance(node, (ast.arg, ast.AnnAssign)) and node.annotation is not None:
            yield node.annotation
            if (
                isinstance(node, ast.AnnAssign)
                and node.value is not None
                and names.member(node.annotation) == "TypeAlias"
            ):
                yield node.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns:
            yield node.returns
        elif isinstance(node, ast.TypeAlias):
            yield node.value
        elif isinstance(node, ast.Call) and names.member(node.func) == "cast":
            if node.args:
                yield node.args[0]
            else:
                yield from (
                    keyword.value for keyword in node.keywords if keyword.arg == "typ"
                )


def _quoted_references(node: ast.AST, names: _TypingNames) -> int:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            quoted = ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return 0
        return sum(names.member(part) == "Any" for part in ast.walk(quoted)) + (
            _quoted_references(quoted, names)
        )
    if isinstance(node, ast.Subscript):
        member = names.member(node.value)
        if member == "Literal":
            return 0
        if member == "Annotated" and isinstance(node.slice, ast.Tuple):
            return _quoted_references(node.slice.elts[0], names)
    return sum(_quoted_references(child, names) for child in ast.iter_child_nodes(node))


def _count_source(source: str) -> int:
    tree = ast.parse(source)
    names = _TypingNames(tree)
    return sum(names.member(node) == "Any" for node in ast.walk(tree)) + sum(
        _quoted_references(expr, names) for expr in _type_expressions(tree, names)
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('from typing import Any\n# Any in a comment\ntext = "Any in prose"', 0),
        ("from typing import Any as A\nimport typing as t\nvalue: list[A | t.Any]", 2),
        ('from typing import Any, cast as c\nvalue = c("dict[str, Any]", value)', 1),
        ('import typing_extensions as ext\ntype Row = list["ext.Any"]', 1),
        ("from .typing import Any\nvalue: Any", 0),
        ('from typing import Any, TypeAlias\nX: TypeAlias = "Any"', 1),
        ('from typing import Any\nasync def f(x: "Any") -> "Any": ...', 2),
        (
            (
                "from typing import Annotated, Any, Literal\n"
                'a: Literal["Any"]\nb: Annotated["Any", "Any"]'
            ),
            1,
        ),
        ('from typing import Any, cast\ncast(typ="Any", val=value)', 1),
    ],
)
def test_counts_typing_references_without_counting_prose(source, expected) -> None:
    assert _count_source(source) == expected


def test_any_density_within_baseline() -> None:
    offenders = []
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        cap = BASELINE.get(rel, DEFAULT_CAP)
        n = _count_source(path.read_text(encoding="utf-8"))
        if n > cap:
            offenders.append(f"{rel}: {n} > {cap}")
    assert not offenders, "Any-density over baseline:\n" + "\n".join(offenders)
