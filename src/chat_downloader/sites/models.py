# SPDX-License-Identifier: MIT

"""Shared site model types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, Self

from chat_downloader._shared_defaults import DEFAULT_MAX_SEEN_MESSAGE_IDS
from chat_downloader.debugging import log
from chat_downloader.models import SiteDefault
from chat_downloader.utils._source_close import _SourceClose
from chat_downloader.utils.console_utils import safe_print
from chat_downloader.utils.interrupts import defer_interrupts, interruptible

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path
    from types import TracebackType

    from chat_downloader.output.targets import ChatOutputWriter
    from chat_downloader.sites.base import BaseChatDownloader
    from chat_downloader.sites.output_dispatch import _ChatOutputDispatcher


__all__ = ["Chat", "Image", "SiteDefault"]


class _CaptureInspector(Protocol):
    """A provider's check of one closed capture."""

    def __call__(
        self, path: Path | None, /, *, run_summary: dict[str, object]
    ) -> dict[str, object]: ...


def _default_formatter(item: dict[str, object]) -> str:
    """Render a chat item before a pipeline formatter is configured."""
    return str(item)


def _close_chat_generator(close: Callable[[], object]) -> None:
    try:
        close()
    except (OSError, RuntimeError, ValueError) as error:
        log("debug", f"Suppressed chat generator close() error: {error}")


@dataclass(slots=True)
class Image:
    """An image with a URL, optional dimensions, and an optional ID."""

    url: str
    width: int | None = None
    height: int | None = None
    image_id: str | None = field(default=None, repr=False)
    id: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        """Normalize the URL and use the supplied ID or derive one from dimensions."""
        if self.url.startswith("//"):
            self.url = "https:" + self.url

        if self.width and self.height and not self.image_id:
            self.id = f"{self.width}x{self.height}"
        elif self.image_id:
            self.id = self.image_id

    def json(self) -> dict[str, Any]:
        """Return the JSON representation of an Image."""
        return {
            k: v
            for k in ("url", "width", "height", "id")
            if (v := getattr(self, k)) is not None
        }


class Chat:
    """Manage chat data for a single stream or video."""

    def __init__(
        self,
        chat: Iterator[dict[str, Any]] | None = None,
        title: str | None = None,
        duration: float | None = None,
        status: str | None = None,
        video_type: str | None = None,
        start_time: float | None = None,
        id: str | None = None,  # noqa: A002 — public Chat API; renaming `id` would break callers
        max_seen_message_ids: int = DEFAULT_MAX_SEEN_MESSAGE_IDS,
        diagnostics: dict[str, object] | None = None,
        **kwargs: Any,  # noqa: ARG002 — forward-compat absorber; site subclasses pass extra fields
    ) -> None:
        """Set up chat metadata, output dispatch, and deduplication state."""
        self.chat = chat

        self.title = title
        self.duration = duration

        self.status = status
        self.video_type = video_type

        self.start_time = start_time
        self.id = id
        self._metadata_pending = False
        self.diagnostics = diagnostics if diagnostics is not None else {}
        self._owns_capture_diagnostics = False
        self._request_window: dict[str, object] | None = None
        # Providers with a relative public start time can supply the recording origin.
        self._recording_start_time: int | None = None
        # The whole length of this recording or clip, if duration means the
        # requested window or the source of a clip.
        self._recording_duration: float | None = None

        self._capture_inspector: _CaptureInspector | None = None

        # Site object that produced this chat — set by configure_chat().
        self.site: BaseChatDownloader | None = None

        # Formatter used by print_formatted() and formatted file writers. The default
        # keeps Chat usable without pipeline configuration.
        self._formatter: Callable[[dict[str, Any]], str] = _default_formatter
        self._rendered_format_names: set[str] = set()

        # Output dispatch (writers, deduplication, and shutdown) is created
        # lazily when the first writer is attached, so this model module stays
        # free of the output layer at import time. The deduplication-cache size
        # is remembered here and handed to the dispatcher, which owns it.
        self._output_dispatcher: _ChatOutputDispatcher | None = None
        self._closed = False
        self._source_close = _SourceClose()
        self._max_seen_message_ids = max_seen_message_ids

    def set_formatter(self, formatter: Callable[[dict[str, Any]], str]) -> None:
        """Set the callable used to render formatted chat items."""
        self._formatter = formatter

    def format(self, item: dict[str, Any]) -> str:
        """Render one chat item with the currently configured formatter."""
        return self._formatter(item)

    def __iter__(self) -> Chat:
        """Allow the chat object to be iterable."""
        return self

    def __enter__(self) -> Self:
        """Return this chat without taking ownership of its provider session."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        _exc_value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """Close this chat's source and writers without suppressing body errors."""
        try:
            self.close()
        except Exception as close_error:
            if exc_type is None:
                raise
            log(
                "debug",
                f"Suppressed close() error while unwinding chat: {close_error}",
            )

    def attach_writer(self, writer: ChatOutputWriter) -> None:
        """Attach a writer to this chat, creating the dispatcher on demand."""
        if self._closed:
            msg = "Cannot attach a writer to a closed chat"
            raise RuntimeError(msg)
        if self._output_dispatcher is None:
            # Deferred import: output dispatch is only needed once a caller
            # actually wires up output, keeping sites.models import-light.
            from chat_downloader.sites.output_dispatch import _ChatOutputDispatcher

            self._output_dispatcher = _ChatOutputDispatcher(
                self, self._max_seen_message_ids
            )
        self._output_dispatcher.attach_writer(writer)

    def close(self) -> None:
        """Close the source and writers, retrying interrupted source cleanup."""
        self._closed = True
        try:
            self._source_close.close(lambda: self.chat, invoke=_close_chat_generator)
        finally:
            if self._output_dispatcher is not None:
                self._output_dispatcher.close()

    @property
    def write_error_count(self) -> int:
        """Return the number of writer close errors encountered."""
        if self._output_dispatcher is None:
            return 0
        return self._output_dispatcher.write_error_count

    def __next__(self) -> dict[str, Any]:
        """Get the next chat message from the generator."""
        if self._closed:
            raise StopIteration
        if self.chat is None:
            msg = "No chat generator available"
            raise StopIteration(msg)

        try:
            with interruptible():
                item: object = next(self.chat)
            with defer_interrupts():
                if self._closed:
                    raise StopIteration  # noqa: TRY301 — close raced with source advancement
                if not isinstance(item, dict):
                    msg = "Chat source must yield message dictionaries"
                    raise TypeError(msg)  # noqa: TRY301 — close outputs on invalid data
                if self._output_dispatcher is not None:
                    self._output_dispatcher.emit(item)
        except BaseException:
            # Close writers while unwinding any generator termination,
            # including KeyboardInterrupt/SystemExit. Runner-level cleanup may
            # call close() again; the dispatcher keeps that idempotent.
            try:
                self.close()
            except Exception as close_error:  # noqa: BLE001 — close() must not mask the iteration error being unwound
                # Preserve the original iteration error.
                log(
                    "debug",
                    f"Suppressed close() error while unwinding chat: {close_error}",
                )
            raise
        else:
            return item

    def print_formatted(self, item: dict[str, Any], *, flush: bool = True) -> None:
        """Safely print the formatted message."""
        safe_print(self.format(item), flush=flush)
