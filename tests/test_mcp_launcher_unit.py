# SPDX-License-Identifier: MIT

"""The launcher's streams, environment and refusals. These tests run everywhere."""

from __future__ import annotations

import os
import sys
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING

import pytest

import chat_downloader_mcp
from tests.mcp_helpers import MARKER, Streams

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@pytest.fixture
def streams() -> Iterator[Streams]:
    pipes = Streams()
    yield pipes
    pipes.close()


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Keep the settings that the launcher drops for the tests after these."""
    copy = dict(os.environ)
    monkeypatch.setattr(os, "environ", copy)
    return copy


def launch(
    monkeypatch: pytest.MonkeyPatch, streams: Streams, *argv: str
) -> tuple[int, str, str]:
    private = (streams.stdin, streams.stdout, streams.stderr)
    monkeypatch.setattr(chat_downloader_mcp, "_claim_streams", lambda: private)
    monkeypatch.setattr(sys, "argv", ["chat_downloader_mcp", *argv])
    return (chat_downloader_mcp.main(), *streams.read())


def test_the_launcher_hands_over_the_private_streams(
    monkeypatch: pytest.MonkeyPatch, streams: Streams
) -> None:
    calls: list[object] = []
    replace_server(monkeypatch, lambda *arguments: calls.append(arguments) or 0)
    assert launch(monkeypatch, streams, "--help") == (0, "", "")
    private = (streams.stdin, streams.stdout, streams.stderr)
    assert calls == [(["--help"], *private)]


def replace_server(monkeypatch: pytest.MonkeyPatch, run: Callable[..., object]) -> None:
    """Let the launcher start a function on any system."""
    module = ModuleType("chat_downloader.mcp_server.cli")
    module.run = run  # ty: ignore[unresolved-attribute]
    monkeypatch.setitem(sys.modules, "chat_downloader.mcp_server.cli", module)
    monkeypatch.setattr(chat_downloader_mcp, "_platform_supported", lambda: True)


def test_the_server_starts_in_a_clean_environment(
    monkeypatch: pytest.MonkeyPatch, streams: Streams, environment: dict[str, str]
) -> None:
    environment["HTTPS_PROXY"] = MARKER
    replace_server(monkeypatch, lambda *_arguments: int("HTTPS_PROXY" in environment))
    assert launch(monkeypatch, streams) == (0, "", "")


def test_the_launcher_hides_the_reason_of_a_failure(
    monkeypatch: pytest.MonkeyPatch, streams: Streams
) -> None:
    def fail(*_arguments: object) -> int:
        raise RuntimeError(MARKER)

    replace_server(monkeypatch, fail)
    status, out, err = launch(monkeypatch, streams)
    assert (status, out) == (1, "")
    assert err == "chat_downloader_mcp: The MCP server could not start.\n"


def without_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "resource", None)  # ty: ignore[invalid-argument-type]


def without_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "resource", ModuleType("resource"))


def without_descriptor_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    class Missing:
        def __init__(self, _path: str) -> None:
            pass

        def exists(self) -> bool:
            return False

    monkeypatch.setattr(chat_downloader_mcp, "Path", Missing)


@pytest.mark.parametrize(
    "remove",
    [
        lambda patch: patch.setattr(sys, "platform", "win32"),
        lambda patch: patch.setattr(sys, "platform", "darwin"),
        lambda patch: patch.delattr(os, "O_PATH", raising=False),
        without_resource,
        without_limit,
        without_descriptor_paths,
    ],
)
def test_the_launcher_refuses_other_systems_before_any_import(
    monkeypatch: pytest.MonkeyPatch,
    streams: Streams,
    remove: Callable[[pytest.MonkeyPatch], None],
) -> None:
    name = "chat_downloader.mcp_server.cli"
    monkeypatch.setitem(sys.modules, name, None)  # ty: ignore[invalid-argument-type]
    remove(monkeypatch)
    status, out, err = launch(monkeypatch, streams)
    assert (status, out) == (1, "")
    assert err.startswith("chat_downloader_mcp: The MCP server runs on Linux only.")


def test_the_launcher_accepts_exactly_linux() -> None:
    assert chat_downloader_mcp._platform_supported() is (sys.platform == "linux")


def test_the_launcher_drops_settings_that_write_or_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    removed = {
        "CHAT_DOWNLOADER_CAPTURE_KICK_FRAMES": "1",
        "SSLKEYLOGFILE": "/tmp/keys",
        "HTTPS_PROXY": "http://proxy",
        "http_proxy": "http://proxy",
        "All_Proxy": "http://proxy",
        "no_proxy": "*",
    }
    environment = {**removed, "PATH": "/bin", "CHAT_DOWNLOADER": "1"}
    monkeypatch.setattr(chat_downloader_mcp, "os", SimpleNamespace(environ=environment))
    chat_downloader_mcp._clean_environment()
    assert environment == {"PATH": "/bin", "CHAT_DOWNLOADER": "1"}


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_the_launcher_leaves_only_the_null_device_on_the_standard_streams(
    streams: Streams,
) -> None:
    saved = [os.dup(descriptor) for descriptor in range(3)]
    try:
        for descriptor, private in enumerate(
            (streams.stdin, streams.stdout, streams.stderr)
        ):
            os.dup2(private, descriptor)
        claimed = chat_downloader_mcp._claim_streams()
        targets = [os.readlink(f"/proc/self/fd/{number}") for number in range(3)]
        os.write(1, MARKER.encode())
        os.write(claimed[1], b"out")
        os.write(claimed[2], b"err")
    finally:
        for descriptor, copy in enumerate(saved):
            os.dup2(copy, descriptor)
            os.close(copy)
    assert targets == [os.devnull] * 3
    assert streams.read() == ("out", "err")
    for descriptor in claimed:
        os.close(descriptor)


@pytest.mark.parametrize("missing", range(3))
def test_a_missing_stream_is_noticed_before_its_number_is_reused(
    monkeypatch: pytest.MonkeyPatch, missing: int
) -> None:
    real = os.fstat

    def fstat(descriptor: int) -> os.stat_result:
        if descriptor == missing:
            raise OSError(MARKER)
        return real(descriptor)

    changes: list[object] = []
    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "dup", changes.append)
    monkeypatch.setattr(os, "dup2", lambda *numbers: changes.append(numbers))
    status = chat_downloader_mcp.main()
    monkeypatch.undo()
    assert (status, changes) == (1, [])


def test_closed_standard_streams_end_the_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> tuple[int, int, int]:
        raise OSError(MARKER)

    monkeypatch.setattr(chat_downloader_mcp, "_claim_streams", fail)
    assert chat_downloader_mcp.main() == 1


def test_a_closed_error_stream_does_not_break_a_refusal(streams: Streams) -> None:
    descriptor = os.dup(streams.stderr)
    os.close(descriptor)
    assert chat_downloader_mcp._refuse(descriptor, "text") == 1
