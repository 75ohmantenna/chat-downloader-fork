# SPDX-License-Identifier: MIT

"""Color conversion for chat message fields."""

from __future__ import annotations


def argb_to_rgba_hex(argb: int) -> str:
    """Convert a packed ARGB integer to a lowercase ``#rrggbbaa`` string.

    Args:
        argb: Packed ARGB integer. Only its low 32 bits are used.
    """
    rgba = ((argb & 0xFFFFFF) << 8) | ((argb >> 24) & 0xFF)
    return f"#{rgba:08x}"
