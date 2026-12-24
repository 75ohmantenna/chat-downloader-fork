# SPDX-License-Identifier: MIT

"""Bound Kick HTTP bodies before JSON parsing.

Requests and cloudscraper consume checked chunks before response hooks run.
The synchronous curl-cffi content callback bounds the encoded representation.
Verify it after the final headers become available and before rotating cookies.
"""

from __future__ import annotations

import zlib
from enum import Enum, auto
from threading import Event
from typing import TYPE_CHECKING, cast

import requests
from requests.adapters import HTTPAdapter

from chat_downloader.sites.http_content import (
    UnsupportedEncoding,
    decoded_chunks,
    inflate,
)
from chat_downloader.sites.http_deadline import request_budget
from chat_downloader.sites.http_framing import (
    MalformedResponse,
    ResponseHeaders,
    validate_text,
)
from chat_downloader.sites.http_policy import bounded_consumer
from chat_downloader.utils.retrieval_policy import BodyMeter, stop_at_limit
from chat_downloader.utils.timed_generator import _PollingCancelled

from .errors import KickError, KickResourceLimit, KickServerError
from .http_session import clear_native_cookies, forget_cookies
from .resource_limits import (
    HTTP_ENCODING_OVERHEAD_BYTES,
    MAX_HISTORY_RESPONSE_BYTES,
    MAX_OTHER_RESPONSE_BYTES,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Literal

    from curl_cffi.requests import Response as CurlResponse

    from .http_session import _KickSession

_HTTP_CHUNK_BYTES = 16 * 1024


def _skip_body(status: int) -> bool:
    return 300 <= status < 400 or status == 423


class BodyFailure(Enum):
    """Defer raising a body error until Kick has classified the HTTP status."""

    LIMIT = auto()
    UNSUPPORTED = auto()
    MALFORMED = auto()

    def exception(self, *, history: bool) -> KickError:
        """Build a fresh, sanitized exception without retaining the response."""
        if self is BodyFailure.MALFORMED:
            return KickServerError("Malformed Kick HTTP response.")
        if self is BodyFailure.UNSUPPORTED:
            return KickError("Unsupported Kick HTTP content encoding.")
        if history:
            return KickResourceLimit(
                "Kick history response byte resource limit exceeded; "
                "capture is incomplete."
            )
        return KickResourceLimit("Kick HTTP response byte resource limit exceeded.")


class _ResponseBody:
    """Bound one stage of a response and defer failures to status classification."""

    def __init__(
        self, limit: int, *, history: bool, meter: BodyMeter | None = None
    ) -> None:
        """Initialize one bounded collection, independent of backend buffering."""
        self.meter = meter or BodyMeter()
        self.limit = limit
        self.history = history
        self.content = bytearray()
        self.error: BodyFailure | None = None

    @property
    def exceeded(self) -> bool:
        """Whether a byte limit stopped collection."""
        return self.error is BodyFailure.LIMIT

    def collect(self, chunk: bytes | bytearray) -> int:
        """Buffer a chunk and signal overflow with a zero return."""
        if self.error is not None:
            return 0
        remaining = self.limit - len(self.content)
        if len(chunk) > remaining:
            self.content.extend(chunk[:remaining])
            self.error = BodyFailure.LIMIT
            stop_at_limit()
            return 0
        self.content.extend(chunk)
        return len(chunk)

    def collect_charged(self, chunks: Iterable[bytes | bytearray]) -> None:
        """Buffer decoded chunks and charge them, until a limit stops them."""
        for chunk in chunks:
            self.meter.add(decoded=len(chunk))
            if not self.collect(chunk):
                break

    def check_text(self, encoding: str | None, *, partial: bool = False) -> None:
        """Validate the backend charset and the UTF-8 used for history JSON."""
        encoding = encoding or "utf-8"
        partial = partial or self.exceeded
        validate_text(self.content, encoding, partial=partial)
        if self.history and encoding.lower() not in {"utf8", "utf-8", "utf-8-sig"}:
            validate_text(self.content, "utf-8", partial=partial)


def _consume_response(
    response: requests.Response, body: _ResponseBody, *, checked: bool
) -> None:
    """Read bounded decoded chunks, always releasing the backend response."""
    try:
        if _skip_body(response.status_code):
            return
        chunks = (
            decoded_chunks(response, body.limit)
            if checked
            else response.iter_content(chunk_size=_HTTP_CHUNK_BYTES)
        )
        for chunk in chunks:
            if chunk and not body.collect(chunk):
                break
        if checked:
            body.check_text(response.encoding)
    finally:
        response.close()


def _buffered_response(
    original: requests.Response, body: _ResponseBody
) -> requests.Response:
    """Expose only the bounded bytes to the existing status/challenge policy."""
    response = requests.Response()
    response.status_code = original.status_code
    response.headers.update(original.headers)
    response.encoding = "utf-8" if body.history else getattr(original, "encoding", None)
    response._content = bytes(body.content)
    response._content_consumed = True
    return response


def fetch_bounded_response(
    session: _KickSession,
    method: Literal["GET", "POST"],
    url: str,
    options: dict[str, object],
    *,
    history: bool = False,
) -> tuple[requests.Response, BodyFailure | None]:
    """Return a bounded response and any failure that precludes JSON parsing."""
    limit = MAX_HISTORY_RESPONSE_BYTES if history else MAX_OTHER_RESPONSE_BYTES
    body = _ResponseBody(limit, history=history)
    request = session.get if method == "GET" else session.post
    kwargs = {**options, "stream": True}
    try:
        if isinstance(session, requests.Session) and isinstance(
            adapter := session.get_adapter(url), HTTPAdapter
        ):
            response = _fetch_streamed_response(adapter, request, url, kwargs, body)
        elif any(
            cls.__module__.startswith("curl_cffi.") for cls in type(session).__mro__
        ):
            response = _native_request(session, request, url, kwargs, body)
            if history:
                response = _buffered_response(response, body)
            else:
                cast("CurlResponse", response).content = bytes(body.content)
        else:
            # Injected transports may supply an already decoded response.
            response = request(url, **kwargs)
            _consume_response(response, body, checked=False)
            response = _buffered_response(response, body)
    except UnsupportedEncoding:
        raise BodyFailure.UNSUPPORTED.exception(history=history) from None
    except MalformedResponse:
        raise BodyFailure.MALFORMED.exception(history=history) from None
    return response, body.error


def _fetch_streamed_response(
    adapter: HTTPAdapter,
    request: Callable[..., requests.Response],
    url: str,
    kwargs: dict[str, object],
    body: _ResponseBody,
) -> requests.Response:
    def bound_response(response: requests.Response) -> requests.Response:
        if body.exceeded:
            response.close()
        else:
            # A scraper may issue another bounded response while solving access.
            body.content.clear()
            _consume_response(response, body, checked=True)
        response._content = bytes(body.content)
        response._content_consumed = True
        if body.history:
            response.encoding = "utf-8"
        return response

    with bounded_consumer(adapter, kwargs.get("timeout"), bound_response):
        return request(url, **kwargs)


def _raw_options(session: _KickSession, kwargs: dict[str, object]) -> None:
    from curl_cffi import CurlOpt
    from curl_cffi.requests import Session as CurlSession

    # curl-cffi applies these options after request settings and impersonation.
    if isinstance(session, CurlSession) and session.curl_options.keys() & {
        CurlOpt.ACCEPT_ENCODING,
        CurlOpt.HTTPHEADER,
        CurlOpt.HTTP_TRANSFER_DECODING,
        CurlOpt.WRITEFUNCTION,
        CurlOpt.WRITEDATA,
        CurlOpt.HEADERFUNCTION,
        CurlOpt.HEADERDATA,
    }:
        msg = "Incompatible curl options for bounded Kick HTTP responses."
        raise KickError(msg)
    # Setting accept_encoding="gzip" alone still permits the full Chrome offer
    # and enables automatic decoding. A manual header keeps the trailer visible.
    headers = cast("dict[str, str | None]", kwargs.get("headers") or {})
    headers = {k: v for k, v in headers.items() if k.lower() != "accept-encoding"}
    kwargs.update(
        accept_encoding=None,
        headers={**headers, "Accept-Encoding": "gzip"},
    )


def _native_request(
    session: _KickSession,
    request: Callable[..., requests.Response],
    url: str,
    kwargs: dict[str, object],
    body: _ResponseBody,
) -> requests.Response:
    from curl_cffi import CurlInfo
    from curl_cffi.requests import Session as CurlSession

    _raw_options(session, kwargs)
    # Defer cookie rotation until the response has passed validation. Keep
    # libcurl's own domain, path, expiry and deletion decisions.
    rotate = isinstance(session, CurlSession) and not session.discard_cookies
    if rotate:
        if CurlInfo.COOKIECHANGES not in session.curl_infos:
            session.curl_infos.append(CurlInfo.COOKIECHANGES)
        kwargs["discard_cookies"] = True
    encoded = _ResponseBody(
        body.limit + HTTP_ENCODING_OVERHEAD_BYTES,
        history=body.history,
        meter=body.meter,
    )
    with request_budget(kwargs.get("timeout")):
        response = None
        try:
            response = _fetch_curl_response(request, url, kwargs, encoded)
            _verify_native_body(cast("CurlResponse", response), encoded, body)
        finally:
            # The header limits apply to cookies too, so drop them only now.
            forget_cookies(response)
            clear_native_cookies(session)
    if rotate and body.error is None and not _skip_body(response.status_code):
        # curl-cffi indexes its info map with CurlInfo keys at runtime.
        info = cast("dict[CurlInfo, list[bytes]]", cast("CurlResponse", response).infos)
        session.cookies.update_cookies_from_curl_changes(info[CurlInfo.COOKIECHANGES])
    return response


def _fetch_curl_response(
    request: Callable[..., requests.Response],
    url: str,
    kwargs: dict[str, object],
    body: _ResponseBody,
) -> requests.Response:
    from curl_cffi import CurlECode
    from curl_cffi.curl import CURL_WRITEFUNC_ERROR
    from curl_cffi.requests.exceptions import RequestException as CurlRequestError

    cancelled = Event()

    def write_chunk(chunk: bytes) -> int:
        try:
            body.meter.add(received=len(chunk))
            written = body.collect(chunk)
        except _PollingCancelled:
            cancelled.set()  # No exception can pass through libcurl.
            return CURL_WRITEFUNC_ERROR
        return CURL_WRITEFUNC_ERROR if body.exceeded else written

    # Keep the callback local so the caller's options do not retain the
    # encoded buffer when it copies the verified response. stream=True would
    # enqueue arbitrary data before iter_content consumes it.
    kwargs = {**kwargs, "stream": False, "content_callback": write_chunk}
    response = None
    try:
        response = request(url, **kwargs)
    except Exception as error:
        wrapped_response = getattr(error, "response", None)
        forget_cookies(wrapped_response)
        if not body.exceeded:
            if isinstance(error, CurlRequestError) and error.code in {
                CurlECode.WEIRD_SERVER_REPLY,
                CurlECode.PARTIAL_FILE,
                CurlECode.BAD_CONTENT_ENCODING,
                CurlECode.RECV_ERROR,
                CurlECode.UNSUPPORTED_PROTOCOL,
                CurlECode.TOO_LARGE,
            }:
                raise MalformedResponse from None
            raise
        if wrapped_response is None or not 200 <= wrapped_response.status_code <= 599:
            raise BodyFailure.LIMIT.exception(history=body.history) from None
        response = wrapped_response
    finally:
        if cancelled.is_set():
            forget_cookies(response)
            raise _PollingCancelled from None
    return response


def _native_coding(native: CurlResponse) -> bytes:
    from curl_cffi import CurlHttpVersion

    headers = ResponseHeaders()
    coding = b"identity"
    for name, raw in native.headers.raw:
        value = raw or b""
        headers.add(name, value)
        if name.lower() == b"content-encoding":
            coding = value.strip(b" \t").lower()
    headers.check(
        native.status_code,
        http11=native.http_version == CurlHttpVersion.V1_1,
        reason=native.reason.encode(),
    )
    return coding


def _verify_native_body(
    native: CurlResponse, encoded: _ResponseBody, body: _ResponseBody
) -> None:
    coding = _native_coding(native)
    if _skip_body(native.status_code):
        return
    try:
        if coding == b"gzip":
            _decode_gzip(encoded, body)
        elif coding == b"identity":
            body.collect_charged((encoded.content,))
        else:
            body.error = BodyFailure.UNSUPPORTED
        body.check_text(native.encoding, partial=encoded.exceeded)
    except (zlib.error, MalformedResponse):
        body.content.clear()
        if body.error is None:
            body.error = BodyFailure.MALFORMED
    if encoded.exceeded:
        body.error = encoded.error


def _decode_gzip(encoded: _ResponseBody, body: _ResponseBody) -> None:
    """Require one complete member unless transfer overflow is already latched."""
    chunks = (
        bytes(encoded.content[offset : offset + _HTTP_CHUNK_BYTES])
        for offset in range(0, len(encoded.content), _HTTP_CHUNK_BYTES)
    )
    body.collect_charged(
        inflate(
            chunks,
            body.limit,
            gzip=True,
            single_member=True,
            truncated=encoded.exceeded,
        )
    )
