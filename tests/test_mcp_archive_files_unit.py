# SPDX-License-Identifier: MIT

"""Opening the operator's archives: what is refused, and what is never opened."""

from __future__ import annotations

import errno
import os
import socket
import stat
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from chat_downloader.mcp_server import archive_files, limits
from chat_downloader.mcp_server.archive_files import (
    Archive,
    ArchiveRefusedError,
    open_archives,
)
from tests import mcp_helpers

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

CONTENT = b'{"message_type":"text_message"}\n'


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """Return a directory that only this user can change."""
    directory = tmp_path / "home"
    directory.mkdir(mode=0o700)
    return directory


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[object, int]]]:
    """Record every open call that could read, block or run device code."""
    calls: list[tuple[object, int]] = []
    real = os.open

    def spy(path: str, flags: int, *args: int, **kwargs: int) -> int:
        if not flags & os.O_PATH:
            calls.append((path, flags))
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    yield calls
    monkeypatch.undo()


@pytest.fixture(autouse=True)
def _descriptors(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Close the archives that a test leaves open, as the end of a server would."""
    pinned: list[Archive] = []

    def remember(*arguments: Any, **fields: Any) -> Archive:
        pinned.append(Archive(*arguments, **fields))
        return pinned[-1]

    monkeypatch.setattr(archive_files, "Archive", remember)
    yield
    for item in pinned:
        os.close(item.descriptor)


def archive(directory: Path, name: str = "chat.jsonl") -> Path:
    path = directory / name
    path.write_bytes(CONTENT)
    return path


def read_all(pinned: Archive) -> bytes:
    return os.pread(pinned.descriptor, 1000, 0)


def refusal(*paths: Path | str) -> str:
    with pytest.raises(ArchiveRefusedError) as caught:
        open_archives([str(path) for path in paths])
    text = str(caught.value)
    assert not any(name and name in text for name in (Path(p).name for p in paths))
    assert "/" not in text
    return text


def test_regular_files_are_pinned_by_name(home: Path) -> None:
    first, second = archive(home), archive(home, "other.jsonl")
    second.write_bytes(b"{}\n")

    archives = open_archives([str(first), str(second)])

    assert [(a.index, a.name, read_all(a)) for a in archives.values()] == [
        (1, "chat.jsonl", CONTENT),
        (2, "other.jsonl", b"{}\n"),
    ]
    assert open_archives([]) == {}


@pytest.mark.parametrize("ending", ["/", "//", "/.", "/./"])
def test_a_path_that_continues_behind_the_file_is_refused(
    home: Path, opened: list[tuple[object, int]], ending: str
) -> None:
    path = f"{archive(home)}{ending}"
    with pytest.raises(NotADirectoryError):
        os.stat(path)
    opened.clear()
    assert refusal(path) == "archive 1 refused: file name does not end in .jsonl"
    assert opened == []


def test_relative_paths_start_at_the_working_directory(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive(home)
    monkeypatch.chdir(home)

    assert read_all(open_archives(["chat.jsonl"])["chat.jsonl"]) == CONTENT


def test_a_pinned_file_survives_replacement_and_shows_appends(home: Path) -> None:
    path = archive(home)
    pinned = open_archives([str(path)])["chat.jsonl"]

    with path.open("ab") as stream:
        stream.write(b"{}\n")
    assert read_all(pinned) == CONTENT + b"{}\n"

    other = archive(home, "new.jsonl")
    other.write_bytes(b"replaced\n")
    other.replace(path)
    home.rename(home.with_name("moved"))
    assert read_all(pinned) == CONTENT + b"{}\n"


def test_missing_wrongly_named_and_repeated_files_are_refused(home: Path) -> None:
    path = archive(home)
    (home / "CHAT.jsonl").write_bytes(CONTENT)

    cannot = "path cannot be opened safely"
    assert refusal(home / "none.jsonl") == f"archive 1 refused: {cannot}"
    assert refusal(path, home / "none.jsonl") == f"archive 2 refused: {cannot}"
    assert refusal(path / "x.jsonl") == f"archive 1 refused: {cannot}"
    assert refusal("nul\0/chat.jsonl") == f"archive 1 refused: {cannot}"
    assert "does not end in .jsonl" in refusal(archive(home, "chat.json"))
    assert "does not end in .jsonl" in refusal("/")
    assert "parent reference" in refusal(home / ".." / "home" / "chat.jsonl")
    assert "file name is used twice" in refusal(path, home / "CHAT.jsonl")


@pytest.mark.parametrize(
    "character", ["\n", "\x1b", "\u202e", "\u2028", "\udcff", "\U000e0041"]
)
def test_a_name_that_results_cannot_show_is_refused(
    home: Path, opened: list[tuple[object, int]], character: str
) -> None:
    path = archive(home, f"chat{character}.jsonl")
    opened.clear()
    assert refusal(path) == "archive 1 refused: file name has unprintable characters"
    assert opened == []
    assert set(open_archives([str(archive(home, "chat é😀.jsonl"))])) == {
        "chat é😀.jsonl"
    }


def test_the_number_of_archives_is_limited(home: Path) -> None:
    paths = [str(archive(home, f"{n}.jsonl")) for n in range(limits.MAX_ARCHIVES + 1)]

    assert len(open_archives(paths[:-1])) == limits.MAX_ARCHIVES
    with pytest.raises(ArchiveRefusedError, match=r"^more than 32 archives$"):
        open_archives(paths)


def make_directory(path: Path) -> None:
    path.mkdir()


def make_socket(path: Path) -> None:
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))


@pytest.mark.parametrize("create", [make_directory, os.mkfifo, make_socket])
def test_special_files_are_refused_without_a_readable_open(
    home: Path, opened: list[tuple[object, int]], create: Callable[[Path], None]
) -> None:
    path = home / "x.jsonl"
    create(path)

    assert refusal(path) == "archive 1 refused: not a regular file"
    assert opened == []


def test_a_waiting_fifo_writer_is_not_woken(home: Path) -> None:
    path = home / "x.jsonl"
    os.mkfifo(path)
    writer = os.fork()
    if writer == 0:  # pragma: no cover
        os.open(path, os.O_WRONLY)
        os._exit(0)
    try:
        mcp_helpers.eventually(lambda: "S" in process_state(writer))
        assert "not a regular file" in refusal(path)
        assert os.waitpid(writer, os.WNOHANG) == (0, 0)
    finally:
        os.kill(writer, 9)
        os.waitpid(writer, 0)


def process_state(pid: int) -> str:
    stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return stat_line.rsplit(")", 1)[1].split()[0]


def fake_status(monkeypatch: pytest.MonkeyPatch, inode: int, **changes: int) -> None:
    """Change what ``fstat`` reports for one object."""
    real = os.fstat

    def fstat(descriptor: int) -> object:
        info = real(descriptor)
        if info.st_ino != inode:
            return info
        fields = ("st_mode", "st_uid", "st_gid", "st_nlink", "st_ino", "st_dev")
        return SimpleNamespace(
            **{name: getattr(info, name) for name in fields} | changes
        )

    monkeypatch.setattr(os, "fstat", fstat)


def test_devices_are_refused_without_a_readable_open(
    home: Path, opened: list[tuple[object, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = archive(home)
    fake_status(monkeypatch, path.stat().st_ino, st_mode=stat.S_IFCHR | 0o600)

    assert refusal(path) == "archive 1 refused: not a regular file"
    assert opened == []


def test_links_are_refused_at_every_depth(
    home: Path, opened: list[tuple[object, int]]
) -> None:
    path = archive(home)
    (home / "file.jsonl").symlink_to(path)
    (home / "here").symlink_to(".")
    (home / "deep").mkdir()
    archive(home / "deep")
    (home / "link").symlink_to("deep")
    opened.clear()

    for linked in ("file.jsonl", "here/chat.jsonl", "link/chat.jsonl"):
        assert refusal(home / linked) == "archive 1 refused: symbolic link in path"
    assert opened == []

    (home / "second.jsonl").hardlink_to(path)
    assert refusal(path) == "archive 1 refused: file has more than one name"


def test_a_directory_that_others_can_change_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = archive(home)
    message = "archive 1 refused: directory in path is writable by other users"

    home.chmod(0o777)
    assert refusal(path) == message
    # The same rule holds further up.
    (home / "a" / "b").mkdir(parents=True)
    assert refusal(archive(home / "a" / "b")) == message

    home.chmod(0o775)
    monkeypatch.setattr(archive_files, "_is_private_group", lambda *_: False)
    assert refusal(path) == message
    monkeypatch.setattr(archive_files, "_is_private_group", lambda *_: True)
    assert read_all(open_archives([str(path)])["chat.jsonl"]) == CONTENT


def test_a_directory_of_another_user_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = archive(home)
    fake_status(monkeypatch, home.stat().st_ino, st_uid=os.geteuid() + 1)

    assert refusal(path) == (
        "archive 1 refused: directory in path belongs to another user"
    )


def test_a_sticky_directory_needs_a_trusted_next_entry(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = archive(home)
    home.chmod(0o1777)
    assert read_all(open_archives([str(path)])["chat.jsonl"]) == CONTENT

    fake_status(monkeypatch, path.stat().st_ino, st_uid=os.geteuid() + 1)
    assert refusal(path) == (
        "archive 1 refused: file or directory in path belongs to another user"
    )


@pytest.mark.parametrize(
    ("error", "accepted"),
    [(None, False), (errno.ENODATA, True), (errno.ENOTSUP, True), (errno.EIO, False)],
)
def test_access_lists_of_group_writable_directories(
    home: Path, monkeypatch: pytest.MonkeyPatch, error: int | None, accepted: bool
) -> None:
    path = archive(home)
    home.chmod(0o775)
    monkeypatch.setattr(archive_files, "_is_private_group", lambda *_: True)
    seen: list[str] = []

    def getxattr(target: str, name: str) -> bytes:
        seen.append(name)
        assert os.path.samefile(target, home)
        if error is not None:
            raise OSError(error, "scripted")
        return b"entries"

    monkeypatch.setattr(os, "getxattr", getxattr)

    if accepted:
        assert read_all(open_archives([str(path)])["chat.jsonl"]) == CONTENT
    else:
        refusal(path)
    assert seen == ["system.posix_acl_access"]
    # Without the group write bit, no entry of a list can grant writing.
    home.chmod(0o755)
    seen.clear()
    open_archives([str(path)])
    assert seen == []


def grant(directory: Path, user: int) -> None:
    """Let another user write to a directory through a real access list."""
    entries = [(0x01, 7, -1), (0x02, 7, user), (0x04, 7, -1), (0x10, 7, -1)]
    entries.append((0x20, 5, -1))
    value = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHi", *entry) for entry in entries
    )
    try:
        os.setxattr(directory, "system.posix_acl_access", value)
    except OSError as error:
        if error.errno != errno.ENOTSUP:
            raise
        pytest.skip("the file system has no access lists")


def private(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a directory writable for the user's own group and nobody else."""
    home.chmod(0o775)
    if not archive_files._is_private_group(home.stat().st_gid, os.geteuid()):
        # The user of this machine shares a group. Only the list matters here.
        monkeypatch.setattr(archive_files, "_is_private_group", lambda *_: True)


def test_a_real_access_list_for_another_user_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch, opened: list[tuple[object, int]]
) -> None:
    path = archive(home)
    private(home, monkeypatch)
    assert read_all(open_archives([str(path)])["chat.jsonl"]) == CONTENT
    opened.clear()

    grant(home, 65534)
    # The mode bits look the same as before.
    assert stat.S_IMODE(home.stat().st_mode) == 0o775
    assert refusal(path) == (
        "archive 1 refused: directory in path is writable by other users"
    )
    assert opened == []


@pytest.mark.parametrize("access", ["everyone", "group", "list"])
def test_repeated_renames_by_another_user_are_refused_before_any_read(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    opened: list[tuple[object, int]],
    access: str,
) -> None:
    """Two directories trade places before and after every step of the walk."""
    shared = home / "shared"
    (shared / "a").mkdir(parents=True)
    (shared / "b").mkdir()
    path, other = archive(shared / "a"), archive(shared / "b")
    other.write_bytes(b"outside\n")
    if access == "everyone":
        shared.chmod(0o777)
    elif access == "group":
        shared.chmod(0o775)
        monkeypatch.setattr(archive_files, "_is_private_group", lambda *_: False)
    else:
        private(shared, monkeypatch)
        grant(shared, 65534)
    renames = 0

    def trade() -> None:
        nonlocal renames
        renames += 1
        (shared / "a").rename(shared / "c")
        (shared / "b").rename(shared / "a")
        (shared / "c").rename(shared / "b")

    def around(real: Callable[..., Any]) -> Callable[..., Any]:
        def traded(*arguments: Any, **options: Any) -> Any:
            trade()
            try:
                return real(*arguments, **options)
            finally:
                trade()

        return traded

    monkeypatch.setattr(os, "open", around(os.open))
    monkeypatch.setattr(os, "fstat", around(os.fstat))
    for _ in range(3):
        assert refusal(path) == (
            "archive 1 refused: directory in path is writable by other users"
        )
    assert renames > 20
    assert opened == []


def test_only_the_users_own_group_is_private(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = [
        SimpleNamespace(pw_name="me", pw_uid=7, pw_gid=70),
        SimpleNamespace(pw_name="you", pw_uid=8, pw_gid=80),
    ]
    members: list[str] = []
    monkeypatch.setattr(archive_files.pwd, "getpwuid", lambda _uid: accounts[0])
    monkeypatch.setattr(archive_files.pwd, "getpwall", lambda: accounts)
    monkeypatch.setattr(
        archive_files.grp, "getgrgid", lambda _gid: SimpleNamespace(gr_mem=members)
    )

    assert archive_files._is_private_group(70, 7)
    assert not archive_files._is_private_group(80, 7)
    members[:] = ["me"]
    assert archive_files._is_private_group(70, 7)
    members[:] = ["me", "you"]
    assert not archive_files._is_private_group(70, 7)
    members.clear()
    accounts[1].pw_gid = 70
    assert not archive_files._is_private_group(70, 7)


def test_unknown_accounts_are_a_refusal(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = archive(home)
    home.chmod(0o775)

    def missing(_uid: int) -> None:
        raise KeyError

    monkeypatch.setattr(archive_files.pwd, "getpwuid", missing)
    assert "cannot be opened safely" in refusal(path)


SWAPS = {
    "link": lambda path, other: path.symlink_to(other),
    "fifo": lambda path, _other: os.mkfifo(path),
    "file": lambda path, other: other.rename(path),
}


@pytest.mark.parametrize("swap", SWAPS)
@pytest.mark.parametrize("step", range(4))
def test_swaps_between_any_two_steps_pin_one_regular_file(
    home: Path, monkeypatch: pytest.MonkeyPatch, swap: str, step: int
) -> None:
    """The operator's own processes may race; no link or device is ever opened."""
    path = archive(home)
    outside = archive(home.parent, "outside.jsonl")
    outside.write_bytes(b"outside\n")
    real_open, real_status = os.open, os.fstat
    count = 0

    def maybe_swap() -> None:
        nonlocal count
        if count == step:
            path.unlink()
            SWAPS[swap](path, outside)
        count += 1

    def racing_open(target: str, flags: int, **kwargs: int) -> int:
        if target == "chat.jsonl":
            maybe_swap()
        descriptor = real_open(target, flags, **kwargs)
        if target == "chat.jsonl":
            maybe_swap()
        if not flags & os.O_PATH:
            assert stat.S_ISREG(real_status(descriptor).st_mode)
        return descriptor

    def racing_status(descriptor: int) -> os.stat_result:
        info = real_status(descriptor)
        if stat.S_ISREG(info.st_mode):
            maybe_swap()
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", racing_open)
        patch.setattr(os, "fstat", racing_status)
        try:
            pinned = open_archives([str(path)])["chat.jsonl"]
        except ArchiveRefusedError:
            return
    assert read_all(pinned) in {CONTENT, b"outside\n"}
    assert swap == "file" or read_all(pinned) == CONTENT


def test_a_file_that_changes_during_the_open_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, other = archive(home), archive(home, "other.jsonl")
    real = os.open

    def redirected(target: str, flags: int, **kwargs: int) -> int:
        return real(target if flags & os.O_PATH else str(other), flags, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", redirected)
        assert refusal(path) == "archive 1 refused: file changed while it was opened"
