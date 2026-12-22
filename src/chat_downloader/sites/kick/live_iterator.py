# SPDX-License-Identifier: MIT

"""Kick live transport cancellation during setup and streaming."""

from __future__ import annotations

from typing import TYPE_CHECKING

from chat_downloader.sites._live_iterator import LiveIterator

if TYPE_CHECKING:
    from .websocket_transport import _KickTransport


class KickLiveIterator(LiveIterator):
    """Close a cancelled Kick connection before advancing setup."""

    def close_if_stopped(self, transport: _KickTransport) -> bool:
        """Close this attempt if cancellation arrived during a setup step."""
        if not self.stopped.is_set():
            return False
        transport.close()
        return True
