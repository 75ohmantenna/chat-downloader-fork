# SPDX-License-Identifier: MIT

"""Shared infrastructure for the models package.

Provides model validation, CLI metadata and defaults, and the DEFAULT_*
constants re-exported via :mod:`chat_downloader.models`.
"""

from __future__ import annotations

import dataclasses
import math
from typing import Any

DEFAULT_MAX_ATTEMPTS: int = 15
DEFAULT_MESSAGE_RECEIVE_TIMEOUT: float = 1.0
DEFAULT_BUFFER_SIZE: int = 4096


def _validate_finite_number(
    name: str,
    value: object,
    *,
    positive: bool,
    allow_none: bool,
) -> None:
    """Validate a numeric model field that must be representable as a float."""
    if value is None and allow_none:
        return
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            finite = math.isfinite(value)
        except OverflowError:
            msg = f"{name} must be within the floating-point range"
            raise ValueError(msg) from None
        if finite and (not positive or value > 0):
            return
    qualifier = "finite positive number" if positive else "finite number"
    suffix = " or None" if allow_none else ""
    msg = f"{name} must be a {qualifier}{suffix}, got {value!r}"
    raise ValueError(msg)


def _cli_metadata(
    description: str, group: str = "general", flags: list[str] | None = None
) -> dict[str, Any]:
    """Build dataclass metadata containing the CLI option description.

    Args:
        description: Help text shown in ``--help`` output.
        group: Declarative argument-group ownership label.
        flags: Additional short-form flags, such as ``["-s"]``.
    """
    m: dict[str, Any] = {"help": description, "group": group}
    if flags:
        m["flags"] = flags
    return {"cli": m}


def get_field_default(f: dataclasses.Field[Any]) -> Any:
    """Return the default value for a dataclass field.

    Calls ``default_factory`` if present; returns ``None`` for fields with no
    default (which should not appear on public dataclasses here).
    """
    if f.default is not dataclasses.MISSING:
        return f.default
    if f.default_factory is not dataclasses.MISSING:
        return f.default_factory()
    return None
