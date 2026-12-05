# SPDX-License-Identifier: MIT

"""Unit tests for pure IRC buffer-processing helpers in irc_transport.py."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from chat_downloader.sites.twitch.constants import MESSAGE_REGEX
from chat_downloader.sites.twitch.irc_transport import (
    _consume_irc_buffer,
    _create_irc_socket,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Minimal Twitch PRIVMSG line that matches MESSAGE_REGEX.
_TAG = "@badge-info=;badges=;color=;display-name=User;emotes=;id=1;mod=0;room-id=1;subscriber=0;tmi-sent-ts=1;turbo=0;user-id=1;user-type="  # noqa: E501
_PRIVMSG_TEMPLATE = "{tag} :user!user@user.tmi.twitch.tv PRIVMSG #example :{text}"


def _privmsg(text: str) -> str:
    """Return a syntactically valid Twitch IRC PRIVMSG line (without CRLF)."""
    return _PRIVMSG_TEMPLATE.format(tag=_TAG, text=text)


# ---------------------------------------------------------------------------
# _consume_irc_buffer
# ---------------------------------------------------------------------------


def test_consume_irc_buffer_complete_buffer_returns_all_matches() -> None:
    r"""A buffer ending with \r\n yields every frame in order and no remainder."""
    buf = _privmsg("hello") + "\r\n" + _privmsg("world") + "\r\n"

    remaining, matches, unmatched = _consume_irc_buffer(buf, MESSAGE_REGEX)

    assert [match[3] for match in matches] == ["hello", "world"]
    assert remaining == ""
    assert unmatched is None


def test_consume_irc_buffer_without_frame_boundary_keeps_whole_buffer() -> None:
    """A buffer with no CRLF yet is carried forward untouched."""
    buf = _privmsg("only_partial")  # no \r\n — the line is still arriving
    remaining, matches, unmatched = _consume_irc_buffer(buf, MESSAGE_REGEX)

    assert matches == []
    assert remaining == buf
    assert unmatched is None


def test_consume_irc_buffer_empty_buffer_returns_empty() -> None:
    """An empty buffer yields no matches and an empty remainder."""
    assert _consume_irc_buffer("", MESSAGE_REGEX) == ("", [], None)


# ---------------------------------------------------------------------------
# _create_irc_socket
# ---------------------------------------------------------------------------


def test_create_irc_socket_uses_shared_tls_connector(
    monkeypatch,
) -> None:
    """Verify ``_create_irc_socket`` delegates target and proxy settings."""
    wrapped_socket = Mock()
    connector = Mock(return_value=wrapped_socket)
    monkeypatch.setattr(
        "chat_downloader.sites.twitch.irc_transport.open_proxied_tls_socket",
        connector,
    )

    result = _create_irc_socket(3.5, "socks5h://user:pass@proxy.test:1080")

    assert result is wrapped_socket
    connector.assert_called_once_with(
        "irc.chat.twitch.tv",
        6697,
        timeout=3.5,
        proxy_url="socks5h://user:pass@proxy.test:1080",
    )


def test_create_irc_socket_propagates_connector_failure(
    monkeypatch,
) -> None:
    """Connection failures remain visible to the reconnect loop."""
    monkeypatch.setattr(
        "chat_downloader.sites.twitch.irc_transport.open_proxied_tls_socket",
        Mock(side_effect=OSError("tls-fail")),
    )

    with pytest.raises(OSError, match="tls-fail"):
        _create_irc_socket()
