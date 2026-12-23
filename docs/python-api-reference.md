# Python API Reference

The stable Python surface exposed by `chat-downloader-fork`. The authoritative
sources are `src/chat_downloader/__init__.py`,
`src/chat_downloader/chat_downloader.py`, and `src/chat_downloader/models/`;
this document reflects them.

## Quick Start

Most integrations need only three objects:

- `ChatDownloader`
- `DownloaderConfig`
- `ChatRequest`

`RunConfig` and `SiteDefault` are also part of the typed model layer for
CLI-style execution and site-default markers. Import them from
`chat_downloader.models`; they are not re-exported from the top-level package.

Minimal example:

```python
from chat_downloader import ChatDownloader

downloader = ChatDownloader()
try:
    with downloader.get_chat("https://www.youtube.com/watch?v=QBFiiEVBWvE") as chat:
        for message in chat:
            print(message.get("author"), message.get("message"))
finally:
    downloader.close()
```

## Version

The package version is exposed as `chat_downloader.__version__`:

```python
from chat_downloader import __version__

print(__version__)
```

## Primary Entry Points

### `ChatDownloader`

`ChatDownloader` owns shared configuration, cookie state, and per-site session
instances.

Important methods:

- `get_chat(...)`: resolve the site from the URL and return a `Chat` object
- `get_chat_request(request)`: typed entry point that accepts a `ChatRequest`
- `create_session(...)` reuses an open session for the same class unless
  `overwrite=True`. It replaces closed sessions. A different class with the
  same cached name raises `TypeError` even with `overwrite=True`.
- `get_session(...)` returns the cached session for that class, even if
  closed, or `None` if there is no match.
- `clear_cookies()` clears current cookies and stops future sessions from
  loading the configured cookie file.
- `set_cookie_value(...)` and `get_cookie_value(...)` work before and after
  session creation. `set_cookie_value` raises `InvalidParameter` for empty or
  whitespace-padded domains and domains with no dot after removing leading dots.
- `close()`: close all owned sessions

Use `ChatDownloader` when you want direct control over lifecycle, cookies, or
session reuse.

Each returned `Chat` owns its message source, deadline worker, and attached
outputs separately from the downloader's shared provider sessions. Use
`with downloader.get_chat(...) as chat:` (or `with
downloader.get_chat_request(request) as chat:`) so an early `break` or exception
in consumer code closes the chat. Without a context manager, call `chat.close()`
in `finally`, before `downloader.close()`. Closing a chat leaves its provider
session available for another request; closing the downloader does not close
returned chats. A deadline does not replace explicit cleanup after abandoning
iteration.

Public `get_cookie_value()` remains name-only introspection. Authentication
instead selects cookies using provider domain, path, expiry, secure-transport,
and port scope. Conflicting applicable credential values are not used.
YouTube SID promotion preserves the selected cookie's scope and does not extend
its existing expiration. Provider API requests reject HTTP redirects; YouTube
initial pages permit at most five same-origin HTTPS redirects.

The shared Requests transport checks HTTP/1.0 and HTTP/1.1 replies before
response hooks run. It rejects malformed status lines, invalid field names,
forbidden control bytes, repeated or nondecimal `Content-Length`, conflicting
length and transfer coding, malformed chunk extensions and invalid trailers.
The reader checks cookie `Max-Age` values for one to 20 decimal digits with
an optional sign. It rejects bare and repeated charset declarations. Each
field block permits up to 99 fields and 128 KiB in total, with a 64 KiB line limit.
The reader rejects surplus bytes already buffered with the headers and never
waits for extra bytes beyond a declared length. Framing violations raise
`ParsingError` without including response data. An early disconnect can
instead raise a Requests connection error.

The shared reader rejects raw escape bytes (`0x1B`) even without a charset.
For responses with a selected text encoding, it accepts UTF-8, ASCII,
Latin-1 and Windows-1252. It rejects raw NUL bytes and byte sequences
invalid for that encoding. Escaped characters in JSON strings remain valid.

Shared YouTube/Twitch requests retain at most 16 MiB of decoded HTTP body before
`.text` or `.json()` can parse it. The decoder checks one extra byte for overflow.
Every gzip member must finish. Deflate accepts a zlib wrapper or raw DEFLATE
and rejects trailing bytes. Unsupported or stacked content encodings,
incomplete streams and decoded-body overflow raise `ParsingError`. A decoder
error can also raise a Requests connection error. Framing, text and decoding
errors prevent session cookie updates. If the decoded body exceeds the limit
first, the downloader stops reading and retains the existing Requests cookie
behavior.

A separate 32 MiB HTTP-wire quota, including headers and framing, also bounds
compressed decoder input that produces no output.
Responses are released on every exit, while their owning sessions remain
reusable. A monotonic completion deadline spans connect, response headers,
decoded body reads, and any permitted redirect chain; its budget is the
configured connect plus read timeouts. The configured read timeout remains an
inactivity limit, not a 0.1-second polling timeout. Timed-worker cancellation is
checked during socket reads, SOCKS negotiation, nested HTTPS-proxy TLS reads,
urllib3 retry sleeps, and blocking connection-pool acquisition without spawning
body-reader threads. When an HTTPS proxy forwards an HTTP request, the
shared Requests adapter applies the request's certificate verification
settings to the connection to that proxy. The destination still uses HTTP.
For a private CA, set the Requests session's `verify` to the path of the
trusted CA bundle. Custom `cert_verify` hooks receive the proxy's HTTPS
address for this forwarding case.
Direct exposed-session requests share one budget across their complete
redirect chain. Unused intermediate retry bodies close without
being drained into memory. Host-specific adapter mounts retain supported
Requests TLS, retry, and pool settings under the same bounds; custom senders,
response builders, connection readers, retry implementations, and pool policies
that cannot enforce the policy fail explicitly before transport. Short-lived
custom adapter and pool classes are not strongly cached globally. User-supplied
callbacks and hooks are not preempted; they must terminate cooperatively.
Platform DNS resolution is synchronous and cannot be preempted by this policy;
an expired budget is enforced when resolution returns.

`ChatDownloader.get_chat(...)` still accepts keyword arguments for compatibility
with upstream-style usage, but those arguments map to `ChatRequest` fields. New
request options should be added to `ChatRequest` first.

### `run`

`run(propagate_interrupt=False, **kwargs)` is the CLI-oriented convenience
wrapper. It creates a `ChatDownloader`, separates init, request, and runtime
parameters through `runtime/cli_bridge.py`, iterates the chat, applies logging
behavior, finalizes attached writers, and closes resources.

Use `run()` when embedding CLI-like behavior. Calls to `cli.main()` in the same
process must be serialized because the command-line entry point temporarily
configures shared logging and attempts to install handlers for `SIGINT`
and `SIGTERM`. Calling `run()` directly leaves signal handling to the host.

`run()` also accepts runtime controls such as `quiet`, `compact_console`,
`exit_on_debug`,
`pause_on_debug`, `resume`, `verify_output`, `require_complete`,
`run_manifest`, and `max_seen_message_ids`. These fields are defined by
`RunConfig` in `chat_downloader.models`. With `compact_console=True`,
stdout suppresses unchanged Kick prediction updates. Each accepted prediction
event still counts toward the message limit and goes to the configured files.

Pass `propagate_interrupt=True` to re-raise `KeyboardInterrupt` instead of
swallowing it — useful when `run()` is called from within a larger
application that needs to handle interrupts itself.

Both `run()` and `ChatRequest.from_kwargs()` reject unknown keyword arguments
by default. `run()` accepts the combined init, request, and runtime field names;
`ChatRequest.from_kwargs(strict=False, ...)` explicitly filters a mixed mapping.

`run()` returns `chat_downloader.runtime.RunResult`, a structured summary with
these fields:

| Field | Meaning |
| --- | --- |
| `success` | Whether the run completed without a terminal error |
| `message_count` | Number of messages processed |
| `interrupted` | Whether the run caught `KeyboardInterrupt` or recorded an interrupt during shutdown, even if another error determined the outcome |
| `error_message` | Terminal error text, or `None` on success |
| `message_type_counts` | Per-type counts for processed messages; partial counts remain available after an error, and messages without a string type use the `<missing>` key |
| `parity_status` | `not_requested`, `not_run`, `passed`, or `failed`; parity verifies artifacts, not provider completeness |
| `termination_reason` | Completion, message limit, timeout, interruption, `error`, or a provider reason such as `empty_window` or `pagination_stalled` |
| `provider_inspection` | Content-free YouTube, Twitch live, or Kick live inspection report, including eligible partial captures after retrieval failures, or `None` when inspection did not run |
| `elapsed_seconds` | Monotonic duration from initialization through capture shutdown, excluding output verification and manifest writing |
| `prefetched_after_deadline_count` | Source items excluded by a retrieval deadline, observed once after bounded shutdown |
| `deadline_prefetch_count_complete` | `True` for a final count or absent summary, `False` for incomplete accounting or an observation error |
| `provider_diagnostics` | Detached snapshot of chat diagnostics and surviving request-scoped setup counters. The manifest selects supported fields from this snapshot |
| `failure_stage` | Failed lifecycle phase, or `None` on success; see the CLI manifest reference for phase names |

`RunResult` is available from `chat_downloader.runtime`; it is not a top-level
`chat_downloader` export.

Check `success` separately from `termination_reason`. For example, a Twitch
pagination stall can accompany success, and an inspection finding or failed
completion requirement can leave the retrieval reason intact.

Ordinary initialization, bootstrap, and capture failures report `error`.
A raised close error or failed deadline observation can also set this reason.
Without an earlier error message, verification and checkpoint save exceptions
set it too. A manifest write failure can change `interrupted` to `error` when
the first interrupt arrived during shutdown and no message was recorded yet.

Bounded shutdown can return while a source worker is still unwinding. The
snapshot detaches built-in dictionaries, lists, and tuples. Opaque adapter
values retain their identity without invoking copy hooks. Later counter
updates do not revise the snapshot. See
[run manifests](cli-usage.md#replay-completion-and-run-manifests) for
incomplete counts, observation failures, and verification conditions.

## Typed Configuration Objects

### `DownloaderConfig`

`DownloaderConfig` holds session-level settings passed into
`ChatDownloader(...)`.

| Field | Default | Description |
| --- | --- | --- |
| `headers` | `None` | Custom HTTP headers |
| `cookies` | `None` | Path to a UTF-8 Netscape-format cookies file |
| `proxy` | `None` | HTTP, HTTPS, or SOCKS proxy URL. `None` allows system proxy settings. `""` disables environment proxies. |
| `connect_timeout` | `10.0` | TCP connect timeout in seconds. Use a finite positive number. |
| `read_timeout` | `30.0` | HTTP read timeout in seconds. Use a finite positive number. |
| `request_profile` | `None` | Optional request-header preset (`youtube_web`, `youtube_android`, `youtube_ios`, `twitch_web`); any other value raises `ValueError` during configuration |
| `auto_profile_fallback` | `True` | Auto-rotate YouTube request profiles after unknown broadcast status, generic initial playability, repeated incomplete continuation responses, or an initial live, upcoming, or replay chat `INVALID_ARGUMENT` rejection |
| `twitch_client_id` | `None` | Optional Twitch Client-ID override for GraphQL and VOD comment requests |

Both timeouts accept integers and floats. Booleans, other types, nonpositive
values, NaN, infinity, and integers outside the float range raise `ValueError`.

`DownloaderConfig` stores the proxy setting. When `cookies` is not `None`,
`ChatDownloader` checks proxy hosts once during construction. It checks an
explicit proxy directly. With `proxy=None` it checks the proxies Requests
selects for `https://www.youtube.com/`, `https://www.twitch.tv/` and
`https://kick.com/` regardless of which site you plan to use. An empty proxy
skips this check.

The downloader raises `InvalidParameter` if any selected host fails the
loopback check. It logs a warning if it finds one or more proxies and all
use loopback addresses or `localhost`. Both diagnostics describe the
configuration at construction, before the downloader loads a cookie file
or contacts a provider. The host check does not examine other destinations
or establish whether a proxy can see credentials.

A malformed URL can raise `ValueError` during the cookie-file check. Its
message can include proxy credentials. Redact them before sharing the error.

When a site session opens, explicit proxy URL validation raises
`InvalidParameter` for an unsupported scheme, missing host or a specified
port outside 1–65535. If Requests raises `ValueError` on a GET or POST, the
shared HTTP session checks the effective proxy for that URL. An invalid
environment proxy can therefore raise `InvalidParameter` at request time.

Helper:

- `as_dict()`: convert the dataclass to the keyword shape accepted by
  `ChatDownloader(...)`

`headers` is part of the Python API but is handled specially by the CLI through
`--user-agent` and repeatable `--header "Name: Value"` flags. The CLI normalizes
header names to title-case (`content-type` → `Content-Type`). See the
[CLI header precedence rules](cli-usage.md#common-flags).

Example:

```python
from chat_downloader import ChatDownloader, DownloaderConfig

config = DownloaderConfig(
    proxy="socks5://127.0.0.1:1080",
    read_timeout=45.0,
    request_profile="youtube_web",
)

downloader = ChatDownloader(**config.as_dict())
```

### `ChatRequest`

`ChatRequest` holds request-level settings passed into
`ChatDownloader.get_chat(...)` or `ChatDownloader.get_chat_request(...)`.
The `overwrite`, `sort_keys`, and `interruptible_retry` fields require Python
booleans.

Fields appear in dataclass definition order. Contract tests compare every name
and default below with the dataclass definitions used by the facade and CLI:

| Field | Default | Description |
| --- | --- | --- |
| `url` | `""` | Stream, video, or clip URL |
| `start_time` | `None` | Inclusive replay start offset; must not exceed `end_time`; supported by YouTube replay, Twitch replay, and Kick VOD/clip URLs; YouTube live captures warn and ignore it |
| `end_time` | `None` | Replay end offset; supported by YouTube replay, Twitch replay, and Kick VOD/clip URLs; YouTube live captures warn and ignore it |
| `max_attempts` | `15` | Maximum attempts per retry loop, including the initial attempt; reconnect recovery uses a consecutive-failure budget |
| `retry_timeout` | `None` | Delay before retry; `None` uses exponential backoff, while a negative value requires an interactive terminal |
| `interruptible_retry` | `True` | Let Enter skip supported timed retry waits in a terminal. Timed YouTube request retries and runs with redirected stdin wait out the delay. |
| `timeout` | `None` | Message-retrieval duration limit after chat configuration; provider setup and finalization can extend total wall time |
| `inactivity_timeout` | `None` | Stop when the configured message iterator yields no message within this period; filtered provider traffic does not reset it |
| `max_messages` | `None` | Stop after this many messages |
| `message_groups` | site default | High-level message filtering; `["all"]` accepts every supported provider event type |
| `message_types` | `None` | Explicit provider message types; unknown names fail unless the list contains `all`, which accepts every type and overrides other entries; a nonempty list overrides `message_groups`, while `None` or an empty list uses groups |
| `output` | `None` | Output path or list of paths |
| `overwrite` | `True` | Replace existing explicit-path output files; metadata-generated destinations must be new |
| `sort_keys` | `True` | Sort keys in JSON output |
| `format` | site default | Text-format template override |
| `format_file` | `None` | Custom formatter definition |
| `chat_type` | `"live"` | YouTube chat mode: `"live"` or `"top"` |
| `ignore` | `None` | YouTube video IDs to skip during channel discovery. Explicit video URLs and `/live` shortcuts select a video directly. |
| `youtube_replay_poll_interval` | `None` | Replay polling override from `0.5` through `8` seconds, including `post_live`. `None` uses YouTube's hint within that range or falls back to one second |
| `message_receive_timeout` | `1.0` | Live receive-poll timeout. Twitch and legacy standalone Kick enforce a one-second minimum. Kick's negotiated public transport uses one second for socket and queue polls. |
| `buffer_size` | `4096` | Twitch IRC receive-buffer size in bytes |

URL dispatch matches the complete input. Normal query strings and fragments are
accepted, while URLs embedded in unrelated text, reserved site routes, and
trailing non-URL text are rejected. Host/path inputs without a scheme and
protocol-relative inputs beginning with `//` are normalized to HTTPS.

For YouTube live chats, the site default text format renders absolute
UTC clock timestamps as `HH:MM:SS` (for example, `01:21:15`) before elapsed
replay offsets and omits the author separator for
authorless system events. Moderation events without message text render a
bracketed notice containing the removed-message or affected-author identifier
when available. Replay chats keep the standard elapsed-time rendering.

For live messages with an integer source timestamp, YouTube fills in
`time_in_seconds` and `time_text` if both are absent. The offset from capture
start can be negative, zero or positive in any batch. Live messages without a
source timestamp receive a UTC-microsecond `received_timestamp` for the batch.
Default live text output labels it `[received]`. Receipt time cannot establish
the original event time or replay offset. Capture inspection reports source
omissions and receive fallbacks separately and skips the synthetic `chat_ended`
record for timing.

Kick VOD offsets are relative to the recording start and are clamped to its
duration. Kick clip offsets are relative to the clip. Both web and mobile
metadata can locate the clip within its source VOD. The mobile fallback can
also use the validated clip start timestamp if the VOD is unavailable or
subscriber-only. Kick live channel URLs reject `start_time` and
`end_time` because the public live feed cannot seek. A Kick live WebSocket event
that lacks a valid provider `timestamp` receives a distinct
UTC-microsecond `received_timestamp`; provider timestamps retain priority, TXT
labels the fallback `[received]`, including `kicks_gifted` notices.
Replay/preloaded records are unchanged.

Twitch channel URLs also reject `start_time` and `end_time`, including offline
channels and reruns, with `InvalidParameter` before metadata or IRC access.
Use a Twitch VOD or clip URL for replay offsets, or `timeout` to limit live
capture duration. Twitch rounds the initial seek down to a nonnegative whole
second and applies the original VOD bounds locally. Clip bounds are relative
to the clip when its source offset is usable. Otherwise they apply to the
backing recording. See [Twitch clip handling](twitch-integration-guide.md#clip-handling).

Request validation raises `ValueError` for malformed or non-finite time
bounds and for an `end_time` earlier than `start_time`. Equal bounds are
valid. Kick treats an equal pair as an empty selection. Twitch includes
comments at the selected instant when it falls within the replay window.
Time offsets accept an optional leading `+` or `-` applying to the whole value.
Surrounding whitespace is ignored. Signs inside colon-separated components are
rejected.

`max_attempts`, `buffer_size` and any explicit `max_messages` must be positive
integers. `message_receive_timeout` and any explicit `timeout` or
`inactivity_timeout` must be positive and finite. `retry_timeout` must be
finite when set. `chat_type` must be `"live"` or `"top"`. An explicit
`youtube_replay_poll_interval` must be finite and between `0.5` and `8`
inclusive. Invalid values raise `ValueError`.

Helpers:

- `from_kwargs(**kwargs)`: build a request from keyword arguments, rejecting
  unknown names with `TypeError` by default; use `strict=False` only when
  deliberately extracting request fields from a mixed mapping
- `with_updates(**kwargs)`: clone with selected values replaced
- `resolved_for_site(site_object)`: resolve site defaults against a concrete
  site instance
- `as_dict()`: convert to the keyword shape accepted by
  `ChatDownloader.get_chat(...)`
- `retry_kwargs()`: return the retry-related subset used by site code

Example:

```python
from chat_downloader import ChatDownloader, ChatRequest

request = ChatRequest(
    url="https://www.twitch.tv/videos/123456789",
    max_messages=200,
    output=["chat.jsonl", "chat.txt"],
)

downloader = ChatDownloader()
try:
    with downloader.get_chat_request(request) as chat:
        for message in chat:
            print(message)
finally:
    downloader.close()
```

### `RunConfig`

`RunConfig` holds runtime-only controls for `run(...)`:

| Field | Default | Description |
| --- | --- | --- |
| `quiet` | `False` | Suppress formatted chat output to stdout |
| `compact_console` | `False` | Suppress unchanged provider-selected state updates on stdout; retain file records and capture counts |
| `resume` | `None` | Create or resume a validated replay shutdown checkpoint |
| `verify_output` | `False` | Verify one JSONL/TXT pair after successful, interrupted, or broken-stdout retrieval with safe cleanup; inspect supported provider captures even after other retrieval errors |
| `require_complete` | `False` | Fail unless the selected completed replay is exhausted without known record loss |
| `run_manifest` | `None` | New filename for a JSON outcome, recording, and output-hash report |
| `max_seen_message_ids` | `10000` | Maximum number of paid, membership, and ticker IDs remembered for stdout deduplication |
| `exit_on_debug` | `False` | Exit when unexpected debug conditions are hit |
| `pause_on_debug` | `False` | Pause on interactive stdin when selected debug conditions are hit |

Helpers:

- `from_kwargs(**kwargs)`: build a config from keyword arguments, ignoring
  unrelated keys
- `as_dict()`: convert to a plain dictionary

The CLI exposes every `RunConfig` field except `max_seen_message_ids`.
The `--testing` flag is a CLI convenience that enables debug logging and
`pause_on_debug`. Pause prompts go to stderr. A run restores the caller's
testing mode when it finishes.

### `SiteDefault`

`SiteDefault(name)` is the marker used by `ChatRequest.message_groups` and
`ChatRequest.format` to request a concrete site default during URL dispatch.
The canonical import path is `chat_downloader.models.SiteDefault`.
`chat_downloader.sites.models.SiteDefault` remains a compatibility alias to
the same class.

## `Chat` Objects

`get_chat()` returns a `Chat` object from `chat_downloader.sites.models`. It
wraps the underlying generator and carries metadata such as `title`, `id`,
`status`, `video_type`, `start_time`, and `duration`. For Kick live channels,
`start_time` is the initial livestream start time in UTC Unix-epoch microseconds,
or `None` when offline, missing, or invalid; Kick replay start times remain
offsets in seconds. Provider-specific live diagnostics, when available, are
exposed through `chat.diagnostics` and included
in debug run summaries, including failed runs. Twitch live diagnostics use
fixed-schema counters for recognized optional metadata degradations, connection
setup and reconnects, IRC frames, recognized benign control frames, parsed
messages, receive timeouts and idle-watchdog expirations, `PING`/`PONG` keepalives,
duplicate suppression, filtering, and source emission. They contain no
endpoint, error path/message, or chat-content fields.
Kick live diagnostics likewise expose fixed-schema WebSocket, control, parsed,
unsupported, malformed, reconnect, Pusher-key recovery, Pusher/Centrifugo
connection, public subscription, snapshot polling, synthetic-frame, and
preload/live/backfill emission counters. They also retain bounded
malformed-event-type counts, truncated backfill counts and uncovered time, and
separate UTC receive timestamps for the last decoded WebSocket frame and the
last synthetic frame from a changed REST snapshot. See the
[Kick diagnostic schema](kick-integration-guide.md#live-diagnostics).

Use the chat as a context-managed iterable of message dictionaries. If you
construct `Chat` directly, pass an iterator that yields dictionaries with
string keys. Iteration raises `TypeError` if the source yields a non-dictionary
value.

```python
with chat:
    for item in chat:
        print(item["message_type"], item.get("message"))
```

Context exit closes the message source and attached outputs on early exit,
consumer failure, or exhaustion. It does not suppress consumer exceptions.
A closed chat is exhausted, and attaching a writer to it raises `RuntimeError`.
Source shutdown keeps its existing bounded-worker behavior; an in-flight
provider request may finish later under its transport timeout.

## Output and Formatting Helpers

- `ContinuousWriter` and `ContinuousFileWriter`: long-running output writers
- `ItemFormatter`: text-formatting engine used for stdout and `.txt` output
- `TimedGenerator`: generator wrapper that enforces timeout and inactivity
  limits

`ContinuousWriter` accepts `overwrite`, `format`, `lazy_initialise`, and
`sort_keys` as keyword-only options. Unknown names raise `TypeError` before any
output file or parent directory is created, repaired, or truncated, including
with lazy initialization. `sort_keys` defaults to `True` and affects JSONL only;
the factory accepts it for TXT output without changing the text. Concrete text
writers do not accept JSON-specific options. Use `overwrite=False` to append to
an explicit output path; a misspelling such as `over_write` is an error.

With `lazy_initialise=True`, a direct `ContinuousWriter.write()` call checks
the first record before opening the file. If JSON serialization, text
conversion or UTF-8 encoding fails, the writer stays uninitialized and you
can retry with a valid record.

`TimedGenerator` transfers source exceptions to the consuming thread, including
`SystemExit` and `GeneratorExit`. Call `close()` when stopping consumption early
to request worker shutdown and cancel its timers. Deadline expiry requests
worker shutdown even while the consumer is between calls to `next()`. An
already-queued item completed before the deadline remains available for
delivery. The timeout callback runs during iteration when the deadline ends
consumption. Restarting an overall timer cancels its predecessor; callbacks from
superseded timers cannot expire the new deadline. Timer starts after closure or
expiry do nothing.

Custom `ItemFormatter` field definitions may provide a `template`, an optional
`singular_template`, and `omit_if_false: true`. The singular template is used
only for an exact numeric value of one; booleans and numeric strings continue to
use the normal template. A field definition with `format: "json"` renders its
value as compact JSON with sorted keys and readable Unicode characters.
JSON formatting bypasses separators and escapes lone Unicode surrogates so
the result can be written as UTF-8.
A field definition with `format: "poll"` renders a poll metadata object as
` | Option: 17 votes (25.4%) | Other: 50 votes (74.6%) | Total: 67 | Remaining: 3s`.
It derives the total from complete nonnegative integer option counts, omits
percentages for a zero total, and uses `votes unknown` with no total or
percentages for incomplete counts. Remaining seconds are optional. The built-in
Kick format applies this conversion to `metadata` for poll updates.
A field definition with `format: "count"` renders nonnegative integers and
ASCII decimal strings, preserving zero even with `omit_if_false: true`;
booleans and invalid counts render empty. `format: "viewer_count"` renders a
single valid viewer count, an explicitly offline public REST snapshot, or the
generic `Viewer count` label when no count is known.
A field definition with `format: "leaderboard"` summarizes valid entries in
the first three supplied ranking slots of each enabled weekly, monthly, and
lifetime list, using its `unit` setting for quantities.
`format: "subscription_leaderboard"` instead accepts `weekly_leaderboard`,
`monthly_leaderboard`, and `leaderboard` without enable flags, labeling the
last list Overall. Each absent subscription field permits the corresponding
enabled legacy `gifts_*` list as a fallback. Valid empty lists display `empty`.
`format: "goal"` summarizes available integer
current/target values and string status. These conversions preserve the
structured records; the built-in Kick formats apply them to `metadata.data`.
A field definition with `format: "prediction"` summarizes a prediction object:
question, string state, outcome vote counts, and a complete total. Invalid or
missing counts display as `votes unknown`; a total requires every supplied
outcome to have a nonnegative integer count. Non-object outcomes are omitted
from display and prevent a total. Untitled outcomes use `Outcome N` based on
their original position. In `RESOLVED` state, a nonblank explicit winner ID must
match exactly one outcome before a winner is shown. The built-in Kick formats
apply this conversion to `metadata.data.prediction`; raw payloads are preserved.
A field definition with `format: "nonnegative_integer"` renders nonnegative
integer counts, including zero. Booleans, negative numbers, numeric strings,
and other malformed values suppress the entire field template. The built-in
Kick activity formats use this conversion for subscriber counts and months.
A field definition with `format: "iso8601"` renders a date string as UTC
`YYYY-MM-DD HH:MM:SS`, treating dates without a timezone as UTC. Invalid dates
render as an empty value; use `omit_if_false: true` to omit their template too.
Custom `timestamp` and `received_timestamp` strftime formats preserve fractional
seconds with `%f`. Built-in clock formats omit fractional seconds. The generic
`24_hour` and `12_hour` presets show hours and minutes. The YouTube live
`24_hour` variant includes seconds.
Conditional fields suppress their complete rendered
fragment for false, zero, empty, or null values, with the `count` exception
described above. The final formatted string,
including custom-template text, renders carriage returns, newlines, and Unicode
line separators visibly as `\r`, `\n`, `\u0085`, `\u2028`, or `\u2029` and
preserves horizontal tabs while removing other terminal controls. This keeps
each rendered message on one physical line. Lone Unicode
surrogates in the final text are escaped so it can be written as UTF-8. These
controls support natural event notices without adding presentation-only fields
to normalized JSONL records.
Redirected stdout uses its destination encoding and visibly escapes characters
that encoding cannot represent, rather than silently discarding them. The
destination's text encoder is preserved across records, including encodings that
write an initial signature. File writers always use UTF-8.

The runtime can attach multiple output writers when `output` is a list or when
the CLI receives repeated `--output` flags. Use `.jsonl` for structured chat
output. JSON-array `.json` output is not supported.

All formatted writers attached to a `Chat` share the same
[duplicate suppression rules](cli-usage.md#output-formats) and ID cache.
Pass a positive `max_seen_message_ids` to the `Chat` constructor to set the
cache capacity. Zero selects the default.
`RunConfig.max_seen_message_ids` controls only the separate stdout cache in
`run()`. Both default to 10,000 IDs. Calling `chat.print_formatted()` directly
bypasses these caches. Iteration and JSONL retain the captured records, so
their counts can exceed the number of TXT lines.

Writers configured through `output` open on the first record. A successful
zero-record run leaves those paths untouched. The runner makes a best-effort
check for existing files in its [output logs](cli-usage.md#output-formats).

A `ContinuousWriter` you attach yourself opens its file at construction by
default. It can create, truncate or repair the file before `chat.attach_writer()`.
With `lazy_initialise=True` the writer waits for use or an explicit
`initialize()` call. Until initialization, even a `.txt` writer reports
`output_mode == "raw"` and `is_default() == False`.

When a lazy file starts receiving records, the chat checks the current record
for every built-in writer, including writers already open. A formatting,
UTF-8 or JSON serialization error leaves existing file contents intact.
Custom writers control their own encoding and side effects. Attach writers
between records. Calling `chat.attach_writer()` from a formatter or writer
during output dispatch raises `RuntimeError`. If a formatter or writer raises
`StopIteration` during file output, chat iteration raises `ChatDownloaderError`
with the original exception as its cause. Only the chat source can signal
normal exhaustion.

When a record fails after writing starts, a group of multiple built-in writers
tries to restore each file to its length after activation and before the record.
Checkpointed captures also do this for a single file and require built-in
writers. If recovery fails for one file, the others still get a recovery attempt.
The reported counts reflect accepted records even if a file contains extra bytes.

Output paths support `{title}` and `{id}` placeholders, with `{{` and `}}` for
literal braces. Other fields, conversions, and nonempty format specifications
are rejected. The substituted values are sanitized as single filename components.
When resolving output paths, the chat skips an uninitialized writer if an
earlier writer targets the same file in the same format. It keeps already
initialized writers, even when their paths match. Attaching the same writer
object twice registers it only once.

A name with substituted fields must create a new file exclusively, even
when `overwrite=False`. Existing generated targets raise `FileExistsError`.
Explicit fixed paths keep their overwrite/append behavior.
Writers reject symbolic links, hard links, special
files, and unverifiable identities before changing contents. Repair and writing
use the same validated descriptor. Newly created POSIX files use mode `0600`.
YouTube channel discovery keeps distinct templates until the selected video's
metadata is available. The chat checks aliases and format conflicts before
opening lazy files. Already resolved outputs retain preflight
deduplication for verification. Manifest and verification path observations do
not freeze pending metadata or reinterpret already opened filenames as templates.

[Append repair](cli-usage.md#append-repair) reuses the last LF or CRLF found
by the bounded search. TXT looks for an LF in the final 16 MiB. JSONL parses
only the unterminated tail and can discard it on a decoding error.

File writers flush each successful record and check whether about 60 seconds
have elapsed before synchronizing to disk. Close flushes and synchronizes again.
A crash or power failure can still leave an incomplete tail or output newer
than a shutdown checkpoint. JSONL writers accept JSON-compatible values, so
callers must convert `datetime` objects to UTC
integer microseconds or ISO 8601 strings. For a `dict` record, a direct field
value that is a `datetime` with `tzinfo is None` raises `ValueError`. The JSON
encoder raises `TypeError` for a bare `datetime`, a nested one or a
timezone-aware value.
Nonfinite floats, including nested NaN and infinity values, raise `ValueError`
before the affected record is written. Earlier records in the capture remain
intact.
Kick pin records reserve the top-level `timestamp` for the pin event time.
Startup pin state has no event time and omits it; the original chat message time
is available as `metadata.original_message_created_at`, with
`metadata.pinned_message_created_at` retained as a compatibility alias.
Kick subscription-renewal celebrations remain `text_message` records and expose
their provider ID, kind, total-month count, and normalized event timestamp under
`metadata.celebration`.
Kick live poll updates and deletions use the `poll_update` and `poll_deleted`
message types in the opt-in `polls` group. Because the provider omits IDs and
timestamps, these records receive monotonic namespaced IDs and
`received_timestamp`; update metadata retains countdown, option, and vote state.

## Debugging Helpers

`chat_downloader.debugging` provides:

- `log(...)` and `debug_log(...)` for package logging

`chat_downloader.redaction` provides:

- `sanitize_for_log(...)` for masking recognized fields and text patterns
- `render_for_log(...)` for converting the sanitized result to text and
  escaping ASCII control characters (U+0000–U+001F and U+007F)
- `capture_debug_sample(label, payload, *, sample_limit=None,
  sample_group=None, group_limit=None, skip_redundant=False)` for opt-in
  sanitized sample capture

`sanitize_for_log()` rebuilds dictionaries, lists and tuples, keeping
dictionary keys intact. It processes strings and passes other types through
unchanged. Use a `dict` for structured data. When `render_for_log()` or
sample capture converts other objects to text, sensitive values can remain
visible. Examples include non-`dict` mappings and exceptions.

- The sanitizer masks values for recognized names such as `apiKey` and name
  components such as `auth`, `cookie`, `proxy`, `credential`, `secret` and
  `token`. For example, `access_token` matches. Arbitrary substrings and
  plurals can go unmatched.
- In provider dictionaries, a sensitive label in `key` or `name` masks the
  corresponding `value`. These three field names are case-sensitive.
- In a `dict` stored under `headers` (ignoring case), the sanitizer also
  masks values starting with Basic, Bearer, OAuth or SAPISIDHASH followed
  by whitespace and a nonblank value. The scheme check ignores case and
  leading whitespace.

Text matching covers URL credentials, sensitive query fields and labeled
values. URLs can be re-encoded and a matched label can hide later query pairs.
Avoid logging raw credentials. In plain text such as `Authorization: Basic SAMPLE`,
the label rule masks `Basic` and leaves `SAMPLE` visible.

The package logger filters records logged directly to it. For child loggers
and urllib3, the package applies its filter at the CLI handler. Other
handlers can see the original values from those loggers if they run earlier,
if the CLI handler is absent or if its level excludes the record. The filter
escapes ASCII control characters, including newlines, in messages, exception
text and stack information.

The filter processes format strings before substituting arguments. A call
such as `debugging.logger.debug("token=%s", value)` can raise `TypeError`
because masking the labeled value removes the placeholder.

When YouTube continuation JSON fails to decode, retry diagnostics report
the attempt and response length without including the body or a title
extracted from it.

`capture_debug_sample()` writes only when debug logging is enabled and
`CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES` is set to `1`, `true`, `yes` or `on`
(case-insensitive, without surrounding whitespace). The target directory defaults
to a temporary directory and can be overridden with
`CHAT_DOWNLOADER_DEBUG_SAMPLE_DIR`. An empty override uses the default. On
supported POSIX systems, custom capture directories must be owned by the
current user with mode `0700`; sample files
use mode `0600`. Capture rejects symbolic links, unexpected file types, foreign
ownership and permissions that differ from the required modes. When sampling
is enabled, retrieval checks the directory before opening a provider session.
An unsafe directory or missing support for secure directory-relative creation
can stop retrieval. A later I/O failure in `capture_debug_sample()` logs a
warning and returns `None`.

`sample_limit` bounds unique sanitized payloads per normalized label and
absolute directory path in the current process. Repeated calls can return
the same path. Set `sample_group` and `group_limit` together for an aggregate
limit across related labels. Group names and labels share the same quota
keys after normalization. Use distinct normalized names to keep their counts
separate. The backend does not count existing files when initializing quotas.

Dynamic YouTube anomaly labels retain independent ten-payload per-label limits
and a fixed 50-sample aggregate limit for each family (empty action parse,
missing keys, untyped action, unknown message type, unknown action, and unknown
continuation). The aggregate reservation runs first, so exhausted families do
not accumulate new label keys. Failed writes release aggregate and per-label
claims unless the sample was published. These anomaly quotas require the shared
capture opt-in and debug logging and are separate from clean-response sampling.

Unsupported Kick event names and unknown YouTube actions set
`skip_redundant=True`. This returns `None` without serializing the payload
once a quota fills, or without revalidating a duplicate already published
in this process.

To sample ordinary public chat data, enable debug logging and the shared
flag above, then opt in to the relevant provider. For the three-attempt
limits below, each attempt counts even if it produces no new file. The
per-run limits span reconnects. Unique-payload limits also apply across
runs in the same process and directory.

- `CHAT_DOWNLOADER_CAPTURE_YOUTUBE_RESPONSES=1` makes one attempt for each
  of the first three structurally valid continuation responses per retrieval
  run. API errors and structurally incomplete responses are excluded.
- `CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_FRAMES=1` makes one attempt for each
  of the first three successfully parsed raw IRC frames.
- `CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_EVENT_FRAMES=1` samples up to 12 event
  keys. If the first attempt returns no path, the next frame with that key
  gets one more attempt. See the
  [Twitch sampling rules](twitch-integration-guide.md#clean-run-raw-frame-sampling)
  for key selection and independent text quotas.
- `CHAT_DOWNLOADER_CAPTURE_KICK_FRAMES=1` allows three attempts per normalized
  event type and source for successfully parsed raw payloads. WebSocket frames
  and public REST snapshots use separate labels. See the
  [Kick sampling rules](kick-integration-guide.md#debug-sample-capture).

`chat_downloader.debug_sample_utils` contains naming helpers used to turn
captured samples into stable fixture names.

## Public Errors

The exported downloader-specific errors derive from `ChatDownloaderError`.
Direct API calls can also propagate configuration `ValueError`/`TypeError`,
standard I/O errors, and transport exceptions; catching the package base class
does not catch those failures. Internal testing-mode controls use a separate
`debugging.TestingException`.

Common exceptions:

- `InvalidURL`
- `URLNotProvided`
- `VideoNotFound`
- `VideoUnavailable`
- `LoginRequired`
- `CaptchaChallengeRequired`
- `KickCountryBlocked`
- `NoChatReplay`
- `SiteNotSupported`
- `RetriesExceeded`
- `IncompleteContinuationError`
- `FormatNotFound`
- `FormatFileNotFound`

If you are writing an integration, catch `ChatDownloaderError` at the top level
and handle narrower subclasses only when you need custom recovery behavior.

`TwitchError` remains exported for compatibility with earlier releases. Current
Twitch paths classify failures with narrower shared exceptions such as
`VideoUnavailable`, `UserNotFound`, `NoChatReplay`, and `ParsingError`; callers
should not rely on new Twitch failures being wrapped in `TwitchError`.

## Top-Level Exports

Import these names directly from `chat_downloader`:

```python
from chat_downloader import (
    BaseChatDownloader,
    CaptchaChallengeRequired,
    Chat,
    ChatDisabled,
    ChatDownloader,
    ChatDownloaderError,
    ChatGeneratorError,
    ChatRequest,
    CookieError,
    ContinuousFileWriter,
    ContinuousWriter,
    DownloaderConfig,
    FormatError,
    FormatFileNotFound,
    FormatNotFound,
    Image,
    IncompleteContinuationError,
    ItemFormatter,
    InvalidParameter,
    InvalidURL,
    KickChatDownloader,
    KickCountryBlocked,
    KickError,
    LoginRequired,
    NoChatReplay,
    NoContinuation,
    NoVideos,
    ParsingError,
    Remapper,
    RetriesExceeded,
    SiteError,
    SiteNotSupported,
    TimedGenerator,
    TwitchChatDownloader,
    TwitchError,
    URLNotProvided,
    UserNotFound,
    VideoNotFound,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeChatDownloader,
    __version__,
    get_all_sites,
    run,
)
```

Additional typed model helpers are available from `chat_downloader.models`,
including `RunConfig`, `coerce_chat_request` (converts a keyword-argument
dictionary to a `ChatRequest` with `strict=True`, rejecting unknown keys), and
the default constants used by the facade.

## Site Classes

In normal usage you do not touch site classes directly — `get_chat()` resolves
the site from the URL. When you need a concrete class (custom dispatch, type
checks), `TwitchChatDownloader`, `YouTubeChatDownloader`, `KickChatDownloader`,
`KickCountryBlocked`, and `KickError` are all re-exported at the top level:

```python
from chat_downloader import KickChatDownloader, KickCountryBlocked, KickError
```

`get_all_sites()` returns every registered site class, including
`KickChatDownloader`.

Kick URLs (`kick.com/{username}` for live chat,
`kick.com/{username}/videos/{uuid}` for VOD replay, and
`kick.com/{username}/clips/{clip_id}` for clip replay) work through the
standard `get_chat()` and `get_chat_request()` entry points like any other
site.

Direct provider `get_chat_by_*` methods return a `Chat` without the facade's
limits, timeouts, formatting, or file writers. When these methods ignore
non-default options such as `max_messages`, `timeout`, `inactivity_timeout`,
or `output`, they log a warning naming the options. Kick VOD and clip
replay apply `max_messages` in their replay source. Use
`ChatDownloader.get_chat()` or `ChatDownloader.get_chat_request()` to apply
all of these options across providers.

### Replay checkpoints and automatic parity

Use `run(resume="capture.checkpoint.json", verify_output=True, ...)` with explicit
JSONL and TXT output paths to resume a completed recording. These are runtime
controls on `run()`, not fields of `ChatRequest` or `get_chat()`.
See [CLI capture recovery](cli-usage.md#replay-checkpoints-and-output-verification)
for shutdown semantics, immutable settings, and recovery limits.

For Kick live URLs, `run(verify_output=True, ...)` also inspects closed JSONL
records and reconciles provider counters with the current run without requiring
debug logging. The content-free report appears in `RunResult.provider_inspection`
and run manifests. Review findings or inspection errors fail the run even when
TXT parity passes; an original retrieval error retains priority. Kick replay
verification remains parity-only; use the offline inspector with the debug
logs from each replay run to reconcile an appended archive.

YouTube video, clip, and channel/handle captures also run provider inspection
with `verify_output=True`. Missing mobile source timestamps remain observations;
unknown types, invalid records, count mismatches, and known parser loss require
review. Resumed captures include checkpoint-verified prior records. Twitch live
inspection retains its IRC frame and record diagnostics. If inspection raises
a handled exception, the brief error report omits the deadline fields. They
remain available on `RunResult`.

Kick VOD and clip messages include `time_in_seconds` and `time_text`,
relative to the recording or clip origin even when selecting a later start.
Absolute provider timestamps remain available in `timestamp`.


`run(require_complete=True, run_manifest="run.json", ...)` opts into replay
completion enforcement and a content-free run report. Manifest names must be
new and distinct from output/checkpoint paths. Reaching a message limit, timing
out, or retaining known malformed-record loss fails completion even if output
parity passes. Checkpointed loss survives resume. See
[completion and manifests](cli-usage.md#replay-completion-and-run-manifests) for
empty-window, append, and compatibility semantics.
