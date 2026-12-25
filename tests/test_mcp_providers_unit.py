# SPDX-License-Identifier: MIT

"""The five URL tools through the real provider code and a scripted network."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import closing
from typing import TYPE_CHECKING, Any

import anyio
import jsonschema
import pytest

from chat_downloader import ChatDownloader
from chat_downloader.errors import InvalidParameter
from chat_downloader.mcp_server import limits, results, worker
from chat_downloader.mcp_server.catalog import TOOLS
from chat_downloader.mcp_server.errors import Failure, ToolFailure
from chat_downloader.mcp_server.retrieval import LiveSample, Retrieval
from chat_downloader.mcp_server.tools import Toolbox
from chat_downloader.models import ChatRequest
from chat_downloader.runtime.site_dispatch import public_access_policies
from chat_downloader.sites.kick.live_service import _KickLiveDiagnostics
from chat_downloader.sites.twitch import irc_transport
from chat_downloader.sites.twitch.irc_diagnostics import _TwitchLiveDiagnostics
from chat_downloader.utils import timed_generator
from chat_downloader.utils.retrieval_policy import install_policy
from tests.mcp_helpers import Record, eventually
from tests.mcp_web import (
    JOINED,
    KICK_CLIP,
    KICK_LIVE,
    KICK_REPLAY,
    TITLE,
    TWITCH_CLIP,
    TWITCH_LIVE,
    TWITCH_REPLAY,
    YOUTUBE_CHANNEL,
    YOUTUBE_CLIP,
    YOUTUBE_LIVE,
    YOUTUBE_REPLAY,
    Web,
    irc_message,
    kick_clip,
    kick_frame,
    kick_live_chat,
    kick_replay,
    twitch_clip,
    twitch_comment,
    twitch_live,
    twitch_replay,
    youtube_action,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

END = "chat_ended"
SCHEMAS = {spec.name: spec.output_schema for spec in TOOLS}


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Iterator[Web]:
    monkeypatch.setattr(worker, "_exit_after", lambda _seconds: None)
    # This process runs all tests, so its size says nothing about a child.
    monkeypatch.setattr(worker, "_resident_bytes", lambda: 0)
    before = set(threading.enumerate())
    scripted = Web(monkeypatch)
    yield scripted
    scripted.close()
    install_policy(None)
    eventually(lambda: set(threading.enumerate()) <= before)


class Direct:
    """Run the child's main loop on a thread of this process."""

    async def call(
        self, request: Mapping[str, object], started: float, timeout: float
    ) -> dict[str, object]:
        job = {**request, "deadline": started + timeout}
        return await anyio.to_thread.run_sync(self._serve, job)

    @staticmethod
    def _serve(job: Record) -> Record:
        stdin, to_child = os.pipe()
        from_child, stdout = os.pipe()
        os.write(to_child, json.dumps(job).encode() + b"\n")
        thread = threading.Thread(target=worker._serve, args=(stdin, stdout))
        thread.start()
        with os.fdopen(from_child, "rb") as source:
            output = source.read()
        os.close(to_child)
        thread.join(10)
        assert not thread.is_alive()
        os.close(stdin)
        return json.loads(output)


def ask(tool: str, url: str, **arguments: object) -> Record:
    result = anyio.run(Toolbox({}, Direct()).run, tool, {"url": url, **arguments})
    jsonschema.validate(json.loads(results.compact(result)), SCHEMAS[tool])
    return result


def texts(result: Record) -> list[str]:
    """Return the viewers' texts; YouTube ends a replay with an event of its own."""
    return [message["text"] for message in result["messages"] if message["type"] != END]


def outcome(result: Record) -> tuple[str, bool, bool]:
    return result["stop_reason"], result["partial"], result["record_loss"]


# A Kick snapshot can wait for one receive timeout of a second before its delivery.
SETTLED = {"youtube": 1, "twitch": 1, "kick": 2}


# --- The same three messages from every provider ----------------------------


MALFORMED_KICK_EVENT = json.dumps(
    {
        "event": "App\\Events\\UserBannedEvent",
        "channel": "chatrooms.456.v2",
        "data": "[]",
    }
)


def youtube_live(web: Web) -> str:
    web.youtube_pages["liveliveliv"] = [
        [youtube_action(0)],
        [youtube_action(1, "find me"), youtube_action(2)],
    ]
    return YOUTUBE_LIVE


def youtube_replay(web: Web) -> str:
    web.youtube_pages["replayrepla"] = [
        [youtube_action(0, replay=True), youtube_action(1, "find me", replay=True)],
        [youtube_action(2, replay=True)],
    ]
    return YOUTUBE_REPLAY


def twitch_channel(web: Web) -> str:
    twitch_live(web, [irc_message(0), irc_message(1, "find me") + irc_message(2)])
    return TWITCH_LIVE


def twitch_vod(web: Web) -> str:
    twitch_replay(
        web, [twitch_comment(0), twitch_comment(1, "find me")], [twitch_comment(2)]
    )
    return TWITCH_REPLAY


def kick_channel(web: Web) -> str:
    web.kick_state_waits = True
    kick_live_chat(web, kick_frame(0), kick_frame(1, "find me"), kick_frame(2))
    return KICK_LIVE


def kick_vod(web: Web) -> str:
    kick_replay(web, [0, 1, 2], texts={1: "find me"})
    return KICK_REPLAY


REPLAYS = [youtube_replay, twitch_vod, kick_vod]
LIVE = [youtube_live, twitch_channel, kick_channel]
SITES = {"youtube": "youtube.com", "twitch": "twitch.tv", "kick": "kick.com"}


def site_of(source: Callable[[Web], str]) -> str:
    return SITES[source.__name__.partition("_")[0]]


@pytest.mark.parametrize("source", REPLAYS)
def test_a_replay_is_read_to_its_end(web: Web, source: Callable[[Web], str]) -> None:
    result = ask("get_chat", source(web))
    assert outcome(result) == ("completed", False, False)
    assert result["scope"]["site"] == site_of(source)
    assert texts(result) == ["hello", "find me", "hello"]
    assert [message["offset"] for message in result["messages"][:3]] == [0, 1, 2]
    events = 3 + (source is youtube_replay)
    assert result["counts"] == {
        "upstream_records": 3,
        "scanned": events,
        "matched": events,
        # YouTube's last event has no time.
        "untimed": events - 3,
        "returned": events,
        "malformed_fields": 0,
    }
    # Kick needs the bounds of the recording to ask for its history.
    whole = (0, 60) if source is kick_vod else (None, None)
    assert result["window"] == {
        "start_time": whole[0],
        "end_time": whole[1],
        "time_basis": "recording",
    }


@pytest.mark.parametrize("source", LIVE)
def test_a_live_chat_is_read_up_to_the_message_limit(
    web: Web, source: Callable[[Web], str]
) -> None:
    result = ask("get_chat", source(web), max_messages=3, timeout_seconds=10)
    assert outcome(result) == ("message_limit", True, False)
    assert texts(result) == ["hello", "find me", "hello"]
    assert result["stream"]["is_live"] is True
    for message in result["messages"]:
        # Live chat has no recording that an offset could refer to.
        assert set(message) == {"timestamp", "type", "author", "text"}


@pytest.mark.parametrize("source", REPLAYS + LIVE)
def test_a_search_finds_literal_text_and_authors(
    web: Web, source: Callable[[Web], str]
) -> None:
    result = ask(
        "search_chat", source(web), keyword="FIND", author="Viewer1", max_matches=1
    )
    assert texts(result) == ["find me"]
    assert result["counts"]["matched"] == 1
    assert result["counts"]["scanned"] == 2


@pytest.mark.parametrize("source", REPLAYS + LIVE)
def test_statistics_describe_participation_and_activity(
    web: Web, source: Callable[[Web], str]
) -> None:
    result = ask("get_chat_stats", source(web), max_scan=3, bucket_seconds=2)
    live = source in LIVE
    statistics = result["statistics"]
    assert result["stop_reason"] == "scan_limit"
    assert statistics["types"] == [{"type": "text_message", "messages": 3}]
    assert statistics["unique_authors"] == 2
    assert statistics["top_authors"] == [
        {"author": "viewer0", "messages": 2},
        {"author": "viewer1", "messages": 1},
    ]
    assert statistics["time_basis"] == ("timestamp" if live else "offset")
    assert statistics["activity"] == {
        "bucket_seconds": 2,
        "buckets": [
            {"start": "2026-01-01T00:00:00.000Z" if live else 0, "messages": 2},
            {"start": "2026-01-01T00:00:02.000Z" if live else 2, "messages": 1},
        ],
    }


def test_every_listed_type_selects_the_messages_that_it_counts(web: Web) -> None:
    """Twitch names a type in the message, and can use one that is new."""
    new = ("example-new-type", "all")
    lines = [
        irc_message(0),
        *(irc_message(n, tags=f"msg-id={kind};") for n, kind in enumerate(new, 1)),
        irc_message(3),
    ]
    twitch_live(web, ["".join(lines)], ["".join(lines)])
    everything = ask("get_chat_stats", TWITCH_LIVE, max_scan=4)
    statistics = everything["statistics"]
    assert statistics["types"] == [{"type": "text_message", "messages": 2}]
    assert statistics["other_types"] == len(new)
    selected = ask(
        "get_chat_stats", TWITCH_LIVE, max_scan=4, message_types=["text_message"]
    )
    assert selected["counts"]["matched"] == 2


@pytest.mark.parametrize("source", REPLAYS + LIVE)
def test_stream_information_opens_no_chat(
    web: Web, source: Callable[[Web], str]
) -> None:
    result = ask("get_stream_info", source(web))
    live = source in LIVE
    assert result["stream"]["title"] == TITLE
    assert result["stream"]["is_live"] is live
    assert result["stream"]["is_completed_replay"] is not live
    assert result["stream"]["duration_seconds"] == (None if live else 60)
    assert "messages" not in result
    assert not web.sockets
    assert not any(server.sockets for server in web.irc)
    assert not any(
        name.endswith(("get_live_chat", "get_live_chat_replay", "/messages", "Cursor"))
        for name in web.requests
    )


@pytest.mark.parametrize("source", REPLAYS)
def test_a_window_limits_a_replay(web: Web, source: Callable[[Web], str]) -> None:
    result = ask("get_chat", source(web), start_time=1, end_time=1.5)
    assert texts(result) == ["find me"]
    assert result["window"]["start_time"] == 1
    assert result["window"]["end_time"] == 1.5
    assert outcome(result) == ("completed", False, False)


@pytest.mark.parametrize("source", REPLAYS)
def test_a_window_does_not_change_the_length_of_the_recording(
    web: Web, source: Callable[[Web], str]
) -> None:
    url = source(web)
    whole = ask("get_stream_info", url)["stream"]
    assert whole["duration_seconds"] == 60
    part = ask("get_chat", url, start_time=1, end_time=1.5)["stream"]
    assert part == whole


@pytest.mark.parametrize("source", LIVE)
def test_only_providers_that_refuse_a_window_make_the_tools_refuse_one(
    web: Web, source: Callable[[Web], str]
) -> None:
    """The declared routes and the providers' own checks must agree."""
    url = source(web)
    resolved = public_access_policies()[site_of(source)].resolve(url)
    assert resolved is not None
    request = ChatRequest(url=url, start_time=1, max_attempts=1)
    with closing(ChatDownloader()) as downloader:
        if resolved[0].accepts_window:
            downloader.get_chat_request(request).close()
        else:
            with pytest.raises(InvalidParameter):
                downloader.get_chat_request(request)
            assert web.requests == []


@pytest.mark.parametrize("source", REPLAYS)
def test_a_search_without_a_match_reads_the_whole_replay(
    web: Web, source: Callable[[Web], str]
) -> None:
    result = ask("search_chat", source(web), keyword="absent")
    assert outcome(result) == ("completed", False, False)
    assert result["counts"] == {
        "upstream_records": 3,
        "scanned": 3 + (source is youtube_replay),
        "matched": 0,
        "untimed": 0,
        "returned": 0,
        "malformed_fields": 0,
    }


# --- Metadata and completion ------------------------------------------------


@pytest.mark.parametrize("source", REPLAYS)
def test_start_times_have_one_unit(web: Web, source: Callable[[Web], str]) -> None:
    started = ask("get_stream_info", source(web))["stream"]["started_at"]
    # Twitch does not say when the broadcast of a recording began.
    assert started == (None if source is twitch_vod else "2026-01-01T00:00:00.000Z")


def test_an_impossible_length_is_unknown(web: Web) -> None:
    url = youtube_replay(web)
    web.youtube_length = "1e999"
    result = ask("get_stream_info", url)
    assert result["stream"]["duration_seconds"] is None
    assert result["unknown"] == ["duration_seconds"]


def test_a_clip_without_an_offset_reads_the_recording(web: Web) -> None:
    twitch_replay(web, [twitch_comment(number) for number in range(6)])
    twitch_clip(web, offset=None)
    result = ask("get_chat", TWITCH_CLIP)
    assert result["scope"]["kind"] == "clip"
    assert result["window"]["time_basis"] == "recording"
    assert result["counts"]["returned"] == 6


@pytest.mark.parametrize("tool", ["get_chat", "search_chat", "get_chat_stats"])
def test_a_clip_of_a_running_stream_returns_no_other_chat(web: Web, tool: str) -> None:
    """YouTube would send what viewers write now, far behind the clip."""
    web.youtube_pages["liveliveliv"] = [[youtube_action(50)]]
    web.youtube_clip_of = "liveliveliv"
    web.youtube_clip = (10, 20)
    arguments = {"start_time": 4, "end_time": 6, "max_scan": 1}
    if tool == "search_chat":
        arguments["keyword"] = "hello"
    result = ask(tool, YOUTUBE_CLIP, **arguments)
    assert outcome(result) == ("replay_unavailable", True, False)
    assert result["window"] is None
    assert result["counts"]["upstream_records"] == 0
    assert result.get("messages", []) == []
    assert result["stream"]["status"] == "live"
    assert not [request for request in web.requests if "get_live_chat" in request]
    # Its metadata is still available.
    info = ask("get_stream_info", YOUTUBE_CLIP)
    assert outcome(info) == ("completed", False, False)
    assert info["stream"]["video_type"] == "clip"


def test_the_longest_id_of_a_url_is_reported_completely(web: Web) -> None:
    twitch_replay(web, [])
    twitch_clip(web, offset=2)
    slugs = ["x" * 199 + last for last in "ab"]
    for slug in slugs:
        url = f"https://clips.twitch.tv/{slug}"
        result = ask("get_stream_info", url)
        assert result["stream"]["id"] == slug
        assert result["scope"]["url"] == url


def test_a_clip_reports_its_own_time_basis(web: Web) -> None:
    twitch_replay(web, [twitch_comment(number) for number in range(6)])
    twitch_clip(web, offset=2, duration=2)
    result = ask("get_chat", TWITCH_CLIP)
    assert result["scope"]["kind"] == "clip"
    assert result["window"]["time_basis"] == "clip"
    assert [message["timestamp"][17:19] for message in result["messages"]] == [
        "02",
        "03",
        "04",
    ]


def test_times_of_a_clip_count_from_what_the_schema_says(web: Web) -> None:
    """Each clip has ten seconds and begins ten seconds into its recording."""
    result: dict[str, Any] = {}

    def offsets(url: str, **arguments: object) -> tuple[object, list[object]]:
        result.update(ask("get_chat", url, **arguments))
        assert result["scope"]["kind"] == "clip"
        assert result["stream"]["duration_seconds"] == 10
        shown = [message.get("offset") for message in result["messages"]]
        return tuple(result["window"].values()), shown

    window = {"start_time": 4, "end_time": 6}
    comments = [twitch_comment(number) for number in range(12, 18)]
    twitch_replay(web, comments)
    twitch_clip(web, offset=10)
    assert offsets(TWITCH_CLIP, **window) == ((4, 6, "clip"), [4, 5, 6])
    assert result["stream"]["started_at"] is None
    # Without its position, everything about the clip counts from the recording.
    twitch_replay(web, comments)
    twitch_clip(web, offset=None)
    whole = (12, 14, "recording"), [12, 13, 14]
    assert offsets(TWITCH_CLIP, start_time=12, end_time=14) == whole

    kick_replay(web, list(range(12, 18)))
    kick_clip(web, offset=10, duration=10)
    assert offsets(KICK_CLIP, **window) == ((4, 6, "clip"), [4, 5, 6])
    assert result["stream"]["started_at"] == "2026-01-01T00:00:10.000Z"
    assert result["messages"][0]["timestamp"] == "2026-01-01T00:00:14.000Z"

    # YouTube names the window by the recording, but its messages by the clip.
    web.youtube_pages["replayrepla"] = [
        [youtube_action(number, replay=True) for number in range(12, 18)]
    ]
    web.youtube_clip = (10, 20)
    assert offsets(YOUTUBE_CLIP, **window) == ((14, 16, "recording"), [4, 5, 6])
    assert result["stream"]["started_at"] == "2026-01-01T00:00:00.000Z"
    assert result["messages"][0]["timestamp"] == "2026-01-01T00:00:14.000Z"
    schema = SCHEMAS["get_chat"]["$defs"]
    described = schema["Message"]["properties"]["offset"]["description"]
    assert "for a clip, of the clip" in described
    described = schema["Window"]["properties"]["time_basis"]["description"]
    assert "For a YouTube clip it is the recording" in described
    described = schema["Stream"]["properties"]["started_at"]["description"]
    assert "for a Kick clip, the clip. For a YouTube clip it is the rec" in described
    assert "Twitch does not provide it" in described


def test_a_replay_whose_pages_stall_is_incomplete(web: Web) -> None:
    twitch_replay(web, [twitch_comment(0)], [twitch_comment(1)], stalled=True)
    result = ask("get_chat", TWITCH_REPLAY)
    assert outcome(result) == ("pagination_stalled", True, False)
    assert len(result["messages"]) == 2


def test_a_malformed_record_makes_a_complete_replay_partial(web: Web) -> None:
    kick_replay(web, [0, 1, 2], malformed=True)
    result = ask("get_chat", KICK_REPLAY)
    assert outcome(result) == ("completed", True, True)
    assert result["counts"]["returned"] == 3
    assert result["counts"]["upstream_records"] == 4


def test_a_replay_that_youtube_may_still_extend_is_not_final(web: Web) -> None:
    web.youtube_pages["replayendin"] = [[youtube_action(0, replay=True)]]
    web.youtube_final = False
    result = ask("get_chat", "https://youtu.be/replayendin")
    assert result["stream"]["status"] == "post_live"
    assert result["stream"]["is_completed_replay"] is False
    assert outcome(result) == ("replay_not_final", True, False)


def test_kick_history_that_fails_halfway_is_an_error(web: Web) -> None:
    """Kick sends the newest page first, so there is nothing to show yet."""
    kick_replay(web, [2], [0, 1])
    pages = web.kick["/api/v2/channels/123/messages"]
    calls = []

    def fail_after_the_first(parameters: Mapping[str, Any]) -> object:
        calls.append(parameters)
        return pages(parameters) if len(calls) == 1 else {"data": "text"}

    web.kick["/api/v2/channels/123/messages"] = fail_after_the_first
    with pytest.raises(ToolFailure):
        ask("get_chat", KICK_REPLAY, timeout_seconds=10)
    assert len(calls) > 1


# --- Live samples -----------------------------------------------------------


def test_a_youtube_sample_leaves_out_the_first_page(web: Web) -> None:
    result = ask("monitor_chat", youtube_live(web), duration_seconds=1)
    assert texts(result) == ["find me", "hello"]
    assert outcome(result) == ("duration_reached", False, False)
    assert result["before_observation"] == 1
    assert result["observed_seconds"] >= 1


def test_a_twitch_sample_starts_with_the_confirmed_join(web: Web) -> None:
    twitch_live(web, [irc_message(1, "live")], greeting=irc_message(0, "early"))
    result = ask("monitor_chat", TWITCH_LIVE, duration_seconds=1)
    assert texts(result) == ["live"]
    assert outcome(result) == ("duration_reached", False, False)
    assert result["before_observation"] == 1


def test_a_kick_sample_leaves_out_history_pins_and_setup_state(web: Web) -> None:
    kick_live_chat(web, 0.3, kick_frame(3, "live"), recent=[1, 2], pin=0, viewers=5)
    result = ask("monitor_chat", KICK_LIVE, max_messages=1, duration_seconds=5)
    assert texts(result) == ["live"]
    assert outcome(result) == ("message_limit", True, False)


@pytest.mark.parametrize("source", LIVE)
def test_a_sample_ends_at_its_first_message_limit(
    web: Web, source: Callable[[Web], str]
) -> None:
    result = ask("monitor_chat", source(web), max_messages=1, duration_seconds=5)
    assert result["stop_reason"] == "message_limit"
    assert result["counts"]["returned"] == 1


@pytest.mark.parametrize("site", ["youtube", "twitch", "kick"])
def test_an_idle_chat_gives_an_empty_complete_sample(web: Web, site: str) -> None:
    if site == "youtube":
        web.youtube_pages["liveliveliv"] = [[], []]
        url = YOUTUBE_LIVE
    elif site == "twitch":
        twitch_live(web, [])
        url = TWITCH_LIVE
    else:
        kick_live_chat(web)
        url = KICK_LIVE
    result = ask("monitor_chat", url, duration_seconds=SETTLED[site])
    assert outcome(result) == ("duration_reached", False, False)
    assert result["messages"] == []
    assert result["observed_seconds"] >= 1


@pytest.mark.parametrize("site", ["twitch", "kick"])
def test_the_chat_of_an_offline_channel_can_be_sampled(web: Web, site: str) -> None:
    if site == "twitch":
        twitch_live(web, [irc_message(0)], live=False)
        url, status = TWITCH_LIVE, "upcoming"
    else:
        kick_live_chat(web, kick_frame(0), live=False)
        url, status = KICK_LIVE, "idle"
    result = ask("monitor_chat", url, duration_seconds=SETTLED[site])
    assert result["stream"]["status"] == status
    assert result["stream"]["is_live"] is False
    assert texts(result) == ["hello"]
    assert outcome(result) == ("duration_reached", False, False)


@pytest.fixture
def short_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limits, "MONITOR_SETUP_SECONDS", 0.5)


@pytest.mark.usefixtures("short_setup")
@pytest.mark.parametrize(
    "reply",
    [
        "",
        "@msg-id=msg_channel_suspended :tmi.twitch.tv NOTICE #example :gone\r\n",
        "other channel",
    ],
)
def test_a_join_that_twitch_does_not_confirm_is_no_sample(web: Web, reply: str) -> None:
    if reply == "other channel":
        reply = JOINED.replace("#example", "#other")
    twitch_live(web, [irc_message(0)], greeting=reply, joined=False)
    result = ask("monitor_chat", TWITCH_LIVE, duration_seconds=5)
    assert outcome(result) == ("not_connected", True, False)
    assert result["messages"] == []
    assert result["observed_seconds"] == 0


@pytest.mark.usefixtures("short_setup")
def test_a_connection_that_blocks_is_no_sample(
    web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    twitch_live(web, [])

    def block(*_arguments: object, **_options: object) -> None:
        assert web.released.wait(30)
        raise OSError

    monkeypatch.setattr(irc_transport, "open_proxied_tls_socket", block)
    releasing = threading.Timer(1.5, web.released.set)
    releasing.start()
    started = time.monotonic()
    result = ask("monitor_chat", TWITCH_LIVE, duration_seconds=5)
    releasing.join()
    assert outcome(result) == ("not_connected", True, False)
    assert time.monotonic() - started < 5


@pytest.mark.usefixtures("short_setup")
def test_a_kick_socket_without_an_acknowledgement_is_no_sample(web: Web) -> None:
    kick_live_chat(web, kick_frame(0), confirmed=False)
    result = ask("monitor_chat", KICK_LIVE, duration_seconds=5)
    assert outcome(result) == ("not_connected", True, False)
    assert (result["before_observation"], result["messages"]) == (1, [])


@pytest.mark.parametrize("source", REPLAYS)
def test_a_replay_cannot_be_sampled(web: Web, source: Callable[[Web], str]) -> None:
    result = ask("monitor_chat", source(web), duration_seconds=5)
    assert outcome(result) == ("not_live", True, False)
    assert result["messages"] == []


@pytest.mark.parametrize("problem", ["empty", "failing"])
@pytest.mark.parametrize("site", ["twitch", "kick"])
def test_the_history_of_a_replay_is_not_read_for_a_sample(
    web: Web, site: str, problem: str
) -> None:
    url = TWITCH_REPLAY if site == "twitch" else KICK_REPLAY
    (twitch_replay if site == "twitch" else kick_replay)(web, [])
    scripts = web.twitch if site == "twitch" else web.kick
    history = {
        "twitch": "VideoCommentsByOffsetOrCursor",
        "kick": "/api/v2/channels/123/messages",
    }[site]
    if problem == "failing":
        scripts[history] = lambda _parameters: "text"
    result = ask("monitor_chat", url, duration_seconds=5)
    assert outcome(result) == ("not_live", True, False)
    assert result["counts"]["upstream_records"] == 0
    assert not any(request.endswith(history) for request in web.requests)


def test_a_malformed_kick_event_makes_a_sample_partial(web: Web) -> None:
    """Kick counts such an event instead of reporting it as lost input."""
    kick_live_chat(web, MALFORMED_KICK_EVENT, kick_frame(1))
    result = ask("monitor_chat", KICK_LIVE, duration_seconds=1)
    assert texts(result) == ["hello"]
    assert outcome(result) == ("duration_reached", True, True)


@pytest.mark.parametrize(
    ("before", "lost"), [([], False), (["not json"], True)], ids=["valid", "invalid"]
)
def test_an_invalid_kick_frame_makes_a_sample_partial(
    web: Web, before: list[str], lost: bool
) -> None:
    kick_live_chat(web, *before, kick_frame(1))
    result = ask("monitor_chat", KICK_LIVE, duration_seconds=SETTLED["kick"])
    assert texts(result) == ["hello"]
    assert outcome(result) == ("duration_reached", lost, lost)


def test_a_reconnect_leaves_a_gap(web: Web) -> None:
    twitch_live(web, [irc_message(0), None], [irc_message(1)])
    result = ask("monitor_chat", TWITCH_LIVE, duration_seconds=3)
    assert texts(result) == ["hello", "hello"]
    assert outcome(result) == ("duration_reached", True, True)
    assert 2 < result["observed_seconds"] < 3


def test_an_early_line_of_a_new_twitch_connection_is_left_out(web: Web) -> None:
    twitch_live(
        web,
        [irc_message(1, "first"), None],
        [irc_message(3, "second")],
        greeting=[irc_message(0, "early"), irc_message(2, "early again")],
    )
    result = ask("monitor_chat", TWITCH_LIVE, duration_seconds=10, max_messages=2)
    assert texts(result) == ["first", "second"]
    assert result["before_observation"] == 2
    assert outcome(result) == ("message_limit", True, True)


def test_an_early_frame_of_a_new_kick_connection_is_left_out(web: Web) -> None:
    kick_live_chat(web, kick_frame(1, "first"))
    broken = OSError("closed")
    web.kick_connections = [
        [None, kick_frame(1, "first"), 0.5, broken],
        # This connection breaks before the server has confirmed the chat.
        [kick_frame(2, "early"), broken],
        [kick_frame(3, "early again"), None, kick_frame(4, "second")],
    ]
    result = ask("monitor_chat", KICK_LIVE, duration_seconds=20, max_messages=2)
    assert texts(result) == ["first", "second"]
    assert result["before_observation"] == 2
    assert outcome(result)[:2] == ("message_limit", True)


@pytest.mark.parametrize("scanned", [1, 2])
@pytest.mark.parametrize("site", ["youtube", "twitch"])
def test_a_sample_that_ends_inside_a_batch_is_partial(
    web: Web, monkeypatch: pytest.MonkeyPatch, site: str, scanned: int
) -> None:
    """One read of the socket, or one page, brings both messages."""
    if site == "youtube":
        web.youtube_pages["liveliveliv"] = [[], [youtube_action(1), youtube_action(2)]]
        url = YOUTUBE_LIVE
    else:
        twitch_live(web, [irc_message(1) + irc_message(2)])
        url = TWITCH_LIVE
    calls: list[Retrieval] = []
    start = Retrieval.__init__

    def remember(self: Retrieval, job: Mapping[str, Any]) -> None:
        calls.append(self)
        start(self, job)

    def expire(_self: LiveSample) -> str | None:
        done = calls[0].collector.scanned >= scanned
        settled = scanned == 1 or calls[0]._policy.caught_up
        return "duration_reached" if done and settled else None

    monkeypatch.setattr(Retrieval, "__init__", remember)
    monkeypatch.setattr(LiveSample, "outcome", expire)
    result = ask("monitor_chat", url, duration_seconds=30)
    assert result["stop_reason"] == "duration_reached"
    assert result["partial"] is (scanned == 1)
    assert result["counts"]["returned"] == scanned


@pytest.mark.parametrize("noticed", ["before the count", "after the count"])
@pytest.mark.parametrize("site", ["twitch", "kick"])
def test_a_loss_that_is_counted_after_the_end_does_not_belong_to_a_sample(
    web: Web, monkeypatch: pytest.MonkeyPatch, site: str, noticed: str
) -> None:
    """The time ends between the event and its count by the provider."""
    calls: list[Retrieval] = []
    over = threading.Event()
    start = Retrieval.__init__

    def remember(self: Retrieval, job: Mapping[str, Any]) -> None:
        calls.append(self)
        start(self, job)

    def end() -> None:
        over.set()
        if noticed == "before the count":
            calls[0].tick()

    monkeypatch.setattr(Retrieval, "__init__", remember)
    monkeypatch.setattr(
        LiveSample,
        "outcome",
        lambda _self: "duration_reached" if over.is_set() else None,
    )
    # The child's main loop must not notice the end by itself in between.
    monkeypatch.setattr(worker, "_TICK_SECONDS", 1)
    if site == "twitch":
        twitch_live(web, [irc_message(0), None], [])
        start_outage = _TwitchLiveDiagnostics.start_outage

        def lose_connection(self: _TwitchLiveDiagnostics) -> None:
            start_outage(self)
            end()

        monkeypatch.setattr(_TwitchLiveDiagnostics, "start_outage", lose_connection)
        url = TWITCH_LIVE
    else:
        kick_live_chat(web, MALFORMED_KICK_EVENT)
        increment = _KickLiveDiagnostics.increment

        def count(self: _KickLiveDiagnostics, name: str) -> None:
            if name == "malformed_event_count":
                end()
            increment(self, name)

        monkeypatch.setattr(_KickLiveDiagnostics, "increment", count)
        url = KICK_LIVE
    result = ask("monitor_chat", url, duration_seconds=30)
    # The connection was lost, or the event was still on its way, at the end.
    assert outcome(result) == ("duration_reached", True, False)


# --- YouTube channels -------------------------------------------------------


def test_a_channel_sample_follows_the_stream_that_it_finds(web: Web) -> None:
    youtube_live(web)
    web.youtube_streams.append("liveliveliv")
    result = ask("monitor_chat", YOUTUBE_CHANNEL, duration_seconds=1)
    assert result["scope"]["kind"] == "channel"
    assert result["stream"]["id"] == "liveliveliv"
    assert result["stream"]["title"] == TITLE
    assert texts(result) == ["find me", "hello"]
    assert outcome(result) == ("duration_reached", False, False)


def test_the_end_of_a_stream_is_the_last_event_of_its_sample(web: Web) -> None:
    youtube_live(web)
    web.youtube_ended.add("liveliveliv")
    result = ask("monitor_chat", YOUTUBE_LIVE, duration_seconds=10)
    kinds = [message["type"] for message in result["messages"]]
    assert kinds == ["text_message", "text_message", END]
    assert result["before_observation"] == 1
    assert result["stop_reason"] == "stream_ended"


def test_a_channel_sample_leaves_out_early_messages_of_its_next_stream(
    web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    def search_again(_seconds: float) -> None:
        web.youtube_streams[:] = ["livesecond2"]

    monkeypatch.setattr(timed_generator, "polling_sleep", search_again)
    web.youtube_pages["liveliveliv"] = [
        [youtube_action(0, "early")],
        [youtube_action(1, "first")],
    ]
    web.youtube_ended.add("liveliveliv")
    web.youtube_pages["livesecond2"] = [
        [youtube_action(2, "early again")],
        [youtube_action(3, "second")],
    ]
    web.youtube_streams.append("liveliveliv")
    result = ask(
        "monitor_chat",
        YOUTUBE_CHANNEL,
        duration_seconds=10,
        max_messages=2,
        message_types=["text_message"],
    )
    assert texts(result) == ["first", "second"]
    assert result["stream"]["id"] == "livesecond2"
    assert result["stop_reason"] == "message_limit"


@pytest.mark.usefixtures("short_setup")
def test_a_channel_without_a_stream_stays_unresolved(web: Web) -> None:
    result = ask("monitor_chat", YOUTUBE_CHANNEL, duration_seconds=5)
    assert outcome(result) == ("discovery_unresolved", True, False)
    assert result["stream"] is None


@pytest.mark.parametrize("tool", ["get_chat", "get_chat_stats", "monitor_chat"])
def test_a_channel_search_that_reaches_a_ceiling_is_an_error(
    web: Web, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    monkeypatch.setattr(limits, "MAX_BODY_BYTES", 200)
    with pytest.raises(ToolFailure) as caught:
        ask(tool, YOUTUBE_CHANNEL)
    assert caught.value.failure is Failure.RESOURCE_LIMIT
    assert web.requests
    # A stream that was found is worth a partial result.
    web.requests.clear()
    monkeypatch.setattr(limits, "MAX_BODY_BYTES", 8 * limits.MIB)
    monkeypatch.setattr(limits, "MAX_UPSTREAM_RECORDS", 0)
    web.youtube_pages["liveliveliv"] = [[youtube_action(0)]]
    web.youtube_streams.append("liveliveliv")
    result = ask(tool, YOUTUBE_CHANNEL)
    assert outcome(result)[:2] == ("resource_limit", True)
    assert result["stream"]["id"] == "liveliveliv"
    assert result["counts"]["scanned"] == 0


def test_a_channel_stream_that_has_just_ended_is_not_sampled(web: Web) -> None:
    web.youtube_pages["replayendin"] = [[youtube_action(0, replay=True)]]
    web.youtube_final = False
    web.youtube_streams.append("replayendin")
    result = ask("monitor_chat", YOUTUBE_CHANNEL, duration_seconds=5)
    assert outcome(result) == ("not_live", True, False)
    assert result["stream"]["status"] == "post_live"
    assert result["messages"] == []


def test_malformed_input_before_a_blocked_poll_is_reported(web: Web) -> None:
    web.youtube_pages["liveliveliv"] = [[], [{"unknownAction": {}}]]
    web.youtube_streams.append("liveliveliv")
    result = ask("monitor_chat", YOUTUBE_CHANNEL, duration_seconds=1)
    assert outcome(result) == ("duration_reached", True, True)
    assert result["messages"] == []


# --- Kick threads -----------------------------------------------------------


@pytest.mark.parametrize("blocked", ["viewers", "negotiation"])
@pytest.mark.usefixtures("short_setup")
def test_a_blocked_kick_request_does_not_delay_the_result(
    web: Web, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    kick_live_chat(web, kick_frame(0))
    path = {
        "viewers": "/current-viewers",
        "negotiation": "/api/v1/realtime/channels/123/chat/connection",
    }[blocked]
    answer = web.kick[path]
    entered = threading.Event()

    def block(parameters: Mapping[str, Any]) -> object:
        entered.set()
        assert web.released.wait(30)
        return answer(parameters)

    web.kick[path] = block
    finished: list[bool] = []
    freeze = Retrieval._describe

    def describe(self: Retrieval, reason: str) -> dict[str, object]:
        finished.append(web.released.is_set())
        # The result is ready while the request still blocks. Now it may end.
        threading.Timer(0.2, web.released.set).start()
        return freeze(self, reason)

    monkeypatch.setattr(Retrieval, "_describe", describe)
    result = ask("monitor_chat", KICK_LIVE, duration_seconds=1)
    assert entered.is_set()
    assert finished == [False]
    expected = "duration_reached" if blocked == "viewers" else "not_connected"
    assert result["stop_reason"] == expected
