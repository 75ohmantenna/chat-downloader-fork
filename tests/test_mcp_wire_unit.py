# SPDX-License-Identifier: MIT

"""The gate between the client's pipes and the SDK, without the SDK's server."""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import pytest
from mcp.shared.dispatcher import coerce_request_id

from chat_downloader.mcp_server import limits, wire
from chat_downloader.mcp_server.diagnostics import Diagnostics
from chat_downloader.mcp_server.server import _validates
from chat_downloader.mcp_server.wire import Gate, request_key
from tests.mcp_helpers import Record, eventually

if TYPE_CHECKING:
    from collections.abc import Iterator

VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"


class Pipes:
    """The client's end of a gate."""

    def __init__(self) -> None:
        self.stdin, self.to_server = os.pipe()
        self.from_server, self.stdout = os.pipe()
        self.log, stderr = os.pipe()
        os.set_blocking(self.log, False)
        self.gate = Gate(self.stdin, self.stdout, Diagnostics(stderr), _validates)
        self._open = {
            self.stdin,
            self.to_server,
            self.from_server,
            self.stdout,
            self.log,
            stderr,
            self.gate._closed,
            self.gate._close_signal,
        }

    def close(self, *descriptors: int) -> None:
        for descriptor in descriptors or tuple(self._open):
            self._open.discard(descriptor)
            os.close(descriptor)

    def send(self, *messages: object) -> None:
        for message in messages:
            text = message if isinstance(message, str) else json.dumps(message)
            os.write(self.to_server, text.encode("utf-8", "surrogatepass") + b"\n")

    def forwarded(self, *messages: object) -> list[Any]:
        """Send messages, end the input and return what the SDK would read."""

        def write() -> None:
            self.send(*messages)
            self.close(self.to_server)

        # More than a pipe holds, so read at the same time.
        writer = threading.Thread(target=write)
        writer.start()
        found = self.drain()
        writer.join(5)
        return found

    def drain(self) -> list[Any]:
        found = []
        while line := self.gate.readline():
            assert line.endswith("\n")
            found.append(json.loads(line))
        return found

    def reply(self, message: Record) -> Any:
        """Write one message as the SDK does and return what the client reads."""
        text = json.dumps(message)
        assert self.gate.write(text + "\n") == len(text) + 1
        self.gate.flush()
        return json.loads(os.read(self.from_server, 1 << 20))

    @property
    def events(self) -> str:
        try:
            return os.read(self.log, 10_000).decode()
        except BlockingIOError:
            return ""


@pytest.fixture
def pipes() -> Iterator[Pipes]:
    ends = Pipes()
    yield ends
    ends.close()


def request(request_id: object, method: object = "tools/list", **fields: Any) -> Record:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, **fields}


UNSUPPORTED = {"jsonrpc": "2.0", "method": "unsupported"}
NESTED = "[" * 100_000 + "]" * 100_000


# --- Input ------------------------------------------------------------------


def test_known_requests_are_rebuilt_from_their_known_parts(pipes: Pipes) -> None:
    call = {"name": "x", "arguments": {"a": [1, None]}, "_meta": {"progressToken": 1}}
    assert pipes.forwarded(
        request(1, "initialize", params={"protocolVersion": "x"}, extra="private"),
        request(2, "tools/call", params=call),
        request("a", "ping"),
        request(3, "server/discover"),
        request(4, params=None),
        request(-(2**63), "ping"),
        request(2**63 - 1, "ping"),
    ) == [
        request(1, "initialize", params={"protocolVersion": "x"}),
        request(2, "tools/call", params=call),
        request("a", "ping"),
        request(3, "server/discover"),
        request(4),
        request(-(2**63), "ping"),
        request(2**63 - 1, "ping"),
    ]


@pytest.mark.parametrize("method", ["resources/list", "x" * 100_000, "initialize"])
def test_other_methods_reach_the_sdk_under_a_fixed_name(
    pipes: Pipes, method: str
) -> None:
    meta: Record = {VERSION_KEY: "2026-07-28", "private": "marker"}
    first, second, third, fourth = pipes.forwarded(
        request(1, "ping"),
        request(2, method, params={"private": "marker", "_meta": meta}),
        request(3, method, params=["marker"]),
        request(4, method, params={"_meta": {VERSION_KEY: "x" * 33}}),
    )
    assert first == request(1, "ping")
    kept = {"_meta": {VERSION_KEY: "2026-07-28", CAPABILITIES_KEY: {}}}
    assert second == {**UNSUPPORTED, "id": 2, "params": kept}
    assert third == {**UNSUPPORTED, "id": 3}
    assert fourth == {**UNSUPPORTED, "id": 4}


def test_only_two_notifications_pass(pipes: Pipes) -> None:
    def notify(method: object, params: object = None) -> Record:
        return {"jsonrpc": "2.0", "method": method, "params": params}

    cancelled = "notifications/cancelled"
    assert pipes.forwarded(
        notify("notifications/initialized", {"private": 1}),
        notify(cancelled, {"requestId": 7, "reason": "private"}),
        notify(cancelled, {"requestId": "a"}),
        notify(cancelled, {"requestId": "x" * 129}),
        notify(cancelled, {"requestId": 1.5}),
        *(
            notify(cancelled, {"requestId": number})
            for number in (-(2**63) - 1, -(2**63), 2**63 - 1, 2**63)
        ),
        notify(cancelled, {"requestId": "\ud800"}),
        notify(cancelled, {}),
        notify(cancelled, []),
        notify("notifications/progress", {"progressToken": 1}),
        notify(["notifications/initialized"]),
        *(
            {**notify(method, {"requestId": 8}), **version}
            for method in ("notifications/initialized", cancelled)
            for version in ({"jsonrpc": "1.0"}, {"jsonrpc": None}, {"jsonrpc": 2.0})
        ),
        {"method": cancelled, "params": {"requestId": 8}},
    ) == [
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": cancelled, "params": {"requestId": 7}},
        {"jsonrpc": "2.0", "method": cancelled, "params": {"requestId": "a"}},
        {"jsonrpc": "2.0", "method": cancelled, "params": {"requestId": -(2**63)}},
        {"jsonrpc": "2.0", "method": cancelled, "params": {"requestId": 2**63 - 1}},
    ]


@pytest.mark.parametrize(
    "line",
    [
        "",
        "marker",
        "[]",
        '"text"',
        "{}",
        '{"jsonrpc": "2.0", "id": 1, "result": {}}',
        '{"jsonrpc": "2.0", "id": 1, "error": {"code": 1, "message": "x"}}',
        '{"jsonrpc": "2.0", "params": {}}',
        "[" * 100_000,
        "\ud800",
        json.dumps(request("x" * 129)),
        json.dumps(request(2**63)),
        json.dumps(request(-(2**63) - 1)),
        json.dumps(request(1.0)),
        json.dumps(request(True)),
        json.dumps(request([1])),
        json.dumps(request("\ud800")),
        json.dumps(request("a\udfffb", "resources/list")),
        json.dumps({"id": "\udbff", "method": 1}),
        # The ID itself cannot be read, or the line has none.
        pytest.param('{"method": "ping", "id": ' + "9" * 5_000 + "}", id="long id"),
        pytest.param('{"method": "ping", "id": ' + NESTED + "}", id="nested id"),
        '{"id": 1, "method": "ping"',
        '{"id": 1]}',
        pytest.param(
            '{"jsonrpc": "2.0", "method": "notifications/cancelled", "params": '
            '{"requestId": ' + "9" * 5_000 + "}}",
            id="long id in a cancel",
        ),
    ],
)
def test_lines_without_a_usable_request_are_dropped(pipes: Pipes, line: str) -> None:
    assert pipes.forwarded(line, request(5, "ping")) == [request(5, "ping")]
    assert pipes.gate._pending == {5}
    assert pipes.events == ""


@pytest.mark.parametrize(
    "malformed",
    [
        {"id": 5, "method": "tools/list"},
        {"id": 5},
        {"jsonrpc": "2.0", "id": 5, "params": {"name": "marker"}},
        request(5, 7),
        request(5, params=[1]),
        request(5, params="marker"),
        request(5, "tools/call", params={"_meta": "x"}) | {"jsonrpc": "1.0"},
    ],
)
def test_a_malformed_request_gets_exactly_one_fixed_reply(
    pipes: Pipes, malformed: Record
) -> None:
    assert pipes.forwarded(malformed) == [{**UNSUPPORTED, "id": 5}]
    error = {"code": -32601, "message": "marker", "data": "marker"}
    assert pipes.reply({"jsonrpc": "2.0", "id": 5, "error": error}) == {
        "jsonrpc": "2.0",
        "id": 5,
        "error": {"code": -32600, "message": "Invalid request"},
    }
    assert pipes.gate._pending == pipes.gate._malformed == set()


@pytest.mark.parametrize(
    "arguments",
    [
        '{"max_records": ' + "9" * 5_000 + "}",
        NESTED,
        '["]}", {"\\"]": [1]}], "more": ' + NESTED,
        '{"a": 1e}',
        '"", "more": -' + "9" * 5_000,
    ],
    ids=["integer", "nesting", "strings", "invalid", "top level"],
)
def test_a_request_that_python_cannot_read_gets_a_reply(
    pipes: Pipes, arguments: str
) -> None:
    line = '{"jsonrpc": "2.0", "method": "tools/call", "params": %s, "id": 5}'
    before, after = request(4, "ping"), request(6, "ping")
    found = pipes.forwarded(before, line % arguments, after)
    assert found == [before, {**UNSUPPORTED, "id": 5}, after]
    error = {"code": -32601, "message": "marker"}
    reply = pipes.reply({"jsonrpc": "2.0", "id": 5, "error": error})
    assert reply["error"] == {"code": -32600, "message": "Invalid request"}
    assert pipes.gate._pending == {4, 6}


def test_a_request_that_python_cannot_write_gets_a_reply(
    pipes: Pipes, monkeypatch: pytest.MonkeyPatch
) -> None:
    dump = wire._dump

    def fail(message: Record) -> str:
        if "params" in message:
            raise RecursionError
        return dump(message)

    monkeypatch.setattr(wire, "_dump", fail)
    assert pipes.forwarded(request(5, params={})) == [{**UNSUPPORTED, "id": 5}]


def test_an_unreadable_line_takes_no_long_time(pipes: Pipes) -> None:
    started = time.monotonic()
    line = '{"id": 5, ' + '"\\' * 120_000
    assert pipes.forwarded(line, request(6, "ping")) == [request(6, "ping")]
    assert time.monotonic() - started < 5


def test_the_sdk_only_sees_lines_that_it_accepts(pipes: Pipes) -> None:
    """The SDK answers other lines itself, which can block its reader."""
    checked: list[tuple[str, object]] = []

    def refuse(line: str, request_id: object) -> bool:
        checked.append((json.loads(line)["method"], request_id))
        return False

    pipes.gate._validates = refuse
    initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert pipes.forwarded(initialized, request(5, "ping"), request(6)) == []
    assert checked == [
        ("notifications/initialized", None),
        ("ping", 5),
        ("unsupported", 5),
    ]
    assert pipes.events.endswith("session ended: a request could not be rebuilt\n")


@pytest.mark.parametrize(
    ("line", "request_id", "accepted"),
    [
        (request(5), 5, True),
        (request("5"), "5", True),
        (request("5"), 5, False),
        (request(5), None, False),
        ({"jsonrpc": "2.0", "method": "ping"}, None, True),
        ({"jsonrpc": "2.0", "method": "ping"}, 5, False),
        # The SDK takes this for a notification with an unknown field.
        (request([5]), 5, False),
        ({"jsonrpc": "2.0", "id": 5, "result": {}}, 5, False),
    ],
)
def test_a_line_must_reach_the_sdk_as_what_it_was_built_for(
    line: Record, request_id: int | str | None, accepted: bool
) -> None:
    assert _validates(json.dumps(line), request_id) is accepted


@pytest.mark.parametrize(
    "request_id", [0, 1, -5, "1", "01", "+1", " 1 ", "1_0", "1.0", "a", "", "\u0661"]
)
def test_ids_are_compared_like_in_the_sdk(request_id: int | str) -> None:
    assert request_key(request_id) == coerce_request_id(request_id)


@pytest.mark.parametrize("again", [1, "1", "01", "+1"])
def test_a_pending_id_cannot_be_used_again(pipes: Pipes, again: object) -> None:
    pipes.send(request(1), request(again), request(2))
    assert pipes.drain() == [request(1)]
    assert pipes.events == (
        "chat_downloader_mcp: session ended: request id used again\n"
    )


def test_an_answered_id_may_be_used_again(pipes: Pipes) -> None:
    for _ in range(3):
        pipes.send(request(1))
        assert json.loads(pipes.gate.readline()) == request(1)
        assert pipes.reply({"jsonrpc": "2.0", "id": 1, "result": {}})["result"] == {}
        # A handler that was cancelled gets no reply. Its id is free as well.
        pipes.send(request("1"))
        assert json.loads(pipes.gate.readline()) == request("1")
        pipes.gate.release(1)
        pipes.gate.release(1)
    assert pipes.events == ""


@pytest.mark.parametrize("pending", [1, limits.MAX_PENDING_REQUESTS])
def test_a_client_may_be_faster_than_the_writer(pipes: Pipes, pending: int) -> None:
    """The client has the reply, but the writer has not released the request yet."""
    send, has_next = pipes.gate._send, threading.Event()

    def pause(frame: bytes) -> bool:
        sent = send(frame)
        assert has_next.wait(5)
        time.sleep(0.05)
        return sent

    for number in range(1, pending + 1):
        pipes.send(request(number))
        assert json.loads(pipes.gate.readline())["id"] == number
    pipes.gate._send = pause  # ty: ignore[invalid-assignment]
    text = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}})
    writer = threading.Thread(target=pipes.gate.write, args=(text,))
    writer.start()
    assert json.loads(os.read(pipes.from_server, 1 << 20))["id"] == 1
    following = 1 if pending == 1 else "next"
    pipes.send(request(following))
    has_next.set()
    assert json.loads(pipes.gate.readline())["id"] == following
    writer.join(5)
    assert pipes.events == ""


def test_pending_requests_are_bounded_but_notifications_still_pass(
    pipes: Pipes,
) -> None:
    cancel = {"requestId": 3}
    notification = {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": cancel,
    }
    numbers = range(limits.MAX_PENDING_REQUESTS)
    pipes.send(*(request(number, "ping") for number in numbers), notification)
    for number in numbers:
        assert json.loads(pipes.gate.readline())["id"] == number
    assert json.loads(pipes.gate.readline()) == notification
    pipes.send(request("one more"))
    assert pipes.gate.readline() == ""
    assert pipes.events.endswith("session ended: too many pending requests\n")


def test_a_line_may_have_the_maximum_length(pipes: Pipes) -> None:
    line = json.dumps(request(1, "ping"))
    line += " " * (limits.MAX_LINE_BYTES - len(line))
    writer = threading.Thread(target=pipes.send, args=(line, line + " "))
    writer.start()
    assert json.loads(pipes.gate.readline()) == request(1, "ping")
    assert pipes.gate.readline() == ""
    writer.join(5)
    assert pipes.events.endswith("session ended: message too long\n")


def test_an_endless_line_ends_the_session(pipes: Pipes) -> None:
    def flood() -> None:
        try:
            while True:
                os.write(pipes.to_server, b"x" * 65536)
        except OSError:
            pass

    writer = threading.Thread(target=flood)
    writer.start()
    assert pipes.gate.readline() == ""
    assert len(pipes.gate._buffer) <= limits.MAX_LINE_BYTES + wire._READ_BYTES
    pipes.close(pipes.stdin)
    writer.join(5)
    assert not writer.is_alive()
    assert pipes.events.endswith("session ended: message too long\n")


def test_split_lines_are_joined_and_an_unfinished_one_is_dropped(pipes: Pipes) -> None:
    text = json.dumps(request(1, "ping")).encode()
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.append(pipes.gate.readline()))
    reader.start()
    for index in range(len(text)):
        os.write(pipes.to_server, text[index : index + 1])
    os.write(pipes.to_server, b"\n" + text)
    reader.join(5)
    assert json.loads(lines[0]) == request(1, "ping")
    pipes.close(pipes.to_server)
    assert pipes.gate.readline() == ""


def test_closing_wakes_a_blocked_read(pipes: Pipes) -> None:
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.append(pipes.gate.readline()))
    reader.start()
    time.sleep(0.05)
    assert reader.is_alive()
    pipes.gate.close()
    reader.join(5)
    assert lines == [""]
    # Signals may repeat; the pipe that carries them never blocks.
    for _ in range(100_000):
        pipes.gate.close()


# --- Output -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected", "text"),
    [
        (-32700, -32700, "Parse error"),
        (-32600, -32600, "Invalid request"),
        (-32601, -32601, "Method not found"),
        (-32602, -32602, "Invalid params"),
        (-32603, -32603, "Internal error"),
        (0, -32603, "Internal error"),
        ("marker", -32603, "Internal error"),
        ([1], -32603, "Internal error"),
    ],
)
def test_errors_carry_only_fixed_texts(
    pipes: Pipes, code: object, expected: int, text: str
) -> None:
    error = {"code": code, "message": "marker", "data": {"supported": ["marker"]}}
    answer = pipes.reply({"jsonrpc": "2.0", "id": 1, "error": error})
    assert answer["error"] == {"code": expected, "message": text}


def test_a_version_error_keeps_the_supported_versions(pipes: Pipes) -> None:
    data = {"supported": ["2026-07-28"], "requested": "marker"}
    error = {"code": -32022, "message": "marker", "data": data}
    assert pipes.reply({"jsonrpc": "2.0", "id": 1, "error": error})["error"] == {
        "code": -32022,
        "message": "Unsupported protocol version",
        "data": {"supported": ["2026-07-28"], "requested": "unsupported"},
    }
    error = {"code": -32022, "message": "marker"}
    assert "data" not in pipes.reply({"id": 1, "error": error})["error"]


def test_an_oversized_reply_becomes_an_error(pipes: Pipes) -> None:
    fitting = {"jsonrpc": "2.0", "id": 1, "result": {"a": ""}}
    fitting["result"] = {"a": "x" * (limits.MAX_FRAME_BYTES - len(json.dumps(fitting)))}
    sent: list[Any] = []
    # One byte is left for the line ending.
    text = json.dumps(fitting)
    fitting["result"] = {"a": "x" * (text.count("x") - 1)}
    reader = threading.Thread(target=lambda: sent.append(read_line(pipes)))
    reader.start()
    pipes.gate.write(json.dumps(fitting) + "\n")
    reader.join(5)
    assert sent == [fitting]
    fitting["result"] = {"a": "x" * text.count("x")}
    pipes.gate.write(json.dumps(fitting) + "\n")
    assert read_line(pipes)["error"]["code"] == -32603


def read_lines(pipes: Pipes, count: int) -> list[Any]:
    data = b""
    while data.count(b"\n") < count:
        data += os.read(pipes.from_server, 65536)
    return [json.loads(line) for line in data.splitlines()]


def read_line(pipes: Pipes) -> Any:
    (line,) = read_lines(pipes, 1)
    return line


def test_messages_that_are_no_replies_stay_inside(pipes: Pipes) -> None:
    pipes.gate.write('{"jsonrpc": "2.0", "method": "notifications/message"}\n')
    pipes.gate.write('{"jsonrpc": "2.0", "id": 1, "method": "roots/list"}\n')
    assert pipes.reply({"id": 2, "result": {}}) == {"id": 2, "result": {}}


def test_a_request_is_pending_until_the_client_took_its_reply(pipes: Pipes) -> None:
    pipes.send(request(1), request(2))
    for _ in range(2):
        pipes.gate.readline()
    # The size of a pipe depends on the system and on what its user already has.
    with suppress(PermissionError):
        fcntl.fcntl(pipes.stdout, fcntl.F_SETPIPE_SZ, 32_768)
    capacity = fcntl.fcntl(pipes.stdout, fcntl.F_GETPIPE_SZ)
    assert capacity < limits.MAX_FRAME_BYTES
    text = "x" * (capacity * 5 // 8)
    large = {"jsonrpc": "2.0", "id": 1, "result": {"a": text}}

    def reply() -> None:
        for number in (1, 2, 1):
            pipes.gate.write(json.dumps({**large, "id": number}) + "\n")

    writer = threading.Thread(target=reply)
    writer.start()
    # The pipe takes the first reply and only part of the second one.
    eventually(lambda: pipes.gate._pending == {2})
    time.sleep(0.05)
    assert pipes.gate._pending == {2}
    assert [reply["id"] for reply in read_lines(pipes, 3)] == [1, 2, 1]
    writer.join(5)
    assert pipes.gate._pending == set()


def test_a_client_that_stopped_reading_delays_the_end_only_briefly(
    pipes: Pipes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wire, "_LAST_WRITE_SECONDS", 0.2)
    reply = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"a": "x" * 60_000}})

    def write() -> None:
        for _ in range(5):
            pipes.gate.write(reply + "\n")

    writer = threading.Thread(target=write)
    writer.start()
    time.sleep(0.05)
    assert writer.is_alive()
    started = time.monotonic()
    pipes.gate.close()
    writer.join(5)
    # The replies share one allowance.
    assert 0.1 < time.monotonic() - started < 2


def test_a_last_reply_is_still_sent_after_the_end(pipes: Pipes) -> None:
    pipes.gate.close()
    assert pipes.reply({"id": 1, "result": {}}) == {"id": 1, "result": {}}


def test_a_client_that_closed_its_end_ends_the_session(pipes: Pipes) -> None:
    pipes.send(request(1))
    pipes.gate.readline()
    pipes.close(pipes.from_server)
    pipes.gate.write('{"jsonrpc": "2.0", "id": 1, "result": {}}\n')
    assert pipes.gate.readline() == ""
