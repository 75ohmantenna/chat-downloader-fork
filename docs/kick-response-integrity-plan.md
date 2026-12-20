# Verify compressed Kick replies before accepting them

**Status** — Implemented. The [Kick integration guide](kick-integration-guide.md#cloudflare-dependency)
owns current transport behavior and [resource limits](kick-integration-guide.md#resource-limits).
This record explains the design and the checks to repeat when updating curl-cffi.

## Regression

A loopback server returned a complete gzip member and a copy missing the last
five bytes. Each HTTP response declared the exact number of bytes sent.
With curl-cffi 0.17.1 and Chrome impersonation, automatic decoding returned
identical JSON for both responses. A wrong checksum or size already caused
libcurl to report an error. Missing trailer bytes could still go unnoticed.

## Implementation

1. **Keep encoded bytes available.** The
   [native request](../src/chat_downloader/sites/kick/http_response.py)
   sets `accept_encoding=None` and a single manual `Accept-Encoding: gzip`
   header. The [libcurl option](https://curl.se/libcurl/c/CURLOPT_ACCEPT_ENCODING.html)
   controls automatic decoding. Setting `accept_encoding="gzip"` alone still
   advertised four codings under the tested Chrome profile. The manual
   header leaves session-wide decoder settings intact.
2. **Bound both stages.** The synchronous native callback sees the body before
   curl-cffi exposes the final headers. It bounds encoded input and signals
   overflow with `CURL_WRITEFUNC_ERROR`. After header validation, the
   [shared decompressor](../src/chat_downloader/sites/http_content.py)
   checks the deadline between bounded calls. It keeps a one-byte allowance
   to check the trailer even at the exact decoded limit. The native path
   requires a single member with [end of stream](https://docs.python.org/3/library/zlib.html#zlib.Decompress.eof)
   and no trailing data.
3. **Protect state.** Native cookie changes remain pending through framing,
   decompression and text validation. The
   [status classifier](../src/chat_downloader/sites/kick/api_client.py)
   can identify a challenge from a bounded overflow prefix. It skips JSON
   classifiers for unverified bodies and retains status-based retry delays.
   A failed page never supplies a new history cursor.

The program cannot detect data lost before compression or an early close
when closure is the only length signal for an uncompressed body. On the
native path, libcurl owns HTTP framing. Normalized header folding and
discarded chunk extensions cannot be recovered from the decoded transfer.

## Verification

- The [history fixture](../tests/fixtures/http_policy/kick-history-gzip.json)
  and [integrity tests](../tests/test_kick_response_integrity_unit.py)
  cover every trailer cut, corrupt checksums and sizes, extra members, exact
  limits, callback aborts, status precedence and cookie isolation. Verify the
  next request received by the server as well as the session cookie jar.
- [Backend checks](../tests/test_kick_http_framing_unit.py) cover the shared
  and native transports. [Decoder checks](../tests/test_http_framing_unit.py)
  exercise split input, concatenated gzip and deflate completion.
- Run `uv run pytest -q tests/test_http_framing_unit.py tests/test_kick_*`
  followed by `make ci`. Measure peak memory for encoded input, decoded
  output, text conversion and parsed JSON separately.

## Compatibility check

Before changing the encoding offer, compare it with the current offer using
public channel metadata and reverse history. Run three pairs per endpoint
over HTTP/1.1 and HTTP/2, alternating order. Require successful controls,
no additional denials or challenges and only supported response codings.
Treat failed controls and untested protocols as inconclusive. Stop on rate
limiting. On a controlled server, check header count and order.

The initial comparison and the repeat through the assembled client each
passed 12 pairs. Both offers returned successful JSON. The controlled TLS
server saw one encoding header and unchanged header order. The sample
covers two endpoints from one network and cannot establish compatibility
for every region or endpoint.
