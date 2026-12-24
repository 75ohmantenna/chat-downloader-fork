# SPDX-License-Identifier: MIT

"""Check every protocol line in both directions between the client and the SDK.

The SDK reads and writes through one ``Gate``. The gate bounds input, pending
requests and output, and lets only fixed error texts out. It uses the private
descriptors, so stray prints can never reach the client.
"""

from __future__ import annotations

import json
import math
import os
import re
import select
import time
from contextlib import suppress
from threading import Condition
from typing import TYPE_CHECKING

from . import limits

if TYPE_CHECKING:
    from collections.abc import Callable

    from .diagnostics import Diagnostics

_REQUESTS = frozenset(
    {"initialize", "ping", "server/discover", "tools/call", "tools/list"}
)
_UNSUPPORTED = "unsupported"
_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
_CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
_INVALID_REQUEST = -32600
_INTERNAL_ERROR = -32603
_UNSUPPORTED_VERSION = -32022
_ERROR_TEXTS = {
    -32700: "Parse error",
    _INVALID_REQUEST: "Invalid request",
    -32601: "Method not found",
    -32602: "Invalid params",
    _INTERNAL_ERROR: "Internal error",
    _UNSUPPORTED_VERSION: "Unsupported protocol version",
}
# A whole string, up to the end if it is not closed, or one bracket.
_STRUCTURE = re.compile(r'"(?:[^"\\]|\\.?)*+"?|[\[\]{}]')
_MAX_ID_DIGITS = len(str(-(2**63)))
_READ_BYTES = 64 * limits.KIB
# A pipe that polls as writable accepts this much without blocking.
_WRITE_BYTES = select.PIPE_BUF
_LAST_WRITE_SECONDS = 1.0
_RELEASE_SECONDS = 1.0


type RequestId = int | str | None


def request_key(request_id: RequestId) -> RequestId:
    """Return the identity under which the SDK correlates a request."""
    if isinstance(request_id, str):
        with suppress(ValueError):
            return int(request_id)
    return request_id


def _usable_id(value: object) -> int | str | None:
    """Accept bounded integers and strings that the SDK accepts as well."""
    if isinstance(value, str) and len(value) <= limits.MAX_REQUEST_ID_CHARS:
        # An escaped lone surrogate is valid JSON, but no text that can be sent.
        return None if any("\ud800" <= char <= "\udfff" for char in value) else value
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    return None


def _top_level(text: str) -> object:
    """Read a line that Python cannot, with null instead of nested values.

    Python refuses deep nesting and very long integers. A client whose request
    contains them still needs a reply, and that needs its ID.
    """
    parts, depth, copied = [], 0, 0
    for token in _STRUCTURE.finditer(text):
        if token[0] in ("[", "{"):
            depth += 1
            if depth == 2:
                parts += [text[copied : token.start()], "null"]
        elif token[0] in ("]", "}"):
            depth -= 1
            if depth == 1:
                copied = token.end()
    parts.append(text[copied:])
    try:
        return json.loads("".join(parts), parse_int=_bounded_integer)
    except ValueError:
        return None


def _bounded_integer(digits: str) -> float:
    """Return a number of any length; a long one is no usable ID."""
    return int(digits) if len(digits) <= _MAX_ID_DIGITS else math.inf


def _dump(message: dict[str, object]) -> str:
    return json.dumps(message, separators=(",", ":")) + "\n"


def _protocol_params(params: object) -> dict[str, object]:
    """Keep only what selects the protocol mode of a session."""
    meta = params.get("_meta") if isinstance(params, dict) else None
    version = meta.get(_VERSION_KEY) if isinstance(meta, dict) else None
    if isinstance(version, str) and len(version) <= 32 and version.isascii():
        return {"params": {"_meta": {_VERSION_KEY: version, _CAPABILITIES_KEY: {}}}}
    return {}


def _fixed_error(request_id: object, code: object, data: object = None) -> str:
    """Build an error reply from its code; only version lists keep their data."""
    known = code if isinstance(code, int) and code in _ERROR_TEXTS else _INTERNAL_ERROR
    error: dict[str, object] = {"code": known, "message": _ERROR_TEXTS[known]}
    if known == _UNSUPPORTED_VERSION and isinstance(data, dict):
        supported = data.get("supported")
        error["data"] = {"supported": supported, "requested": "unsupported"}
    return _dump({"jsonrpc": "2.0", "id": request_id, "error": error})


class Gate:
    """File object for the SDK's reader thread and writer thread."""

    def __init__(
        self,
        stdin: int,
        stdout: int,
        diagnostics: Diagnostics,
        validates: Callable[[str, RequestId], bool],
    ) -> None:
        """Serve two descriptors.

        ``validates`` says whether the SDK's reader accepts a line as a request
        with this ID, or as a notification without one. Its reader must never see
        another line: it answers those itself, and a client that does not read its
        replies could then keep it from reading a cancel.
        """
        self._stdin = stdin
        self._stdout = stdout
        self._diagnostics = diagnostics
        self._validates = validates
        self._closed, self._close_signal = os.pipe()
        self._ended = False
        self._buffer = bytearray()
        self._searched = 0
        self._charges = Condition()
        self._first = True
        self._pending: set[RequestId] = set()
        self._malformed: set[RequestId] = set()
        self._write_until: float | None = None

    def close(self) -> None:
        """End the session: wake a blocked read and bound a blocked write.

        Lines that already arrived are not handed on any more.
        """
        self._ended = True
        with suppress(BlockingIOError):
            os.set_blocking(self._close_signal, False)
            os.write(self._close_signal, b"x")

    def release(self, request_id: RequestId) -> None:
        """Forget a request that its handler saw cancelled; it gets no reply."""
        with self._charges:
            self._pending.discard(request_key(request_id))
            self._charges.notify_all()

    # Input -----------------------------------------------------------------

    def readline(self) -> str:
        """Return the next acceptable line, or an empty string at the end."""
        while (line := self._next_line()) is not None:
            forwarded = self._admit(line)
            if forwarded is not None:
                return forwarded
        return ""

    def _next_line(self) -> bytes | None:
        while not self._ended:
            end = self._buffer.find(b"\n", self._searched)
            size = len(self._buffer) if end < 0 else end
            if size > limits.MAX_LINE_BYTES:
                return self._end_session("message too long")
            if end >= 0:
                line = bytes(self._buffer[:end])
                del self._buffer[: end + 1]
                self._searched = 0
                return line
            self._searched = size
            ready = select.select([self._stdin, self._closed], [], [])[0]
            chunk = b"" if self._closed in ready else os.read(self._stdin, _READ_BYTES)
            if not chunk:
                return None
            self._buffer += chunk
        return None

    def _end_session(self, event: str) -> None:
        self._diagnostics.event(f"session ended: {event}")
        self.close()

    def _admit(self, line: bytes) -> str | None:
        """Rebuild one message from its known parts, or drop it."""
        try:
            text = line.decode()
        except UnicodeDecodeError:
            return None
        readable = True
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            readable, message = False, _top_level(text)
        if not isinstance(message, dict) or _is_response(message):
            return None
        if message.get("id") is None:
            return self._checked(_notification(message), None)
        request_id = _usable_id(message["id"])
        if request_id is None or not self._charge(request_id):
            return None
        first, self._first = self._first, False
        rebuilt = _request(request_id, message, first=first) if readable else None
        forwarded = self._checked(rebuilt, request_id)
        if forwarded is None:
            with self._charges:
                self._malformed.add(request_key(request_id))
            fallback = _unsupported(request_id, message.get("params"))
            forwarded = self._checked(fallback, request_id)
            if forwarded is None:
                self._end_session("a request could not be rebuilt")
        return forwarded

    def _checked(self, text: str | None, request_id: RequestId) -> str | None:
        """Return a rebuilt line only if the SDK's reader accepts it."""
        return text if text is not None and self._validates(text, request_id) else None

    def _charge(self, request_id: int | str) -> bool:
        """Count a request until its reply is written, within a fixed bound."""
        key = request_key(request_id)
        with self._charges:
            # The client can have a reply before the writer has released its request.
            if self._charges.wait_for(lambda: self._has_room(key), _RELEASE_SECONDS):
                self._pending.add(key)
                return True
            reused = key in self._pending
        self._end_session(
            "request id used again" if reused else "too many pending requests"
        )
        return False

    def _has_room(self, key: RequestId) -> bool:
        return (
            key not in self._pending
            and len(self._pending) < limits.MAX_PENDING_REQUESTS
        )

    # Output ----------------------------------------------------------------

    def write(self, text: str) -> int:
        """Send one reply and only then release its request."""
        message = json.loads(text)
        if "id" in message and "method" not in message:
            request_id = message["id"]
            if self._send(self._reply(text, message).encode()):
                with self._charges:
                    self._pending.discard(request_key(request_id))
                    self._malformed.discard(request_key(request_id))
                    self._charges.notify_all()
        return len(text)

    def flush(self) -> None:
        """Do nothing: ``write`` returns after the kernel accepted the bytes."""

    def _reply(self, text: str, message: dict[str, object]) -> str:
        request_id = message["id"]
        error = message.get("error")
        with self._charges:
            malformed = (
                isinstance(request_id, (int, str))
                and request_key(request_id) in self._malformed
            )
        if malformed:
            return _fixed_error(request_id, _INVALID_REQUEST)
        if isinstance(error, dict):
            return _fixed_error(request_id, error.get("code"), error.get("data"))
        if len(text.encode()) > limits.MAX_FRAME_BYTES:
            return _fixed_error(request_id, _INTERNAL_ERROR)
        return text

    def _send(self, frame: bytes) -> bool:
        """Write a frame without ever blocking after the session has ended."""
        view = memoryview(frame)
        while view:
            try:
                if not self._client_reads():
                    break
                view = view[os.write(self._stdout, view[:_WRITE_BYTES]) :]
            except OSError:
                break
        if view:
            self.close()
        return not view

    def _client_reads(self) -> bool:
        """Wait for space in the client's pipe; briefly once the session ended."""
        if self._write_until is None:
            readable, writable, _ = select.select([self._closed], [self._stdout], [])
            if not readable:
                return bool(writable)
            self._write_until = time.monotonic() + _LAST_WRITE_SECONDS
        wait = max(0.0, self._write_until - time.monotonic())
        return bool(select.select([], [self._stdout], [], wait)[1])


def _is_response(message: dict[str, object]) -> bool:
    """Whether this answers a request, of which this server sends none."""
    return "method" not in message and bool(message.keys() & {"result", "error"})


def _unsupported(request_id: RequestId, params: object) -> str:
    """Build a request that the SDK answers with an error in the client's mode."""
    request = {"jsonrpc": "2.0", "id": request_id, "method": _UNSUPPORTED}
    return _dump(request | _protocol_params(params))


def _request(
    request_id: RequestId, message: dict[str, object], *, first: bool
) -> str | None:
    """Rebuild a request; None means that it is malformed."""
    method, params = message.get("method"), message.get("params")
    if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return None
    if method not in _REQUESTS or (method == "initialize" and not first):
        return _unsupported(request_id, params)
    request = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        request["params"] = params
    try:
        return _dump(request)
    except RecursionError:
        # Writing can need a little more room than reading did.
        return None


def _notification(message: dict[str, object]) -> str | None:
    """Rebuild the two notifications that matter to a session of tools."""
    method, params = message.get("method"), message.get("params")
    if message.get("jsonrpc") != "2.0":
        return None
    if method == "notifications/initialized":
        return _dump({"jsonrpc": "2.0", "method": method})
    if method == "notifications/cancelled" and isinstance(params, dict):
        request_id = _usable_id(params.get("requestId"))
        if request_id is not None:
            cancelled: dict[str, object] = {"requestId": request_id}
            return _dump({"jsonrpc": "2.0", "method": method, "params": cancelled})
    return None
