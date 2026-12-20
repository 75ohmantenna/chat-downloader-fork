# SPDX-License-Identifier: MIT

"""Provider-neutral capability defaults on BaseChatDownloader.

The runtime asks the site to classify statuses, select live formats and
identify checkpoint overrides. Each provider can override individual defaults.
"""

from __future__ import annotations

from chat_downloader.sites.base import BaseChatDownloader


class _BareSite(BaseChatDownloader):
    """A site that inherits every capability default."""


def test_is_live_status_defaults_to_false() -> None:
    site = _BareSite()

    # Base _LIVE_STATUSES is empty, so nothing counts as live.
    assert site.is_live_status("live") is False
    assert site.is_live_status("past") is False
    assert site.is_live_status(None) is False


def test_completed_replay_status_defaults_to_completed() -> None:
    site = _BareSite()

    assert site.is_completed_replay_status("completed") is True
    assert site.is_completed_replay_status("live") is False
    assert site.is_completed_replay_status("past") is False
    assert site.is_completed_replay_status(None) is False


def test_checkpoint_key_defaults_to_no_override() -> None:
    assert _BareSite().get_checkpoint_key({"message_id": "id"}) is None


def test_resolve_live_format_defaults_to_identity() -> None:
    site = _BareSite()

    assert site.resolve_live_format("default") == "default"
    assert site.resolve_live_format("24_hour") == "24_hour"
