# SPDX-License-Identifier: MIT

"""File identities and accepted bytes for parity, checkpoints, and manifests."""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from chat_downloader.errors import ChatDownloaderError
from chat_downloader.output._artifact_hash import (
    _ArtifactBytes,
    _ArtifactContentError,
    _ArtifactHash,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping
    from pathlib import Path
    from typing import BinaryIO

    from chat_downloader.output.targets import _OutputArtifact


type _Identity = tuple[int, int]
_CHECKPOINT_CHANGED = "Capture files changed after checkpoint verification."


@dataclass(frozen=True, slots=True)
class ArtifactSignature:
    """One whole file observed through a validated descriptor."""

    identity: _Identity
    digest: str
    size: int
    # Detect edits during this scan. Separate scans compare identity and bytes.
    modified_ns: int = field(compare=False)


@dataclass(slots=True)
class CheckpointEvidence:
    """Keep verified output prefixes separate from complete post-capture files."""

    prefixes: Mapping[Path, ArtifactSignature | None]
    verified: Mapping[Path, ArtifactSignature] | None = None


@contextmanager
def open_artifact(
    path: Path, expected: _Identity | None = None
) -> Generator[tuple[BinaryIO, os.stat_result]]:
    """Open a regular artifact and reject aliases or substituted paths."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        msg = "Capture artifacts must be regular files with exactly one link."
        raise ValueError(msg)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as source:
        opened = os.fstat(source.fileno())
        identity = (opened.st_dev, opened.st_ino)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or identity != (before.st_dev, before.st_ino)
            or (expected is not None and identity != expected)
        ):
            msg = "Manifest artifact identity changed after capture."
            raise ValueError(msg)
        yield source, opened


def _signature(
    path: Path,
    expected: _Identity | None = None,
    contents: _ArtifactBytes | None = None,
) -> ArtifactSignature:
    """Check the accepted bytes during the same pass that hashes the file."""
    with open_artifact(path, expected) as (source, opened):
        artifact_hash = _ArtifactHash(contents)
        while chunk := source.read(262_144):
            artifact_hash.update(chunk)
        return ArtifactSignature(
            identity=(opened.st_dev, opened.st_ino),
            digest=artifact_hash.require_match(),
            size=source.tell(),
            modified_ns=opened.st_mtime_ns,
        )


def existing_signature(path: Path) -> ArtifactSignature | None:
    """Observe an input before capture, allowing only a missing file."""
    try:
        return _signature(path)
    except FileNotFoundError:
        return None


def _recheck_group(
    observations: Iterable[tuple[Path, ArtifactSignature | None]],
) -> None:
    """Check paths together after the last read, including required absences."""
    for path, observed in observations:
        try:
            current = path.lstat()
        except FileNotFoundError:
            current = None
        if observed is None and current is None:
            continue
        if (
            observed is None
            or current is None
            or not stat.S_ISREG(current.st_mode)
            or current.st_nlink != 1
            or (current.st_dev, current.st_ino) != observed.identity
            or current.st_size != observed.size
            or current.st_mtime_ns != observed.modified_ns
        ):
            msg = "Capture output changed while hashing the output group."
            raise ValueError(msg)


def initial_artifacts(paths: Iterable[Path]) -> dict[Path, ArtifactSignature]:
    """Check all requested outputs before accepting a checkpoint prefix."""
    observed = {path: existing_signature(path) for path in paths}
    _recheck_group(observed.items())
    return {path: state for path, state in observed.items() if state is not None}


def _accepted_bytes(
    artifact: _OutputArtifact, prefix: ArtifactSignature | None = None
) -> _ArtifactBytes | None:
    """Bind accepted writes to their verified prefix, even on an idle resume."""
    accepted = artifact.accepted_bytes
    if accepted is None:
        if artifact.summary["file_created"]:
            msg = "Output certification requires recorded byte evidence."
            raise ValueError(msg)
        return _ArtifactBytes(0, prefix.digest) if prefix is not None else None
    if prefix is None:
        return accepted
    if accepted.offset != prefix.size:
        raise _ArtifactContentError(_CHECKPOINT_CHANGED)
    return replace(accepted, prefix_digest=prefix.digest)


def _append_identity(
    artifact: _OutputArtifact, prefix: ArtifactSignature | None
) -> _Identity | None:
    """Require the writer and any verified prefix to identify the same file."""
    identity = artifact.identity
    if prefix is not None:
        if identity is not None and identity != prefix.identity:
            msg = "Output artifact identity changed after checkpoint verification."
            raise ChatDownloaderError(msg)
        identity = prefix.identity
    if artifact.summary["file_created"] and identity is None:
        msg = "Output verification requires a recorded file identity."
        raise ChatDownloaderError(msg)
    return identity


def parity_expectations(
    outputs: Iterable[_OutputArtifact],
    prefixes: Mapping[Path, ArtifactSignature] | None,
) -> tuple[dict[Path, _Identity | None], dict[Path, _ArtifactBytes]]:
    """Bind the parity reader's paths without opening or hashing a second time."""
    prefixes = prefixes or {}
    identities = {}
    contents = {}
    for output in outputs:
        prefix = prefixes.get(output.path.absolute())
        identities[output.path] = _append_identity(output, prefix)
        if (expected := _accepted_bytes(output, prefix)) is not None:
            contents[output.path] = expected
    return identities, contents


def checkpoint_artifacts(
    outputs: Mapping[Path, _OutputArtifact],
    prefixes: Mapping[Path, ArtifactSignature],
) -> dict[Path, ArtifactSignature]:
    """Verify each append or require the untouched checkpoint file or absence."""
    signatures = {}
    for path, output in outputs.items():
        prefix = prefixes.get(path)
        contents = _accepted_bytes(output, prefix)
        try:
            identity = _append_identity(output, prefix)
            current = _signature(path, identity, contents)
        except FileNotFoundError:
            current = None
        except (ChatDownloaderError, _ArtifactContentError) as error:
            raise ValueError(_CHECKPOINT_CHANGED) from error
        if (output.identity is not None and current is None) or (
            output.identity is None and current != prefix
        ):
            raise ValueError(_CHECKPOINT_CHANGED)
        if current is not None:
            signatures[path] = current
    _recheck_group((path, signatures.get(path)) for path in outputs)
    return signatures


def _manifest_signature(
    output: _OutputArtifact, checkpoint: CheckpointEvidence | None
) -> ArtifactSignature | None:
    """Require a whole verified file or check the append against its prefix."""
    prefix = whole = None
    if checkpoint is not None:
        path = output.path.absolute()
        if checkpoint.verified is not None:
            whole = checkpoint.verified.get(path)
        elif output.summary["file_created"]:
            prefix = checkpoint.prefixes.get(path)
        else:
            # No writer activated, so the saved prefix is the entire file.
            whole = checkpoint.prefixes.get(path)
    if not output.summary["file_created"] and whole is None:
        return None
    identity = (
        _append_identity(output, whole or prefix) if checkpoint else output.identity
    )
    contents = _accepted_bytes(output, prefix)
    current = _signature(output.path, identity, contents)
    if whole is not None and current != whole:
        msg = "Manifest artifact changed after checkpoint verification."
        raise ValueError(msg)
    return current


def manifest_digests(
    outputs: list[_OutputArtifact],
    checkpoint: CheckpointEvidence | None,
    *,
    succeeded: Callable[[], bool],
) -> list[str | None]:
    """Recheck whole checkpoint signatures and return hashes in writer order.

    A failed capture can report an accepted-byte mismatch without certifying
    those bytes. An interrupt during hashing can change the capture outcome.
    """
    if checkpoint is not None:
        paths = {output.path.absolute() for output in outputs}
        if len(paths) != len(outputs) or paths != checkpoint.prefixes.keys():
            msg = "Resume output paths changed during capture."
            raise ValueError(msg)
    certified = []
    digests: list[str | None] = []
    for output in outputs:
        capture_succeeded = succeeded()
        try:
            current = _manifest_signature(output, checkpoint)
        except _ArtifactContentError:
            if capture_succeeded:
                raise
            current = None
        if current is not None:
            certified.append((output.path, current))
        digests.append(current.digest if current is not None else None)
    _recheck_group(certified)
    return digests
