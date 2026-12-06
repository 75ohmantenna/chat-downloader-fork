# SPDX-License-Identifier: MIT

"""Exclusive, content-free run reports and replay completeness policy."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from chat_downloader.metadata import __version__
from chat_downloader.output._artifact_hash import _ArtifactContentError
from chat_downloader.redaction import sanitize_for_log
from chat_downloader.request_profiles import REQUEST_PROFILES
from chat_downloader.sites.proxy import TLS_DIAGNOSTIC_CIPHERS, TLS_DIAGNOSTIC_VERSIONS
from chat_downloader.utils.atomic_files import atomic_text_file
from chat_downloader.utils.filename_utils import output_path_identity
from chat_downloader.utils.time_utils import ensure_seconds

from .capture_verification import _artifact_signature, _capture_bytes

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


def _manifest_diagnostics(state: Mapping[str, object]) -> dict[str, object]:
    """Select bounded capture counters without retaining arbitrary adapter data."""
    counters: dict[str, object] = {
        key: state[key]
        for key in (
            "poll_count",
            "processed_action_count",
            "emitted_message_count",
            "channel_overlap_suppressed_count",
            "parse_error",
            "continuation_request_count",
            "continuation_retry_count",
            "http_error_count",
            "network_error_count",
            "json_error_count",
            "bootstrap_request_count",
            "bootstrap_http_error_count",
            "bootstrap_network_error_count",
            "bootstrap_fallback_count",
            "bootstrap_profile_switch_count",
            "continuation_profile_switch_count",
            "replay_timestamp_missing_count",
            "replay_zero_offset_without_timestamp_count",
            "replay_repeated_page_count",
            "initial_replay_recovery_attempt_count",
            "initial_replay_recovery_success_count",
            "initial_live_recovery_attempt_count",
            "initial_live_recovery_success_count",
            "websocket_frame_count",
            "control_frame_count",
            "parsed_event_count",
            "unsupported_event_count",
            "unknown_message_type_count",
            "malformed_event_count",
            "invalid_websocket_frame_count",
            "websocket_reconnect_count",
            "pusher_error_count",
            "pusher_key_recovery_count",
            "pusher_connection_count",
            "centrifugo_connection_count",
            "public_state_poll_count",
            "public_state_poll_failure_count",
            "public_subscription_count",
            "synthetic_frame_count",
            "last_websocket_frame_timestamp",
            "last_rest_snapshot_timestamp",
            "preloaded_emitted_count",
            "startup_backfill_emitted_count",
            "history_recovery_failure_count",
            "live_emitted_count",
            "optional_metadata_degradation_count",
            "optional_metadata_primary_team_service_error_count",
            "connection_setup_duration_ms",
            "connection_setup_max_duration_ms",
            "reconnect_outage_duration_ms",
            "reconnect_outage_max_duration_ms",
            "connection_attempt_count",
            "connection_success_count",
            "connection_setup_failure_count",
            "reconnect_count",
            "server_reconnect_requested_count",
            "received_irc_chunk_count",
            "received_irc_frame_count",
            "benign_irc_control_frame_count",
            "parsed_irc_message_count",
            "receive_timeout_count",
            "idle_watchdog_expiration_count",
            "keepalive_ping_sent_count",
            "keepalive_ping_received_count",
            "keepalive_pong_sent_count",
            "keepalive_pong_received_count",
            "duplicate_message_suppressed_count",
            "filtered_message_count",
            "reconnect_backfill_emitted_count",
            "reconnect_backfill_truncated_count",
            "reconnect_backfill_truncated_microseconds",
        )
        if type(value := state.get(key)) is int and value >= 0
    }
    for key in ("initial_request_profile", "active_request_profile"):
        value = state.get(key)
        if isinstance(value, str) and value in REQUEST_PROFILES:
            counters[key] = value
    for key, allowed in (
        ("irc_tls_version", TLS_DIAGNOSTIC_VERSIONS),
        ("irc_tls_cipher", TLS_DIAGNOSTIC_CIPHERS),
    ):
        value = state.get(key)
        if isinstance(value, str) and value in allowed:
            counters[key] = value
    view = state.get("chat_view")
    if isinstance(view, str) and view in {
        "Top chat",
        "Live chat",
        "Top chat replay",
        "Live chat replay",
    }:
        counters["chat_view"] = view
    reasons = state.get("non_emission_counts")
    if isinstance(reasons, dict):
        counters["non_emission_counts"] = {
            key: reasons[key]
            for key in (
                "known ignored/control actions",
                "known ignored renderers",
                "unparsed actions",
                "invalid messages",
                "message type/group filtered",
                "time-range filtered",
                "time-range stop",
            )
            if type(value := reasons.get(key)) is int and value >= 0
        }
    return counters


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
            "provider_diagnostics": _manifest_diagnostics(result.provider_diagnostics),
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
