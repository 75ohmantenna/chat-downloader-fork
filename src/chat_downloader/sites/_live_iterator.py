# SPDX-License-Identifier: MIT

"""Cooperative cancellation for live sources with an interruptible receive."""

from __future__ import annotations

from threading import Event
from typing import TYPE_CHECKING

from chat_downloader.utils.retrieval_policy import end_retrieval

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Protocol, Self

    from chat_downloader.utils.json_types import JSONDict

    class _StopTarget(Protocol):
        def request_stop(self) -> None: ...


class LiveIterator:
    """Let a deadline wake the active receive while a worker owns advancement."""

    def __init__(self) -> None:
        self.stopped = Event()
        self.source: Iterator[JSONDict] = iter(())
        self.transport: _StopTarget | None = None

    def __iter__(self) -> Self:
        return self

    def __next__(self) -> JSONDict:
        if self.stopped.is_set():
            raise StopIteration
        return next(self.source)

    def request_stop(self) -> None:
        """Signal first so a transport registered during shutdown sees the stop."""
        end_retrieval()
        self.stopped.set()
        transport = self.transport
        if transport is not None:
            transport.request_stop()

    def close(self) -> None:
        """Stop the transport and close the source when the caller owns advancement."""
        self.request_stop()
        close = getattr(self.source, "close", None)
        if callable(close):
            close()
