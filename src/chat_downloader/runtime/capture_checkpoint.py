# SPDX-License-Identifier: MIT

"""Validated shutdown checkpoints for append-only replay captures."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeGuard, cast

from chat_downloader.errors import ChatDownloaderError
from chat_downloader.formatting import format as format_module
from chat_downloader.metadata import __version__
from chat_downloader.models import ChatRequest
from chat_downloader.output._artifact_hash import _ArtifactContentError
from chat_downloader.utils._source_close import _SourceClose
from chat_downloader.utils.atomic_files import sync_directory
from chat_downloader.utils.filename_utils import output_path_identity

from .capture_manifest import (
    has_record_loss,
    is_completed_replay,
)
from .capture_replay_order import ordered_initial_preroll
from .capture_verification import _artifact_signature, _capture_bytes, _open_artifact
from .chat_pipeline import _configure_timeouts

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from chat_downloader.output._artifact_hash import _ArtifactBytes
    from chat_downloader.output.targets import _OutputArtifact
    from chat_downloader.sites.models import Chat
    from chat_downloader.utils.json_types import JSONDict

    from .capture_verification import _ArtifactSignature

_BOUNDARY_LIMIT = 10_000
# Allow substantial reset history beyond the roughly 1 MiB event boundary.
_CHECKPOINT_SIZE_LIMIT = 16 * 1024 * 1024


class _ReplayOrderError(ValueError):
    """Replay offsets moved backwards; the checkpoint must not advance."""


def _formatted_keys(value: object, total: int) -> list[str] | None:
    """Validate a saved FIFO cache, or recognize a legacy checkpoint."""
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or len(value) > total
        or any(
            not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{64}", key) is None
            for key in value
        )
        or len(set(value)) != len(value)
    ):
        msg = "Invalid checkpoint formatted output cache."
        raise ValueError(msg)
    return value


def _event_identity(item: JSONDict) -> str:
    """Identify a provider event without mutable presentation/enrichment fields."""
    identity = [item.get(key) for key in ("message_id", "message_type", "action_type")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


class _RecordCounter(Protocol):
    """Accepted-record count participating in checkpointed emission."""

    message_count: int


def _valid_offset(value: object) -> TypeGuard[int | float]:
    return (type(value) is int or type(value) is float) and math.isfinite(value)


def _file_state(
    path: Path,
    expected: tuple[int, int] | None = None,
    *,
    contents: _ArtifactBytes | None = None,
) -> _ArtifactSignature | None:
    """Read a regular artifact without following a substituted pathname."""
    try:
        return _artifact_signature(path, expected, contents=contents)
    except FileNotFoundError:
        return None


def _file_signature(path: Path) -> str | None:
    """Hash a regular artifact, distinguishing lazy absence from bad inputs."""
    state = _file_state(path)
    return state[1] if state is not None else None


def _verified_file_state(
    path: Path,
    artifact: _OutputArtifact,
    previous: _ArtifactSignature | None,
) -> _ArtifactSignature | None:
    """Require the opened artifact, or the unchanged verified resumed prefix."""
    writer_identity = artifact.identity
    expected = writer_identity or (previous[0] if previous else None)
    try:
        current = _file_state(
            path, expected, contents=_capture_bytes(artifact, previous)
        )
    except _ArtifactContentError as error:
        msg = "Capture files changed after checkpoint verification."
        raise ValueError(msg) from error
    if (
        (writer_identity is not None and current is None)
        or (writer_identity is None and current != previous)
        or (previous is not None and current is not None and current[0] != previous[0])
    ):
        msg = "Capture files changed after checkpoint verification."
        raise ValueError(msg)
    return current


def _output_directories(path: Path) -> Generator[Path, None, None]:
    """Yield directories to sync if a lazy writer creates its capture here."""
    for directory in path.parents:
        yield directory
        if directory.is_dir():
            break


def _builtin_format_signature() -> str:
    """Hash the format definitions actually loaded by the text formatter."""
    try:
        return hashlib.sha256(
            format_module.BUILTIN_FORMAT_FILE.read_bytes()
        ).hexdigest()
    except OSError as error:
        msg = f"Unable to read built-in formats for checkpoint identity: {error}"
        raise ValueError(msg) from error


def _atomic_json(
    path: Path, data: Mapping[str, object], expected: tuple[int, int] | None = None
) -> None:
    """Commit a checkpoint only after its capture writers have closed."""
    descriptor, temporary = tempfile.mkstemp(prefix=".capture-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=True, allow_nan=False)
            stream.write("\n")
            if stream.tell() > _CHECKPOINT_SIZE_LIMIT:
                msg = "Resume checkpoint exceeds the size limit."
                raise ValueError(msg)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is None:
            os.link(temporary, path)
            Path(temporary).unlink()
        else:
            with _open_artifact(path, expected):
                pass
            Path(temporary).replace(path)
        sync_directory(path.parent)
    finally:
        if Path(temporary).exists():
            Path(temporary).unlink()


@contextmanager
def checkpoint_lock(name: str) -> Generator[None, None, None]:
    """Exclude concurrent writers; stale locks require explicit operator recovery."""
    lock = Path(name + ".lock")
    if not lock.parent.is_dir():
        msg = f"Resume checkpoint parent directory must already exist: {lock.parent}"
        raise ValueError(msg)
    descriptor = None
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        yield
    finally:
        if descriptor is not None:
            lock.unlink()


class _CheckpointSource:
    """Retain source cleanup and deadline accounting around overlap filtering."""

    def __init__(
        self, source: object, remaining: Generator[JSONDict, None, None]
    ) -> None:
        self.source, self.remaining = source, remaining
        self._source_close = _SourceClose()

    def __iter__(self) -> _CheckpointSource:
        return self

    def __next__(self) -> JSONDict:
        return next(self.remaining)

    def close(self) -> None:
        if self._source_close.started:
            return
        self.remaining.close()
        self._close_source()

    def request_stop(self) -> None:
        """Preserve cooperative cancellation for a timer wrapping this filter."""
        request_stop = getattr(self.source, "request_stop", None)
        if callable(request_stop):
            request_stop()

    def _close_source(self) -> None:
        self._source_close.close(lambda: self.source)

    def deadline_prefetch_summary(self) -> tuple[int, bool]:
        summary = getattr(self.source, "deadline_prefetch_summary", None)
        return cast("tuple[int, bool]", summary()) if callable(summary) else (0, True)


class CaptureCheckpoint:
    """Own request identity, overlap suppression, and verified output state.

    Checkpoints advance on normal or interrupted shutdown, after writer fsync.
    A crash after an earlier checkpoint leaves a detectable artifact mismatch;
    resumption never truncates or guesses how to repair those artifacts.
    """

    def __init__(self, name: str, parameters: dict[str, Any]) -> None:
        """Validate checkpoint identity before any output can be opened."""
        self.path = Path(name).absolute()
        request = ChatRequest.from_kwargs(strict=True, **parameters)
        outputs = request.output
        names = outputs if isinstance(outputs, list) else [outputs] if outputs else []
        if not names or any("{" in name or "}" in name for name in names):
            msg = "Resume requires explicit output paths without placeholders."
            raise ValueError(msg)
        unique: dict[tuple[object, ...], Path] = {}
        for name in names:
            path = Path(name).absolute()
            unique.setdefault((output_path_identity(path), path.suffix.lower()), path)
        self.outputs = list(unique.values())
        self._output_directories = {
            path: tuple(_output_directories(path)) for path in self.outputs
        }
        identities = [output_path_identity(path) for path in [self.path, *self.outputs]]
        if len(set(identities)) != len(identities):
            msg = "Checkpoint and output paths must be distinct."
            raise ValueError(msg)
        if len({path.suffix.lower() for path in self.outputs}) != len(self.outputs):
            msg = "Resume accepts at most one JSONL and one TXT output."
            raise ValueError(msg)
        # Immutable request semantics are hashed; credentials never enter state.
        identity = request.as_dict()
        for key in (
            "max_messages",
            "timeout",
            "inactivity_timeout",
            "overwrite",
            "max_attempts",
            "retry_timeout",
            "interruptible_retry",
        ):
            identity.pop(key, None)
        identity["output"] = [str(path) for path in self.outputs]
        identity["format_file"] = (
            _file_signature(Path(request.format_file)) if request.format_file else None
        )
        identity["program_version"] = __version__
        identity["builtin_formats"] = _builtin_format_signature()
        self.fingerprint = hashlib.sha256(
            json.dumps(identity, default=str, sort_keys=True).encode()
        ).hexdigest()
        self.offset: float | None = None
        self.events: Counter[str] = Counter()
        self.total = 0
        self.resets: list[int] = []
        self.formatted_keys: list[str] | None = []
        self.chat_id: str | None = None
        self.completed = False
        self.loaded = False
        self.ordering_failed = False
        self._ordering_reported = False
        self._checkpoint_identity: tuple[int, int] | None = None
        self.record_loss = False
        self.limit = request.max_messages
        # Deadlines wrap the checkpoint limit, as they wrap the ordinary limit,
        # so a timed worker cannot read records past it.
        self._timeouts = (request.timeout, request.inactivity_timeout)
        self._source_exhausted = False
        self._prior_offset: float | None = None
        self._prior_events: Counter[str] = Counter()
        initial_files = [_file_state(path) for path in self.outputs]
        self.artifacts = {
            path: state
            for path, state in zip(self.outputs, initial_files, strict=True)
            if state is not None
        }
        self._initial_signatures = [
            state[1] if state is not None else None for state in initial_files
        ]
        self._load()
        if not self.loaded and any(
            value is not None for value in self._initial_signatures
        ):
            msg = "A new checkpoint requires absent output files."
            raise ValueError(msg)
        self._prior_offset, self._prior_events = self.offset, self.events.copy()
        parameters["overwrite"] = False
        parameters["max_messages"] = None  # Count after overlap suppression.
        parameters["timeout"] = parameters["inactivity_timeout"] = None
        resume_offset = cast("float | None", self.offset)
        if resume_offset is not None:
            parameters["start_time"] = math.floor(resume_offset) - 1

    def _load(self) -> None:
        try:
            with _open_artifact(self.path) as (source, opened):
                if opened.st_size > _CHECKPOINT_SIZE_LIMIT:
                    msg = "Resume checkpoint exceeds the size limit."
                    raise ValueError(msg)
                payload = source.read(_CHECKPOINT_SIZE_LIMIT + 1)
        except FileNotFoundError:
            return
        if len(payload) > _CHECKPOINT_SIZE_LIMIT:
            msg = "Resume checkpoint exceeds the size limit."
            raise ValueError(msg)
        state = json.loads(payload.decode("utf-8"))
        if (
            not isinstance(state, dict)
            or state.get("version") != 2
            or state.get("request") != self.fingerprint
        ):
            msg = (
                "Checkpoint does not match this schema, replay request, "
                "program version, or built-in formats."
            )
            raise ValueError(msg)
        if state.get("artifacts") != self._initial_signatures:
            msg = "Capture files changed since the checkpoint; refusing to append."
            raise ValueError(msg)
        self.record_loss = state.get("record_loss", False)
        offset, events, total = (
            state.get("offset"),
            state.get("events"),
            state.get("total"),
        )
        if (
            (offset is not None and not _valid_offset(offset))
            or type(self.record_loss) is not bool
            or not isinstance(events, dict)
            or len(events) > _BOUNDARY_LIMIT
            or any(type(count) is not int or count < 1 for count in events.values())
            or type(total) is not int
            or total < 0
            or bool(events) != (offset is not None)
            or bool(total) != bool(events)
            or sum(events.values()) > total
            or any(re.fullmatch(r"[0-9a-f]{64}", key) is None for key in events)
        ):
            msg = "Invalid checkpoint boundary."
            raise ValueError(msg)
        self.offset, self.events, self.total = offset, Counter(events), total
        self.formatted_keys = _formatted_keys(state.get("formatted_keys"), total)
        self.chat_id = state.get("chat_id")
        self.resets = state.get("resets", [])
        if (
            not isinstance(self.chat_id, str)
            or not isinstance(self.resets, list)
            or any(
                type(item) is not int or item < 1 or item > total
                for item in self.resets
            )
            or sorted(set(self.resets)) != self.resets
        ):
            msg = "Invalid checkpoint identity or output boundaries."
            raise ValueError(msg)
        self._checkpoint_identity = (opened.st_dev, opened.st_ino)
        self.loaded = True

    def bind(self, chat: Chat) -> None:  # noqa: C901 — replay boundary validation and source lifecycle
        """Validate metadata and filter already committed overlap before output."""
        if not is_completed_replay(chat) or not chat.id or chat.chat is None:
            msg = "Resume requires a completed replay with stable identity."
            raise ValueError(msg)
        if self.chat_id is not None and chat.id != self.chat_id:
            msg = "Checkpoint video identity changed."
            raise ValueError(msg)
        self.chat_id = chat.id
        chat.diagnostics["checkpoint_overlap_suppressed"] = 0
        chat.diagnostics["prior_message_count"] = self.total
        chat.diagnostics["prior_record_loss"] = self.record_loss
        dispatcher = chat._output_dispatcher
        if dispatcher is not None:
            dispatcher.prepare_checkpoint(
                self.outputs,
                existing=self.artifacts,
                formatted_keys=self.formatted_keys,
            )
        source = chat.chat

        def remaining() -> Generator[JSONDict, None, None]:
            emitted = 0
            last_offset: int | float | None = None
            overlap = self._prior_events.copy()
            try:
                for item in ordered_initial_preroll(source, _BOUNDARY_LIMIT):
                    # Provider-generated end markers carry no replay position
                    # and do not represent an archival chat record.
                    if (
                        item.get("message_type") == "chat_ended"
                        and item.get("action_type") == "chat_ended"
                        and "message_id" not in item
                        and "time_in_seconds" not in item
                    ):
                        continue
                    offset, message_id = (
                        item.get("time_in_seconds"),
                        item.get("message_id"),
                    )
                    if (
                        not _valid_offset(offset)
                        or not isinstance(message_id, str)
                        or not message_id
                    ):
                        msg = "Resume requires message IDs and finite replay offsets."
                        raise ValueError(msg)
                    if last_offset is not None and offset < last_offset:
                        self.ordering_failed = True
                        msg = "Replay offsets moved backwards; checkpoint not advanced."
                        raise _ReplayOrderError(msg)
                    identity = _event_identity(item)
                    if self._prior_offset is not None and (
                        offset < self._prior_offset
                        or (offset == self._prior_offset and overlap[identity] > 0)
                    ):
                        if offset == self._prior_offset:
                            last_offset = offset
                            overlap[identity] -= 1
                        chat.diagnostics["checkpoint_overlap_suppressed"] = (
                            cast(
                                "int", chat.diagnostics["checkpoint_overlap_suppressed"]
                            )
                            + 1
                        )
                        continue
                    if (
                        offset == self.offset
                        and identity not in self.events
                        and len(self.events) >= _BOUNDARY_LIMIT
                    ):
                        msg = "Checkpoint timestamp has too many message IDs."
                        raise ValueError(msg)
                    last_offset = offset
                    yield item
                    emitted += 1
                    if self.limit is not None and emitted >= self.limit:
                        chat.diagnostics["termination_reason"] = "message_limit"
                        return
                # A timed worker reaches this point before the consumer takes
                # the last record; advance() finalizes completion.
                self._source_exhausted = True
            finally:
                checkpoint_source._close_source()

        checkpoint_source = _CheckpointSource(source, remaining())
        chat.chat = checkpoint_source
        _configure_timeouts(chat, *self._timeouts)

    def _observe(self, offset: float, identity: str) -> None:
        """Advance state only after all attached writers accepted a record."""
        if offset != self.offset:
            self.offset, self.events = offset, Counter()
        self.events[identity] += 1

    def advance(self, chat: Chat, counter: _RecordCounter) -> JSONDict:
        """Consume one fully emitted record or restore its pre-emission state."""
        dispatcher = chat._output_dispatcher
        if dispatcher is None:
            msg = "Resume requires attached output writers."
            raise ChatDownloaderError(msg)
        with dispatcher.record_transaction():
            try:
                item = next(chat, None)
                if item is not None:
                    self._accept(item, counter)
            except _ReplayOrderError:
                self._ordering_reported = True
                raise
            except StopIteration as error:
                msg = "Unexpected StopIteration during checkpoint accounting."
                raise ChatDownloaderError(msg) from error
        # Exhaustion leaves the transaction normally, without file rollback.
        if item is None:
            self._finish_source(chat)
            raise StopIteration
        return item

    def _accept(self, item: JSONDict, counter: _RecordCounter) -> None:
        """Advance replay position and count together or restore both."""
        item_offset = float(cast("float", item["time_in_seconds"]))
        event = _event_identity(item)
        offset, events = self.offset, self.events
        previous_count = events[event]
        count = counter.message_count
        try:
            self._observe(item_offset, event)
            counter.message_count += 1
        except BaseException:
            if item_offset == offset:
                if previous_count:
                    events[event] = previous_count
                else:
                    events.pop(event, None)
            self.offset, self.events = offset, events
            counter.message_count = count
            raise

    def _finish_source(self, chat: Chat) -> None:
        """Mark completion only when the consumer observes source exhaustion."""
        self.completed = (
            self._source_exhausted
            and chat.diagnostics.get("termination_reason", "completed") == "completed"
        )

    def reset_positions(self, count: int) -> tuple[int, ...]:
        """Retain legacy rendering resets for audits of existing output."""
        return (
            (*self.resets, self.total + 1)
            if count and self.total and self.formatted_keys is None
            else tuple(self.resets)
        )

    def save(self, chat: Chat, count: int) -> None:
        """Keep partial-writer failures from becoming valid resume points."""
        if self.ordering_failed:
            if self._ordering_reported:
                return
            # A timed worker can find this on a prefetched record that a
            # deadline then excludes, so report it rather than skip silently.
            msg = "Replay offsets moved backwards; checkpoint not advanced."
            raise _ReplayOrderError(msg)
        dispatcher = chat._output_dispatcher
        if dispatcher is None:
            msg = "Checkpoint not saved: output records disagree."
            raise ChatDownloaderError(msg)
        outputs, seen_keys = dispatcher.checkpoint_writes(count)
        artifacts = {}
        for path, artifact in outputs.items():
            state = _verified_file_state(path, artifact, self.artifacts.get(path))
            if state is not None:
                artifacts[path] = state
        checkpoint_identity = output_path_identity(self.path)
        if any(
            checkpoint_identity == ("inode", *state[0]) for state in artifacts.values()
        ):
            msg = "Checkpoint and output paths must be distinct."
            raise ValueError(msg)
        directories = {
            directory
            for path in artifacts.keys() - self.artifacts.keys()
            for directory in self._output_directories[path]
        }
        for directory in sorted(directories, key=lambda path: (-len(path.parts), path)):
            sync_directory(directory)
        resets = list(self.reset_positions(count))
        total = self.total + count
        formatted_keys = seen_keys if count or self.formatted_keys is not None else None
        record_loss = has_record_loss(chat.diagnostics)
        _atomic_json(
            self.path,
            {
                "version": 2,
                "request": self.fingerprint,
                "chat_id": self.chat_id,
                "offset": self.offset,
                "events": dict(sorted(self.events.items())),
                "total": total,
                "resets": resets,
                "formatted_keys": formatted_keys,
                "completed": self.completed and not record_loss,
                "record_loss": record_loss,
                "artifacts": [
                    artifacts[path][1] if path in artifacts else None
                    for path in self.outputs
                ],
            },
            self._checkpoint_identity,
        )
        self.total, self.resets, self.artifacts = total, resets, artifacts
        self.formatted_keys = formatted_keys
