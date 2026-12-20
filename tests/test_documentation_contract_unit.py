# SPDX-License-Identifier: MIT

"""Contracts for local links and the hand-written Python API reference."""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from dataclasses import MISSING, Field, fields
from pathlib import Path
from urllib.parse import unquote

from chat_downloader import __all__ as public_exports
from chat_downloader.cli import _build_arg_parser
from chat_downloader.models import ChatRequest, DownloaderConfig, RunConfig, SiteDefault
from chat_downloader.output.continuous_write import SUPPORTED_OUTPUT_FORMATS
from chat_downloader.request_profiles import REQUEST_PROFILES
from chat_downloader.runtime import RunResult
from chat_downloader.sites import get_all_sites
from chat_downloader.sites.kick import resource_limits as kick_limits
from chat_downloader.sites.kick.constants import MESSAGE_GROUPS as KICK_MESSAGE_GROUPS
from chat_downloader.sites.kick.live_service import _KickLiveDiagnostics
from chat_downloader.sites.twitch.irc_diagnostics import (
    _EVENT_FRAME_CAPTURE_LIMIT,
    _TEXT_SHAPE_CAPTURE_LIMIT,
    _TwitchLiveDiagnostics,
)
from chat_downloader.sites.twitch.live_service import _SUCCESSFUL_FRAME_CAPTURE_LIMIT

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "chat_downloader"
API_REFERENCE = ROOT / "docs" / "python-api-reference.md"
CLI_REFERENCE = ROOT / "docs" / "cli-usage.md"
KICK_REFERENCE = ROOT / "docs" / "kick-integration-guide.md"
TWITCH_REFERENCE = ROOT / "docs" / "twitch-integration-guide.md"
_MARKDOWN_LINK = re.compile(r"(?<!!)\[[^]]*]\(([^)]+)\)")
_FIELD_ROW = re.compile(
    r"^\| `(?P<name>[a-z_]+)` \| (?P<default>[^|]+?) \|",
    re.MULTILINE,
)


def _project_documents() -> list[Path]:
    """Return human-authored Markdown documents owned by this repository."""
    return sorted(
        {
            *ROOT.glob("*.md"),
            *(ROOT / "docs").rglob("*.md"),
            *(ROOT / "src").rglob("AGENTS.md"),
        }
    )


def _project_text_files() -> list[Path]:
    """Return maintained text files that can carry repository references."""
    suffixes = {".json", ".md", ".py", ".toml", ".txt", ".yaml", ".yml"}
    files = {
        path
        for directory in (
            ROOT / "docs",
            ROOT / "scripts",
            ROOT / "src",
            ROOT / "tests",
        )
        for path in directory.rglob("*")
        if path.is_file() and path.suffix in suffixes
    }
    files.update(ROOT.glob("*.md"))
    files.add(ROOT / "pyproject.toml")
    return sorted(files)


def _section(text: str, heading: str) -> str:
    """Return a level-three Markdown section through the next peer."""
    match = re.search(
        rf"^{re.escape(heading)}\s*$.*?(?=^###\s|^##\s|\Z)",
        text,
        flags=re.DOTALL | re.MULTILINE,
    )
    assert match is not None, f"missing documentation section {heading!r}"
    return match.group(0)


def _field_default(field: Field[object]) -> object:
    """Return a dataclass field's effective default."""
    if field.default is not MISSING:
        return field.default
    if field.default_factory is not MISSING:
        return field.default_factory()
    raise AssertionError(f"public field {field.name!r} has no default")


def _documented_default(value: object) -> str:
    """Render a public dataclass default as used by the API table."""
    if isinstance(value, SiteDefault):
        return "site default"
    if isinstance(value, str):
        return f'`"{value}"`'
    return f"`{value}`"


def _documented_fields(heading: str) -> list[tuple[str, str]]:
    """Return field/default rows from one typed-configuration section."""
    section = _section(API_REFERENCE.read_text(encoding="utf-8"), heading)
    return [
        (match.group("name"), match.group("default").strip())
        for match in _FIELD_ROW.finditer(section)
    ]


def test_local_markdown_links_resolve() -> None:
    """Reject broken relative links in project-owned Markdown."""
    broken: list[str] = []

    for document in _project_documents():
        text = document.read_text(encoding="utf-8")
        for raw_target in _MARKDOWN_LINK.findall(text):
            target = raw_target.strip().split(maxsplit=1)[0].strip("<>")
            if target.startswith(("#", "http://", "https://", "mailto:")):
                continue
            relative = unquote(target.split("#", 1)[0])
            if relative and not (document.parent / relative).exists():
                doc_name = document.relative_to(ROOT).as_posix()
                broken.append(f"{doc_name}: {target}")

    assert not broken, "broken local Markdown links:\n" + "\n".join(broken)


def test_project_does_not_reference_upstream_issues() -> None:
    """Keep fork-owned surfaces independent from upstream issue trackers."""
    forbidden = "github.com/" + "xenova/chat-downloader/" + "issues/"
    references = [
        path.relative_to(ROOT).as_posix()
        for path in _project_text_files()
        if forbidden in path.read_text(encoding="utf-8")
    ]

    assert not references, "upstream issue references found:\n" + "\n".join(references)


def test_current_guides_reference_existing_repository_paths() -> None:
    """Reject stale literal paths while retaining historical changelog entries."""
    stale: list[str] = []
    for document in _project_documents():
        if document.name == "CHANGELOG.md":
            continue
        for reference in re.findall(
            r"`((?:src|tests|scripts)/[^`\n]+)`",
            document.read_text(encoding="utf-8"),
        ):
            path = reference.split("::", maxsplit=1)[0]
            if any(char in path for char in "*<> ") or path == "tests/FILE.py":
                continue
            if not (ROOT / path).exists():
                stale.append(f"{document.relative_to(ROOT)}: {reference}")

    assert not stale, "stale repository paths:\n" + "\n".join(stale)


def test_fork_history_does_not_reference_issue_numbers() -> None:
    """Reject commit messages that GitHub could link to upstream issues."""
    script = ROOT / "scripts" / "check_issue_references.py"
    result = subprocess.run(  # noqa: S603 - fixed local interpreter and script
        [sys.executable, str(script)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_python_api_reference_lists_exact_top_level_exports() -> None:
    """Keep the documented import block aligned with package ``__all__``."""
    text = API_REFERENCE.read_text(encoding="utf-8")
    match = re.search(
        r"from chat_downloader import \(\n(?P<body>.*?)\n\)",
        text,
        flags=re.DOTALL,
    )
    assert match is not None, "Python API reference is missing its import block"
    documented = {
        line.strip().removesuffix(",")
        for line in match.group("body").splitlines()
        if line.strip()
    }
    assert documented == set(public_exports)


def test_python_api_reference_documents_run_result_fields() -> None:
    """Keep the observable ``run()`` result shape documented."""
    section = _section(API_REFERENCE.read_text(encoding="utf-8"), "### `run`")
    documented = [match.group("name") for match in _FIELD_ROW.finditer(section)]

    assert documented == [field.name for field in fields(RunResult)]


def test_python_api_reference_documents_exact_typed_fields_and_defaults() -> None:
    """Keep typed tables in dataclass order with code-derived defaults."""
    for heading, dataclass_type in (
        ("### `DownloaderConfig`", DownloaderConfig),
        ("### `ChatRequest`", ChatRequest),
        ("### `RunConfig`", RunConfig),
    ):
        expected = [
            (field.name, _documented_default(_field_default(field)))
            for field in fields(dataclass_type)
        ]
        assert _documented_fields(heading) == expected


def test_twitch_guide_documents_exact_live_diagnostic_fields() -> None:
    """Keep the observable Twitch live summary schema documented."""
    section = _section(
        TWITCH_REFERENCE.read_text(encoding="utf-8"),
        "### Live diagnostics",
    )
    documented = re.findall(r"^\| `([a-z_]+)` \|", section, flags=re.MULTILINE)

    assert documented == list(_TwitchLiveDiagnostics().summary)


def test_twitch_guide_documents_code_derived_sampling_limits() -> None:
    """Keep the canonical sampling table aligned with the capture budgets."""
    section = _section(
        TWITCH_REFERENCE.read_text(encoding="utf-8"), "### Clean-run raw-frame sampling"
    )
    rows = re.findall(r"^\|([^|]+)\|\s*(\d+)\s*\|", section, re.MULTILINE)
    limits = {name.strip(): int(limit) for name, limit in rows}
    assert len(limits) == len(rows), "duplicate sampling quota"
    shapes = 2 * _TEXT_SHAPE_CAPTURE_LIMIT
    assert limits == {
        "First-three mode": _SUCCESSFUL_FRAME_CAPTURE_LIMIT,
        "Event-diverse event keys": _EVENT_FRAME_CAPTURE_LIMIT,
        "Text shapes": shapes,
        "Both modes combined": _SUCCESSFUL_FRAME_CAPTURE_LIMIT
        + _EVENT_FRAME_CAPTURE_LIMIT
        + shapes,
    }


def test_cli_reference_mentions_only_real_cli_flags() -> None:
    """Reject stale option names in the user-facing CLI guide."""
    text = CLI_REFERENCE.read_text(encoding="utf-8")
    documented = set(re.findall(r"`(--[a-z][a-z0-9_-]*)", text))
    parser = _build_arg_parser()
    actual = {option for action in parser._actions for option in action.option_strings}

    assert documented <= actual


def test_cli_reference_lists_exact_output_formats() -> None:
    """Keep the output-format table aligned with writer dispatch."""
    section = _section(CLI_REFERENCE.read_text(encoding="utf-8"), "## Output Formats")
    documented = set(re.findall(r"^\| `([a-z0-9]+)`\s*\|", section, re.MULTILINE))

    assert documented == set(SUPPORTED_OUTPUT_FORMATS)


def test_documented_cli_examples_parse_and_match_supported_urls() -> None:
    """Validate shell recipes offline using the actual parser and URL registry."""
    parser = _build_arg_parser()
    replacements = {
        "<uuid>": "00000000-0000-0000-0000-000000000001",
        "<channel>": "examplechannel",
        "<clip_id>": "clip_example",
        "${capture_dir}": "capture",
    }
    examples = 0
    for document in _project_documents():
        blocks = re.findall(
            r"^```bash\n(.*?)^```",
            document.read_text(encoding="utf-8"),
            flags=re.DOTALL | re.MULTILINE,
        )
        for block in blocks:
            for command in block.replace("\\\n", "").splitlines():
                # Other tools in a recipe can contain multiline quoted programs.
                if "chat_downloader" not in command:
                    continue
                invocation = re.split(r"\s+\d*>>?\s*", command, maxsplit=1)[0]
                tokens = shlex.split(invocation, comments=True)
                if "chat_downloader" not in tokens:
                    continue
                args = tokens[tokens.index("chat_downloader") + 1 :]
                if not args or args[0].startswith("-"):
                    continue
                for placeholder, value in replacements.items():
                    args = [arg.replace(placeholder, value) for arg in args]
                parsed = vars(parser.parse_args(args))
                request = ChatRequest.from_kwargs(strict=False, **parsed)
                assert any(site.matches(request.url) for site in get_all_sites()), (
                    f"{document.relative_to(ROOT)}: unsupported URL {request.url!r}"
                )
                examples += 1
    assert examples > 0, "no documented CLI retrieval examples found"


def test_configuration_guides_list_exact_request_profiles() -> None:
    """Keep accepted preset names aligned with shared configuration validation."""
    for reference, heading in (
        (CLI_REFERENCE, "## Common Flags"),
        (API_REFERENCE, "### `DownloaderConfig`"),
        (
            ROOT / "docs" / "youtube-integration-guide.md",
            "### Request profiles and fallback",
        ),
    ):
        section = _section(reference.read_text(encoding="utf-8"), heading)
        if reference == API_REFERENCE:
            section = next(
                line
                for line in section.splitlines()
                if line.startswith("| `request_profile` |")
            )
        documented = set(
            re.findall(
                r"`((?:youtube|twitch)_[a-z0-9_]+)`",
                section,
            )
        )
        assert documented == set(REQUEST_PROFILES), reference.name


def test_kick_guide_documents_exact_live_diagnostic_fields() -> None:
    """Keep the Kick live diagnostic table aligned with its production schema."""
    section = _section(
        KICK_REFERENCE.read_text(encoding="utf-8"), "### Live diagnostics"
    )
    documented = re.findall(r"^\| `([a-z_]+)` \|", section, flags=re.MULTILINE)

    assert documented == list(_KickLiveDiagnostics().summary)


def test_kick_reference_lists_exact_message_groups() -> None:
    """Keep the Kick message-group table aligned with provider constants."""
    section = _section(
        KICK_REFERENCE.read_text(encoding="utf-8"),
        "## Message Groups and Types",
    )
    rows = re.findall(r"^\| `([^`]+)` \| ([^|]+) \|", section, re.MULTILINE)
    documented = {
        group: re.findall(r"`([^`]+)`", message_types) for group, message_types in rows
    }

    assert documented == KICK_MESSAGE_GROUPS


def test_kick_guide_resource_limits_match_runtime_budgets() -> None:
    """Keep operator-visible collection and wire bounds derived from code."""
    section = _section(
        KICK_REFERENCE.read_text(encoding="utf-8"), "### Resource limits"
    )
    rows = re.findall(r"^\| ([^|]+) \| ([^|]+) \|$", section, re.MULTILINE)
    documented = dict(rows[2:])
    byte_limits = {
        (
            "WebSocket payload per completed data message, "
            "including interleaved controls"
        ): kick_limits.MAX_WEBSOCKET_MESSAGE_BYTES,
        "Decoded history HTTP response": kick_limits.MAX_HISTORY_RESPONSE_BYTES,
        "Decoded metadata, snapshot, or realtime HTTP response": (
            kick_limits.MAX_OTHER_RESPONSE_BYTES
        ),
        "Serialized replay record, including newline": (
            kick_limits.MAX_REPLAY_RECORD_BYTES
        ),
        "Serialized replay page": kick_limits.MAX_REPLAY_PAGE_BYTES,
        "Total replay spool": kick_limits.MAX_REPLAY_SPOOL_BYTES,
        "Cumulative retained cursor bytes": kick_limits.MAX_REPLAY_CURSOR_BYTES,
    }
    count_limits = {
        "WebSocket frames per completed data message": (
            kick_limits.MAX_WEBSOCKET_MESSAGE_FRAMES
        ),
        "Centrifugo entries per batch": kick_limits.MAX_CENTRIFUGO_BATCH_ENTRIES,
        "Centrifugo queued publications": kick_limits.MAX_CENTRIFUGO_QUEUED_FRAMES,
        "Replay pages": kick_limits.MAX_REPLAY_PAGES,
        "Raw replay records": kick_limits.MAX_REPLAY_RECORDS,
        "Characters per replay cursor": kick_limits.MAX_REPLAY_CURSOR_CHARS,
    }
    expected = {
        label: f"{limit // (1024 * 1024)} MiB" for label, limit in byte_limits.items()
    }
    expected.update({label: f"{limit:,}" for label, limit in count_limits.items()})
    overhead_kib = kick_limits.HTTP_ENCODING_OVERHEAD_BYTES // 1024
    expected["Encoded curl-cffi HTTP body"] = (
        f"Corresponding decoded limit plus {overhead_kib} KiB"
    )
    queue_mib = kick_limits.MAX_PUBLICATION_QUEUE_BYTES // (1024 * 1024)
    expected["Merged socket publication queue"] = (
        f"{kick_limits.MAX_PUBLICATION_QUEUE_FRAMES:,} frames and "
        f"{queue_mib} MiB of wire payload"
    )
    assert documented == expected


def test_python_api_reference_lists_exact_debug_capture_environment_variables() -> None:
    """Keep opt-in capture settings discoverable without documenting stale names."""
    implemented = {
        match
        for path in SRC.rglob("*.py")
        for match in re.findall(
            r'"(CHAT_DOWNLOADER_[A-Z_]+)"',
            path.read_text(encoding="utf-8"),
        )
    }
    documented = set(
        re.findall(
            r"`(CHAT_DOWNLOADER_[A-Z_]+)(?:=1)?`",
            API_REFERENCE.read_text(encoding="utf-8"),
        )
    )

    assert documented == implemented
