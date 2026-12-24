# SPDX-License-Identifier: MIT

"""Validate HTTP response framing before headers or content reach consumers."""

from __future__ import annotations

import codecs
import http.client
import io
import re
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from chat_downloader.errors import ParsingError
from chat_downloader.utils.retrieval_policy import BodyMeter

from .http_deadline import DeadlineReader

if TYPE_CHECKING:
    import socket

_MAX_LINE = 64 * 1024
_MAX_FIELDS = 99  # http.client counts the terminating blank line as field 100.
_MAX_HEAD_BYTES = 128 * 1024
_STATUS = re.compile(rb"HTTP/1\.([01]) (100|[2-5][0-9]{2})(?: [^\r\n]*)?")
_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_TOKEN = re.compile(rb"[!#$%&'*+.^_\x60|~a-zA-Z0-9-]+")
_SINGLE = {
    b"content-length",
    b"transfer-encoding",
    b"content-type",
    b"content-encoding",
    b"location",
}
_QUOTED = rb'"(?:[^"\\]|\\.)*+"'
_CHUNK = re.compile(
    rb"([0-9a-fA-F]{1,16})(?:[ \t]*+;[ \t]*+"
    + _TOKEN.pattern
    + rb"(?:[ \t]*+=[ \t]*+(?:"
    + _TOKEN.pattern
    + rb"|"
    + _QUOTED
    + rb"))?)*+"
)


class MalformedResponse(ParsingError):
    """Reject invalid framing without exposing any response bytes."""

    def __init__(self) -> None:
        """Report a fixed diagnostic even if headers contain credentials."""
        super().__init__("Malformed provider HTTP response.")


def _check_cookie(value: bytes) -> None:
    # Limit Max-Age to a short decimal value before updating session cookies.
    if not value.isascii():
        raise MalformedResponse
    for attribute in value.split(b";")[1:]:
        name, _, age = attribute.partition(b"=")
        if name.strip().lower() == b"max-age" and not re.fullmatch(
            rb"[+-]?[0-9]{1,20}", age.strip()
        ):
            raise MalformedResponse


def _check_content_type(value: bytes) -> None:
    media, *params = value.split(b";")
    major, _, minor = media.rstrip().partition(b"/")
    if not _TOKEN.fullmatch(major) or not _TOKEN.fullmatch(minor):
        raise MalformedResponse
    # Avoid letting the HTTP clients disagree on a repeated or bare charset.
    seen = False
    for param in params:
        name, _, charset = param.partition(b"=")
        if name.strip().lower() == b"charset":
            if seen or not _TOKEN.fullmatch(charset.strip().strip(b"\"'")):
                raise MalformedResponse
            seen = True


def _check_location(value: bytes) -> None:
    if not re.fullmatch(rb"[!-~]+", value):
        raise MalformedResponse
    try:
        # Accessing port also validates its syntax and range.
        _ = urlsplit(value).port
    except ValueError:
        raise MalformedResponse from None


def validate_text(
    content: bytearray, encoding: str | None, *, partial: bool = False
) -> None:
    """Check provider text using only the permitted character sets."""
    charset = encoding.lower().replace("_", "-") if encoding is not None else None
    if charset is not None and charset not in {
        "utf8",
        "utf-8",
        "utf-8-sig",
        "ascii",
        "us-ascii",
        "iso-8859-1",
        "iso8859-1",
        "latin1",
        "latin-1",
        "windows-1252",
    }:
        raise MalformedResponse
    # An overflow prefix can end mid-character. Its owner classifies the
    # status or resource failure without accepting it as a complete payload.
    if partial:
        return
    if b"\x1b" in content:
        raise MalformedResponse
    if charset is None:
        return
    if b"\x00" in content:
        raise MalformedResponse
    # Bound temporary decoded strings even for large non-ASCII responses.
    decoder = codecs.getincrementaldecoder(charset)()
    try:
        for offset in range(0, len(content), 65536):
            decoder.decode(content[offset : offset + 65536])
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        raise MalformedResponse from None


class ResponseHeaders:
    """Validate uncombined fields as they arrive, retaining only singleton values."""

    def __init__(self) -> None:
        """Start an independent header or trailer block."""
        self._size = 0
        self._count = 0
        self._single: dict[bytes, bytes] = {}

    def add(self, name: bytes, value: bytes) -> None:
        """Check field syntax and limits before retaining singleton values."""
        size = len(name) + len(value) + 3
        self._size += size
        self._count += 1
        if (
            self._count > _MAX_FIELDS
            or size > _MAX_LINE
            or self._size > _MAX_HEAD_BYTES
            or not _TOKEN.fullmatch(name)
            or _CONTROL.search(value)
        ):
            raise MalformedResponse
        key = name.lower()
        if key == b"set-cookie":
            _check_cookie(value)
        if key in _SINGLE:
            if key in self._single:
                raise MalformedResponse
            self._single[key] = value.strip(b" \t")

    def check(
        self, status: int, *, http11: bool, buffered: int = 0, reason: bytes = b""
    ) -> None:
        """Check framing and metadata used by response consumers."""
        if not 200 <= status <= 599 or _CONTROL.search(reason):
            raise MalformedResponse
        length = self._single.get(b"content-length")
        transfer = self._single.get(b"transfer-encoding")
        if length is not None and (
            not re.fullmatch(rb"[0-9]{1,20}", length) or buffered > int(length)
        ):
            raise MalformedResponse
        if transfer is not None and (
            not http11 or transfer.lower() != b"chunked" or length is not None
        ):
            raise MalformedResponse
        if status == 204 and (transfer is not None or length is not None or buffered):
            raise MalformedResponse
        self._check_metadata()

    def _check_metadata(self) -> None:
        if b"content-type" in self._single:
            _check_content_type(self._single[b"content-type"])
        location = self._single.get(b"location")
        if location is not None:
            _check_location(location)


def _field(line: bytes) -> tuple[bytes, bytes]:
    name, separator, value = line.partition(b":")
    if not separator:
        raise MalformedResponse
    return name, value


class _ResponseReader(io.BufferedReader):
    """Check each line before http.client can normalize or discard malformed data."""

    def __init__(self, sock: socket.socket) -> None:
        # What arrives counts even if a header is refused or nothing reads the body.
        self.meter = BodyMeter()
        self._source = DeadlineReader(sock, meter=self.meter)
        super().__init__(self._source)
        self._head_bytes = 0
        self._status: int | None = None
        self._http11 = False
        self._fields = ResponseHeaders()
        self._headers_done = False

    def readline(self, size: int | None = -1, /) -> bytes:
        """Require complete lines in the status, fields, chunk sizes and trailers."""
        line = super().readline(size)
        if not line and self._status is None:
            # Retain the normal retryable RemoteDisconnected before a status line.
            return line
        if len(line) > _MAX_LINE or not line.endswith(b"\r\n"):
            raise MalformedResponse
        if not self._headers_done:
            self._head_bytes += len(line)
            self._check_head(line[:-2])
            # Strip optional whitespace before http.client checks for chunking.
            if line.lower().startswith((b"transfer-encoding:", b"content-encoding:")):
                return line[:-2].rstrip(b" \t") + b"\r\n"
        return line

    def _check_head(self, line: bytes) -> None:
        if self._status is None:
            match = _STATUS.fullmatch(line)
            if not match or _CONTROL.search(line):
                raise MalformedResponse
            self._http11 = match[1] == b"1"
            self._status = int(match[2])
        elif line:
            name, value = _field(line)
            if self._status == 100 and name.lower() in _SINGLE:
                raise MalformedResponse
            self._fields.add(name, value)
        elif self._status == 100:
            # http.client consumes interim Continue responses without returning one.
            self._fields = ResponseHeaders()
            self._status = None
        else:
            # Reject surplus bytes already read with the headers. Never probe
            # beyond the declared body on a persistent connection.
            self._fields.check(
                self._status,
                http11=self._http11,
                buffered=self._source.received - self._head_bytes,
            )
            self._headers_done = True


class _ResponseSocket:
    def __init__(self, sock: socket.socket) -> None:
        self._socket = sock

    def makefile(self, _mode: str) -> io.BufferedReader:
        return _ResponseReader(self._socket)


class FramedResponse(http.client.HTTPResponse):
    """Keep stdlib body reads and enforce unambiguous HTTP/1.x framing."""

    def __init__(
        self,
        sock: socket.socket,
        debuglevel: int = 0,
        method: str | None = None,
        url: str | None = None,
    ) -> None:
        """Supply http.client with a deadline-aware, validating stream."""
        super().__init__(
            cast("socket.socket", _ResponseSocket(sock)), debuglevel, method, url
        )
        # The reader is gone once the body has ended.
        self.meter = cast("_ResponseReader", self.fp).meter

    def _get_chunk_left(self) -> int | None:
        """Validate the delimiter and size before read1 uses a peer-supplied count."""
        if self.chunk_left:
            return self.chunk_left
        if self.chunk_left == 0 and self.fp.read(2) != b"\r\n":
            raise MalformedResponse
        line = self.fp.readline(_MAX_LINE + 1)[:-2]
        match = _CHUNK.fullmatch(line)
        if not match or _CONTROL.search(line):
            raise MalformedResponse
        size = int(match[1], 16)
        if size:
            self.chunk_left = size
            return size
        self._finish_chunks()
        return None

    def _finish_chunks(self) -> None:
        trailers = ResponseHeaders()
        while True:
            line = self.fp.readline(_MAX_LINE + 1)
            if line == b"\r\n":
                self.close()
                return
            name, value = _field(line[:-2])
            if name.lower() in _SINGLE:
                raise MalformedResponse
            trailers.add(name, value)
