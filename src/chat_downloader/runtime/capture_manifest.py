# SPDX-License-Identifier: MIT

"""Exclusive, content-free run reports and replay completeness policy."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from chat_downloader.metadata import __version__
from chat_downloader.output._artifact_hash import _ArtifactContentError
from chat_downloader.redaction import sanitize_for_log
from chat_downloader.utils.atomic_files import atomic_text_file
from chat_downloader.utils.filename_utils import output_path_identity
from chat_downloader.utils.time_utils import ensure_seconds

from .capture_verification import _artifact_signature, _capture_bytes
from .site_dispatch import select_manifest_diagnostics

if TYPE_CHECKING:
    from collections.abc import Mapping

    from chat_downloader.output.targets import _OutputArtifact
    from chat_downloader.sites.models import Chat

    from .capture_verification import _ArtifactSignature
    from .runner import RunResult


def is_completed_replay(chat: Chat | None) -> bool:
    """Ask the owning provider whether the chat is a stable completed replay."""
    if chat is None:
        return False
    classifier = getattr(chat.site, "is_completed_replay_status", None)
    if classifier is None:
        # Preserve compatibility for direct Chat use and third-party site
        # adapters that predate the provider capability.
        return chat.status == "completed"
    return bool(classifier(chat.status))


def replay_complete(chat: Chat | None, result: RunResult) -> bool:
    """Require successful exhaustion with no loss in the provider observation."""
    if chat is None or not is_completed_replay(chat) or not result.success:
        return False
    state = result.provider_diagnostics
    return (
        result.termination_reason in {"completed", "empty_window"}
        and state.get("history_complete", True) is True
        and not has_record_loss(state)
    )


def has_record_loss(state: Mapping[str, object]) -> bool:
    """Keep known loss sticky across checkpoints and completion reports."""
    return any(
        state.get(key, 0)
        for key in (
            "malformed_timestamp",
            "malformed_object",
            "parse_error",
            "prior_record_loss",
        )
    )


def _time_window(parameters: Mapping[str, object]) -> dict[str, float | None]:
    """Normalize request bounds without persisting invalid or arbitrary values."""
    return {
        key: ensure_seconds(value)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool)
        else None
        for key in ("start_time", "end_time")
        for value in (parameters.get(key),)
    }


def _effective_window(
    chat: Chat | None, parameters: Mapping[str, object]
) -> dict[str, object] | None:
    """Report only fixed, normalized retrieval metadata after successful setup."""
    if chat is None:
        return None
    window = chat._request_window if chat._request_window is not None else parameters
    return {
        **_time_window(window),
        "time_basis": "clip" if window.get("time_basis") == "clip" else "recording",
    }


def _manifest_artifact_digest(
    artifact: _OutputArtifact,
    previous: _ArtifactSignature | None,
    *,
    capture_succeeded: bool,
) -> str | None:
    """Certify matching bytes and retain failure reports without a false hash."""
    if not artifact.summary["file_created"] and previous is None:
        return None
    expected = artifact.identity or (previous[0] if previous else None)
    try:
        observed = _artifact_signature(
            artifact.path, expected, contents=_capture_bytes(artifact)
        )
    except _ArtifactContentError:
        if capture_succeeded:
            raise
        return None
    if previous is not None and observed != previous:
        msg = "Manifest artifact changed after checkpoint verification."
        raise ValueError(msg)
    return observed[1]


class RunManifest:
    """Validate artifact separation before capture; never replace an existing file."""

    def __init__(
        self,
        name: str,
        resume: str | None,
        *,
        parameters: Mapping[str, object] | None = None,
    ) -> None:
        """Reject existing destinations and reserved checkpoint paths."""
        self.path = Path(name).absolute()
        if self.path.exists() or self.path.is_symlink():
            msg = "Run manifest requires a new file."
            raise ValueError(msg)
        if resume and self.path.resolve() in {
            Path(resume).resolve(),
            Path(resume + ".lock").resolve(),
        }:
            msg = "Run manifest must be distinct from the checkpoint."
            raise ValueError(msg)
        if not self.path.parent.is_dir():
            msg = (
                f"Run manifest parent directory must already exist: {self.path.parent}"
            )
            raise ValueError(msg)
        self.valid = True
        self._parameters = parameters if parameters is not None else {}
        self.selected_window = _time_window(self._parameters)

    def bind(self, chat: Chat) -> None:
        """Reserve the manifest destination when output paths are selected."""
        dispatcher = chat._output_dispatcher
        if dispatcher is not None:
            dispatcher.add_output_path_check(
                self._check_output_paths, allow_partial=True
            )

    def _check_output_paths(self, paths: list[Path]) -> None:
        destination = output_path_identity(self.path)
        if any(output_path_identity(path) == destination for path in paths):
            self.valid = False
            msg = "Run manifest must be distinct from chat outputs."
            raise ValueError(msg)

    def write(
        self,
        chat: Chat | None,
        result: RunResult,
        *,
        verified_artifacts: Mapping[Path, _ArtifactSignature] | None = None,
    ) -> None:
        """Write closed artifacts and outcome using the observed provider counters."""
        if not self.valid:
            msg = "Run manifest output paths were not validated."
            raise ValueError(msg)
        dispatcher = getattr(chat, "_output_dispatcher", None)
        outputs = dispatcher.output_artifacts() if dispatcher is not None else []
        self._check_output_paths([artifact.path for artifact in outputs])
        artifacts: list[dict[str, object]] = []
        for artifact in outputs:
            previous = (
                verified_artifacts.get(artifact.path.absolute())
                if verified_artifacts is not None
                else None
            )
            signature = _manifest_artifact_digest(
                artifact, previous, capture_succeeded=result.success
            )
            artifacts.append({**artifact.summary, "sha256": signature})
        recording_start = getattr(chat, "_recording_start_time", None)
        if recording_start is None:
            recording_start = getattr(chat, "start_time", None)
        payload = {
            "schema_version": 1,
            "program_version": __version__,
            "success": result.success,
            "replay_complete": replay_complete(chat, result),
            "termination_reason": result.termination_reason,
            "failure_stage": result.failure_stage,
            "selected_window": self.selected_window,
            "effective_window": _effective_window(chat, self._parameters),
            "parity_status": result.parity_status,
            # A sanitized preset name would not be usable by the parity auditor.
            "format_names": sorted(
                name
                for name in getattr(chat, "_rendered_format_names", ())
                if sanitize_for_log(name) == name
            ),
            "provider_inspection": result.provider_inspection,
            "message_count": result.message_count,
            "prior_message_count": result.provider_diagnostics.get(
                "prior_message_count", 0
            ),
            "message_type_counts": result.message_type_counts,
            "elapsed_seconds": result.elapsed_seconds,
            "provider_diagnostics": select_manifest_diagnostics(
                result.provider_diagnostics
            ),
            "prefetched_after_deadline_count": result.prefetched_after_deadline_count,
            "deadline_prefetch_count_complete": result.deadline_prefetch_count_complete,
            "recording": {
                "site_name": getattr(getattr(chat, "site", None), "_NAME", None),
                "id": getattr(chat, "id", None),
                "start_time": recording_start,
                "duration": getattr(chat, "duration", None),
                "status": getattr(chat, "status", None),
            },
            "outputs": artifacts,
        }
        encoded = json.dumps(sanitize_for_log(payload), allow_nan=False, indent=2)
        # Stage privately; publish complete JSON without replacing a late arrival.
        with atomic_text_file(self.path) as target:
            target.write(encoded)
            target.write("\n")
            target.flush()
            # This outcome comparison commits the report. A first CLI signal
            # during hashing, encoding, staging, or writing changes the run
            # outcome synchronously; correct only this private staging file.
            # Signals after this point do not revise the committed report.
            if (
                payload["success"] != result.success
                or payload["termination_reason"] != result.termination_reason
                or payload["failure_stage"] != result.failure_stage
            ):
                payload.update(
                    success=result.success,
                    replay_complete=replay_complete(chat, result),
                    termination_reason=result.termination_reason,
                    failure_stage=result.failure_stage,
                )
                target.seek(0)
                target.write(
                    json.dumps(sanitize_for_log(payload), allow_nan=False, indent=2)
                )
                target.write("\n")
                target.truncate()


def validate_complete_request(chat: Chat) -> None:
    """Reject live and unknown replay states before lazy output opens."""
    if not is_completed_replay(chat):
        msg = "Complete capture requires a completed replay."
        raise ValueError(msg)
