# SPDX-License-Identifier: MIT

"""Post-shutdown parity checks using the capture's resolved formatter."""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chat_downloader.errors import ChatDownloaderError
from chat_downloader.output._artifact_hash import (
    _ArtifactBytes,
    _ArtifactContentError,
    _ArtifactHash,
)
from chat_downloader.output.capture_parity import audit_capture
from chat_downloader.utils.dict_utils import copy_containers
from chat_downloader.utils.filename_utils import output_path_identity

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from typing import BinaryIO

    from chat_downloader.output.targets import _OutputArtifact
    from chat_downloader.sites.models import Chat
    from chat_downloader.utils.json_types import JSONDict

    from .runner import RunResult


type _ArtifactSignature = tuple[tuple[int, int], str, int]


@contextmanager
def _open_artifact(
    path: Path, expected: tuple[int, int] | None = None
) -> Generator[tuple[BinaryIO, os.stat_result]]:
    """Open a regular artifact and reject aliases or substituted paths."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        msg = "Capture artifacts must be regular files with exactly one link."
        raise ValueError(msg)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as source:
        opened = os.fstat(source.fileno())
        identity = (opened.st_dev, opened.st_ino)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or identity != (before.st_dev, before.st_ino)
            or (expected is not None and identity != expected)
        ):
            msg = "Manifest artifact identity changed after capture."
            raise ValueError(msg)
        yield source, opened


def _artifact_signature(
    path: Path,
    expected: tuple[int, int] | None = None,
    *,
    contents: _ArtifactBytes | None = None,
) -> _ArtifactSignature:
    """Hash an artifact and validate its capture evidence as we read."""
    with _open_artifact(path, expected) as (source, opened):
        artifact_hash = _ArtifactHash(contents)
        while chunk := source.read(262_144):
            artifact_hash.update(chunk)
        return (
            (opened.st_dev, opened.st_ino),
            artifact_hash.require_match(),
            source.tell(),
        )


def _capture_bytes(
    artifact: _OutputArtifact, previous: _ArtifactSignature | None = None
) -> _ArtifactBytes | None:
    """Carry a verified checkpoint prefix into the writer's byte evidence."""
    accepted = artifact.accepted_bytes
    if accepted is None:
        if artifact.summary["file_created"]:
            msg = "Output certification requires recorded byte evidence."
            raise ValueError(msg)
        return _ArtifactBytes(0, previous[1]) if previous is not None else None
    if previous is None:
        return accepted
    if accepted.offset != previous[2]:
        msg = "Capture files changed after checkpoint verification."
        raise ValueError(msg)
    return replace(accepted, prefix_digest=previous[1])


class _ChatFormatter:
    def __init__(self, chat: Chat) -> None:
        self.chat = chat

    def format(self, item: JSONDict, format_name: str) -> str:  # noqa: ARG002 — audit protocol
        return self.chat.format(item)


def _require_verification_pair(paths: list[Path]) -> None:
    if len(paths) != 2 or {path.suffix.lower() for path in paths} != {".jsonl", ".txt"}:
        msg = "Output verification requires one JSONL and one TXT file."
        raise ValueError(msg)
    first, second = paths
    if output_path_identity(first) == output_path_identity(second):
        msg = "Output verification requires distinct files."
        raise ValueError(msg)


def bind_verification(chat: Chat) -> None:
    """Require a pair once the chat's destinations are known."""
    dispatcher = chat._output_dispatcher
    if dispatcher is None:
        _require_verification_pair([])
    else:
        dispatcher.add_output_path_check(_require_verification_pair)


def _capture_pair(chat: Chat) -> dict[str, _OutputArtifact]:
    dispatcher = chat._output_dispatcher
    outputs = dispatcher.output_artifacts() if dispatcher is not None else []
    paths = [artifact.path for artifact in outputs]
    _require_verification_pair(paths)
    return {artifact.path.suffix.lower(): artifact for artifact in outputs}


def capture_paths(chat: Chat) -> dict[str, Path]:
    """Resolve a distinct pair before output starts and after it closes."""
    return {suffix: artifact.path for suffix, artifact in _capture_pair(chat).items()}


def verify_capture(
    chat: Chat,
    *,
    resets: tuple[int, ...] = (),
    previous_artifacts: Mapping[Path, _ArtifactSignature] | None = None,
) -> None:
    """Audit the files owned by this capture or its verified checkpoint."""
    artifacts = _capture_pair(chat)
    previous_artifacts = previous_artifacts or {}
    expected_identities: dict[Path, tuple[int, int] | None] = {}
    expected_bytes: dict[Path, _ArtifactBytes] = {}
    for artifact in artifacts.values():
        identity = artifact.identity
        previous = previous_artifacts.get(artifact.path.absolute())
        if previous is not None:
            if identity is not None and identity != previous[0]:
                msg = "Output artifact identity changed after checkpoint verification."
                raise ChatDownloaderError(msg)
            identity = previous[0]
        if artifact.summary["file_created"] and identity is None:
            msg = "Output verification requires a recorded file identity."
            raise ChatDownloaderError(msg)
        expected_identities[artifact.path] = identity
        if (contents := _capture_bytes(artifact, previous)) is not None:
            expected_bytes[artifact.path] = contents
    try:
        stats = audit_capture(
            artifacts[".jsonl"].path,
            artifacts[".txt"].path,
            formatter=_ChatFormatter(chat),
            format_name="resolved",
            dedup_reset_before_lines=resets,
            max_seen_message_ids=chat._max_seen_message_ids,
            expected_identities=expected_identities,
            expected_bytes=expected_bytes,
        )
    except _ArtifactContentError as error:
        msg = f"JSONL/TXT output parity verification failed: {error}"
        raise ChatDownloaderError(msg) from error
    if stats.failed or not stats.comparison_complete:
        msg = "JSONL/TXT output parity verification failed."
        raise ChatDownloaderError(msg)


def validate_verification(parameters: dict[str, Any], *, resume: bool) -> None:
    """Check requested formats and append authorization before building a chat."""
    outputs = parameters.get("output")
    names = outputs if isinstance(outputs, list) else [outputs] if outputs else []
    if {Path(name).suffix.lower() for name in names} != {".jsonl", ".txt"}:
        msg = "Output verification requires one JSONL and one TXT file."
        raise ValueError(msg)
    if parameters.get("overwrite") is False and not resume:
        msg = "Append verification requires a resume checkpoint."
        raise ValueError(msg)


def inspect_provider_capture(
    chat: Chat, result: RunResult, *, allow_existing: bool = False
) -> dict[str, object] | None:
    """Inspect closed artifacts using an inspector-owned copy of the observation."""
    if chat._capture_inspector is None:
        return None
    try:
        artifact = _capture_pair(chat)[".jsonl"]
        count = result.prefetched_after_deadline_count
        complete = result.deadline_prefetch_count_complete
        report = chat._capture_inspector(
            artifact.path
            if artifact.summary["file_created"] or allow_existing
            else None,
            {
                "success": result.success,
                "message_count": result.message_count,
                "prior_message_count": result.provider_diagnostics.get(
                    "prior_message_count", 0
                ),
                "message_type_counts": dict(result.message_type_counts),
                "provider_diagnostics": copy_containers(result.provider_diagnostics),
                "prefetched_after_deadline_count": count,
                "deadline_prefetch_count_complete": complete,
            },
        )
        report["prefetched_after_deadline_count"] = count
        report["deadline_prefetch_count_complete"] = complete
    except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError):
        return {"status": "error", "error": "provider_inspection_failed"}
    else:
        return report
