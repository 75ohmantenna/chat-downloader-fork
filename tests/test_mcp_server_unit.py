# SPDX-License-Identifier: MIT

"""Whole sessions: the real SDK server and real children, over the client's pipes."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import jsonschema
import mcp_types as types
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import MCPError

from chat_downloader.mcp_server import limits, server, supervisor
from chat_downloader.mcp_server.archive_files import open_archives
from chat_downloader.mcp_server.catalog import TOOLS
from chat_downloader.mcp_server.diagnostics import Diagnostics
from chat_downloader.mcp_server.supervisor import Supervisor
from chat_downloader.mcp_server.tools import Toolbox
from chat_downloader.metadata import __version__
from tests.mcp_children import contacted, program
from tests.mcp_helpers import (
    MARKER,
    VIDEO_URL,
    Record,
    alive,
    chat_record,
    children,
    eventually,
    lines,
    widest_records,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from chat_downloader.mcp_server.archive_files import Archive

COMMAND = Path(sys.executable).parent / "chat_downloader_mcp"
INITIALIZE = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "test", "version": "1"},
}
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"


class Client:
    """Speak the protocol line by line over two descriptors."""

    def __init__(self, to_server: int, from_server: int) -> None:
        self.to_server, self.from_server = to_server, from_server
        self.buffer = b""
        self.received = 0
        self.closed = False

    def send(self, message: object) -> None:
        text = message if isinstance(message, str) else json.dumps(message)
        os.write(self.to_server, text.encode() + b"\n")

    def request(self, request_id: object, method: str, params: object = None) -> None:
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        self.send(message if params is None else {**message, "params": params})

    def call(self, request_id: object, name: str, **arguments: object) -> None:
        params = {"name": name, "arguments": arguments}
        self.request(request_id, "tools/call", params)

    def cancel(self, request_id: object) -> None:
        params = {"requestId": request_id, "reason": MARKER}
        method = "notifications/cancelled"
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def receive(self, seconds: float = 30) -> Any:
        """Return the next message, or None at the end of the output."""
        deadline = time.monotonic() + seconds
        while b"\n" not in self.buffer:
            left = deadline - time.monotonic()
            assert left > 0, "no message arrived"
            if select.select([self.from_server], [], [], left)[0]:
                data = os.read(self.from_server, 65536)
                if not data:
                    assert self.buffer == b""
                    return None
                self.buffer += data
        line, _, self.buffer = self.buffer.partition(b"\n")
        self.received = len(line) + 1
        assert self.received <= limits.MAX_FRAME_BYTES
        message = json.loads(line)
        assert message["jsonrpc"] == "2.0"
        return message

    def handshake(self) -> Any:
        self.request("init", "initialize", INITIALIZE)
        answer = self.receive()
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return answer["result"]

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            os.close(self.to_server)


class Host:
    """Run the server on the main thread and a script of the client beside it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.archives: Mapping[str, Archive] = {}
        self.sessions: list[Supervisor] = []
        self.gates: list[Any] = []
        self.log = ""

    def children_run(self, bootstrap: str, cleanup: float = 5.0) -> None:
        """Select the children's program and the time for their cleanup."""

        def create() -> Supervisor:
            session = Supervisor(bootstrap=bootstrap, cleanup_seconds=cleanup)
            self.sessions.append(session)
            return session

        self.monkeypatch.setattr(server, "Supervisor", create)

    def serve(self, script: Callable[[Client], object], *, reads: bool = True) -> None:
        """Serve one client until its script has ended."""
        build = server.build_server

        def record(toolbox: Any, gate: Any, diagnostics: Any) -> Any:
            self.gates.append(gate)
            return build(toolbox, gate, diagnostics)

        self.monkeypatch.setattr(server, "build_server", record)
        stdin, to_server = os.pipe()
        from_server, stdout = os.pipe()
        log, stderr = os.pipe()
        client = Client(to_server, from_server)
        errors: list[BaseException] = []

        def act() -> None:
            try:
                script(client)
                client.close()
                while reads and client.receive() is not None:
                    pass
            except BaseException as error:
                errors.append(error)
                client.close()

        thread = threading.Thread(target=act, daemon=True)
        thread.start()
        try:
            server.serve(stdin, stdout, Diagnostics(stderr), self.archives)
        finally:
            # The end of the real process closes its side of both pipes, and the
            # pipe that wakes its gate.
            os.close(stdin)
            os.close(stdout)
            os.close(self.gates[-1]._closed)
            os.close(self.gates[-1]._close_signal)
            thread.join(30)
            os.close(stderr)
            self.log = os.read(log, 100_000).decode()
            os.close(from_server)
            os.close(log)
        if errors:
            raise errors[0]

    @property
    def busy(self) -> int:
        return self.sessions[-1]._network_slots.borrowed_tokens


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[Host]:
    before = children()
    running = Host(monkeypatch)
    running.children_run(program("finite"))
    yield running
    assert children() == before


# --- Discovery and calls ----------------------------------------------------


def test_a_session_offers_only_read_only_tools(host: Host) -> None:
    def script(client: Client) -> None:
        found = client.handshake()
        # The first SDK 2 releases also name an empty group of experimental features.
        offered = {name for name, value in found["capabilities"].items() if value}
        assert offered <= {"tools"} <= set(found["capabilities"])
        assert found["serverInfo"]["name"] == "chat_downloader_mcp"
        assert found["serverInfo"]["version"] == __version__
        assert "never" in found["instructions"]
        client.request(1, "tools/list")
        tools = client.receive()["result"]["tools"]
        assert [tool["name"] for tool in tools] == [spec.name for spec in TOOLS]
        for tool in tools:
            local = tool["name"] == "analyze_archive"
            assert tool["annotations"] == {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": local,
                "openWorldHint": not local,
            }
            jsonschema.Draft202012Validator.check_schema(tool["inputSchema"])
            jsonschema.Draft202012Validator.check_schema(tool["outputSchema"])
        client.request(2, "ping")
        assert client.receive()["result"] == {}

    host.serve(script)
    assert host.log == ""


def no_constant(name: str) -> None:
    message = f"{name} is no JSON"
    raise AssertionError(message)


@pytest.mark.parametrize("mode", ["finite", "immeasurable"])
def test_a_result_is_sent_as_data_and_as_text(host: Host, mode: str) -> None:
    schemas = {spec.name: spec.output_schema for spec in TOOLS}
    host.children_run(program(mode))

    def script(client: Client) -> None:
        client.handshake()
        for number, name in enumerate(("get_chat", "get_stream_info")):
            client.call(number, name, url=VIDEO_URL)
            result = client.receive()["result"]
            assert not result.get("isError")
            data = result["structuredContent"]
            jsonschema.validate(data, schemas[name])
            texts = [part["text"] for part in result["content"]]
            assert [json.loads(t, parse_constant=no_constant) for t in texts] == [data]
            assert data["stop_reason"] in {"completed", "stream_ended"}
            assert data["stream"]["duration_seconds"] is None
            assert "unknown" not in data or "duration_seconds" in data["unknown"]

    host.serve(script)


def test_an_archive_is_analyzed_in_a_child(host: Host, tmp_path: Path) -> None:
    directory = tmp_path / "home"
    directory.mkdir(mode=0o700)
    path = directory / "a.jsonl"
    path.write_bytes(lines([chat_record(number) for number in range(5)]))
    host.archives = open_archives([str(path)])
    host.children_run(supervisor.BOOTSTRAP)

    def script(client: Client) -> None:
        client.handshake()
        client.call(1, "analyze_archive", archive="a.jsonl", max_records=3)
        first = client.receive()["result"]["structuredContent"]
        assert (first["stop_reason"], first["counts"]["scanned"]) == ("scan_limit", 3)
        cursor = first["next_cursor"]
        client.call(2, "analyze_archive", archive="a.jsonl", cursor=cursor)
        answer = client.receive()
        assert "structuredContent" in answer["result"], answer
        second = answer["result"]["structuredContent"]
        assert (second["stop_reason"], second["counts"]["scanned"]) == ("completed", 2)

    try:
        host.serve(script)
    finally:
        os.close(host.archives["a.jsonl"].descriptor)


def test_failures_carry_only_fixed_texts(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    def script(client: Client) -> None:
        client.handshake()
        client.call(1, "get_chat", url=f"https://{MARKER}.com/")
        result = client.receive()["result"]
        assert result["isError"]
        assert "structuredContent" not in result
        assert result["content"][0]["text"].startswith("unsupported_url: ")
        assert MARKER not in json.dumps(result)

        client.call(2, MARKER)
        error = client.receive()["error"]
        assert error == {"code": -32602, "message": "Invalid params"}

        async def fail(_self: object, _name: str, _arguments: object) -> None:
            raise RuntimeError(MARKER)

        monkeypatch.setattr(Toolbox, "run", fail)
        client.call(3, "get_chat", url=VIDEO_URL)
        result = client.receive()["result"]
        assert result["isError"]
        assert result["content"][0]["text"] == (
            "internal_error: The server failed to handle this call."
        )

    host.serve(script)
    assert host.log == "chat_downloader_mcp: internal error in a tool call\n"


# --- Cancellation, slots and shutdown ---------------------------------------


def test_a_cancelled_call_gets_no_reply_and_blocks_nothing(host: Host) -> None:
    host.children_run(program("idle"))

    def script(client: Client) -> None:
        client.handshake()
        for number in range(3):
            client.call("call", "get_chat", url=VIDEO_URL)
            eventually(children)
            client.request("ping", "ping")
            assert client.receive()["id"] == "ping"
            client.request("list", "tools/list")
            assert client.receive()["id"] == "list"
            client.cancel("call")
            # The same id is free as soon as the handler has seen the cancel.
            eventually(lambda: host.gates[-1]._pending == set())
            assert number < 3
        eventually(lambda: host.busy == 0)
        client.request("last", "ping")
        assert client.receive()["id"] == "last"

    host.serve(script)


def test_calls_beyond_the_slots_are_refused_at_once(host: Host) -> None:
    host.children_run(program("idle"))

    def script(client: Client) -> None:
        client.handshake()
        for number in range(limits.NETWORK_SLOTS + 1):
            client.call(number, "get_chat", url=VIDEO_URL)
        answer = client.receive(5)
        assert answer["id"] == limits.NETWORK_SLOTS
        assert answer["result"]["content"][0]["text"].startswith("busy: ")
        client.call("info", "get_stream_info", url="https://example.com")
        assert client.receive(5)["result"]["content"][0]["text"].startswith("uns")
        for number in range(limits.NETWORK_SLOTS):
            client.cancel(number)
        eventually(lambda: host.busy == 0)

    host.serve(script)


def end_of_input(client: Client) -> None:
    client.close()


def terminate(_client: Client) -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def interrupt(_client: Client) -> None:
    os.kill(os.getpid(), signal.SIGINT)


def violate(client: Client) -> None:
    client.call(0, "get_chat", url=VIDEO_URL)


@pytest.mark.parametrize("end", [end_of_input, terminate, interrupt, violate])
def test_every_shutdown_cleans_up_its_children(
    host: Host, tmp_path: Path, end: Callable[[Client], None]
) -> None:
    log = tmp_path / "log"
    host.children_run(program("idle", log))

    def script(client: Client) -> None:
        client.handshake()
        for number in range(2):
            client.call(number, "get_chat", url=VIDEO_URL)
        eventually(lambda: len(children()) == 2)
        # Wait until both children read from their provider.
        eventually(lambda: contacted(log, children=2))
        time.sleep(1)
        started = time.monotonic()
        end(client)
        while client.receive(15) is not None:
            pass
        assert time.monotonic() - started < 15

    host.serve(script, reads=False)
    closed = log.read_text(encoding="utf-8").splitlines()
    assert sorted(closed) == ["chat closed"] * 2 + ["downloader closed"] * 2
    violated = "session ended: request id used again" in host.log
    assert violated is (end is violate)


def test_a_shutdown_kills_children_that_do_not_end(host: Host, tmp_path: Path) -> None:
    log = tmp_path / "log"
    host.children_run(program("stuck", log), cleanup=0.5)

    def script(client: Client) -> None:
        client.handshake()
        client.call(1, "get_chat", url=VIDEO_URL)
        eventually(lambda: contacted(log))

    started = time.monotonic()
    host.serve(script)
    assert time.monotonic() - started < 15


def test_a_repeated_signal_does_not_interrupt_the_cleanup(
    host: Host, tmp_path: Path
) -> None:
    log = tmp_path / "log"
    host.children_run(program("stuck", log), cleanup=3)

    def script(client: Client) -> None:
        client.handshake()
        client.call(1, "get_chat", url=VIDEO_URL)
        eventually(lambda: contacted(log))
        for _ in range(4):
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.2)
        # The cleanup is still waiting for this child.
        assert children()

    host.serve(script)


# --- Unusual clients --------------------------------------------------------


def test_sessions_work_without_a_handshake(host: Host) -> None:
    def script(client: Client) -> None:
        # The first request decides how the SDK treats the session.
        meta = {VERSION_KEY: "2026-07-28", CAPABILITIES_KEY: {}}
        client.request(1, "tools/list", {"_meta": meta})
        assert len(client.receive()["result"]["tools"]) == len(TOOLS)
        params = {"name": "get_stream_info", "arguments": {"url": VIDEO_URL}}
        client.request(2, "tools/call", {**params, "_meta": meta})
        assert client.receive()["result"]["structuredContent"]["stream"]["id"] == "x"

    host.serve(script)


@pytest.mark.parametrize("params", [None, {"_meta": {VERSION_KEY: "2026-07-28"}}])
def test_an_unsupported_first_method_is_not_found(
    host: Host, params: Record | None
) -> None:
    def script(client: Client) -> None:
        client.request(1, "resources/list", params)
        assert client.receive()["error"] == {
            "code": -32601,
            "message": "Method not found",
        }

    host.serve(script)


def test_an_unknown_version_gets_the_supported_ones(host: Host) -> None:
    def script(client: Client) -> None:
        meta = {VERSION_KEY: "1999-01-01", CAPABILITIES_KEY: {}}
        client.request(1, "tools/list", {"_meta": meta})
        error = client.receive()["error"]
        assert (error["code"], error["message"]) == (
            -32022,
            "Unsupported protocol version",
        )
        assert "2026-07-28" in error["data"]["supported"]
        assert error["data"]["requested"] == "unsupported"

    host.serve(script)


def test_malformed_requests_get_one_correlated_reply(host: Host) -> None:
    deep: object = {}
    for _ in range(300):
        deep = [deep]

    def script(client: Client) -> None:
        client.handshake()
        for number, params in enumerate(([1], deep, "x", {"_meta": deep})):
            client.request(number, "tools/list", params)
            client.request(f"ping {number}", "ping")
            answers = {answer["id"]: answer for answer in map(read, [client] * 2)}
            assert set(answers) == {number, f"ping {number}"}
            assert set(answers[number]) == {"jsonrpc", "id", "error"}
            assert MARKER not in json.dumps(answers)
        # Python itself refuses to read these.
        call = '{"name":"analyze_archive","arguments":{"max_records":%s}}'
        for number, value in enumerate(("9" * 5_000, "[" * 9**5 + "]" * 9**5), 20):
            line = '{"jsonrpc":"2.0","id":%d,"method":"tools/call","params":%s}'
            client.send(line % (number, call % value))
            client.request(f"ping {number}", "ping")
            answers = {answer["id"]: answer for answer in map(read, [client] * 2)}
            assert answers[number]["error"]["message"] == "Invalid request"
            assert f"ping {number}" in answers
        # An escaped lone surrogate parses as JSON, but is no valid text.
        client.send('{"jsonrpc":"2.0","id":9,"method":"ping","params":{"a":"\\ud800"}}')
        assert client.receive()["id"] == 9
        eventually(lambda: host.gates[-1]._pending == set())

    host.serve(script)


def read(client: Client) -> Any:
    return client.receive()


def test_pipelined_calls_and_cancels_leave_nothing_behind(host: Host) -> None:
    """A cancel can arrive before, while or after its request is handled."""

    def script(client: Client) -> None:
        client.handshake()
        for number in range(200):
            client.call(number, "get_chat", url="https://example.com")
            client.cancel(number)
        client.request("end", "ping")
        while client.receive()["id"] != "end":
            pass
        eventually(lambda: host.gates[-1]._pending == set())

    host.serve(script)
    assert host.log == ""


def test_a_late_cancel_does_not_affect_the_next_use_of_an_id(host: Host) -> None:
    def script(client: Client) -> None:
        client.handshake()
        for _ in range(20):
            client.request(1, "ping")
            assert client.receive()["id"] == 1
            client.cancel(1)
            client.request(1, "ping")
            assert client.receive()["id"] == 1

    host.serve(script)


@pytest.mark.parametrize("cancelling", [False, True])
def test_a_client_that_never_reads_cannot_grow_the_server(
    host: Host, cancelling: bool
) -> None:
    def script(client: Client) -> None:
        client.handshake()
        try:
            for number in range(10_000):
                client.request(number, "tools/list")
                if cancelling:
                    client.cancel(number)
        except BrokenPipeError:
            pass
        # Every reply is 33 KB, so the client's pipe is full after two of them.
        assert len(host.gates[-1]._pending) <= limits.MAX_PENDING_REQUESTS

    started = time.monotonic()
    host.serve(script, reads=False)
    assert time.monotonic() - started < 30
    assert "session ended: too many pending requests" in host.log


def test_a_cancel_arrives_while_the_output_is_blocked(host: Host) -> None:
    """The SDK itself would answer some of these lines from its reader."""
    host.children_run(program("idle"))
    deep: object = {}
    for _ in range(300):
        deep = [deep]
    malformed = [
        {"method": "ping", "params": {"a": deep}},
        {"method": "ping", "params": {"a": "\ud800"}},
        {"method": 7},
        {"method": "tools/list", "jsonrpc": "1.0"},
    ]

    def script(client: Client) -> None:
        client.handshake()
        client.call("call", "get_chat", url=VIDEO_URL)
        eventually(children)
        for number in range(20):
            client.request(number, "tools/list")
        for number in range(20, 40):
            client.request(number, "initialize", INITIALIZE)
        # With the call itself, all but one of the pending requests are in use.
        for number in range(40, limits.MAX_PENDING_REQUESTS - 2):
            fields = malformed[number % len(malformed)]
            client.send({"jsonrpc": "2.0", "id": number, **fields})
        for unusable in ("\ud800", "x" * 200, 1.5, [1]):
            client.request(unusable, "ping")
            client.cancel(unusable)
        client.cancel("call")
        eventually(lambda: host.busy == 0)
        # The pipe holds at most two of the lists, so the output is still blocked.
        assert len(host.gates[-1]._pending & set(range(20))) >= 18
        assert "call" not in host.gates[-1]._pending
        expected = set(range(limits.MAX_PENDING_REQUESTS - 2))
        assert {client.receive()["id"] for _ in expected} == expected

    host.serve(script)
    assert host.log == ""


def test_a_deadline_passes_while_the_output_is_blocked(host: Host) -> None:
    host.children_run(program("idle"))

    def script(client: Client) -> None:
        client.handshake()
        client.call("call", "get_chat", url=VIDEO_URL, timeout_seconds=5)
        eventually(children)
        for number in range(20):
            client.request(number, "tools/list")
        started = time.monotonic()
        eventually(lambda: host.busy == 0, 15)
        assert time.monotonic() - started < 10
        assert "call" in host.gates[-1]._pending
        answers = {answer["id"]: answer for answer in map(read, [client] * 21)}
        result = answers["call"]["result"]["structuredContent"]
        assert result["stop_reason"] == "deadline"

    host.serve(script)


# --- The installed command and the SDK's client -----------------------------


NOISE = f"""\
import os, sys

class Finder:
    def find_spec(self, name, *_rest):
        if name in ("websocket", "chat_downloader.mcp_server.archive_scan"):
            print("{MARKER}", flush=True)
            print("{MARKER}", file=sys.stderr, flush=True)
            for descriptor in (1, 2):
                os.write(descriptor, b"{MARKER}")

sys.meta_path.insert(0, Finder())
"""


async def use_sdk_client(
    parameters: StdioServerParameters, log: Path, scenario: Any
) -> None:
    with log.open("w", encoding="utf-8") as errlog:
        async with (
            stdio_client(parameters, errlog=errlog) as streams,
            ClientSession(*streams) as session,
        ):
            with anyio.fail_after(60):
                await session.initialize()
                await scenario(session)


def test_the_sdk_client_works_with_the_installed_command(tmp_path: Path) -> None:
    """Use a dependency that prints whenever it is imported."""
    directory = tmp_path / "home"
    directory.mkdir(mode=0o700)
    archive = directory / "a.jsonl"
    archive.write_bytes(lines([chat_record(number) for number in range(3)]))
    noise = tmp_path / "noise"
    noise.mkdir()
    (noise / "sitecustomize.py").write_text(NOISE, encoding="utf-8")
    parameters = StdioServerParameters(
        command=str(COMMAND),
        args=["--archive", str(archive)],
        env={"PYTHONPATH": str(noise), "SSLKEYLOGFILE": str(tmp_path / "keys")},
    )

    async def scenario(session: ClientSession) -> None:
        listed = await session.list_tools()
        assert [tool.name for tool in listed.tools] == [spec.name for spec in TOOLS]
        result = await session.call_tool("analyze_archive", {"archive": "a.jsonl"})
        assert not result.is_error
        assert result.structured_content is not None
        assert result.structured_content["counts"]["scanned"] == 3
        failed = await session.call_tool("get_chat", {"url": "x", MARKER: 1})
        assert failed.is_error
        assert isinstance(failed.content[0], types.TextContent)
        assert failed.content[0].text.startswith("invalid_arguments: ")
        with pytest.raises(MCPError, match="Invalid params"):
            await session.call_tool(MARKER, {})

    log = tmp_path / "log"
    anyio.run(use_sdk_client, parameters, log, scenario)
    assert log.read_text(encoding="utf-8") == ""
    assert not (tmp_path / "keys").exists()


REFUSE_CHILDREN = """\
import os, sys
sys.addaudithook(lambda event, _values: event == "subprocess.Popen" and os._exit(9))
"""
BASE: dict[str, Record] = {
    **{spec.name: {"url": VIDEO_URL} for spec in TOOLS},
    "search_chat": {"url": VIDEO_URL, "keyword": "a"},
    "analyze_archive": {"archive": "a.jsonl"},
}
NOT_ACCEPTED = ("output", "headers", "cookies", "proxy", "client_id", "read_timeout")


def broken_values(schema: Record) -> list[object]:
    """Return values around the limits of one argument, and of other types."""
    rules = next(
        (rule for rule in schema.get("anyOf", ()) if rule["type"] != "null"), schema
    )
    values: list[object] = [7, 1.5, True, "7", "", [], [7], {"a": 1}]
    values += [rules["minimum"] - 1] if "minimum" in rules else []
    values += [rules["maximum"] + 1] if "maximum" in rules else []
    values += ["x" * (rules["maxLength"] + 1)] if "maxLength" in rules else []
    values += [["x"] * (rules["maxItems"] + 1)] if "maxItems" in rules else []
    # The only patterns are those of times.
    values += ["2026-05-01T00:00", "2026-05-01T00:00:00.0000001Z"] * (
        "pattern" in rules
    )
    return values


def invalid_calls(name: str, schema: Record) -> list[Record]:
    """Break the arguments of one tool in every way that its schema rules out."""
    base = BASE[name]
    calls = [{}, *({**base, extra: MARKER} for extra in (MARKER, *NOT_ACCEPTED))]
    calls += [
        {**base, argument: value}
        for argument, rules in schema["properties"].items()
        for value in broken_values(rules)
    ]
    check = jsonschema.Draft202012Validator(schema)
    calls = [call for call in calls if not check.is_valid(call)]
    # A schema cannot express these.
    if "message_groups" in schema["properties"]:
        calls.append({**base, "message_types": ["a"], "message_groups": ["b"]})
    if "start_time" in schema["properties"]:
        calls.append({**base, "start_time": 20, "end_time": 10})
    if name == "search_chat":
        calls.append({"url": VIDEO_URL})
    if name == "analyze_archive":
        late, early = "2026-05-02T00:00Z", "2026-05-01T00:00Z"
        calls += [
            {**base, "start_offset": 20, "end_offset": 10},
            {**base, "start_timestamp": late, "end_timestamp": early},
            {**base, "start_timestamp": "2026-02-30T00:00Z"},
        ]
    return calls


def test_the_sdk_client_gets_a_fixed_refusal_of_invalid_input(tmp_path: Path) -> None:
    """The first child process would end the server."""
    directory = tmp_path / "home"
    directory.mkdir(mode=0o700)
    archive = directory / "a.jsonl"
    archive.write_bytes(lines([chat_record()]))
    guard = tmp_path / "guard"
    guard.mkdir()
    (guard / "sitecustomize.py").write_text(REFUSE_CHILDREN, encoding="utf-8")
    parameters = StdioServerParameters(
        command=str(COMMAND),
        args=["--archive", str(archive)],
        env={"PYTHONPATH": str(guard)},
    )
    counts: dict[str, int] = {}

    async def scenario(session: ClientSession) -> None:
        for tool in (await session.list_tools()).tools:
            calls = invalid_calls(tool.name, tool.input_schema)
            counts[tool.name] = len(calls)
            for call in calls:
                result = await session.call_tool(tool.name, call)
                assert result.is_error, call
                assert result.structured_content is None
                (part,) = result.content
                assert isinstance(part, types.TextContent)
                assert part.text.startswith("invalid_arguments: "), call
                assert MARKER not in part.text
        with pytest.raises(MCPError):
            await session.call_tool("analyze_archive", BASE["analyze_archive"])

    log = tmp_path / "log"
    anyio.run(use_sdk_client, parameters, log, scenario)
    assert log.read_text(encoding="utf-8") == ""
    assert set(counts) == set(BASE)
    assert min(counts.values()) >= 14


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"url": VIDEO_URL, "unknown": 1},
        {"url": 7},
        {"url": VIDEO_URL, "max_messages": "5"},
        {"url": VIDEO_URL, "max_messages": 0},
        {"url": VIDEO_URL, "max_messages": 201},
        {"url": VIDEO_URL, "max_messages": 1.5},
        {"url": VIDEO_URL, "start_time": float("nan")},
        {"url": VIDEO_URL, "start_time": 20, "end_time": 10},
        {"url": VIDEO_URL, "message_types": ["a"], "message_groups": ["b"]},
        {"url": VIDEO_URL, "output": "/tmp/x"},
        {"url": VIDEO_URL, "headers": {"a": "b"}},
        {"url": VIDEO_URL, "cookies": "x"},
        {"url": VIDEO_URL, "proxy": "x"},
        {"url": "x" * 5_000},
    ],
)
def test_invalid_arguments_start_no_child(
    host: Host, monkeypatch: pytest.MonkeyPatch, arguments: Record
) -> None:
    async def refuse(*_arguments: object, **_options: object) -> None:
        raise AssertionError

    monkeypatch.setattr(supervisor.anyio, "open_process", refuse)

    def script(client: Client) -> None:
        client.handshake()
        client.call(1, "get_chat", **arguments)
        answer = client.receive()
        text = answer["result"]["content"][0]["text"]
        assert text.startswith(("invalid_arguments: ", "unsupported_url: "))
        client.call(2, "search_chat", url=VIDEO_URL)
        text = client.receive()["result"]["content"][0]["text"]
        assert text.startswith("invalid_arguments: ")

    host.serve(script)
    assert host.log == ""


SERVER = """\
import sys; sys.path.insert(0, {root!r})
from chat_downloader.mcp_server import server, supervisor
from chat_downloader.mcp_server.archive_files import open_archives
from chat_downloader.mcp_server.diagnostics import Diagnostics
supervisor.Supervisor.__init__.__kwdefaults__["bootstrap"] = {bootstrap!r}
server.serve(0, 1, Diagnostics(2), open_archives({archives!r}))
"""


@contextmanager
def server_process(
    bootstrap: str, *archives: Path
) -> Iterator[tuple[subprocess.Popen[bytes], Client]]:
    """Run the server in a process of its own, with this program as its children."""
    code = SERVER.format(
        root=str(Path(__file__).resolve().parent.parent),
        bootstrap=bootstrap,
        archives=[str(path) for path in archives],
    )
    process = subprocess.Popen(  # noqa: S603 — fixed program
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    with process:
        try:
            yield process, Client(process.stdin.fileno(), process.stdout.fileno())
        finally:
            process.kill()


def test_a_signal_to_the_whole_group_still_cleans_up(tmp_path: Path) -> None:
    """A terminal signals the server's group; the children are not in it."""
    log = tmp_path / "log"
    with server_process(program("idle", log)) as (process, client):
        client.handshake()
        client.call(1, "get_chat", url=VIDEO_URL)
        eventually(lambda: contacted(log))
        (child,) = children(process.pid)
        os.killpg(process.pid, signal.SIGTERM)
        assert process.wait(20) == 0
        assert not alive(child)
    assert log.read_text(encoding="utf-8") == "chat closed\ndownloader closed\n"


def test_a_cancel_ends_only_its_call_in_a_real_server(tmp_path: Path) -> None:
    log = tmp_path / "log"
    with server_process(program("idle", log)) as (process, client):
        client.handshake()
        client.call("call", "get_chat", url=VIDEO_URL)
        eventually(lambda: contacted(log))
        (child,) = children(process.pid)
        client.cancel("call")
        # The next replies are those to later requests, not one to the call.
        client.request("ping", "ping")
        assert client.receive() == {"jsonrpc": "2.0", "id": "ping", "result": {}}
        client.request("list", "tools/list")
        answer = client.receive()
        assert answer["id"] == "list"
        assert len(answer["result"]["tools"]) == len(TOOLS)
        eventually(lambda: not alive(child))
        assert process.poll() is None
        assert process.stdin is not None
        process.stdin.close()
        assert client.receive() is None
        assert process.wait(20) == 0
    assert log.read_text(encoding="utf-8") == "chat closed\ndownloader closed\n"


SMILE = "\N{GRINNING FACE}"


# JSON writes the first character in six bytes and the second one in four.
@pytest.mark.parametrize(("character", "handshake"), [("\x01", True), (SMILE, False)])
def test_the_largest_result_of_every_tool_fits_into_a_frame(
    tmp_path: Path, character: str, handshake: bool
) -> None:
    """Measure what a real server writes, with the longest ID it accepts."""
    directory = tmp_path / "home"
    directory.mkdir(mode=0o700)
    archive = directory / "a.jsonl"
    archive.write_bytes(lines(widest_records()))
    request_id = character * limits.MAX_REQUEST_ID_CHARS
    wanted: dict[str, Record] = {
        "get_chat": {"max_messages": 200},
        "search_chat": {"max_matches": 200, "keyword": SMILE, "author": SMILE * 100},
        "get_chat_stats": {"bucket_seconds": 1},
        "get_stream_info": {},
        "monitor_chat": {"max_messages": 200},
        "analyze_archive": {
            "max_messages": 200,
            "bucket_seconds": 1,
            "peak_count": limits.MAX_PEAKS,
        },
    }
    sizes: dict[str, int] = {}
    listed: dict[str, dict[str, int]] = {}
    schemas = {spec.name: spec.output_schema for spec in TOOLS}
    meta = {VERSION_KEY: "2026-07-28", CAPABILITIES_KEY: {}}
    with server_process(program("wide"), archive) as (_process, client):
        if handshake:
            client.handshake()
        for name, arguments in wanted.items():
            params: Record = {"name": name, "arguments": {**BASE[name], **arguments}}
            if not handshake:
                params["_meta"] = meta
            client.request(request_id, "tools/call", params)
            answer = client.receive()
            assert answer["id"] == request_id
            result = answer["result"]
            assert not result.get("isError"), result
            jsonschema.validate(result["structuredContent"], schemas[name])
            assert (
                json.loads(result["content"][0]["text"])
                == (result["structuredContent"])
            )
            sizes[name] = client.received
            statistics = result["structuredContent"].get("statistics", {})
            listed[name] = {
                part: len(value["buckets"] if isinstance(value, dict) else value)
                for part, value in statistics.items()
                if isinstance(value, dict | list)
            }
            if {"max_messages", "max_matches"} & set(arguments):
                assert result["structuredContent"]["truncation"] == ["messages"]
    assert max(sizes.values()) <= limits.MAX_FRAME_BYTES
    # Only the parts that must fit were left out.
    for name in ("get_chat", "search_chat", "monitor_chat", "analyze_archive"):
        assert sizes[name] > limits.MAX_FRAME_BYTES * 0.9, sizes
    most = {
        "types": limits.MAX_LISTED_TYPES,
        "top_authors": limits.MAX_LISTED_AUTHORS,
        "activity": limits.MAX_LISTED_BUCKETS,
    }
    assert listed["get_chat_stats"] == most
    assert listed["analyze_archive"] == {**most, "peaks": limits.MAX_PEAKS}
