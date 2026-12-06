# SPDX-License-Identifier: MIT

"""Streaming SHA-256 evidence for a capture's prefix and accepted writes."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

_EMPTY_DIGEST = hashlib.sha256().hexdigest()


class _ArtifactContentError(ValueError):
    """An observed output differs from the bytes recorded during capture."""


@dataclass(frozen=True, slots=True)
class _ArtifactBytes:
    """Digest of accepted bytes starting at an output's activation offset."""

    offset: int
    digest: str
    prefix_digest: str | None = None


class _ArtifactHash:
    """Hash an artifact and check its recorded byte evidence in one pass."""

    def __init__(self, expected: _ArtifactBytes | None = None) -> None:
        self._expected = expected
        self._prefix_remaining = expected.offset if expected is not None else 0
        self._prefix_digest = None if self._prefix_remaining else _EMPTY_DIGEST
        self._whole = hashlib.sha256()
        self._suffix = hashlib.sha256() if self._prefix_remaining else self._whole

    def update(self, data: bytes) -> None:
        """Hash the bytes as read, including chunks spanning the append offset."""
        suffix: bytes | memoryview = data
        if self._prefix_remaining:
            count = min(self._prefix_remaining, len(data))
            view = memoryview(data)
            self._whole.update(view[:count])
            self._prefix_remaining -= count
            if self._prefix_remaining == 0:
                self._prefix_digest = self._whole.hexdigest()
            suffix = view[count:]
        self._whole.update(suffix)
        if self._suffix is not self._whole:
            self._suffix.update(suffix)

    def require_match(self) -> str:
        """Return the full digest after checking the observed byte evidence."""
        expected = self._expected
        if expected is not None and (
            self._prefix_remaining
            or self._suffix.hexdigest() != expected.digest
            or (
                expected.prefix_digest is not None
                and self._prefix_digest != expected.prefix_digest
            )
        ):
            msg = "Output artifact bytes differ from accepted writes."
            raise _ArtifactContentError(msg)
        return self._whole.hexdigest()
