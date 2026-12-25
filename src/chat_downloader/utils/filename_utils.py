# SPDX-License-Identifier: MIT

"""Output-template validation, path identity, and filename sanitization."""

from __future__ import annotations

import os
import re
from pathlib import Path
from string import Formatter

from chat_downloader.errors import InvalidParameter

# Match device names on the stem before the first dot, ignoring case.
_RESERVED_WINDOWS_NAMES_RE = re.compile(
    r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³]",
    re.IGNORECASE,
)

# Default UTF-8 budget for each metadata value before template expansion.
_MAX_FILENAME_BYTES = 200


def requested_output_names(output: str | list[str] | None) -> list[str]:
    """Wrap a single output name in a list.

    A missing or empty scalar gives an empty list.
    Return an explicit list unchanged, including empty entries and aliases.
    Callers must leave its contents and order intact.
    """
    if isinstance(output, list):
        return output
    return [output] if output else []


def output_path_identity(path: str | Path) -> tuple[object, ...]:
    """Identify existing aliases by inode, otherwise by canonical path."""
    canonical = os.path.normcase(os.path.realpath(path))
    try:
        info = Path(canonical).stat()
    except OSError:
        return ("path", canonical)
    return ("inode", info.st_dev, info.st_ino)


def validate_output_template(file_name: str) -> None:
    """Accept only simple title and id placeholders in an output path."""
    try:
        fields = Formatter().parse(file_name)
        for _literal, field, format_spec, conversion in fields:
            if field is not None and (
                field not in {"title", "id"} or format_spec or conversion
            ):
                msg = "Output paths support only {title} and {id} placeholders."
                raise InvalidParameter(msg)
    except ValueError as error:
        msg = f"Invalid output path placeholder: {error}"
        raise InvalidParameter(msg) from error


def sanitize_filename_component(text: str | None) -> str:
    """Sanitize one metadata value for use in a filename.

    Pass a single component. ``None`` returns an empty string. Replace path
    separators, Windows-forbidden characters and ASCII controls with
    underscores. Strip dots and spaces at both ends, leaving interior ``..``
    intact. If nothing remains, return an underscore immediately.

    Prefix recognized Windows device names with an underscore. Then limit the
    result to 200 UTF-8 bytes, dropping an incomplete final character.
    Truncation can leave a trailing dot or space, or a device name. Earlier
    checks do not run again.
    """
    if text is None:
        return ""

    # 1. Replace Windows-hostile characters and path separators
    result = re.sub(r'[\\/:*?"<>|]', "_", text)

    # 2. Replace ASCII control characters (0x00-0x1f, 0x7f)
    result = re.sub(r"[\x00-\x1f\x7f]", "_", result)

    # 3. Strip leading/trailing dots and spaces
    result = result.strip(". ")
    if not result:
        return "_"

    # 4. Prefix matching device names before truncation
    stem = result.partition(".")[0].rstrip(" ")
    if _RESERVED_WINDOWS_NAMES_RE.fullmatch(stem):
        result = "_" + result

    # 5. Truncate without keeping part of a character
    encoded = result.encode("utf-8")
    return encoded[:_MAX_FILENAME_BYTES].decode("utf-8", errors="ignore")
