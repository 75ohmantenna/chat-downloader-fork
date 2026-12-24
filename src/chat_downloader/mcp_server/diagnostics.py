# SPDX-License-Identifier: MIT

"""Fixed event texts on the private stderr, and silence for everything else."""

from __future__ import annotations

import logging
import os
import select
import sys
import threading
import warnings
from contextlib import suppress

PROGRAM = "chat_downloader_mcp"
_INTERNAL_ERROR = "internal error"


class Diagnostics:
    """Write a bounded number of short events that never hold runtime data."""

    def __init__(self, descriptor: int, *, events: int = 100) -> None:
        """Use the stream that the launcher protected."""
        self._descriptor = descriptor
        self._left = events
        # Python can report an error of a finalizer in the middle of an event.
        self._lock = threading.RLock()

    def event(self, text: str) -> None:
        """Write one event, or drop it if a client does not read this stream.

        Callers pass only constants and counters. A pipe that polls as writable
        takes a line as short as these without blocking.
        """
        with self._lock, suppress(OSError):
            if self._left > 0 and select.select([], [self._descriptor], [], 0)[1]:
                self._left -= 1
                os.write(self._descriptor, f"{PROGRAM}: {text}\n".encode())

    def _report_exception(self, *_details: object) -> None:
        self.event(_INTERNAL_ERROR)

    def install_hooks(self) -> None:
        """Replace tracebacks, which can hold private data, by a fixed event."""
        sys.excepthook = self._report_exception
        sys.unraisablehook = self._report_exception
        threading.excepthook = self._report_exception


def silence() -> None:
    """Drop all log records and warnings of this process."""
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
