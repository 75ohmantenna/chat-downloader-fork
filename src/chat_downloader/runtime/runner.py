# SPDX-License-Identifier: MIT

"""Top-level runtime helpers for executing chat download sessions."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import RequestException

from chat_downloader.debugging import (
    TestingException,
    TestingModes,
    log,
    scoped_testing_mode,
)
from chat_downloader.errors import (
    ChatDownloaderError,
    ChatGeneratorError,
    ParsingError,
    RetriesExceeded,
)
from chat_downloader.models import DEFAULT_MAX_SEEN_MESSAGE_IDS, RunConfig
from chat_downloader.redaction import sanitize_for_log
from chat_downloader.sites._message_dedup import (
    _ConsoleStateDeduplicator,
    _FormattedMessageDeduplicator,
)
from chat_downloader.sites.proxy import PROXY_CONNECTION_HINT, is_http_proxy_failure
from chat_downloader.utils.dict_utils import copy_containers
from chat_downloader.utils.interrupts import defer_interrupts

from .capture_checkpoint import CaptureCheckpoint, checkpoint_lock
from .capture_manifest import RunManifest, replay_complete, validate_complete_request
from .capture_verification import (
    bind_verification,
    inspect_provider_capture,
    validate_verification,
    verify_capture,
)
from .cli_bridge import categorize_parameters

DEBUG_RERUN_HINT = "Re-run with --logging debug for details."

if TYPE_CHECKING:
    from collections.abc import Callable

    from chat_downloader.sites.models import Chat

    from .capture_evidence import CheckpointEvidence


class _ClosableDownloader(Protocol):
    def close(self) -> None: ...


def _select_testing_mode(run_config: RunConfig) -> TestingModes:
    """Select the debug testing mode represented by a typed run config."""
    if run_config.exit_on_debug:
        return TestingModes.EXIT_ON_DEBUG
    if run_config.pause_on_debug:
        return TestingModes.PAUSE_ON_DEBUG
    return TestingModes.NONE


def _classify_run_error(e: Exception) -> str:
    """Return the user-facing error string for a run-loop exception.

    Parser, dispatch, and testing failures include debug logging guidance.
    Connection failures use proxy or connection guidance. Other errors keep
    their text.
    """
    if isinstance(e, (ChatGeneratorError, ParsingError, TestingException)):
        detail = str(e).rstrip()
        if not detail:
            return DEBUG_RERUN_HINT
        separator = " " if detail.endswith((".", "!", "?", "…")) else ". "
        return f"{detail}{separator}{DEBUG_RERUN_HINT}"
    if is_http_proxy_failure(e) or (
        isinstance(e, RetriesExceeded)
        and is_http_proxy_failure(e.__cause__ or e.__context__)
    ):
        return PROXY_CONNECTION_HINT
    if isinstance(e, RequestsConnectionError):
        return (
            "Unable to establish a connection. Please check your "
            f"internet connection. {e}"
        )
    return str(e)


def _finalize_run(
    chat: Chat | None,
    downloader: _ClosableDownloader | None,
    *,
    primary_error: bool,
) -> Exception | None:
    """Close chat and downloader.

    Return a suppressed close error so checkpointed runs can reject it while
    preserving any earlier capture error.
    """
    close_error: Exception | None = None
    suppressed_close_error: Exception | None = None
    if chat is not None and hasattr(chat, "close"):
        try:
            chat.close()
        except Exception as e:  # noqa: BLE001 — finalization must preserve cleanup
            suppressed_close_error = e
            if not primary_error and not isinstance(e, (OSError, ValueError)):
                close_error = e
            else:
                log("warning", f"Error finalizing chat output: {e}")

    if (
        chat is not None
        and (write_error_count := getattr(chat, "write_error_count", 0)) > 0
    ):
        msg = f"{write_error_count} output writer(s) reported errors during close"
        writer_error = ChatDownloaderError(msg)
        suppressed_close_error = suppressed_close_error or writer_error
        if not primary_error:
            close_error = close_error or writer_error

    if downloader is not None:
        try:
            downloader.close()
        except Exception as e:  # noqa: BLE001 — close errors must not skip cleanup
            if primary_error:
                suppressed_close_error = suppressed_close_error or e
                log("warning", f"Error closing downloader session(s): {e}")
            else:
                close_error = close_error or e
    if close_error is not None:
        raise close_error
    return suppressed_close_error


@dataclass(slots=True)
class RunResult:
    """Structured result from :func:`execute_run`."""

    success: bool = False
    message_count: int = 0
    interrupted: bool = False
    error_message: str | None = None
    message_type_counts: dict[str, int] = field(default_factory=dict)
    parity_status: str = "not_requested"
    termination_reason: str = "error"
    provider_inspection: dict[str, object] | None = None
    elapsed_seconds: float = 0.0
    prefetched_after_deadline_count: int = 0
    deadline_prefetch_count_complete: bool = True
    provider_diagnostics: dict[str, object] = field(default_factory=dict)
    failure_stage: str | None = None

    def observe_provider(self, chat: Chat | None, downloader: object) -> None:
        """Freeze provider counters after bounded cleanup, including nested ledgers."""
        setup = (
            {}
            if getattr(chat, "_owns_capture_diagnostics", False)
            else getattr(downloader, "_request_diagnostics", {})
        )
        if not isinstance(setup, dict):
            setup = {}
        diagnostics = {**setup, **getattr(chat, "diagnostics", {})}
        # Request-scoped setup counters include unsuccessful fresh bootstraps
        # after a Chat already exists. They supersede the older chat snapshot.
        diagnostics.update(
            (key, value) for key, value in setup.items() if type(value) is int
        )
        self.provider_diagnostics = copy_containers(diagnostics)

    def observe_shutdown(self, chat: Chat | None) -> None:
        """Freeze one deadline observation after bounded capture cleanup.

        An incomplete count is a lower bound even if a worker finishes later.
        All reports consume this observation rather than sampling that worker.
        """
        try:
            deadline_summary = getattr(
                getattr(chat, "chat", None), "deadline_prefetch_summary", None
            )
            (
                self.prefetched_after_deadline_count,
                self.deadline_prefetch_count_complete,
            ) = deadline_summary() if callable(deadline_summary) else (0, True)
        except Exception as error:  # noqa: BLE001 — observation must preserve artifact finalization
            self.prefetched_after_deadline_count = 0
            self.deadline_prefetch_count_complete = False
            self.success = False
            self.termination_reason = "error"
            self.failure_stage = "shutdown"
            message = f"Unable to observe deadline accounting: {error}"
            self.error_message = self.error_message or message
            log("error", message)


def create_message_callback(
    *,
    quiet: bool,
    chat: Chat,
    max_seen_message_ids: int = DEFAULT_MAX_SEEN_MESSAGE_IDS,
    compact_console: bool = False,
) -> Callable[[dict[str, Any]], None]:
    """Render stdout after file dispatch; optional compaction affects no files."""
    if quiet:
        return lambda _: None

    deduplicator = _FormattedMessageDeduplicator(max_seen_message_ids)
    console_states = _ConsoleStateDeduplicator() if compact_console else None
    state_getter = getattr(getattr(chat, "site", None), "get_console_state", None)

    def deduplicating_callback(message: dict[str, Any]) -> None:
        if deduplicator.should_emit(message):
            if (
                console_states is not None
                and callable(state_getter)
                and not console_states.should_emit(state_getter(message))
            ):
                return
            chat.print_formatted(message)

    return deduplicating_callback


def _log_run_summary(
    chat: Chat | None,
    message_count: int,
    message_type_counts: dict[str, int],
    result: RunResult | None = None,
) -> None:
    """Log status and final message/writer counts, including failed runs."""
    output_dispatcher = getattr(chat, "_output_dispatcher", None)
    writer_summaries = getattr(output_dispatcher, "writer_summaries", [])
    summary = sanitize_for_log(
        {
            "success": getattr(result, "success", True),
            "termination_reason": getattr(result, "termination_reason", "completed"),
            "parity_status": getattr(result, "parity_status", "not_requested"),
            "provider_inspection": getattr(result, "provider_inspection", None),
            "failure_stage": getattr(result, "failure_stage", None),
            "elapsed_seconds": getattr(result, "elapsed_seconds", 0.0),
            "message_count": message_count,
            "message_type_counts": message_type_counts,
            "formatted_duplicates_suppressed": getattr(
                output_dispatcher, "formatted_duplicates_suppressed", 0
            ),
            "prefetched_after_deadline_count": getattr(
                result, "prefetched_after_deadline_count", 0
            ),
            "deadline_prefetch_count_complete": getattr(
                result, "deadline_prefetch_count_complete", True
            ),
            "provider_diagnostics": (
                result.provider_diagnostics
                if result is not None
                else getattr(chat, "diagnostics", {})
            ),
            "output_writers": writer_summaries,
        }
    )
    for writer_summary in writer_summaries:
        if (
            getattr(result, "success", True)
            and not writer_summary["file_created"]
            and writer_summary["records_written"] == 0
        ):
            file_name = sanitize_for_log(writer_summary["file_name"])
            try:
                exists = Path(writer_summary["file_name"]).exists()
            except OSError:
                # Optional reporting must not replace the capture result.
                exists = False
            message = (
                "No new records appended to existing output"
                if exists
                else (
                    "Lazy output file was not created because no records were retrieved"
                )
            )
            log("info", f"{message}: {file_name}")
    log("debug", f"Run summary: {summary}")


def _verify_capture_outputs(
    chat: Chat | None,
    run_config: RunConfig,
    result: RunResult,
    checkpoint: CaptureCheckpoint | None,
    *,
    checkpoint_bound: bool,
    verification_bound: bool,
    verify_after_error: bool = False,
) -> None:
    """Run provider inspection, parity verification, and checkpoint save."""
    try:
        if verification_bound and chat is not None:
            result.provider_inspection = inspect_provider_capture(
                chat,
                result,
                allow_existing=checkpoint is not None and checkpoint.loaded,
            )
        if (
            run_config.verify_output
            and verification_bound
            and (result.success or result.interrupted or verify_after_error)
            and chat is not None
        ):
            result.parity_status = "failed"
            verify_capture(
                chat,
                resets=(
                    checkpoint.reset_positions(result.message_count)
                    if checkpoint is not None
                    else ()
                ),
                previous_artifacts=checkpoint.artifacts
                if checkpoint is not None
                else None,
            )
            result.parity_status = "passed"
            if (
                result.success
                and result.provider_inspection is not None
                and result.provider_inspection["status"] != "ok"
            ):
                msg = "Provider capture inspection requires review."
                result.success = False
                result.error_message = msg
                result.failure_stage = "verification"
                log("error", msg)
        if checkpoint is not None and checkpoint_bound and chat is not None:
            checkpoint.save(chat, result.message_count)
    except (ChatDownloaderError, OSError, ValueError) as error:
        result.success = False
        if result.error_message is None:
            result.termination_reason = "error"
            result.failure_stage = "verification"
        result.error_message = result.error_message or str(error)
        result.failure_stage = result.failure_stage or "verification"
        log("error", str(error))


def _complete_run_record(
    chat: Chat | None,
    run_config: RunConfig,
    result: RunResult,
    manifest: RunManifest | None,
    evidence: CheckpointEvidence | None,
) -> None:
    """Finalize counts, completeness, manifest writing, and the summary log."""
    result.message_type_counts = dict(sorted(result.message_type_counts.items()))
    if (
        run_config.require_complete
        and result.success
        and not replay_complete(chat, result)
    ):
        result.success = False
        result.error_message = "Selected replay did not complete without record loss."
        result.failure_stage = "completion"
        log("error", result.error_message)
    try:
        if manifest is not None and manifest.valid:
            manifest.write(chat, result, evidence=evidence)
    except (ChatDownloaderError, OSError, ValueError) as error:
        result.success = False
        result.failure_stage = result.failure_stage or "manifest"
        message = f"Unable to write run manifest: {error}"
        if result.error_message is None:
            result.failure_stage = "manifest"
            if result.interrupted:
                result.termination_reason = "error"
            result.error_message = message
        log("error", message)
    _log_run_summary(chat, result.message_count, result.message_type_counts, result)


def execute_run(
    downloader_cls: type,
    *,
    propagate_interrupt: bool = False,
    **kwargs: Any,
) -> RunResult:
    """Execute a complete chat download session with error handling.

    Returns:
        RunResult: Structured execution summary.
    """
    init_params, chat_params, run_params = categorize_parameters(kwargs)
    run_config = RunConfig.from_kwargs(**run_params)

    with scoped_testing_mode(_select_testing_mode(run_config)):
        return _execute_run(
            downloader_cls,
            init_params,
            chat_params,
            run_config,
            propagate_interrupt=propagate_interrupt,
        )


def _execute_run(  # noqa: C901 — one capture error/finalization lifecycle
    downloader_cls: type,
    init_params: dict[str, object],
    chat_params: dict[str, object],
    run_config: RunConfig,
    *,
    propagate_interrupt: bool,
) -> RunResult:
    downloader = None
    result = RunResult()
    started = monotonic()
    chat = None
    primary_error = False
    checkpoint = None
    manifest = None
    manifest_evidence = None
    checkpoint_resources = ExitStack()
    checkpoint_bound = False
    verification_bound = False
    verify_after_error = False
    phase = "initialization"
    if run_config.verify_output:
        result.parity_status = "not_run"

    def handle_shutdown_interrupt() -> None:
        # Record the request before verification or manifest code snapshots the
        # outcome, without throwing through an owner that is still releasing.
        result.success = False
        result.interrupted = True
        if result.error_message is None:
            result.termination_reason = "interrupted"
            result.failure_stage = (
                phase if phase in {"verification", "manifest"} else "shutdown"
            )

    try:
        if run_config.run_manifest:
            manifest = RunManifest(
                run_config.run_manifest, run_config.resume, parameters=chat_params
            )
        if run_config.verify_output:
            validate_verification(chat_params, resume=bool(run_config.resume))
        if run_config.resume:
            with defer_interrupts():
                checkpoint_resources.enter_context(checkpoint_lock(run_config.resume))
            checkpoint = CaptureCheckpoint(run_config.resume, chat_params)
            if checkpoint.limit is not None:
                log(
                    "debug",
                    f"Resume checkpoint enforces max_messages={checkpoint.limit} "
                    "after overlap suppression.",
                )
        downloader = downloader_cls(**init_params)
        phase = "bootstrap"
        chat = downloader.get_chat(**chat_params)
        if manifest is not None:
            manifest.bind(chat)
        if run_config.require_complete:
            validate_complete_request(chat)
        if run_config.verify_output:
            bind_verification(chat)
            verification_bound = True
        if checkpoint is not None:
            checkpoint.bind(chat)
            checkpoint_bound = True
            # Cleanup can disallow a save without invalidating the bound prefix.
            manifest_evidence = checkpoint.manifest_evidence
        callback = create_message_callback(
            quiet=run_config.quiet,
            chat=chat,
            max_seen_message_ids=run_config.max_seen_message_ids,
            compact_console=run_config.compact_console,
        )

        phase = "capture"
        source = iter(chat)
        while True:
            with defer_interrupts():
                try:
                    message = (
                        checkpoint.advance(chat, result)
                        if checkpoint is not None
                        else next(source)
                    )
                except StopIteration:
                    break
                if checkpoint is None:
                    result.message_count += 1
                message_type = message.get("message_type")
                counter_key = (
                    message_type if isinstance(message_type, str) else "<missing>"
                )
                result.message_type_counts[counter_key] = (
                    result.message_type_counts.get(counter_key, 0) + 1
                )
            callback(message)

        result.success = True
        result.termination_reason = str(
            getattr(chat, "diagnostics", {}).get("termination_reason", "completed")
        )
        log("info", "Finished retrieving chat messages.")

    except (
        ChatDownloaderError,
        RequestException,
        TestingException,
        OSError,
        ValueError,
    ) as e:
        primary_error = True
        verify_after_error = isinstance(e, BrokenPipeError) and phase == "capture"
        result.failure_stage = phase
        result.error_message = _classify_run_error(e)
        log("error", result.error_message)
    except Exception as error:  # noqa: BLE001 — preserve manifest and checkpoint on unexpected failures
        primary_error = True
        result.failure_stage = phase
        result.error_message = _classify_run_error(error)
        log("error", result.error_message)
    except KeyboardInterrupt:
        primary_error = True
        result.interrupted = True
        result.termination_reason = "interrupted"
        result.error_message = "Keyboard Interrupt"
        result.failure_stage = phase
        if propagate_interrupt:
            raise
        log("info", "Capture interrupted by user; outputs finalized on shutdown.")

    finally:
        with (
            defer_interrupts(on_interrupt=handle_shutdown_interrupt),
            checkpoint_resources,
        ):
            phase = "shutdown"
            try:
                suppressed_close_error = _finalize_run(
                    chat, downloader, primary_error=primary_error
                )
                if suppressed_close_error is not None:
                    checkpoint_bound = False
                    verification_bound = False
                    if not primary_error:
                        primary_error = True
                        result.success = False
                        result.termination_reason = "error"
                        result.failure_stage = "shutdown"
                        result.error_message = _classify_run_error(
                            suppressed_close_error
                        )
                        log("error", result.error_message)
            except Exception as error:  # noqa: BLE001 — record cleanup failures
                primary_error = True
                result.success = False
                result.termination_reason = "error"
                result.failure_stage = "shutdown"
                result.error_message = _classify_run_error(error)
                log("error", result.error_message)
                checkpoint_bound = False
                verification_bound = False
            # A worker may finish after the bounded join. Observe finality first
            # so a final prefetch count cannot include a later, uncounted emission.
            result.observe_shutdown(chat)
            result.observe_provider(chat, downloader)
            result.elapsed_seconds = monotonic() - started
            phase = "verification"
            _verify_capture_outputs(
                chat,
                run_config,
                result,
                checkpoint,
                checkpoint_bound=checkpoint_bound,
                verification_bound=verification_bound,
                verify_after_error=verify_after_error,
            )

            phase = "manifest"
            _complete_run_record(chat, run_config, result, manifest, manifest_evidence)

    if result.interrupted:
        result.error_message = result.error_message or "Keyboard Interrupt"
        if propagate_interrupt:
            raise KeyboardInterrupt

    return result
