# SPDX-License-Identifier: MIT

"""Kick requests that never end, for real child processes.

``program`` returns the production bootstrap with one addition: the child reaches
the scripted network of ``tests.mcp_web``, in which one kind of request blocks.
All clients, transports and reader threads are real.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from chat_downloader.sites.kick import public_transport
from tests.mcp_children import with_setup
from tests.mcp_web import KickSocket, Web, kick_frame, kick_live_chat

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_REALTIME = "/api/v1/realtime"
_CHAT = f"{_REALTIME}/channels/123/chat/connection"
_TOKEN = f"{_REALTIME}/auth/connection"
_VIEWERS = "/current-viewers"
MODES = ("viewers", "renewal", "reconnect")


def program(mode: str, log: Path) -> str:
    """Return the worker's bootstrap; the log tells when a request blocks."""
    return with_setup(
        f"from tests.mcp_kick import install\ninstall({mode!r}, {str(log)!r})\n"
    )


def install(mode: str, log: str) -> None:
    """Script the network of this child process."""
    patch = pytest.MonkeyPatch()
    web = Web(patch)
    kick_live_chat(web, kick_frame(1))

    def block(path: str, *, after: int = 0) -> None:
        """Let a request hang like a transfer that ignores its timeout."""
        answer = web.kick[path]
        calls: Counter[str] = Counter()

        def request(parameters: Mapping[str, Any]) -> object:
            calls[path] += 1
            if calls[path] <= after:
                return answer(parameters)
            Path(log).write_text(mode, encoding="utf-8")
            time.sleep(3600)
            return None

        web.kick[path] = request

    _MODES[mode](web, patch, block)


def _viewers(_web: Web, _patch: pytest.MonkeyPatch, block: Callable[..., None]) -> None:
    """Block the snapshot of the public state, on its own thread."""
    block(_VIEWERS)


def _renewal(web: Web, patch: pytest.MonkeyPatch, block: Callable[..., None]) -> None:
    """Block the renewal of a token that soon expires, on the reader's thread."""
    credentials = {"url": "wss://realtime.a.platform.kick.com/connection/websocket"}
    connections = [{"provider": "centrifugo", "credentials": credentials}]
    descriptor = {"data": {"mode": "websocket", "connections": connections}}
    for path in (_CHAT, f"{_REALTIME}/connection"):
        web.kick[path] = lambda _parameters: descriptor
    web.kick[_TOKEN] = lambda _parameters: {"data": {"token": "token"}}

    def connect(*_arguments: object, **_options: object) -> CentrifugoSocket:
        web.sockets.append(CentrifugoSocket(web, chat=not web.sockets))
        return web.sockets[-1]

    patch.setattr(public_transport, "_default_connector", connect)
    # Both connections need a token before the first one expires.
    block(_TOKEN, after=2)


def _reconnect(
    web: Web, _patch: pytest.MonkeyPatch, block: Callable[..., None]
) -> None:
    """Block the negotiation after a connection broke, on the consumer's thread."""
    web.kick_connections[0] += [0.5, OSError("closed")]
    block(_CHAT, after=1)


_MODES = {"viewers": _viewers, "renewal": _renewal, "reconnect": _reconnect}
assert tuple(_MODES) == MODES


class CentrifugoSocket(KickSocket):
    """Speak the other protocol; only the chat's token expires early."""

    def send(self, data: str) -> None:
        self.sent.append(data)
        command = json.loads(data)
        if "connect" in command:
            lease = {"expires": self.chat, "ttl": 1}
            self._recv_results.append(
                json.dumps({"id": command["id"], "connect": lease})
            )
        elif "subscribe" in command:
            reply = {"id": command["id"], "subscribe": {}}
            self._recv_results.append(json.dumps(reply))
            if self.chat:
                message = json.loads(kick_frame(1))
                push = {"channel": message.pop("channel"), "pub": {"data": message}}
                self._recv_results.append(json.dumps({"push": push}))
