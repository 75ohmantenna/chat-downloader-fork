# SPDX-License-Identifier: MIT

"""Proxy resolution and TLS tunnel helpers for non-HTTP site transports."""

from __future__ import annotations

import base64
import socket
import ssl
from contextlib import suppress
from dataclasses import dataclass
from typing import Protocol, cast
from urllib.parse import unquote, urlparse

import requests
import socks
from requests.exceptions import ProxyError as RequestsProxyError
from requests.exceptions import RequestException
from urllib3.exceptions import MaxRetryError
from urllib3.util.ssltransport import SSLTransport

from chat_downloader.errors import InvalidParameter

from .http_socks import SOCKSProxyConnectionError, SOCKSProxyConnectTimeout

PROXY_CONNECTION_HINT = (
    "Unable to connect through the proxy. Check the proxy address, credentials, "
    "reachability, and environment proxy settings."
)

_DEFAULT_PROXY_PORTS = {
    "http": 80,
    "https": 443,
    "socks4": 1080,
    "socks5": 1080,
    "socks5h": 1080,
}
_MAX_CONNECT_RESPONSE_BYTES = 64 * 1024
TLS_DIAGNOSTIC_VERSIONS = frozenset({"TLSv1.2", "TLSv1.3"})
TLS_DIAGNOSTIC_CIPHERS = frozenset(
    {
        "TLS_AES_128_GCM_SHA256",
        "TLS_AES_256_GCM_SHA384",
        "TLS_CHACHA20_POLY1305_SHA256",
        "ECDHE-RSA-AES128-GCM-SHA256",
        "ECDHE-RSA-AES256-GCM-SHA384",
        "ECDHE-ECDSA-AES128-GCM-SHA256",
        "ECDHE-ECDSA-AES256-GCM-SHA384",
        "ECDHE-RSA-CHACHA20-POLY1305",
        "ECDHE-ECDSA-CHACHA20-POLY1305",
    }
)


def is_http_proxy_failure(error: BaseException | None) -> bool:
    """Recognize HTTP and SOCKS tunnel failures without inspecting error text."""
    if isinstance(error, RequestsProxyError):
        return True
    if not isinstance(error, RequestException) or not error.args:
        return False
    wrapper = error.args[0]
    return isinstance(wrapper, MaxRetryError) and isinstance(
        wrapper.reason, (SOCKSProxyConnectionError, SOCKSProxyConnectTimeout)
    )


def tls_socket_diagnostics(transport: object) -> dict[str, object]:
    """Describe recognized negotiated TLS without retaining peer or proxy data."""
    if not isinstance(transport, (ssl.SSLSocket, SSLTransport)):
        return {}
    try:
        version = transport.version()
        cipher = transport.cipher()
    except (OSError, ValueError):
        return {}
    result: dict[str, object] = {}
    if version in TLS_DIAGNOSTIC_VERSIONS:
        result["tls_version"] = version
    if cipher is not None and cipher[0] in TLS_DIAGNOSTIC_CIPHERS:
        result["tls_cipher"] = cipher[0]
    return result


class _ProxySocket(Protocol):
    """Socket operations used by the Twitch and Kick live transports."""

    def sendall(self, data: bytes, /) -> None: ...
    def recv(self, buffer_size: int, /) -> bytes: ...
    def settimeout(self, timeout: float | None, /) -> None: ...
    def shutdown(self, how: int, /) -> None: ...
    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    """Parsed proxy endpoint and optional credentials."""

    scheme: str
    host: str
    port: int
    username: str | None
    password: str | None


def parse_proxy_url(proxy_url: str) -> ProxyConfig:
    """Parse and validate a configured proxy URL.

    The InvalidParameter messages omit the URL. A ValueError from urlparse
    propagates and can include credentials from the proxy address.
    """
    parsed = urlparse(proxy_url)
    scheme = parsed.scheme.lower()
    if scheme not in _DEFAULT_PROXY_PORTS or parsed.hostname is None:
        allowed = ", ".join(sorted(_DEFAULT_PROXY_PORTS))
        msg = f"Invalid proxy URL; expected scheme in {{{allowed}}}"
        raise InvalidParameter(msg)
    try:
        port = parsed.port or _DEFAULT_PROXY_PORTS[scheme]
    except ValueError:
        msg = "Invalid proxy URL; expected a port from 1 to 65535"
        raise InvalidParameter(msg) from None
    return ProxyConfig(
        scheme=scheme,
        host=parsed.hostname,
        port=port,
        username=unquote(parsed.username) if parsed.username is not None else None,
        password=unquote(parsed.password) if parsed.password is not None else None,
    )


def validate_proxy_url(proxy_url: str) -> None:
    """Reject a proxy URL without echoing it, since it can carry credentials."""
    allowed = ", ".join(sorted(_DEFAULT_PROXY_PORTS))
    msg = f"Invalid proxy URL; expected scheme in {{{allowed}}}"
    try:
        parsed = urlparse(proxy_url)
    except ValueError:
        raise InvalidParameter(msg) from None
    if parsed.scheme.lower() not in _DEFAULT_PROXY_PORTS or not parsed.netloc:
        raise InvalidParameter(msg)
    try:
        # Out-of-range or non-numeric ports raise only when accessed.
        valid_endpoint = parsed.hostname is not None and parsed.port != 0
    except ValueError:
        valid_endpoint = False
    if not valid_endpoint:
        msg = "Invalid proxy URL; expected a host and a port from 1 to 65535"
        raise InvalidParameter(msg)


def effective_proxy_error(session: object | None, url: str) -> InvalidParameter | None:
    """Return a configuration error for a malformed explicit or environment proxy.

    Callers raise it without the transport error, whose text echoes the proxy URL.
    """
    proxy_url = resolve_session_proxy(session, url)
    if proxy_url is None:
        return None
    try:
        validate_proxy_url(proxy_url)
    except InvalidParameter as error:
        return error
    return None


def resolve_session_proxy(session: object | None, target_url: str) -> str | None:
    """Resolve the effective explicit or environment proxy for ``target_url``."""
    if session is None:
        return None
    configured = getattr(session, "proxies", {}) or {}
    proxy_url = requests.utils.select_proxy(target_url, configured)
    if not proxy_url and getattr(session, "trust_env", True):
        proxy_url = requests.utils.select_proxy(
            target_url, requests.utils.get_environ_proxies(target_url)
        )
    return proxy_url if isinstance(proxy_url, str) and proxy_url else None


def _target_authority(host: str, port: int) -> str:
    bracketed_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{bracketed_host}:{port}"


def _open_http_tunnel(
    config: ProxyConfig,
    target_host: str,
    target_port: int,
    timeout: float,
) -> _ProxySocket:
    raw_socket: _ProxySocket = socket.create_connection(
        (config.host, config.port),
        timeout=timeout,
    )
    try:
        if config.scheme == "https":
            raw_socket = cast(
                "_ProxySocket",
                SSLTransport(
                    raw_socket,
                    ssl.create_default_context(),
                    server_hostname=config.host,
                ),
            )
        authority = _target_authority(target_host, target_port)
        headers = [
            f"CONNECT {authority} HTTP/1.1",
            f"Host: {authority}",
            "Proxy-Connection: Keep-Alive",
        ]
        if config.username is not None:
            password = config.password or ""
            credentials = base64.b64encode(
                f"{config.username}:{password}".encode()
            ).decode("ascii")
            headers.append(f"Proxy-Authorization: Basic {credentials}")
        raw_socket.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))

        _validate_connect_response(raw_socket)
    except BaseException:
        with suppress(OSError):
            raw_socket.close()
        raise
    else:
        return raw_socket


def _validate_connect_response(proxy_socket: _ProxySocket) -> None:
    """Read and validate an HTTP proxy CONNECT response."""
    response = bytearray()
    while b"\r\n\r\n" not in response:
        chunk = proxy_socket.recv(4096)
        if not chunk:
            msg = "Proxy closed the connection before completing CONNECT."
            raise OSError(msg)
        response.extend(chunk)
        if len(response) > _MAX_CONNECT_RESPONSE_BYTES:
            msg = "Proxy CONNECT response exceeded the safety limit."
            raise OSError(msg)
    status_line = bytes(response).split(b"\r\n", 1)[0]
    parts = status_line.split(maxsplit=2)
    if len(parts) < 2 or not parts[1].isdigit():
        msg = "Proxy returned an invalid CONNECT response."
        raise OSError(msg)
    status_code = int(parts[1])
    if status_code // 100 != 2:
        msg = f"Proxy CONNECT failed with HTTP status {status_code}."
        raise OSError(msg)


def _open_socks_tunnel(
    config: ProxyConfig,
    target_host: str,
    target_port: int,
    timeout: float,
) -> _ProxySocket:
    proxy_types = {
        "socks4": socks.SOCKS4,
        "socks5": socks.SOCKS5,
        "socks5h": socks.SOCKS5,
    }
    return cast(
        "_ProxySocket",
        socks.create_connection(
            (target_host, target_port),
            timeout=timeout,
            proxy_type=proxy_types[config.scheme],
            proxy_addr=config.host,
            proxy_port=config.port,
            proxy_rdns=config.scheme == "socks5h",
            proxy_username=config.username,
            proxy_password=config.password,
        ),
    )


def open_proxied_tls_socket(
    target_host: str,
    target_port: int,
    *,
    timeout: float,
    proxy_url: str | None = None,
) -> _ProxySocket:
    """Open a TLS socket to a target, optionally through the configured proxy."""
    config = parse_proxy_url(proxy_url) if proxy_url else None
    if config is None:
        tunnel: _ProxySocket = socket.create_connection(
            (target_host, target_port),
            timeout=timeout,
        )
    elif config.scheme in {"http", "https"}:
        tunnel = _open_http_tunnel(config, target_host, target_port, timeout)
    else:
        tunnel = _open_socks_tunnel(config, target_host, target_port, timeout)

    try:
        context = ssl.create_default_context()
        if config is not None and config.scheme == "https":
            return cast(
                "_ProxySocket",
                SSLTransport(
                    # urllib3 supports wrapping an existing SSLTransport here.
                    tunnel,  # ty: ignore[invalid-argument-type]
                    context,
                    server_hostname=target_host,
                ),
            )
        return cast(
            "_ProxySocket",
            context.wrap_socket(
                cast("socket.socket", tunnel),
                server_hostname=target_host,
            ),
        )
    except BaseException:
        with suppress(OSError):
            tunnel.close()
        raise
