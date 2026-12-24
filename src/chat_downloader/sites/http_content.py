# SPDX-License-Identifier: MIT

"""Verify compressed HTTP bodies within the caller's decoded byte budget."""

from __future__ import annotations

import zlib
from itertools import chain
from typing import TYPE_CHECKING

import requests
from urllib3.exceptions import HTTPError

from chat_downloader.errors import ParsingError
from chat_downloader.utils.retrieval_policy import BodyMeter

from .http_deadline import current_budget
from .http_framing import FramedResponse, MalformedResponse

if TYPE_CHECKING:
    from collections.abc import Iterator

READ_BYTES = 64 * 1024
_OUTPUT_BYTES = 16 * 1024


class UnsupportedEncoding(ParsingError):
    """The response declares a content coding the transport cannot verify."""


def _deflate_window(first: bytes) -> int:
    # A zlib header has a DEFLATE method, a legal window and a check value.
    # Recognize historical raw DEFLATE without buffering a speculative decode.
    if (
        len(first) >= 2
        and first[0] & 15 == 8
        and first[0] >> 4 <= 7
        and int.from_bytes(first[:2], "big") % 31 == 0
    ):
        return zlib.MAX_WBITS
    return -zlib.MAX_WBITS


def inflate(
    chunks: Iterator[bytes],
    limit: int,
    *,
    gzip: bool,
    single_member: bool = False,
    truncated: bool = False,
) -> Iterator[bytes]:
    """Yield up to one byte over the limit, checking complete streams at EOF.

    A caller that already aborted an oversized transfer may decode a prefix
    for status classification. That caller must still reject the response.
    """
    first = next(chunks, b"")
    if not gzip and len(first) == 1:
        first += next(chunks, b"")
    window = 16 + zlib.MAX_WBITS if gzip else _deflate_window(first)
    decoder = zlib.decompressobj(window)
    remaining = limit + 1
    for chunk in chain((first,), chunks):
        block = chunk
        while block:
            current_budget().remaining()
            if decoder.eof:
                if not gzip or single_member:
                    raise MalformedResponse
                decoder = zlib.decompressobj(window)
            # Never pass zero to zlib. Even at the exact limit we still need
            # to consume the trailer and verify the checksum.
            data = decoder.decompress(block, min(_OUTPUT_BYTES, remaining))
            tail = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
            if not data and len(tail) == len(block):
                raise MalformedResponse
            block = tail
            if data:
                yield data
                remaining -= len(data)
                if not remaining:
                    return
    if not decoder.eof and not truncated:
        raise MalformedResponse


def _raw_chunks(
    response: requests.Response, remaining: int | None = None
) -> Iterator[bytes]:
    budget = current_budget()
    while remaining is None or remaining > 0:
        size = READ_BYTES if remaining is None else min(READ_BYTES, remaining)
        budget.remaining()
        chunk = response.raw.read1(size, decode_content=False)
        budget.remaining()
        if not chunk:
            return
        if remaining is not None:
            remaining -= len(chunk)
        yield chunk


def decoded_chunks(response: requests.Response, limit: int) -> Iterator[bytes]:
    """Read a verified body, charging it to an installed retrieval policy."""
    # The framed response charges what arrives, and this adds what it decodes to.
    framed = getattr(response.raw, "_original_response", None)
    meter = framed.meter if isinstance(framed, FramedResponse) else BodyMeter()
    for chunk in _decoded_chunks(response, limit):
        meter.add(decoded=len(chunk))
        yield chunk


def _decoded_chunks(response: requests.Response, limit: int) -> Iterator[bytes]:
    """Read transfer-decoded bytes and verify any compression before success."""
    encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if encoding not in {"", "identity", "gzip", "x-gzip", "deflate"}:
        msg = "Unsupported provider HTTP content encoding."
        raise UnsupportedEncoding(msg)
    try:
        if (
            encoding in {"", "identity"}
            or response.request.method == "HEAD"
            or response.status_code == 204
        ):
            yield from _raw_chunks(response, limit + 1)
        else:
            yield from inflate(_raw_chunks(response), limit, gzip=encoding != "deflate")
    except (HTTPError, zlib.error):
        msg = "Unable to read provider HTTP response."
        raise requests.exceptions.ConnectionError(msg) from None
