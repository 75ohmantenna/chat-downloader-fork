# SPDX-License-Identifier: MIT

"""Sign archive positions, so that a client can return but not invent them."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import struct
from dataclasses import dataclass
from typing import Literal

from .errors import Failure, ToolFailure

# ``record``: at the start of a record. ``skip``: inside an oversized record.
# ``open``: after a counted record that had no newline yet.
# ``drain``: dropping bytes that belong to an already counted record.
ScanState = Literal["record", "skip", "open", "drain"]
_STATES: tuple[ScanState, ...] = ("record", "skip", "open", "drain")
# With the signature this is a multiple of three bytes. Base64 then has neither
# padding nor unused bits, so each position has exactly one valid cursor.
_LAYOUT = struct.Struct(">HQQB?2x")


@dataclass(frozen=True, slots=True)
class Position:
    """Where the next call continues in one archive."""

    offset: int = 0
    records: int = 0
    state: ScanState = "record"
    record_loss: bool = False


class CursorSigner:
    """Issue cursors that only this server process accepts."""

    def __init__(self) -> None:
        """Create a key that is never stored or shared with a child process."""
        self._key = secrets.token_bytes(32)

    def _signature(self, payload: bytes) -> bytes:
        return hmac.digest(self._key, payload, hashlib.sha256)

    def issue(self, archive: int, position: Position) -> str:
        """Encode one position for one archive."""
        payload = _LAYOUT.pack(
            archive,
            position.offset,
            position.records,
            _STATES.index(position.state),
            position.record_loss,
        )
        return base64.urlsafe_b64encode(payload + self._signature(payload)).decode()

    def read(self, archive: int, cursor: str) -> Position:
        """Return the position, or fail for any cursor not issued for it."""
        try:
            decoded = base64.b64decode(cursor, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError):
            decoded = b""
        payload, signature = decoded[: _LAYOUT.size], decoded[_LAYOUT.size :]
        # The decoder also takes the characters of the ordinary Base64 alphabet.
        exact = base64.urlsafe_b64encode(decoded).decode() == cursor
        if not hmac.compare_digest(self._signature(payload), signature) or not exact:
            raise ToolFailure(Failure.INVALID_CURSOR)
        index, offset, records, state, record_loss = _LAYOUT.unpack(payload)
        if index != archive:
            raise ToolFailure(Failure.INVALID_CURSOR)
        return Position(offset, records, _STATES[state], record_loss)
