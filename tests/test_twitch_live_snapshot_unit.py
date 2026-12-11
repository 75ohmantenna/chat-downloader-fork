# SPDX-License-Identifier: MIT

"""Periodic Twitch live snapshots follow monotonic time and stay content-free."""

from __future__ import annotations

import logging
from typing import Any, cast
from unittest.mock import patch

import pytest

from chat_downloader import debugging
from chat_downloader.models import ChatRequest
from chat_downloader.sites.twitch import irc_diagnostics, irc_transport
from tests.twitch_third_helpers import irc_frame

_SNAPSHOT_PREFIX = "Twitch IRC live snapshot:"


class _ScriptedIRC:
    def __init__(self, responses) -> None:
        self.responses = iter(responses)
        self.sent: list[str] = []

    def recv(self, _buffer_size: int) -> bytes | None:
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response.encode() if response is not None else None

    def send_raw(self, message: str) -> None:
        self.sent.append(message)


def _drain(responses, times, diagnostics) -> list[str]:
    """Run one scripted connection until its EOF triggers a reconnect."""
    messages: list[str] = []
    with (
        patch.object(irc_transport.time, "monotonic", side_effect=times),
        pytest.raises(ConnectionError),
    ):
        messages.extend(
            item["message"]
            for item in irc_transport.get_chat_messages_by_stream_id(
                cast("Any", _ScriptedIRC([*responses, None])),
                "example",
                ChatRequest(url="https://www.twitch.tv/example"),
                diagnostics=diagnostics,
            )
        )
    return messages


def _snapshots(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith(_SNAPSHOT_PREFIX)
    ]


def _fields(snapshot: str) -> dict[str, int]:
    pairs = snapshot.removeprefix(_SNAPSHOT_PREFIX).split()
    return {key: int(value) for key, value in (pair.split("=") for pair in pairs)}


@pytest.fixture(autouse=True)
def _debug_logging(caplog):
    caplog.set_level(logging.DEBUG, logger="chat_downloader")


def test_idle_receive_polls_emit_snapshot_once_per_interval(caplog) -> None:
    diagnostics = irc_diagnostics._TwitchLiveDiagnostics()

    _drain([TimeoutError()] * 3, [0.0, 30.0, 61.0, 90.0], diagnostics)

    [snapshot] = _snapshots(caplog)
    assert _fields(snapshot) == {
        "elapsed_s": 61,
        "received_irc_frame_count": 0,
        "parsed_irc_message_count": 0,
        "live_emitted_count": 0,
        "receive_timeout_count": 2,
        "keepalive_ping_sent_count": 1,
        "keepalive_pong_received_count": 0,
        "keepalive_ping_received_count": 0,
        "keepalive_pong_sent_count": 0,
        "reconnect_count": 0,
    }


def test_busy_stream_emits_elapsed_snapshots_without_changing_output(
    caplog,
) -> None:
    texts = [f"secret-chat-{index}" for index in range(13)]
    chunks = [irc_frame(f"id=m{index}", text=text) for index, text in enumerate(texts)]
    times = [0.0, *(10.0 * index for index in range(1, 14))]

    for mode in (
        debugging.TestingModes.EXIT_ON_DEBUG,
        debugging.TestingModes.PAUSE_ON_DEBUG,
    ):
        caplog.clear()
        diagnostics = irc_diagnostics._TwitchLiveDiagnostics()
        with (
            patch("chat_downloader.debugging.pause") as pause,
            debugging.scoped_testing_mode(mode),
        ):
            assert _drain(chunks, times, diagnostics) == texts

        pause.assert_not_called()
        snapshots = _snapshots(caplog)
        assert [_fields(item)["elapsed_s"] for item in snapshots] == [60, 120]
        assert [_fields(item)["parsed_irc_message_count"] for item in snapshots] == [
            6,
            12,
        ]
        assert not any("secret-chat" in item or "PRIVMSG" in item for item in snapshots)
        assert set(diagnostics.summary) == set(irc_diagnostics.MANIFEST_FIELDS.counters)


def test_snapshot_cadence_spans_reconnects(caplog) -> None:
    diagnostics = irc_diagnostics._TwitchLiveDiagnostics()

    _drain([irc_frame(text="first")], [0.0, 50.0], diagnostics)
    diagnostics.increment("reconnect_count")
    _drain([irc_frame(text="second")], [55.0, 61.0], diagnostics)

    [snapshot] = _snapshots(caplog)
    assert _fields(snapshot)["elapsed_s"] == 61
    assert _fields(snapshot)["reconnect_count"] == 1


def test_snapshot_waits_for_receive_loop_anchor() -> None:
    diagnostics = irc_diagnostics._TwitchLiveDiagnostics()

    assert diagnostics.due_snapshot(1_000.0, 60) is None
    diagnostics.start_snapshot_clock(1_000.0)
    diagnostics.start_snapshot_clock(1_030.0)
    assert diagnostics.due_snapshot(1_059.0, 60) is None
    assert diagnostics.due_snapshot(1_060.0, 60) is not None
