# SPDX-License-Identifier: MIT

"""Scripted YouTube, Twitch and Kick behind the real provider code.

Only the network is replaced: HTTP below the sessions, the IRC socket and the
Kick WebSockets. Any request that a test did not script fails.
"""

from __future__ import annotations

import io
import json
import socket
import threading
from contextlib import suppress
from itertools import repeat
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from urllib3 import HTTPConnectionPool, HTTPResponse

from chat_downloader.sites.kick import api_client, public_state, realtime_connection
from chat_downloader.sites.kick import live_service as kick_live
from chat_downloader.sites.kick import public_transport as kick_transport
from chat_downloader.sites.kick.constants import (
    PUSHER_SUBSCRIBE,
    PUSHER_SUBSCRIPTION_SUCCEEDED,
)
from chat_downloader.sites.kick.public_state import KickPublicState
from chat_downloader.sites.twitch import irc_transport
from chat_downloader.sites.twitch.constants import IRC_ANONYMOUS_NICK
from tests.kick_helpers import (
    FakeKickSession,
    FakeResponse,
    FakeWebSocket,
    message_page,
    pusher_frame,
    raw_message,
)
from tests.twitch_third_helpers import gql_comment, irc_frame
from tests.youtube_third_helpers import item_action, response, submenu_item, watch_chat

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    import pytest

YOUTUBE_LIVE = "https://www.youtube.com/watch?v=liveliveliv"
YOUTUBE_REPLAY = "https://www.youtube.com/watch?v=replayrepla"
YOUTUBE_CLIP = "https://www.youtube.com/clip/ExampleClip"
YOUTUBE_CHANNEL = "https://www.youtube.com/@example"
TWITCH_LIVE = "https://www.twitch.tv/example"
TWITCH_REPLAY = "https://www.twitch.tv/videos/123"
TWITCH_CLIP = "https://clips.twitch.tv/ExampleClipSlug"
KICK_LIVE = "https://kick.com/example"
KICK_VIDEO_ID = "11111111-2222-3333-4444-555555555555"
KICK_REPLAY = f"https://kick.com/example/videos/{KICK_VIDEO_ID}"
KICK_CLIP_ID = "clip_01M0BHEHDAX2NEAGXG0DA8V9S5"
KICK_CLIP = f"https://kick.com/example/clips/{KICK_CLIP_ID}"
START = 1_767_225_600  # 2026-01-01T00:00:00Z
TITLE = "A private-looking title"

type Reply = tuple[int, object]


class Web:
    """Answer each request from a script and remember which ones were sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.requests: list[str] = []
        self.youtube_pages: dict[str, list[object]] = {}
        self.youtube_streams: list[str] = []
        self.youtube_final = True
        self.youtube_length = "60"
        self.youtube_clip: tuple[int, int] = (0, 0)
        self.youtube_clip_of = "replayrepla"
        self.youtube_ended: set[str] = set()
        self.youtube_token_padding = ""
        self.twitch: dict[str, Callable[[Mapping[str, Any]], object]] = {}
        self.kick: dict[str, Callable[[Mapping[str, Any]], object]] = {}
        self.irc: list[IrcServer] = []
        self.sockets: list[KickSocket] = []
        # Kick polls the channel's state on a thread of its own. Its event overtakes
        # chat that waits for a slow reader, unless the poll waits for the end.
        self.kick_state_waits = False
        self.released = threading.Event()
        web = self

        def urlopen(
            pool: HTTPConnectionPool, method: str, url: str, **options: Any
        ) -> HTTPResponse:
            address = f"{pool.host}{urlsplit(url).path}"
            web.requests.append(f"{method} {address}")
            if pool.host == "gql.twitch.tv":
                status, body = web._twitch(json.loads(options["body"]))
            elif pool.host == "www.youtube.com":
                status, body = web._youtube(address, urlsplit(url).query, options)
            else:
                message = f"unexpected request: {method} {address}"
                raise AssertionError(message)
            data = body if isinstance(body, str) else json.dumps(body)
            return HTTPResponse(
                body=io.BytesIO(data.encode()),
                status=status,
                headers={"Content-Type": "application/json"},
                preload_content=False,
                decode_content=False,
            )

        monkeypatch.setattr(HTTPConnectionPool, "urlopen", urlopen)

        class KickSession(FakeKickSession):
            def get(self, url: str, **kwargs: Any) -> FakeResponse:
                parts = urlsplit(url)
                web.requests.append(f"KICK {parts.netloc}{parts.path}")
                return FakeResponse(
                    payload=web.kick[parts.path](kwargs.get("params") or {})
                )

            post = get

        for module in (api_client, realtime_connection, public_state):
            monkeypatch.setattr(
                module, "create_kick_session", lambda **_options: KickSession()
            )

        snapshots = KickPublicState.snapshots

        def poll(
            state: KickPublicState,
            username: str,
            stopped: threading.Event,
            *arguments: Any,
            **options: Any,
        ) -> Iterator[Any]:
            if web.kick_state_waits:
                stopped.wait(30)
            return snapshots(state, username, stopped, *arguments, **options)

        monkeypatch.setattr(KickPublicState, "snapshots", poll)

        def connect(*_arguments: object, **_options: object) -> KickSocket:
            web.sockets.append(KickSocket(web, chat=len(web.sockets) % 2 == 0))
            return web.sockets[-1]

        monkeypatch.setattr(kick_transport, "_default_connector", connect)
        monkeypatch.setattr(kick_live, "_MIN_RECEIVE_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(
            irc_transport,
            "open_proxied_tls_socket",
            lambda *_arguments, **_options: web.irc[0].connect(),
        )
        # What each chat socket receives. None is the confirmation of the chat, and
        # a number is a pause in seconds.
        self.kick_connections: list[list[str | float | Exception | None]] = []

    def close(self) -> None:
        """Release everything that still waits."""
        self.released.set()
        for server in self.irc:
            server.close()

    # YouTube ---------------------------------------------------------------

    def _youtube(self, address: str, query: str, options: Mapping[str, Any]) -> Reply:
        if address.endswith("/watch"):
            video = parse_qs(query)["v"][0]
            assert video in self.youtube_pages
            length = "0" if video.startswith("live") else self.youtube_length
            return 200, _watch_page(video, length, final=self.youtube_final)
        if "/clip/" in address:
            return 200, _watch_page(
                self.youtube_clip_of, "60", final=True, clip=self.youtube_clip
            )
        if "/@example" in address:
            return 200, _streams_page(self.youtube_streams)
        if "/live_chat/get_live_chat" in address:
            token = json.loads(options["body"])["continuation"]
            return self._youtube_chat(*token.split(":")[:2])
        if address.endswith(("/live_chat", "/live_chat_replay")):
            token = parse_qs(query)["continuation"][0]
            chat = {"liveChatContinuation": {"header": _chat_header(token)}}
            return 200, _page({"continuationContents": chat})
        message = f"unexpected request: {address}"
        raise AssertionError(message)

    def _youtube_chat(self, video: str, page: str) -> Reply:
        pages = self.youtube_pages[video]
        number = int(page)
        actions = pages[number] if number < len(pages) else []
        if callable(actions):
            actions = actions()
        replay = video.startswith("replay")
        kind = "liveChatReplayContinuationData" if replay else "timedContinuationData"
        endless = not replay and video not in self.youtube_ended
        more = endless or number + 1 < len(pages)
        # The client then waits long enough for any test to end meanwhile.
        pause = 0 if number + 1 < len(pages) else 60_000
        token = f"{video}:{number + 1}:{self.youtube_token_padding}"
        following = {"continuation": token, "timeoutMs": pause}
        return 200, response(actions, continuations=[{kind: following}] if more else [])

    # Twitch ----------------------------------------------------------------

    def _twitch(self, operations: Any) -> Reply:
        if isinstance(operations, dict):
            # Only the clip lookup sends one query of its own.
            self.requests.append("Clip")
            return 200, {"data": self.twitch["Clip"](operations["variables"])}
        replies = []
        for operation in operations:
            name = operation["operationName"]
            answer = self.twitch.get(name, lambda _variables: {})
            self.requests.append(name)
            replies.append({"data": answer(operation.get("variables", {}))})
        return 200, replies


# --- YouTube ----------------------------------------------------------------


def youtube_action(number: int, text: str = "hello", *, replay: bool = False) -> Any:
    """Build one chat action; a replay adds the offset of ``number`` seconds."""
    renderer = {
        "id": f"y{number}",
        "timestampUsec": str((START + number) * 1_000_000),
        "authorExternalChannelId": f"UC{number % 2}",
        "authorName": {"simpleText": f"viewer{number % 2}"},
        "message": {"runs": [{"text": text}]},
    }
    action = item_action("liveChatTextMessageRenderer", renderer)
    if not replay:
        return action
    offset = str(number * 1000)
    return {
        "replayChatItemAction": {"videoOffsetTimeMsec": offset, "actions": [action]}
    }


def _chat_header(token: str) -> object:
    items = [submenu_item(token, title=title) for title in ("Top chat", "Live chat")]
    menu = {"sortFilterSubMenuRenderer": {"subMenuItems": items}}
    return {"liveChatHeaderRenderer": {"viewSelector": menu}}


def _watch_page(
    video: str, length: str, *, final: bool, clip: tuple[int, int] | None = None
) -> str:
    live = video.startswith("live")
    chat = {
        "header": _chat_header(f"{video}:0"),
        "continuations": [{"reloadContinuationData": {"continuation": f"{video}:0"}}],
        **({} if live else {"isReplay": True}),
    }
    player = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {
            "videoId": video,
            "title": TITLE,
            "lengthSeconds": length,
            "isLiveContent": True,
            **({"isLive": True} if live else {}),
            **({} if live or final else {"isPostLiveDvr": True}),
        },
        "microformat": {
            "playerMicroformatRenderer": {
                "liveBroadcastDetails": {
                    "isLiveNow": live,
                    "startTimestamp": "2026-01-01T00:00:00+00:00",
                    **({} if live else {"endTimestamp": "2026-01-01T00:01:00+00:00"}),
                }
            }
        },
    }
    if clip is not None:
        start, end = (str(second * 1000) for second in clip)
        player["clipConfig"] = {"startTimeMs": start, "endTimeMs": end}
    return _page(watch_chat(chat), player)


def _page(initial: object, player: object | None = None) -> str:
    text = (
        f"<script>var ytInitialData = {json.dumps(initial)};</script>\n"
        '<script>ytcfg.set({"INNERTUBE_API_KEY": "key", '
        '"INNERTUBE_CONTEXT": {"client": {"clientName": "WEB"}}});</script>\n'
    )
    if player is not None:
        value = json.dumps(player)
        text += f"<script>var ytInitialPlayerResponse = {value};</script>\n"
    return text


def _streams_page(videos: Iterable[str]) -> str:
    entries = [
        {
            "richItemRenderer": {
                "content": {
                    "videoRenderer": {
                        "videoId": video,
                        "title": {"runs": [{"text": TITLE}]},
                        "thumbnailOverlays": [
                            {"thumbnailOverlayTimeStatusRenderer": {"style": "LIVE"}}
                        ],
                    }
                }
            }
        }
        for video in videos
    ]
    grid = {"richGridRenderer": {"contents": entries}}
    tab = {"tabRenderer": {"selected": True, "title": "Live", "content": grid}}
    return _page({"contents": {"twoColumnBrowseResultsRenderer": {"tabs": [tab]}}})


# --- Twitch -----------------------------------------------------------------


class IrcServer:
    """The provider's end of a real socket pair; one script per connection."""

    def __init__(
        self, *connections: Sequence[str | None], greetings: Iterable[str]
    ) -> None:
        self.connections = list(connections)
        self.greetings = iter(greetings)
        self.sockets: list[socket.socket] = []

    def connect(self) -> socket.socket:
        if self.sockets:
            threading.Event().wait(0.3)  # A new connection leaves a gap.
        server, client = socket.socketpair()
        self.sockets.append(server)
        server.sendall(next(self.greetings).encode())
        lines = self.connections.pop(0)
        threading.Thread(target=self._send, args=(server, lines), daemon=True).start()
        return client

    @staticmethod
    def _send(server: socket.socket, lines: Sequence[str | None]) -> None:
        # Later reads than the one that confirmed the join. The call may be over.
        with suppress(OSError):
            for line in lines:
                threading.Event().wait(0.1)
                if line is None:
                    server.close()
                    return
                server.sendall(line.encode())

    def close(self) -> None:
        for server in self.sockets:
            server.close()


JOINED = (
    f":{IRC_ANONYMOUS_NICK}.tmi.twitch.tv 366 {IRC_ANONYMOUS_NICK} #example "
    ":End of /NAMES list\r\n"
)


def irc_message(number: int, text: str = "hello", tags: str = "") -> str:
    tags += (
        f"id=t{number};display-name=viewer{number % 2};user-id={number % 2};"
        f"tmi-sent-ts={(START + number) * 1000}"
    )
    return irc_frame(tags, text=text, channel="example", user=f"viewer{number % 2}")


def twitch_live(
    web: Web,
    *connections: Sequence[str | None],
    greeting: str | Sequence[str] = "",
    joined: bool = True,
    live: bool = True,
) -> None:
    """Script a channel and its chat connections; None closes a connection.

    The greeting arrives before the confirmation, but in the same read. Either
    all connections have the same one, or each has its own.
    """
    greetings = repeat(greeting) if isinstance(greeting, str) else greeting
    ending = JOINED if joined else ""
    web.irc.append(
        IrcServer(*connections, greetings=(text + ending for text in greetings))
    )
    web.twitch["StreamMetadata"] = lambda _variables: {
        "user": {
            "id": "9",
            "stream": {"type": "live"} if live else None,
            "lastBroadcast": {"title": TITLE},
        }
    }


def twitch_comment(number: int, text: str = "hello", **changes: object) -> Any:
    node = gql_comment(
        {"fragments": [{"text": text}]},
        id=f"t{number}",
        contentOffsetSeconds=number,
        createdAt=f"2026-01-01T00:00:{number:02}Z",
        commenter={
            "id": str(number % 2),
            "login": f"viewer{number % 2}",
            "displayName": f"viewer{number % 2}",
        },
    )
    return {"cursor": f"cursor{number}", "node": {**node, **changes}}


def twitch_clip(web: Web, *, offset: int | None, duration: int = 10) -> None:
    """Script a clip of the VOD."""
    web.twitch["Clip"] = lambda _variables: {
        "clip": {
            "broadcaster": {"id": "9", "login": "example"},
            "video": {"id": "123"},
            "durationSeconds": duration,
            "videoOffsetSeconds": offset,
            "title": TITLE,
        }
    }


def twitch_replay(web: Web, *pages: Sequence[object], stalled: bool = False) -> None:
    """Script a VOD and the pages of its comments."""
    remaining = list(pages)

    def comments(_variables: object) -> object:
        edges = remaining.pop(0) if len(remaining) > 1 or not stalled else remaining[0]
        page = {"edges": edges, "pageInfo": {"hasNextPage": bool(remaining)}}
        return {
            "video": {"creator": {"id": "9", "channel": {"id": "9"}}, "comments": page}
        }

    web.twitch["VideoCommentsByOffsetOrCursor"] = comments
    web.twitch["VideoMetadata"] = lambda _variables: {
        "video": {
            "title": TITLE,
            "lengthSeconds": 60,
            "owner": {"id": "9", "login": "example"},
        }
    }


# --- Kick -------------------------------------------------------------------


class KickSocket(FakeWebSocket):
    """Confirm each subscription, send the chat's frames, then stay silent."""

    def __init__(self, web: Web, *, chat: bool) -> None:
        super().__init__([])
        self.web, self.chat = web, chat
        self.aborted = threading.Event()
        self.subscribed = threading.Event()

    def send(self, data: str) -> None:
        super().send(data)
        frame = json.loads(data)
        if frame["event"] != PUSHER_SUBSCRIBE:
            return
        channel = frame["data"]["channel"]
        confirmation = {"event": PUSHER_SUBSCRIPTION_SUCCEEDED, "channel": channel}
        script: list[str | float | Exception | None] = [None]
        if self.chat and self.web.kick_connections:
            script = self.web.kick_connections.pop(0)
        self._recv_results += [
            json.dumps(confirmation) if item is None else item for item in script
        ]

    def recv(self) -> Any:
        if self._recv_results:
            item = super().recv()
            if not isinstance(item, float):
                return item
            self.aborted.wait(item)
            raise TimeoutError
        if self.aborted.wait(0.01):
            message = "closed"
            raise OSError(message)
        raise TimeoutError

    def abort(self) -> None:
        self.aborted.set()

    def close(self) -> None:
        self.abort()
        super().close()


def _kick_raw(number: int, text: str, **fields: object) -> dict[str, Any]:
    viewer = f"viewer{number % 2}"
    sender = {"id": number % 2 + 1, "username": viewer, "slug": viewer}
    return raw_message(
        f"k{number}",
        f"2026-01-01T00:00:{number:02}Z",
        text,
        chatroom_id=456,
        sender=sender,
        **fields,
    )


def kick_frame(number: int, text: str = "hello") -> str:
    """Build the frame of one live message."""
    frame = pusher_frame("App\\Events\\ChatMessageEvent", _kick_raw(number, text))
    return json.dumps({**frame, "channel": "chatrooms.456.v2"})


def kick_live_chat(
    web: Web,
    *frames: str | float,
    recent: Sequence[int] = (),
    pin: int | None = None,
    viewers: int | None = None,
    live: bool = True,
    confirmed: bool = True,
) -> None:
    """Script a channel, its recent messages, its state and its first socket."""
    web.kick_connections = [[None, *frames] if confirmed else [*frames]]
    channel = {
        "id": 123,
        "slug": "example",
        "chatroom": {"id": 456},
        "livestream": (
            {"id": 1, "is_live": True, "session_title": TITLE} if live else None
        ),
    }
    page = message_page([_kick_raw(number, "early") for number in recent], cursor=None)
    if pin is not None:
        page["data"]["pinned_message"] = {"message": _kick_raw(pin, "pinned")}
    credentials = {"app_key": "k", "cluster": "u"}
    descriptor = {
        "data": {
            "mode": "websocket",
            "connections": [{"provider": "pusher", "credentials": credentials}],
        }
    }
    web.kick["/api/v2/channels/example"] = lambda _params: channel
    web.kick["/api/v2/channels/123/messages"] = lambda _params: page
    realtime = "/api/v1/realtime"
    web.kick[f"{realtime}/channels/123/chat/connection"] = lambda _params: descriptor
    web.kick[f"{realtime}/connection"] = lambda _params: descriptor
    counts = [] if viewers is None else [{"livestream_id": 1, "viewers": viewers}]
    web.kick["/current-viewers"] = lambda _params: counts


def kick_replay(
    web: Web,
    *pages: Sequence[int],
    texts: Mapping[int, str] | None = None,
    malformed: bool = False,
) -> None:
    """Script a recording whose history comes newest page first."""
    texts = texts or {}
    remaining = [list(page) for page in pages]

    def history(_params: object) -> object:
        numbers = remaining.pop(0)
        messages: list[object] = [
            _kick_raw(number, texts.get(number, "hello")) for number in numbers
        ]
        if malformed and not remaining:
            messages.append({"id": "broken"})
        cursor = str(len(remaining)) if remaining else None
        return message_page(messages, cursor=cursor)

    web.kick[f"/api/v1/video/{KICK_VIDEO_ID}"] = lambda _params: {
        "uuid": KICK_VIDEO_ID,
        "livestream": {
            "channel": {"id": 123, "slug": "example"},
            "session_title": TITLE,
            "start_time": "2026-01-01 00:00:00",
            "duration": 60_000,
        },
    }
    web.kick["/api/v2/channels/123/messages"] = history


def kick_clip(web: Web, *, offset: int, duration: int) -> None:
    """Script a clip of the recording."""
    web.kick[f"/api/v2/clips/{KICK_CLIP_ID}"] = lambda _params: {
        "clip": {
            "id": KICK_CLIP_ID,
            "title": TITLE,
            "duration": duration,
            "vod_starts_at": offset,
            "vod": {"id": KICK_VIDEO_ID},
            "channel_id": 123,
            "channel": {"id": 123, "slug": "example"},
        }
    }
