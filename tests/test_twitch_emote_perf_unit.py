# SPDX-License-Identifier: MIT

"""Emote image-list cache reuse contracts."""

from __future__ import annotations

import pytest

from chat_downloader.sites.twitch.parsing.message_emotes import (
    _generate_emote_image_list,
    _parse_emotes,
)

# ---------------------------------------------------------------------------
# _generate_emote_image_list: cache reuse
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_emote_cache() -> None:
    # Clear cache before each test so tests are independent
    _generate_emote_image_list.cache_clear()


def test_cached_returns_same_object() -> None:
    """Second call with same emote_id must return the exact same object."""
    first = _generate_emote_image_list("25")
    second = _generate_emote_image_list("25")
    assert first is second


# ---------------------------------------------------------------------------
# _parse_emotes: correctness
# ---------------------------------------------------------------------------


def test_no_emotes_returns_empty_list() -> None:
    result = _parse_emotes("no-emote-tag-here")
    assert result == []
