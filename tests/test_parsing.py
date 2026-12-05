# SPDX-License-Identifier: MIT

from __future__ import annotations

import pytest

from chat_downloader.sites.youtube.parsing import _get_simple_text
from chat_downloader.utils.color_utils import argb_int_to_rgba, rgba_to_hex

# ---------------------------------------------------------------------------
# YouTube parsing
# ---------------------------------------------------------------------------


def test_get_simple_text_absent() -> None:
    assert _get_simple_text({"otherField": "value"}) is None


@pytest.mark.parametrize(
    ("argb", "expected_hex"),
    [
        (0xFFFF0000, "#ff0000ff"),  # Red
        (0xFF00FF00, "#00ff00ff"),  # Green
        (0xFF0000FF, "#0000ffff"),  # Blue
        (0xFFFFFFFF, "#ffffffff"),  # White
        (0xFF000000, "#000000ff"),  # Black
    ],
)
def test_color_conversion(argb: int, expected_hex: str) -> None:
    assert rgba_to_hex(argb_int_to_rgba(argb)) == expected_hex
