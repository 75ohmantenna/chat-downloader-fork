# SPDX-License-Identifier: MIT

"""Provider input that costs as much memory as possible, for real child processes.

``program`` returns the production bootstrap with one addition: the child reaches
a scripted network instead of a provider. All parsers and clients are real.
"""

from __future__ import annotations

import base64
import json
import time
from typing import TYPE_CHECKING, Any

import pytest

from chat_downloader.sites.kick import public_transport, websocket_transport
from tests.mcp_children import with_setup
from tests.mcp_web import (
    KICK_LIVE,
    KICK_REPLAY,
    TWITCH_LIVE,
    TWITCH_REPLAY,
    YOUTUBE_LIVE,
    YOUTUBE_REPLAY,
    Web,
    irc_message,
    kick_frame,
    kick_live_chat,
    kick_replay,
    twitch_comment,
    twitch_live,
    twitch_replay,
    youtube_action,
)
from tests.youtube_third_helpers import item_action

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

MIB = 1024 * 1024
_MANY = 200


def program(load: str) -> str:
    """Return the worker's bootstrap with the network of one load."""
    return with_setup(f"from tests.mcp_loads import install\ninstall({load!r})\n")


def install(load: str) -> None:
    """Script the network of this child process."""
    LOADS[load][1](Web(pytest.MonkeyPatch()))


# --- Twitch -----------------------------------------------------------------


def _overlapping_emotes(web: Web) -> None:
    """Send lines in which each emote covers almost the whole text."""
    text = "\N{GRINNING FACE}" * 100_000
    emotes = "/".join(f"{number}:1-99998" for number in range(2_000))
    lines = [irc_message(number, text) for number in range(20)]
    assert "emotes=;" in lines[0]
    twitch_live(web, [line.replace("emotes=;", f"emotes={emotes};") for line in lines])


def _repeated_badges(web: Web) -> None:
    badges = [
        {"id": f"b{number}", "setID": f"set{number}", "version": "1"}
        for number in range(50_000)
    ]
    message = {
        "fragments": [{"text": "x", "emote": None}] * 20_000,
        "userBadges": badges,
        "userColor": None,
    }
    pages = [[twitch_comment(number, message=message)] for number in range(_MANY)]
    twitch_replay(web, *pages)


def _repeated_badge_urls(web: Web, badges: int = 50_000) -> None:
    """Let many badges share one long image address without a scheme.

    The parser completes the address for each image of each badge.
    """
    address = "//static-cdn.jtvnw.net/" + "x" * 100_000
    badge = {
        "id": base64.b64encode(b"vip;1;").decode(),
        "setID": "vip",
        "version": "1",
    }
    images = {f"image{size}x": address for size in (1, 2, 4)}
    web.twitch["GlobalBadges"] = lambda _variables: {"badges": [badge | images]}
    message = {
        "fragments": [{"text": "x", "emote": None}],
        "userBadges": [badge] * badges,
        "userColor": None,
    }
    pages = [[twitch_comment(number, message=message)] for number in range(_MANY)]
    twitch_replay(web, *pages)


# --- YouTube ----------------------------------------------------------------


def _paid_events(web: Web) -> None:
    """Repeat a page of paid messages that consist of custom emotes."""
    thumbnails = [{"url": f"https://yt3.ggpht.com/{n}", "width": n} for n in range(20)]
    emoji = {
        "emojiId": "e",
        "shortcuts": [":e:"],
        "isCustomEmoji": True,
        "image": {"thumbnails": thumbnails},
    }

    def page(number: int) -> Callable[[], list[Any]]:
        return lambda: [
            item_action(
                "liveChatPaidMessageRenderer",
                {
                    "id": f"p{number}-{index}",
                    "timestampUsec": "1767225600000000",
                    "authorExternalChannelId": "UC1",
                    "authorName": {"simpleText": "viewer"},
                    "purchaseAmountText": {"simpleText": "$5.00"},
                    "message": {"runs": [{"emoji": emoji}] * 100},
                },
            )
            for index in range(40)
        ]

    web.youtube_pages["liveliveliv"] = [page(number) for number in range(_MANY)]


def _wide_objects(web: Web) -> None:
    """Send objects with many short keys, just below the ceiling for one body."""
    keys = {chr(0x10000 + number): {} for number in range(400_000)}
    action = youtube_action(1, replay=True)
    web.youtube_pages["replayrepla"] = [[action, keys]] * _MANY


def _large_tokens(web: Web, size: int = 7_000_000) -> None:
    """Let each page name the next one with a token that is almost a whole body.

    One wide character makes each character of a string in memory need four bytes.
    """
    web.youtube_token_padding = "\N{GRINNING FACE}" + "x" * size
    web.youtube_pages["replayrepla"] = [
        [youtube_action(number, replay=True)] for number in range(_MANY)
    ]


# --- Kick -------------------------------------------------------------------


def _distinct_emotes(web: Web) -> None:
    text = "".join(f"[emote:{number}:e]" for number in range(300_000))
    kick_live_chat(web, *[kick_frame(number, text) for number in range(8)] * 5)


def _nested_lists(web: Web) -> None:
    """Send frames that are lists of lists, 100 deep."""
    deep = "[" * 100 + "]" * 100
    frame = f'{{"event":"x","data":[{",".join([deep] * 40_000)}]}}'
    kick_live_chat(web, *[frame] * 20)


def _full_queue(web: Web) -> None:
    """Send many large frames while the consumer still waits for old messages."""
    text = "x" * 200_000
    frames = [kick_frame(number, text) for number in range(60)]
    kick_live_chat(web, *frames * 30, recent=range(50), pin=0, viewers=5)
    path = "/api/v2/channels/123/messages"
    history = web.kick[path]

    def slow(parameters: Any) -> Any:
        time.sleep(1)
        return history(parameters)

    web.kick[path] = slow


def _nested_history(web: Web) -> None:
    kick_replay(web, *([1, 2, 3] for _ in range(_MANY)))
    path = "/api/v2/channels/123/messages"
    history = web.kick[path]
    metadata = json.loads("[" + "[[]]," * 1_000_000 + "[]]")

    def page(parameters: Any) -> Any:
        answer: Any = history(parameters)
        for message in answer["data"]["messages"]:
            message["metadata"] = metadata
        return answer

    web.kick[path] = page


class _EndlessHandshake:
    """Answer a WebSocket upgrade with one part that never ends."""

    # websocket-client asks for this private attribute before it closes a socket.
    _closed = False

    def __init__(self, beginning: bytes, rest: bytes) -> None:
        self.parts = self._parts(beginning, rest)

    @staticmethod
    def _parts(beginning: bytes, rest: bytes) -> Iterator[bytes]:
        for byte in beginning:
            yield bytes([byte])
        while True:
            yield rest

    def recv(self, size: int) -> bytes:
        return next(self.parts)[:size]

    def send(self, data: bytes) -> int:
        return len(data)

    sendall = send

    def gettimeout(self) -> float:
        return 1

    def settimeout(self, _timeout: float) -> None:
        """Accept any timeout, because no read ever waits."""

    def shutdown(self, _how: int) -> None:
        """Do nothing; the script has no other side."""

    close = shutdown


_CONNECT = public_transport._default_connector


def _endless(beginning: bytes, rest: bytes) -> Callable[[Web], None]:
    def install_handshake(web: Web) -> None:
        kick_live_chat(web)
        patch = pytest.MonkeyPatch()
        patch.setattr(public_transport, "_default_connector", _CONNECT)
        patch.setattr(
            websocket_transport,
            "open_proxied_tls_socket",
            lambda *_arguments, **_options: _EndlessHandshake(beginning, rest),
        )

    return install_handshake


_STATUS = b"HTTP/1.1 400 Bad Request\r\n"

LOADS: dict[str, tuple[str, Callable[[Web], None]]] = {
    "overlapping_emotes": (TWITCH_LIVE, _overlapping_emotes),
    "repeated_badges": (TWITCH_REPLAY, _repeated_badges),
    "repeated_badge_urls": (TWITCH_REPLAY, _repeated_badge_urls),
    "paid_events": (YOUTUBE_LIVE, _paid_events),
    "wide_objects": (YOUTUBE_REPLAY, _wide_objects),
    "large_tokens": (YOUTUBE_REPLAY, _large_tokens),
    "distinct_emotes": (KICK_LIVE, _distinct_emotes),
    "nested_lists": (KICK_LIVE, _nested_lists),
    "full_queue": (KICK_LIVE, _full_queue),
    "nested_history": (KICK_REPLAY, _nested_history),
    "handshake_line": (KICK_LIVE, _endless(_STATUS + b"X: ", b"x")),
    "handshake_body": (
        KICK_LIVE,
        _endless(_STATUS + b"Content-Length: 9999999999\r\n\r\n", b"x" * 65_536),
    ),
}
