# SPDX-License-Identifier: MIT

"""Tool failures with fixed texts that never repeat client or provider data."""

from __future__ import annotations

from enum import Enum


class Failure(Enum):
    """Every failure a tool can report, with the text that clients see."""

    ARCHIVE_CHANGED = (
        "The archive is shorter than the cursor position. Start again without a cursor."
    )
    BUSY = "All call slots are in use. Try again after a running call has ended."
    DEADLINE = "The call reached its timeout before it had a result."
    INTERNAL_ERROR = "The server failed to handle this call."
    INVALID_ARGUMENTS = "The arguments do not match the input schema."
    INVALID_CURSOR = (
        "The cursor does not belong to this archive and server run. "
        "Start again without a cursor."
    )
    PROVIDER_ERROR = (
        "The provider refused the request or returned no usable chat. "
        "The stream may be private, deleted, or without a chat."
    )
    RESOURCE_LIMIT = "The call reached a resource limit before it had a result."
    UNKNOWN_ARCHIVE = (
        "No archive with this name is available. "
        "The operator selects archives when the server starts."
    )
    UNKNOWN_MESSAGE_TYPE = "The provider has no such message type or group."
    UNSUPPORTED_URL = (
        "The URL is not a supported public HTTPS address of a YouTube, Twitch "
        "or Kick channel, video or clip."
    )
    WORKER_FAILED = "The process that ran this call failed."

    @property
    def code(self) -> str:
        """Return the stable name that clients can compare."""
        return self.name.lower()


class ToolFailure(Exception):
    """A failed call, described by a fixed failure."""

    def __init__(self, failure: Failure, detail: str = "") -> None:
        """Accept a detail only if it consists of names from our own schemas."""
        text = f"{failure.code}: {failure.value}"
        super().__init__(f"{text} {detail}" if detail else text)
        self.failure = failure
