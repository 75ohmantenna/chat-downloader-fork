# SPDX-License-Identifier: MIT

"""Pusher transport for descriptors negotiated by the public website client."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from chat_downloader.utils.json_types import get_str
from chat_downloader.utils.retrieval_policy import active_policy

from .constants import PUSHER_SUBSCRIPTION_SUCCEEDED
from .websocket_transport import KickPusherTransport, SubscriptionAck

if TYPE_CHECKING:
    from collections.abc import Callable

    from chat_downloader.utils.json_types import JSONDict

    from .websocket_transport import _PusherConnector


class _NegotiatedPusherTransport(KickPusherTransport):
    """Require confirmation of every public subscription before its deadline."""

    def __init__(
        self,
        *,
        url: str | None = None,
        proxy_url: str | None = None,
        connector: _PusherConnector | None = None,
        diagnostic_callback: Callable[[str], None] | None = None,
    ) -> None:
        """Track pending public feed acknowledgements."""
        super().__init__(
            url=url,
            proxy_url=proxy_url,
            connector=connector,
            diagnostic_callback=diagnostic_callback,
        )
        self._pending_subscriptions: dict[str, float] = {}

    def subscribe_channels(self, channels: list[str]) -> None:
        """Register deadlines before commands can be acknowledged."""
        self._pending_subscriptions.update(
            dict.fromkeys(channels, time.monotonic() + 10.0)
        )
        super().subscribe_channels(channels)

    def recv(self) -> JSONDict | None:
        """Reject a connection that silently fails to subscribe to any feed."""
        if any(
            time.monotonic() >= value for value in self._pending_subscriptions.values()
        ):
            self.delivery.take_end()
            msg = "Kick public Pusher subscription acknowledgement timed out."
            raise ConnectionError(msg)
        frame = super().recv()
        if frame is not None and frame.get("event") == PUSHER_SUBSCRIPTION_SUCCEEDED:
            channel = get_str(frame, "channel")
            pending = self._pending_subscriptions.pop(channel, None)
            # Only a policy tells replies to own commands from other frames.
            if pending is not None and active_policy() is not None:
                return SubscriptionAck(frame)
        return frame
