# SPDX-License-Identifier: MIT

"""Continuous file writers for streaming chat messages to disk."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from chat_downloader.debugging import log
from chat_downloader.output._artifact_hash import _EMPTY_DIGEST, _ArtifactBytes
from chat_downloader.output._secure_file import _OutputFile
from chat_downloader.output.writers import (
    _WRITER_CLASSES,
    ContinuousFileWriter,
    JsonLinesContinuousWriter,
    TextContinuousWriter,
    _encode_jsonl_record,
)

__all__ = [
    "ContinuousFileWriter",
    "ContinuousWriter",
    "JsonLinesContinuousWriter",
    "TextContinuousWriter",
]

if TYPE_CHECKING:
    import types
    from collections.abc import Callable, Generator, Iterable

    from chat_downloader.output._secure_file import _OutputWriteLock
    from chat_downloader.output.targets import ChatOutputWriter

DOT_PREFIX_LENGTH = 1
_IGNORED_DEL_EXCEPTIONS = Exception
SUPPORTED_OUTPUT_FORMATS = frozenset(_WRITER_CLASSES)
UNSUPPORTED_OUTPUT_FORMAT_MESSAGE = (
    "Unsupported output format {extension!r}. Use a .jsonl or .txt output path."
)


def _prepare_text(item: object) -> str:
    """Check that the exact text to be written can be encoded before activation."""
    # A custom __str__ can itself return a str subclass. Freeze its value so
    # TextContinuousWriter cannot invoke another conversion after opening.
    text = str.__str__(str(item))
    text.encode("utf-8")
    return text


@contextmanager
def _reserve_files(writers: list[ContinuousWriter]) -> Generator[None]:
    """Keep every reservation deferred while custom writers initialize peers."""
    try:
        for writer in writers:
            writer._prepare_output()
            writer._defer_initialization = True
        yield
    finally:
        for writer in writers:
            writer._defer_initialization = False


class _RecordRecovery:
    """Retain each active file's locked prefix until the whole record settles."""

    def __init__(self) -> None:
        self._pins = ExitStack()
        self._prefixes: dict[_OutputWriteLock, int] = {}

    @staticmethod
    def require_file(writer: ChatOutputWriter) -> ContinuousWriter:
        """Reject unsupported writers at checkpoint binding and at dispatch."""
        if not isinstance(writer, ContinuousWriter):
            msg = "Checkpoint rollback requires descriptor-backed output writers."
            raise TypeError(msg)
        return writer

    def pin(self, writers: Iterable[ChatOutputWriter]) -> None:
        """Snapshot the selected group after activation and before any writes."""
        # A failed snapshot must release the pins without rewriting any files.
        prefixes = self._prefixes.copy()
        for writer in writers:
            lock = self.require_file(writer)._require_writer()._write_lock
            if lock is None:
                msg = "Cannot protect a closed output writer."
                raise RuntimeError(msg)
            if lock not in prefixes:
                prefixes[lock] = self._pins.enter_context(lock.hold_prefix())
        self._prefixes = prefixes

    def restore(self, close_writers: Callable[[], None]) -> None:
        """Finish buffered writes before restoring the group's locked files."""
        try:
            # The dispatcher records close errors. Preserve the capture failure.
            with suppress(Exception):
                close_writers()
        finally:
            self._restore_prefixes()

    def _restore_prefixes(self) -> None:
        """Try every pinned file before reporting the first recovery failure."""
        first_error = None
        for lock, size in self._prefixes.items():
            try:
                lock.restore(size)
            except OSError as error:
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error

    def close(self) -> None:
        """Release the group together, including after a failed snapshot."""
        self._prefixes.clear()
        self._pins.close()


def validate_output_extension(
    file_name: str | None,
    format: str | None = None,  # noqa: A002 — mirrors the ContinuousWriter parameter
) -> None:
    """Raise ValueError if an output path or explicit format is unsupported.

    The check uses the unexpanded path, so callers can reject an output before
    provider metadata is available to fill ``{title}`` or ``{id}``.
    """
    if file_name is None:
        return
    path_extension = Path(file_name).suffix[DOT_PREFIX_LENGTH:].lower()
    extensions = [path_extension]
    if format is not None:
        extensions.append(format.lower())
    for extension in extensions:
        if extension not in SUPPORTED_OUTPUT_FORMATS:
            raise ValueError(
                UNSUPPORTED_OUTPUT_FORMAT_MESSAGE.format(extension=extension)
            )
    if format is not None and path_extension != format.lower():
        msg = (
            f"Output format {format!r} does not match file extension "
            f"{path_extension!r}."
        )
        raise ValueError(msg)


class ContinuousWriter:
    """Factory that selects and manages the right writer for a file path."""

    def __init__(
        self,
        file_name: str | None = None,
        *,
        overwrite: bool = True,
        format: str | None = None,  # noqa: A002 — public ContinuousWriter API; renaming would break callers
        lazy_initialise: bool = False,
        sort_keys: bool = True,
    ) -> None:
        """Initialize the factory; ``sort_keys`` affects only JSONL output."""
        self.file_name = file_name
        self.overwrite = overwrite
        self.format = format
        self.lazy_initialise = lazy_initialise
        self._writer: ContinuousFileWriter | None = None
        self._prepared_file: _OutputFile | None = None
        self._file_identity: tuple[int, int] | None = None
        self._require_new_file = False
        self._defer_initialization = False
        self._sort_keys = sort_keys
        self._validate_extension(file_name)

        if not self.lazy_initialise:
            self._initialize_if_needed()

    @property
    def writer(self) -> ContinuousFileWriter | None:
        """Return the underlying file writer, or None if not yet initialized."""
        return self._writer

    @property
    def sort_keys(self) -> bool:
        """Return the JSON key-sorting option, unused for text output."""
        return self._sort_keys

    @property
    def output_mode(self) -> str:
        """Return 'formatted' for an initialized text writer and 'raw' otherwise."""
        writer = self._writer
        if isinstance(writer, TextContinuousWriter):
            return "formatted"
        return "raw"

    def is_default(self) -> bool:
        """Return True only after a text writer has been initialized."""
        return self.output_mode == "formatted"

    def is_initialised(self) -> bool:
        """Return True when the underlying writer has been created."""
        return self._writer is not None

    def initialize(self) -> None:
        """Initialize the underlying writer if needed."""
        self._initialize_if_needed()

    def _initialize_if_needed(self) -> None:
        """Create the writer, doing nothing if already initialized."""
        if self._writer is not None:
            return

        if self.file_name is None:
            msg = "File name not set"
            raise ValueError(msg)

        try:
            self._open_writer(self.file_name)
        except BaseException:
            self._writer = None
            if self._prepared_file is not None:
                prepared, self._prepared_file = self._prepared_file, None
                prepared.close(discard=True)
            raise

    def _get_extension(self, file_name: str | None) -> str:
        """Return the file extension derived from format or file name."""
        ext = self.format
        if ext is None and file_name is not None:
            ext = Path(file_name).suffix[DOT_PREFIX_LENGTH:].lower()
        return ext.lower() if ext else ""

    def _validate_extension(self, file_name: str | None) -> None:
        """Raise ValueError if the path or explicit format is unsupported."""
        validate_output_extension(file_name, self.format)

    def _prepare_output(self) -> None:
        """Acquire and validate a handle without repairing or truncating it."""
        if self._writer is not None or self._prepared_file is not None:
            return
        if self.file_name is None:
            msg = "File name not set"
            raise ValueError(msg)
        self._validate_extension(self.file_name)
        self._prepared_file = _OutputFile(
            self.file_name,
            append=not self.overwrite,
            exclusive=self._require_new_file,
        )

    def _open_writer(self, file_name: str) -> None:
        """Instantiate the concrete writer using the preflighted handle."""
        # A preceding custom writer may have closed the chat during setup.
        if self._defer_initialization and self._prepared_file is None:
            msg = "Output writer closed during activation."
            raise RuntimeError(msg)
        self._prepare_output()
        prepared, self._prepared_file = self._prepared_file, None
        writer_class = _WRITER_CLASSES[self._get_extension(file_name)]
        options = (
            {"sort_keys": self.sort_keys}
            if writer_class is JsonLinesContinuousWriter
            else {}
        )
        try:
            self._writer = writer_class(
                file_name=file_name,
                overwrite=self.overwrite,
                _prepared_file=prepared,
                _defer_initialization=self._defer_initialization,
                **options,
            )
            if prepared is not None:
                self._file_identity = (prepared.info.st_dev, prepared.info.st_ino)
        except BaseException:
            if prepared is not None:
                prepared.close(discard=True)
            raise

    def _accepted_bytes(self, digest: str | None) -> _ArtifactBytes | None:
        """Combine the writer's activation offset with its accepted digest."""
        start = self._writer._write_start if self._writer is not None else None
        return (
            _ArtifactBytes(start, digest or _EMPTY_DIGEST)
            if start is not None
            else None
        )

    def _require_writer(self) -> ContinuousFileWriter:
        if self._writer is None:
            msg = "Writer was not initialized"
            raise RuntimeError(msg)
        return self._writer

    def write(self, item: dict[str, Any] | str, *, flush: bool = False) -> None:
        """Write *item* using the underlying writer."""
        if self._writer is None:
            line = None
            if self.file_name is not None:
                extension = self._get_extension(self.file_name)
                if extension == "jsonl":
                    line = _encode_jsonl_record(item, sort_keys=self.sort_keys)
                elif extension == "txt":
                    item = _prepare_text(item)
            self._initialize_if_needed()
            if line is not None and isinstance(self._writer, JsonLinesContinuousWriter):
                self._writer._stage_first_record(item, line=line)

        self._require_writer().write(item, flush=flush)

    def __enter__(self) -> Self:
        """Enter the context manager, returning self."""
        return self

    def close(self) -> None:
        """Close the underlying writer if initialized."""
        writer = self._writer
        if self._prepared_file is not None:
            prepared, self._prepared_file = self._prepared_file, None
            prepared.close(discard=True)
        if writer is not None:
            reservation = writer._prepared_file
            try:
                writer.close()
            finally:
                # A reservation alone carries no evidence of accepted bytes.
                # An unactivated resume must still verify the prior checkpoint.
                if writer._write_start is None or (
                    reservation is not None and reservation.discarded
                ):
                    self._file_identity = None

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_val: BaseException | None,
        _exc_tb: types.TracebackType | None,
    ) -> None:
        """Exit the context manager, closing the writer."""
        self.close()

    def __del__(self) -> None:
        """Close the writer on garbage collection, ignoring teardown errors."""
        try:
            self.close()
        except _IGNORED_DEL_EXCEPTIONS as e:
            log(
                "debug",
                "Suppressed error during garbage-collection close of "
                f"{getattr(self, 'file_name', None)!r}: {e}",
            )
