# SPDX-License-Identifier: MIT

"""Exercise native console output in a child with its own Windows console."""

from __future__ import annotations

import json
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

from chat_downloader.utils.console_utils import safe_print

_TEXT = "[café 漢字 😀 end]"


def _read_console_output() -> dict[str, str]:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Coord(ctypes.Structure):
        _fields_ = [("x", wintypes.SHORT), ("y", wintypes.SHORT)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_mode = kernel.GetConsoleMode
    get_mode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    get_mode.restype = wintypes.BOOL
    set_cursor = kernel.SetConsoleCursorPosition
    set_cursor.argtypes = (wintypes.HANDLE, Coord)
    set_cursor.restype = wintypes.BOOL
    read_cells = kernel.ReadConsoleOutputCharacterW
    read_cells.argtypes = (
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        Coord,
        ctypes.POINTER(wintypes.DWORD),
    )
    read_cells.restype = wintypes.BOOL

    output = msvcrt.get_osfhandle(sys.stdout.fileno())
    if not get_mode(output, ctypes.byref(wintypes.DWORD())):
        raise ctypes.WinError(ctypes.get_last_error())

    observed = {}
    with Path("CONOUT$").open("rb", buffering=0) as console:
        reader = msvcrt.get_osfhandle(console.fileno())
        for row, name in enumerate(("safe_print", "text_stream")):
            position = Coord(0, row)
            if not set_cursor(output, position):
                raise ctypes.WinError(ctypes.get_last_error())
            if name == "safe_print":
                safe_print(_TEXT, end="", flush=True)
            else:
                sys.stdout.write(_TEXT)
                sys.stdout.flush()
            buffer = ctypes.create_unicode_buffer(80)
            size = wintypes.DWORD()
            if not read_cells(reader, buffer, 80, position, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            observed[name] = buffer[: size.value].rstrip(" ")
    return observed


@pytest.mark.skipif(sys.platform != "win32", reason="requires a native Windows console")
def test_native_windows_console_output(tmp_path: Path) -> None:
    report = tmp_path / "console-report.json"
    child = subprocess.run(  # noqa: S603 — fixed Python interpreter and test helper
        [sys.executable, "-E", str(Path(__file__).resolve()), str(report)],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
        timeout=30,
        check=False,
    )
    detail = report.read_text(encoding="utf-8") if report.exists() else "no report"
    assert child.returncode == 0, detail
    assert json.loads(detail) == {"safe_print": _TEXT, "text_stream": _TEXT}


if __name__ == "__main__":
    report = Path(sys.argv[1])
    try:
        report.write_text(json.dumps(_read_console_output()), encoding="utf-8")
    except Exception:
        report.write_text(traceback.format_exc(), encoding="utf-8")
        raise
