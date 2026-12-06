# SPDX-License-Identifier: MIT

"""Writer setup, item dispatch, and shutdown for a Chat's outputs."""

from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from chat_downloader._shared_defaults import DEFAULT_MAX_SEEN_MESSAGE_IDS
from chat_downloader.debugging import log
from chat_downloader.errors import ChatDownloaderError
from chat_downloader.output.continuous_write import ContinuousWriter
from chat_downloader.output.targets import (
    ChatOutputWriter,
    _OutputArtifact,
    _OutputTargets,
)
from chat_downloader.output.writers import (
    JsonLinesContinuousWriter,
    TextContinuousWriter,
)

from ._message_dedup import _FormattedMessageDeduplicator

if TYPE_CHECKING:
    from collections.abc import Collection, Generator

    from chat_downloader.output.targets import _OutputPathCheck, _WriterSummary
    from chat_downloader.output.writers import ContinuousFileWriter
    from chat_downloader.sites.models import Chat
    from chat_downloader.utils.json_types import JSONDict


class _ChatHost(Protocol):
    """Narrow interface the dispatcher requires from its Chat host."""

    title: str | None
    id: str | None
    _metadata_pending: bool

    def format(self, item: dict[str, Any]) -> str:
        """Render one chat item with the currently configured formatter."""
        ...  # pragma: no cover — structural typing declaration


class _ChatOutputDispatcher:
    """Initialize writers, dispatch records, track writes, and close outputs.

    Formatted writers share the paid-message deduplication decision and rendered
    text for each record. Raw writers receive the original item.
    """

    def __init__(
        self,
        chat: _ChatHost,
        max_seen_message_ids: int = DEFAULT_MAX_SEEN_MESSAGE_IDS,
    ) -> None:
        self._chat = chat
        self._targets = _OutputTargets()
        self.writers = self._targets.writers
        self._initialised_writer_ids: set[int] = set()
        self._records_written_by_writer: dict[int, int] = {}
        self._record_snapshots: tuple[dict[int, tuple[int, int]], ExitStack] | None = (
            None
        )
        self._checkpoint_paths: set[Path] = set()
        self._accepted_digests: dict[int, str] = {}
        self._formatted_duplicates_suppressed = 0
        self._write_error_count: int = 0
        self._record_recovery_failed = False
        self.closed = False
        self._formatted_deduplicator = _FormattedMessageDeduplicator(
            max_seen_message_ids,
        )

    def _initialise_writers(self, item: JSONDict) -> tuple[str | None, bool | None]:
        """Prepare outputs and render the initial record before activation."""
        formatted: str | None = None
        emit_formatted: bool | None = None
        self._targets.resolve(title=self._chat.title, video_id=self._chat.id)
        pending = [
            writer
            for writer in self.writers
            if id(writer) not in self._initialised_writer_ids
        ]
        try:
            for writer in pending:
                if isinstance(writer, ContinuousWriter):
                    writer._prepare_output()
            concrete_writers = self._transfer_writers(pending)
            if self._has_pending_formatted_output(concrete_writers):
                emit_formatted = self._formatted_deduplicator.should_emit(item)
                if emit_formatted:
                    formatted = self._chat.format(item)
            self._activate_outputs(concrete_writers, item)
            self._initialised_writer_ids.update(map(id, pending))
        except BaseException:
            self.close()
            raise
        finally:
            for writer in pending:
                if isinstance(writer, ContinuousWriter):
                    writer._defer_initialization = False
        return formatted, emit_formatted

    @staticmethod
    def _activate_outputs(writers: list[ContinuousFileWriter], item: JSONDict) -> None:
        """Validate the initial record for every output before any file changes."""
        for writer in writers:
            if isinstance(writer, JsonLinesContinuousWriter):
                writer._stage_first_record(item)
        for writer in writers:
            writer._initialize_file()
        for writer in writers:
            writer._commit_reservation()

    def _has_pending_formatted_output(
        self, concrete_writers: list[ContinuousFileWriter]
    ) -> bool:
        """Pre-render when a built-in group will activate a formatted output."""
        return any(
            isinstance(concrete, TextContinuousWriter) for concrete in concrete_writers
        ) and all(isinstance(writer, ContinuousWriter) for writer in self.writers)

    def _transfer_writers(
        self, pending: list[ChatOutputWriter]
    ) -> list[ContinuousFileWriter]:
        """Transfer and validate all streams before any destructive setup."""
        for writer in pending:
            if not writer.is_initialised():
                log("debug", f"Writing to file: {writer.file_name}")
                if isinstance(writer, ContinuousWriter):
                    writer._defer_initialization = True
                writer.initialize()
        concrete_writers = []
        for writer in pending:
            if isinstance(writer, ContinuousWriter) and writer.writer is not None:
                concrete = writer.writer
                if concrete._prepared_file is not None:
                    concrete._prepared_file.validate(concrete._pending_file)
                    concrete_writers.append(concrete)
        return concrete_writers

    def output_artifacts(self) -> list[_OutputArtifact]:
        """Observe selected outputs without opening files or freezing metadata."""
        return [
            _OutputArtifact(
                Path(name),
                self._writer_summary(writer),
                writer._file_identity if isinstance(writer, ContinuousWriter) else None,
                writer._accepted_bytes(self._accepted_digests.get(id(writer)))
                if isinstance(writer, ContinuousWriter)
                else None,
            )
            for writer, name in self._targets.named_writers(
                title=self._chat.title, video_id=self._chat.id
            )
        ]

    def add_output_path_check(
        self, check: _OutputPathCheck, *, allow_partial: bool = False
    ) -> None:
        """Bind a run-level constraint to this chat's output selection."""
        self._targets.add_path_check(
            check,
            title=self._chat.title,
            video_id=self._chat.id,
            metadata_pending=self._chat._metadata_pending,
            allow_partial=allow_partial,
        )

    def prepare_checkpoint(
        self,
        paths: Collection[Path],
        *,
        existing: Collection[Path],
        formatted_keys: list[str] | None,
    ) -> None:
        """Match paths to writers and protect checkpoint output reservations."""
        targets = [
            (Path(name).absolute(), writer)
            for writer, name in self._targets.named_writers(
                title=self._chat.title, video_id=self._chat.id
            )
        ]
        if len(targets) != len(paths) or {path for path, _ in targets} != set(paths):
            msg = "Resume output paths do not match the checkpoint request."
            raise ValueError(msg)
        if formatted_keys:
            self._formatted_deduplicator.restore(formatted_keys)
        for path, writer in targets:
            if isinstance(writer, ContinuousWriter):
                writer._require_new_file = path not in existing
        self._checkpoint_paths = set(paths)

    def attach_writer(self, writer: ChatOutputWriter) -> None:
        """Attach a writer to the chat, ignoring repeated object attachment."""
        writer_id = id(writer)
        if not self._targets.attach(writer):
            return
        self._records_written_by_writer[writer_id] = 0

    def emit(self, item: dict[str, Any]) -> None:
        """Write a chat item to all configured outputs."""
        if not self.writers:
            return

        formatted_item, emit_formatted = self._initialise_writers(item)
        if self._record_snapshots is not None:
            self._snapshot_records(*self._record_snapshots)
            self._write_item(item, formatted_item, emit_formatted=emit_formatted)
        elif len(self.writers) > 1 and all(
            isinstance(writer, ContinuousWriter) for writer in self.writers
        ):
            with self.record_transaction():
                try:
                    self._write_item(
                        item, formatted_item, emit_formatted=emit_formatted
                    )
                except BaseException:
                    # Closing can flush buffered bytes. Finish it before
                    # restoring the prefixes through the duplicated descriptors.
                    with suppress(Exception):
                        self.close()
                    raise
        else:
            self._write_item(item, formatted_item, emit_formatted=emit_formatted)

    def _write_item(
        self,
        item: JSONDict,
        formatted_item: str | None,
        *,
        emit_formatted: bool | None,
    ) -> None:
        """Dispatch one item after output activation."""
        if emit_formatted is False:
            self._formatted_duplicates_suppressed += 1
        for writer in self.writers:
            if writer.output_mode == "formatted":
                if emit_formatted is None:
                    emit_formatted = self._formatted_deduplicator.should_emit(item)
                    if not emit_formatted:
                        self._formatted_duplicates_suppressed += 1
                if not emit_formatted:
                    continue
                if formatted_item is None:
                    formatted_item = self._chat.format(item)
                writer.write(formatted_item, flush=True)
            else:
                writer.write(item, flush=True)
            self._records_written_by_writer[id(writer)] += 1
        # Snapshot only after every writer has accepted the record.
        self._accepted_digests = {
            id(writer): writer.writer._write_digest.hexdigest()
            for writer in self.writers
            if isinstance(writer, ContinuousWriter) and writer.writer is not None
        }

    def _snapshot_records(
        self, snapshots: dict[int, tuple[int, int]], locks: ExitStack
    ) -> None:
        """Hold independent descriptors so shutdown cannot redirect rollback."""
        for writer in self.writers:
            if id(writer) in snapshots:
                continue
            if not isinstance(writer, ContinuousWriter):
                msg = "Checkpoint rollback requires descriptor-backed output writers."
                raise TypeError(msg)
            concrete = writer.writer
            stream = concrete.file if concrete is not None else None
            if concrete is not None and stream is not None:
                if concrete._write_lock is not None:
                    locks.enter_context(concrete._write_lock.hold())
                size = os.fstat(stream.fileno()).st_size
                snapshots[id(writer)] = (os.dup(stream.fileno()), size)

    @contextmanager
    def record_transaction(self) -> Generator[None, None, None]:
        """Restore descriptor-pinned prefixes and evidence after a torn emission."""
        snapshots: dict[int, tuple[int, int]] = {}
        locks = ExitStack()
        self._record_snapshots = snapshots, locks
        counts = dict(self._records_written_by_writer)
        duplicates = self._formatted_duplicates_suppressed
        digests = self._accepted_digests
        try:
            self._snapshot_records(snapshots, locks)
            with self._formatted_deduplicator.record_transaction():
                yield
        except StopIteration:
            raise
        except BaseException:
            try:
                for descriptor, previous_size in snapshots.values():
                    os.ftruncate(descriptor, previous_size)
                    os.fsync(descriptor)
            except BaseException:
                self._record_recovery_failed = True
                raise
            self._records_written_by_writer = counts
            self._formatted_duplicates_suppressed = duplicates
            self._accepted_digests = digests
            raise
        finally:
            for descriptor, _size in snapshots.values():
                with suppress(OSError):
                    os.close(descriptor)
            self._record_snapshots = None
            locks.close()

    def close(self) -> None:
        """Close every writer once, then propagate the first unexpected error."""
        if self.closed:
            return

        self.closed = True
        first_error: Exception | None = None
        for writer in self.writers:
            try:
                writer.close()
            except (OSError, RuntimeError) as error:
                self._write_error_count += 1
                log(
                    "warning",
                    "Suppressed close() error while finalizing output writer "
                    f"for {self._chat.title!r}: {error}",
                )
            except Exception as error:  # noqa: BLE001 - finish all owned cleanup
                self._write_error_count += 1
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error

    @property
    def write_error_count(self) -> int:
        """Return the number of writer close errors encountered."""
        return self._write_error_count

    @property
    def formatted_duplicates_suppressed(self) -> int:
        """Return provider items omitted from all formatted file outputs."""
        return self._formatted_duplicates_suppressed

    def checkpoint_writes(
        self, count: int
    ) -> tuple[dict[Path, _OutputArtifact], list[str]]:
        """Return writer evidence for the checkpoint's accepted records."""
        formatted_count = count - self._formatted_duplicates_suppressed
        if (
            self._write_error_count
            or self._record_recovery_failed
            or any(
                self._records_written_by_writer[id(writer)]
                != (formatted_count if writer.output_mode == "formatted" else count)
                for writer in self.writers
            )
        ):
            msg = "Checkpoint not saved: output records disagree."
            raise ChatDownloaderError(msg)
        outputs = self.output_artifacts()
        by_path = {artifact.path.absolute(): artifact for artifact in outputs}
        if len(outputs) != len(by_path) or by_path.keys() != self._checkpoint_paths:
            msg = "Resume output paths changed during capture."
            raise ValueError(msg)
        return by_path, self._formatted_deduplicator.seen_keys

    def _writer_summary(self, writer: ChatOutputWriter) -> _WriterSummary:
        return {
            "file_name": self._targets.name(writer),
            "file_created": writer.is_initialised()
            and (
                not isinstance(writer, ContinuousWriter)
                or writer._file_identity is not None
            ),
            "records_written": self._records_written_by_writer[id(writer)],
        }

    @property
    def writer_summaries(self) -> list[_WriterSummary]:
        """Return successful record counts for attached output writers."""
        return [self._writer_summary(writer) for writer in self.writers]


def configure_outputs(
    chat: Chat,
    outputs: str | list[str] | None,
    *,
    overwrite: bool,
    sort_keys: bool,
) -> None:
    """Attach a provisionally selected lazy group without changing existing writers."""
    if not outputs:
        return
    targets = _OutputTargets()
    for name in outputs if isinstance(outputs, list) else [outputs]:
        targets.attach(
            ContinuousWriter(
                name, overwrite=overwrite, sort_keys=sort_keys, lazy_initialise=True
            )
        )
    targets.resolve(
        title=chat.title,
        video_id=chat.id,
        provisional=True,
        metadata_pending=chat._metadata_pending,
    )
    for writer in targets.writers:
        chat.attach_writer(writer)
