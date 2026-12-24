# SPDX-License-Identifier: MIT

"""Pin the operator's archives without following links or waking special files.

A path is accepted only if nobody but root and the operator can change what it
leads to. Each archive is opened once, when the server starts. Tools use the
pinned handle, so no later rename or link can redirect them.
"""

from __future__ import annotations

import errno
import grp
import os
import pwd
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .limits import MAX_ARCHIVES
from .query import clean_text

if TYPE_CHECKING:
    from collections.abc import Sequence

_REFERENCE = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
_SUFFIX = ".jsonl"


class ArchiveRefusedError(Exception):
    """An archive path that breaks a rule, described without the path."""


@dataclass(frozen=True, slots=True)
class Archive:
    """One pinned archive. ``index`` ties cursors to it."""

    index: int
    name: str
    descriptor: int


def _reopened(descriptor: int) -> str:
    """Return a path to the object that a descriptor refers to."""
    return f"/proc/self/fd/{descriptor}"


def _is_private_group(gid: int, user: int) -> bool:
    """Whether a group consists of nobody but this user."""
    account = pwd.getpwuid(user)
    return (
        account.pw_gid == gid
        and set(grp.getgrgid(gid).gr_mem) <= {account.pw_name}
        and all(other.pw_uid == user for other in pwd.getpwall() if other.pw_gid == gid)
    )


def _has_access_list(descriptor: int) -> bool:
    """Whether a directory carries access entries beyond its mode bits."""
    try:
        os.getxattr(_reopened(descriptor), "system.posix_acl_access")
    except OSError as error:
        if error.errno in {errno.ENODATA, errno.ENOTSUP}:
            return False
        raise
    return True


def _check_directory(descriptor: int, user: int) -> bool:
    """Accept a directory that others cannot change; return whether it is sticky."""
    info = os.fstat(descriptor)
    if info.st_uid not in {0, user}:
        msg = "directory in path belongs to another user"
        raise ArchiveRefusedError(msg)
    if info.st_mode & stat.S_ISVTX:
        # Nobody else can rename an entry of a sticky directory. The caller
        # checks who owns the next entry.
        return True
    if info.st_mode & stat.S_IWOTH or (
        info.st_mode & stat.S_IWGRP
        and (_has_access_list(descriptor) or not _is_private_group(info.st_gid, user))
    ):
        msg = "directory in path is writable by other users"
        raise ArchiveRefusedError(msg)
    return False


def _open_entry(name: str, parent: int, flags: int) -> int:
    """Refer to one directory entry without opening its content."""
    descriptor = os.open(name, _REFERENCE | flags, dir_fd=parent)
    if stat.S_ISLNK(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        msg = "symbolic link in path"
        raise ArchiveRefusedError(msg)
    return descriptor


def _check_file(descriptor: int) -> os.stat_result:
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        msg = "not a regular file"
        raise ArchiveRefusedError(msg)
    if info.st_nlink != 1:
        msg = "file has more than one name"
        raise ArchiveRefusedError(msg)
    return info


def _pin(path: str) -> int:
    """Walk from the root to a file and open exactly the object found there."""
    user = os.geteuid()
    *directories, name = Path(path).absolute().parts[1:] or ("",)
    if ".." in directories:
        msg = "parent reference in path"
        raise ArchiveRefusedError(msg)
    # A path object drops a slash or a dot at the end, which the kernel refuses.
    if not path.endswith(_SUFFIX):
        msg = "file name does not end in .jsonl"
        raise ArchiveRefusedError(msg)
    current = os.open("/", _REFERENCE | os.O_DIRECTORY)
    try:
        for part in (*directories, name):
            sticky = _check_directory(current, user)
            entry = _open_entry(part, current, 0)
            os.close(current)
            current = entry
            if sticky and os.fstat(current).st_uid not in {0, user}:
                msg = "file or directory in path belongs to another user"
                raise ArchiveRefusedError(msg)
        found = _check_file(current)
        pinned = os.open(_reopened(current), _READ)
    finally:
        os.close(current)
    if not os.path.samestat(found, os.fstat(pinned)):
        os.close(pinned)
        msg = "file changed while it was opened"
        raise ArchiveRefusedError(msg)
    return pinned


def open_archives(paths: Sequence[str]) -> dict[str, Archive]:
    """Pin every configured archive, or refuse all of them.

    The error names an archive by its position, never by its path.
    """
    if len(paths) > MAX_ARCHIVES:
        msg = f"more than {MAX_ARCHIVES} archives"
        raise ArchiveRefusedError(msg)
    archives: dict[str, Archive] = {}
    used: set[str] = set()
    for index, path in enumerate(paths, 1):
        name = Path(path).name
        if clean_text(name, len(name)) != name:
            # Every result about this archive shows its name.
            msg = f"archive {index} refused: file name has unprintable characters"
            raise ArchiveRefusedError(msg)
        if name.casefold() in used:
            msg = f"archive {index} refused: file name is used twice"
            raise ArchiveRefusedError(msg)
        used.add(name.casefold())
        try:
            archives[name] = Archive(index, name, _pin(path))
        except ArchiveRefusedError as error:
            msg = f"archive {index} refused: {error}"
            raise ArchiveRefusedError(msg) from None
        except (OSError, KeyError, ValueError):
            msg = f"archive {index} refused: path cannot be opened safely"
            raise ArchiveRefusedError(msg) from None
    return archives
