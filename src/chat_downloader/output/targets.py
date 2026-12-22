# SPDX-License-Identifier: MIT

"""Output target selection, template provenance, and group activation."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from string import Formatter
from typing import TYPE_CHECKING, Any, Protocol, TypedDict

from chat_downloader.debugging import log
from chat_downloader.errors import InvalidParameter
from chat_downloader.output._secure_file import _check_output_path
from chat_downloader.output.continuous_write import (
    ContinuousWriter,
    _prepare_text,
    _reserve_files,
)
from chat_downloader.output.writers import (
    JsonLinesContinuousWriter,
    TextContinuousWriter,
    _activate_files,
)
from chat_downloader.utils.filename_utils import (
    output_path_identity,
    sanitize_filename_component,
    validate_output_template,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from chat_downloader.output._artifact_hash import _ArtifactBytes
    from chat_downloader.utils.json_types import JSONDict

    type _OutputPathCheck = Callable[[list[Path]], None]


class _WriterSummary(TypedDict):
    """Debug-facing creation state and record count for one output."""

    file_name: str
    file_created: bool
    records_written: int


@dataclass(frozen=True, slots=True)
class _OutputArtifact:
    """One selected path and the evidence from its own writer."""

    path: Path
    summary: _WriterSummary
    identity: tuple[int, int] | None
    accepted_bytes: _ArtifactBytes | None


@dataclass(frozen=True, slots=True)
class _PreparedText:
    """A shared decision to suppress a record or emit its rendered text."""

    emit: bool
    text: str = ""
    file_text: str | None = None

    def for_writer(self, writer: ChatOutputWriter) -> str:
        """Use prepared file text when available for ContinuousWriter instances.

        Other writers receive the original formatter result.
        """
        if self.file_text is not None and isinstance(writer, ContinuousWriter):
            return self.file_text
        return self.text


class ChatOutputWriter(Protocol):
    """Structural writer interface used by the chat output dispatcher."""

    @property
    def file_name(self) -> str | None:
        """Return the configured name, which may await lazy configuration."""
        ...  # pragma: no cover — structural typing declaration

    @file_name.setter
    def file_name(self, value: str) -> None:
        """Set the resolved output path before opening the writer."""
        ...  # pragma: no cover — structural typing declaration

    @property
    def output_mode(self) -> str:
        """After initialization, report 'formatted' for text or 'raw' for records."""
        ...  # pragma: no cover — structural typing declaration

    def is_initialised(self) -> bool:
        """Return True if the writer has been initialized."""
        ...  # pragma: no cover — structural typing declaration

    def initialize(self) -> None:
        """Initialize the writer, creating files and resources as needed."""
        ...  # pragma: no cover — structural typing declaration

    def write(self, item: dict[str, Any] | str, *, flush: bool = False) -> None:
        """Write a chat item to the output target."""
        ...  # pragma: no cover — structural typing declaration

    def close(self) -> None:
        """Close the writer and release any held resources."""
        ...  # pragma: no cover — structural typing declaration


def _expand_output_file_name(
    file_name: str,
    *,
    title: str | None,
    video_id: str | None,
) -> str:
    """Sanitize each title and ID and replace pairs of dots before formatting.

    The byte limit applies to each value. Literal template text does not
    go through the metadata sanitizer.
    """
    validate_output_template(file_name)
    try:
        safe_title = sanitize_filename_component(title).replace("..", "_")
        safe_id = sanitize_filename_component(video_id).replace("..", "_")
        path = file_name.format(title=safe_title, id=safe_id)
        os.fsencode(path)
    except UnicodeEncodeError as error:
        msg = f"Output path could not be encoded as {error.encoding}."
        raise InvalidParameter(msg) from error
    return path


def _select_writers(
    targets: list[tuple[ChatOutputWriter, str]],
    identities: dict[int, tuple[object, ...]],
    *,
    warn_on_duplicate: bool,
) -> list[tuple[ChatOutputWriter, str]]:
    """Reject format conflicts and keep the first and all initialized writers."""
    seen: dict[tuple[object, ...], str] = {}
    selected = []
    for writer, path in targets:
        identity = identities[id(writer)]
        suffix = path.rsplit(".", 1)[-1].lower()
        previous_suffix = seen.get(identity)
        if previous_suffix is None:
            seen[identity] = suffix
        elif previous_suffix != suffix:
            msg = "Different output formats require distinct files."
            raise ValueError(msg)
        keep = writer.is_initialised() or previous_suffix is None
        if previous_suffix is not None and warn_on_duplicate:
            action = "keeping initialized writer" if keep else "skipping"
            log("warning", f"Duplicate output path '{path}' — {action}.")
        if keep:
            selected.append((writer, path))
    return selected


def _unresolved_fields(
    title: str | None, video_id: str | None, *, metadata_pending: bool
) -> set[str]:
    return {
        field
        for field, value in (("title", title), ("id", video_id))
        if metadata_pending or value is None
    }


def _prepare_writers(pending: list[ChatOutputWriter]) -> bool:
    """Reserve all files first, then transfer them and report pending activation."""
    files = [
        writer
        for writer in pending
        if isinstance(writer, ContinuousWriter) and not writer.is_initialised()
    ]
    with _reserve_files(files):
        for writer in pending:
            if not writer.is_initialised():
                log("debug", f"Writing to file: {writer.file_name}")
                writer.initialize()
    return bool(files)


class _OutputMetadata(Protocol):
    """Current chat metadata for output path checks, observation and activation."""

    title: str | None
    id: str | None
    _metadata_pending: bool


class _OutputTargets:
    """Keep selected writers and their template state behind one interface."""

    def __init__(self, metadata: _OutputMetadata) -> None:
        self._metadata = metadata
        self.writers: list[ChatOutputWriter] = []
        self._attached: set[int] = set()
        self._pending: set[int] = set()
        self._resolved: set[int] = set()
        self._generated: set[int] = set()
        self._path_checks: list[_OutputPathCheck] = []

    def attach(self, writer: ChatOutputWriter) -> bool:
        """Retain each writer object once, including already opened writers."""
        if id(writer) in self._attached:
            return False
        self._attached.add(id(writer))
        self._pending.add(id(writer))
        self.writers.append(writer)
        return True

    @staticmethod
    def name(writer: ChatOutputWriter) -> str:
        """Require a configured name without assuming writer initialization."""
        if writer.file_name is None:
            msg = "File name not set"
            raise ValueError(msg)
        return writer.file_name

    def _fields(self, writer: ChatOutputWriter) -> set[str]:
        if writer.is_initialised() or id(writer) in self._resolved:
            return set()
        return {
            field
            for _literal, field, _spec, _conversion in Formatter().parse(
                self.name(writer)
            )
            if field is not None
        }

    def named_writers(self) -> Iterator[tuple[ChatOutputWriter, str]]:
        """Observe current names without freezing provisional metadata."""
        return self._named_writers(self._metadata.title, self._metadata.id)

    def _named_writers(
        self, title: str | None, video_id: str | None
    ) -> Iterator[tuple[ChatOutputWriter, str]]:
        for writer in self.writers:
            name = self.name(writer)
            if not writer.is_initialised() and id(writer) not in self._resolved:
                name = _expand_output_file_name(name, title=title, video_id=video_id)
            yield writer, name

    def add_path_check(self, check: _OutputPathCheck, *, allow_partial: bool) -> None:
        """Check known names now when possible and all names before activation."""
        title, video_id = self._metadata.title, self._metadata.id
        unresolved = _unresolved_fields(
            title, video_id, metadata_pending=self._metadata._metadata_pending
        )
        settled = [
            (writer, name)
            for writer, name in self._named_writers(title, video_id)
            if self._fields(writer).isdisjoint(unresolved)
        ]
        if allow_partial or len(settled) == len(self.writers):
            identities = {
                id(writer): output_path_identity(name) for writer, name in settled
            }
            selected = _select_writers(settled, identities, warn_on_duplicate=False)
            check([Path(name) for _, name in selected])
        self._path_checks.append(check)

    def _identities(
        self,
        targets: list[tuple[ChatOutputWriter, str]],
        *,
        unresolved: set[str],
    ) -> dict[int, tuple[object, ...]]:
        """Snapshot identity and provenance together for alias selection."""
        identities: dict[int, tuple[object, ...]] = {}
        for writer, path in targets:
            fields = self._fields(writer)
            identities[id(writer)] = (
                ("template", self.name(writer))
                if not fields.isdisjoint(unresolved)
                else output_path_identity(path)
            )
            if (
                not writer.is_initialised()
                and id(writer) not in self._resolved
                and (
                    fields
                    or (
                        isinstance(writer, ContinuousWriter)
                        and writer._require_new_file
                    )
                )
            ):
                self._generated.add(id(writer))
        return identities

    def resolve(self, *, provisional: bool = False) -> None:
        """Select aliases now, committing names and preflight only when final."""
        title, video_id = self._metadata.title, self._metadata.id
        unresolved = (
            _unresolved_fields(
                title, video_id, metadata_pending=self._metadata._metadata_pending
            )
            if provisional
            else set()
        )
        if all(writer.is_initialised() for writer in self.writers):
            return
        targets = list(self._named_writers(title, video_id))
        identities = self._identities(targets, unresolved=unresolved)
        generated = {identities[key] for key in self._generated if key in identities}
        selected = _select_writers(targets, identities, warn_on_duplicate=True)
        if not provisional:
            for writer, path in targets:
                if not writer.is_initialised() and isinstance(writer, ContinuousWriter):
                    _check_output_path(path, exclusive=id(writer) in self._generated)
        self.writers[:] = [writer for writer, _path in selected]
        for writer, path in selected:
            if not provisional:
                writer.file_name = path
                self._resolved.add(id(writer))
            if isinstance(writer, ContinuousWriter):
                writer._require_new_file |= identities[id(writer)] in generated
        if not provisional and self._path_checks:
            paths = [Path(path) for _, path in selected]
            for check in self._path_checks:
                check(paths)

    def activate_for(
        self,
        item: JSONDict,
        *,
        render: Callable[[JSONDict], _PreparedText],
    ) -> _PreparedText | None:
        """Activate newly selected files only after their whole group is ready.

        A missing decision leaves formatting to dispatch on ordinary records.
        """
        if not self._pending:
            return None
        self.resolve()
        pending = [writer for writer in self.writers if id(writer) in self._pending]
        prepared = None
        if _prepare_writers(pending):
            # Lazy writers know their output mode only after stream transfer.
            # Eager and late-attached peers must accept this same record too.
            files = [
                writer._require_writer()
                for writer in self.writers
                if isinstance(writer, ContinuousWriter)
            ]
            if any(writer.output_mode == "formatted" for writer in self.writers):
                prepared = render(item)
                if prepared.emit and any(
                    isinstance(writer, TextContinuousWriter) for writer in files
                ):
                    prepared = replace(prepared, file_text=_prepare_text(prepared.text))
            for writer in files:
                if isinstance(writer, JsonLinesContinuousWriter):
                    writer._stage_first_record(item)
            _activate_files(files)
        self._pending.clear()
        return prepared
