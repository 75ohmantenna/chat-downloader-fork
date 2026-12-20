# SPDX-License-Identifier: MIT

"""Post-shutdown parity checks using the capture's resolved formatter."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chat_downloader.errors import ChatDownloaderError
from chat_downloader.output._artifact_hash import _ArtifactContentError
from chat_downloader.output.capture_parity import audit_capture
from chat_downloader.utils.dict_utils import copy_containers
from chat_downloader.utils.filename_utils import output_path_identity

from .capture_evidence import parity_expectations

if TYPE_CHECKING:
    from collections.abc import Mapping

    from chat_downloader.output.targets import _OutputArtifact
    from chat_downloader.sites.models import Chat
    from chat_downloader.utils.json_types import JSONDict

    from .capture_evidence import ArtifactSignature
    from .runner import RunResult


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
    previous_artifacts: Mapping[Path, ArtifactSignature] | None = None,
) -> None:
    """Audit the files owned by this capture or its verified checkpoint."""
    artifacts = _capture_pair(chat)
    expected_identities, expected_bytes = parity_expectations(
        artifacts.values(), previous_artifacts
    )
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
                "termination_reason": result.termination_reason,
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
