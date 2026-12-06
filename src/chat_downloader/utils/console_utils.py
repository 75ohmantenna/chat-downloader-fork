# SPDX-License-Identifier: MIT

"""Console output and encoding detection helpers."""

from __future__ import annotations

import codecs
import contextlib
import io
import locale
import sys
from typing import Any, cast

# Windows console constants
STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12
FILE_TYPE_CHAR = 0x0002
FILE_TYPE_REMOTE = 0x8000
MAX_BMP_CODEPOINT = 0xFFFF
WINDOWS_CONSOLE_BUFFER_SIZE = 1024
WINDOWS_CONSOLE_MAX_WRITE_FAILURES = 3

# Windows output handle mapping
WIN_OUTPUT_IDS = {
    1: STD_OUTPUT_HANDLE,
    2: STD_ERROR_HANDLE,
}


def preferredencoding() -> str:
    """Return the preferred locale encoding, falling back to UTF-8.

    Returns the best encoding scheme for the system, based on
    ``locale.getpreferredencoding()`` and some further tweaks.
    """
    try:
        pref = locale.getpreferredencoding()
        "TEST".encode(pref)
    except (LookupError, UnicodeError):
        pref = "utf-8"

    return pref


def _get_windows_console_handle(out: Any) -> Any:
    """Return the Windows console handle for an output stream.

    Args:
        out: Output stream to inspect.
    """
    import ctypes
    import ctypes.wintypes

    try:
        fileno = out.fileno()
    except (AttributeError, io.UnsupportedOperation):
        return None

    if fileno not in WIN_OUTPUT_IDS:
        return None

    # ctypes.WINFUNCTYPE and ctypes.windll are Windows-only;
    # absent from non-Windows ctypes stubs.
    GetStdHandle = ctypes.WINFUNCTYPE(  # noqa: N806 — Windows API name
        ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD
    )(
        ("GetStdHandle", ctypes.windll.kernel32),
    )

    return GetStdHandle(WIN_OUTPUT_IDS[fileno])


def _is_valid_console(handle: Any) -> bool:
    """Return whether a handle refers to a Windows console.

    Args:
        handle: Windows console handle.
    """
    import ctypes
    import ctypes.wintypes

    INVALID_HANDLE_VALUE = ctypes.wintypes.DWORD(-1).value  # noqa: N806 — Windows API constant name

    if handle == INVALID_HANDLE_VALUE or handle is None:
        return False

    # ctypes.WINFUNCTYPE and ctypes.windll are Windows-only;
    # absent from non-Windows ctypes stubs.
    GetFileType = ctypes.WINFUNCTYPE(  # noqa: N806 — Windows API name
        ctypes.wintypes.DWORD, ctypes.wintypes.DWORD
    )(
        ("GetFileType", ctypes.windll.kernel32),
    )

    GetConsoleMode = ctypes.WINFUNCTYPE(  # noqa: N806 — Windows API name
        ctypes.wintypes.BOOL,
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    )(("GetConsoleMode", ctypes.windll.kernel32))

    file_type = GetFileType(handle) & ~FILE_TYPE_REMOTE
    if file_type != FILE_TYPE_CHAR:
        return False

    return bool(GetConsoleMode(handle, ctypes.byref(ctypes.wintypes.DWORD())))


def _find_next_nonbmp_position(s: str) -> int:
    """Return the next non-BMP character index, or the string length.

    Args:
        s: String to search.
    """
    try:
        return next(i for i, c in enumerate(s) if ord(c) > MAX_BMP_CODEPOINT)
    except StopIteration:
        return len(s)


def _write_to_windows_console(
    handle: Any, text: str, *, skip_errors: bool = True
) -> bool:
    """Write text to a Windows console through ``WriteConsoleW``.

    Args:
        handle: Windows console handle.
        text: Text to write.
        skip_errors: Retry failures and allow fallback if no text was written.

    Raises:
        OSError: A write fails with retries disabled, or repeated failures
            leave partially written output.
    """
    import ctypes
    import ctypes.wintypes

    # ctypes.WINFUNCTYPE and ctypes.windll are Windows-only;
    # absent from non-Windows ctypes stubs.
    WriteConsoleW = ctypes.WINFUNCTYPE(  # noqa: N806 — Windows API name
        ctypes.wintypes.BOOL,
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.LPWSTR,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.wintypes.DWORD),
        ctypes.wintypes.LPVOID,
    )(("WriteConsoleW", ctypes.windll.kernel32))

    written = ctypes.wintypes.DWORD(0)
    consecutive_failures = 0
    wrote_any = False

    while text:
        next_nonbmp = _find_next_nonbmp_position(text)
        count = min(next_nonbmp, WINDOWS_CONSOLE_BUFFER_SIZE)

        ret = WriteConsoleW(
            handle,
            text,
            count or 2,
            ctypes.byref(written),
            None,
        )

        if ret == 0:
            if not skip_errors:
                msg = "Failed to write string"
                raise OSError(msg)
            consecutive_failures += 1
            if consecutive_failures >= WINDOWS_CONSOLE_MAX_WRITE_FAILURES:
                if wrote_any:
                    msg = "Windows console write failed after partial output"
                    raise OSError(msg)
                return False
            continue

        consecutive_failures = 0
        wrote_any = True

        if not count:  # We just wrote a non-BMP character
            if written.value != 2:
                msg_0 = (
                    f"Expected 2 code units for non-BMP character, got {written.value}"
                )
                raise RuntimeError(msg_0)
            text = text[1:]
        else:
            if written.value <= 0:
                msg_0 = "WriteConsoleW reported zero characters written"
                raise RuntimeError(msg_0)
            text = text[written.value :]

    return True


def _windows_write_string(
    s: str, out: Any, *, skip_errors: bool = True, flush: bool = False
) -> bool:
    """Write a string to a Windows console using special API methods.

    Returns True if the string was written using the Windows console API, False
    if it has yet to be written (i.e. the normal path should be used).
    """
    # Adapted from http://stackoverflow.com/a/3259271/35070

    handle = _get_windows_console_handle(out)
    if handle is None:
        return False

    if not _is_valid_console(handle):
        return False

    if flush and hasattr(out, "flush"):
        out.flush()
    return _write_to_windows_console(handle, s, skip_errors=skip_errors)


def safe_print(
    *objects: object,
    sep: str = " ",
    end: str = "\n",
    out: Any = None,
    encoding: str | None = None,
    flush: bool = False,
) -> None:
    """Print objects to stdout safely across platforms.

    Handles Windows encoding issues that arise with emoji and non-UTF-8
    characters while preserving the destination's text encoder state.
    An explicit encoding reconfigures a buffered text destination when needed.
    """
    output_string = sep.join(str(x) for x in objects) + end

    if out is None:
        out = sys.stdout

    if sys.platform == "win32" and encoding is None and hasattr(out, "fileno"):
        if _windows_write_string(output_string, out, flush=flush):
            return

    if hasattr(out, "buffer"):
        current_encoding = getattr(out, "encoding", None) or preferredencoding()
        enc = encoding or current_encoding
        if encoding is not None and (
            codecs.lookup(enc).name != codecs.lookup(current_encoding).name
        ):
            cast("io.TextIOWrapper", out).reconfigure(encoding=enc)
        # A failed write can advance a stateful encoder without emitting bytes.
        # Escape first, then let the destination own its single encoder lifetime.
        output_string = output_string.encode(enc, "backslashreplace").decode(enc)
    out.write(output_string)

    if flush and hasattr(out, "flush"):
        out.flush()


def stdin_is_interactive() -> bool:
    """Treat detached or closed input as noninteractive."""
    try:
        return sys.stdin.isatty()
    except (OSError, ValueError, AttributeError):
        return False


def pause(text: str = "Press Enter to continue...") -> None:
    """Prompt on stderr and wait for Enter when stdin is interactive.

    Args:
        text: Prompt text displayed to the user.
    """
    if stdin_is_interactive():
        print(text, end="", file=sys.stderr, flush=True)
        with contextlib.suppress(EOFError):
            input()
