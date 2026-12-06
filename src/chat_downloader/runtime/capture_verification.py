# SPDX-License-Identifier: MIT

"""Post-shutdown parity checks using the capture's resolved formatter."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chat_downloader.errors import ChatDownloaderError
from chat_downloader.output.capture_parity import audit_capture
from chat_downloader.utils.dict_utils import copy_containers
from chat_downloader.utils.filename_utils import output_path_identity

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from typing import BinaryIO

    from chat_downloader.sites.models import Chat
    from chat_downloader.sites.output_dispatch import _OutputArtifact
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
    prefix: _ArtifactSignature | None = None,
    appended: str | None = None,
) -> _ArtifactSignature:
    """Hash an artifact and verify any previously committed prefix as we read."""
    with _open_artifact(path, expected) as (source, opened):
        digest = hashlib.sha256()
        if prefix is not None:
            remaining = prefix[2]
            while remaining:
                chunk = source.read(min(remaining, 262_144))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
            if remaining or digest.hexdigest() != prefix[1]:
                msg = "Capture files changed after checkpoint verification."
                raise ValueError(msg)
        suffix = (
            hashlib.sha256() if prefix is not None and appended is not None else None
        )
        while chunk := source.read(262_144):
            digest.update(chunk)
            if suffix is not None:
                suffix.update(chunk)
        signature = digest.hexdigest()
        if appended is not None and appended != (
            suffix.hexdigest() if suffix is not None else signature
        ):
            msg = "Capture files changed after checkpoint verification."
            raise ValueError(msg)
        return (opened.st_dev, opened.st_ino), signature, source.tell()


class _ChatFormatter:
    def __init__(self, chat: Chat) -> None:
        self.chat = chat

    def format(self, item: JSONDict, format_name: str) -> str:  # noqa: ARG002 — audit protocol
        return self.chat.format(item)


def _require_verification_pair(paths: list[Path]) -> None:
    if len(paths) != 2 or {path.suffix.lower() for path in paths} != {".jsonl", ".txt"}:
        msg = "Output verification requires one JSONL and one TXT file."
        raise ValueError(msg)


def _capture_pair(chat: Chat) -> dict[str, _OutputArtifact]:
    dispatcher = chat._output_dispatcher
    outputs = dispatcher.output_artifacts() if dispatcher is not None else []
    paths = [artifact.path for artifact in outputs]
    _require_verification_pair(paths)
    first, second = paths
    if first.resolve() == second.resolve() or (
        first.exists() and second.exists() and first.samefile(second)
    ):
        msg = "Output verification requires distinct files."
        raise ValueError(msg)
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
    stats = audit_capture(
        artifacts[".jsonl"].path,
        artifacts[".txt"].path,
        formatter=_ChatFormatter(chat),
        format_name="resolved",
        dedup_reset_before_lines=resets,
        max_seen_message_ids=chat._max_seen_message_ids,
        expected_identities=expected_identities,
    )
    if stats.failed or not stats.comparison_complete:
        msg = "JSONL/TXT output parity verification failed."
        raise ChatDownloaderError(msg)


def validate_verification(parameters: dict[str, Any], *, resume: bool) -> None:
    """Reject invalid pairs before lazy outputs can open or truncate anything."""
    outputs = parameters.get("output")
    names = outputs if isinstance(outputs, list) else [outputs] if outputs else []
    unique = {
        (output_path_identity(path), path.suffix.lower()): path
        for name in names
        for path in (Path(name),)
    }
    paths = list(unique.values())
    # Different templates may expand to the same destination. Defer their
    # cardinality check until metadata is available, before any writer opens.
    templated = any("{" in name for name in names)
    if not templated or {path.suffix.lower() for path in paths} != {".jsonl", ".txt"}:
        _require_verification_pair(paths)
    identities = [output_path_identity(path) for path in paths]
    if len(set(identities)) != len(identities):
        msg = "Output verification requires distinct files."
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
