# SPDX-License-Identifier: MIT

"""Frame Twitch IRC socket bytes before decoding them."""

from __future__ import annotations

from typing import TYPE_CHECKING

from chat_downloader.debugging import log

if TYPE_CHECKING:
    from collections.abc import Iterator


class _IrcFramer:
    """Assemble bounded CRLF-delimited lines for one IRC connection."""

    def __init__(self, max_frame_bytes: int) -> None:
        self._max_frame_bytes = max_frame_bytes
        self._line = bytearray()
        self._pending_cr = False
        self._discarding = False

    def feed(self, chunk: bytes) -> Iterator[str | None]:
        """Yield decoded lines, or None for each oversized line's delimiter."""
        # A trailing CR is payload only if the next byte is not LF.
        if self._pending_cr:
            chunk = b"\r" + chunk
        self._pending_cr = chunk.endswith(b"\r")
        if self._pending_cr:
            chunk = chunk[:-1]

        start = 0
        while start < len(chunk):
            boundary = chunk.find(b"\r\n", start)
            stop = len(chunk) if boundary == -1 else boundary
            self._append(chunk, start, stop)
            if boundary == -1:
                break

            frame = None if self._discarding else self._line.decode("utf-8", "ignore")
            self._line.clear()
            self._discarding = False
            yield frame
            start = boundary + 2

    def _append(self, chunk: bytes, start: int, stop: int) -> None:
        if self._discarding:
            return
        if len(self._line) + stop - start > self._max_frame_bytes:
            self._line.clear()
            self._discarding = True
            log(
                "warning",
                f"IRC line exceeded {self._max_frame_bytes} bytes; "
                "discarding through its next CRLF.",
            )
            return
        self._line.extend(chunk[start:stop])
