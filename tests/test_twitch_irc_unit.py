# SPDX-License-Identifier: MIT

"""Unit tests for the Twitch IRC socket connector."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from chat_downloader.sites.twitch.irc_transport import _create_irc_socket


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
