# SPDX-License-Identifier: MIT

from __future__ import annotations

from chat_downloader.sites.youtube.parsing import _get_simple_text

# ---------------------------------------------------------------------------
# YouTube parsing
# ---------------------------------------------------------------------------


def test_get_simple_text_absent() -> None:
    assert _get_simple_text({"otherField": "value"}) is None
