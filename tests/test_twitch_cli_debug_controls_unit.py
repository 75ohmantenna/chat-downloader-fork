# SPDX-License-Identifier: MIT

"""Twitch IRC drift reaches CLI debug controls through the real transport."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from chat_downloader.cli import main
from chat_downloader.sites.twitch import irc_transport
from chat_downloader.sites.twitch.extractor import TwitchChatDownloader
from tests.twitch_third_helpers import irc_control, irc_frame

_UNMATCHED_NUMERIC = ":tmi.twitch.tv 421 justinfan12345 WHO :Unknown command\r\n"
_BENIGN_CONTROL = irc_control("PONG tmi.twitch.tv :tmi.twitch.tv")
_STREAM_METADATA = [
    {
        "data": {
            "user": {
                "id": "999",
                "stream": {"type": "live"},
                "lastBroadcast": {"title": "Scripted stream"},
            }
        }
    }
]


class _ScriptedSocket:
    def __init__(self, chunks: list[str]) -> None:
        self._chunks = [chunk.encode() for chunk in chunks]
        self.sent: list[bytes] = []

    def settimeout(self, _timeout: float) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, _size: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def shutdown(self, _how: int) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def scripted_twitch(monkeypatch):
    def install(first_chunk: str) -> Mock:
        chunks = [first_chunk, irc_frame(text="still delivered")]
        monkeypatch.setattr(
            irc_transport,
            "_create_irc_socket",
            lambda *_args: _ScriptedSocket(chunks),
        )
        monkeypatch.setattr(
            TwitchChatDownloader,
            "_download_gql",
            lambda *_args, **_kwargs: _STREAM_METADATA,
        )
        monkeypatch.setattr(TwitchChatDownloader, "_update_badge_info", Mock())
        capture = Mock()
        monkeypatch.setattr(irc_transport, "capture_debug_sample", capture)
        pause = Mock()
        monkeypatch.setattr("chat_downloader.debugging.pause", pause)
        return pause

    return install


def _run(tmp_path, *flags: str) -> list[dict[str, object]]:
    output = tmp_path / "chat.jsonl"
    main(
        [
            "https://www.twitch.tv/scripted",
            "--output",
            str(output),
            "--max_messages",
            "1",
            "--quiet",
            *flags,
        ]
    )
    return [json.loads(line) for line in output.read_text().splitlines()]


def test_unmatched_irc_frame_exits_under_exit_on_debug(
    scripted_twitch, tmp_path
) -> None:
    scripted_twitch(_UNMATCHED_NUMERIC)

    with pytest.raises(SystemExit) as raised:
        _run(tmp_path, "--exit_on_debug")

    assert raised.value.code == 1
    irc_transport.capture_debug_sample.assert_called_once_with(
        "twitch-unknown-irc-shape",
        {"raw": _UNMATCHED_NUMERIC},
        sample_limit=10,
    )


@pytest.mark.parametrize("flag", ["--pause_on_debug", "--testing"])
def test_unmatched_irc_frame_pauses_then_delivers_chat(
    scripted_twitch, tmp_path, flag
) -> None:
    pause = scripted_twitch(_UNMATCHED_NUMERIC)

    records = _run(tmp_path, flag)

    pause.assert_called_once_with()
    assert [record["message"] for record in records] == ["still delivered"]


@pytest.mark.parametrize("flag", ["--exit_on_debug", "--pause_on_debug"])
def test_benign_control_frame_skips_debug_controls(
    scripted_twitch, tmp_path, flag
) -> None:
    pause = scripted_twitch(_BENIGN_CONTROL)

    records = _run(tmp_path, flag)

    pause.assert_not_called()
    irc_transport.capture_debug_sample.assert_not_called()
    assert [record["message"] for record in records] == ["still delivered"]


def test_unmatched_irc_frame_delivers_chat_without_debug_controls(
    scripted_twitch, tmp_path
) -> None:
    pause = scripted_twitch(_UNMATCHED_NUMERIC)

    records = _run(tmp_path)

    pause.assert_not_called()
    irc_transport.capture_debug_sample.assert_called_once()
    assert [record["message"] for record in records] == ["still delivered"]
