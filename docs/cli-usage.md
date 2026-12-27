# CLI Usage

End-user reference for the `chat_downloader` command-line interface: common
recipes, the supported output formats, the most useful flags, and a short
troubleshooting guide.

For the embeddable Python API see
[`python-api-reference.md`](python-api-reference.md). To use chat from an AI
client see [`mcp-server-guide.md`](mcp-server-guide.md). For the development
workflow see [`development-workflow-guide.md`](development-workflow-guide.md).

## Quick Start

Print messages to stdout:

```bash
chat_downloader "https://www.youtube.com/watch?v=QBFiiEVBWvE" --max_messages 20
```

YouTube channel, user, and handle live shortcuts are accepted directly:

```bash
chat_downloader "https://www.youtube.com/@example/live" --max_messages 20
```

Capture a Twitch VOD to JSONL:

```bash
chat_downloader "https://www.twitch.tv/videos/123456789" \
  --output vod-chat.jsonl \
  --max_messages 500
```

Write the same run to two formats at once:

```bash
chat_downloader "https://www.youtube.com/watch?v=QBFiiEVBWvE" \
  --output chat.jsonl \
  --output chat.txt
```

Capture every supported Kick live event type:

```bash
chat_downloader "https://kick.com/xqc" \
  --message_groups all \
  --output kick-chat.jsonl
```

Capture Kick VOD chat replay:

```bash
chat_downloader "https://kick.com/xqc/videos/<uuid>" \
  --output kick-vod.jsonl
```

Capture chat for a Kick clip:

```bash
chat_downloader "https://kick.com/<channel>/clips/<clip_id>" \
  --output kick-clip.jsonl
```

Replace `<uuid>` with the recording's lowercase canonical UUID, `<channel>`
with its channel slug, and `<clip_id>` with the complete ID beginning with
`clip_`. These placeholders represent provider identifiers, not literal URLs.

Use cookies and custom headers:

```bash
chat_downloader "https://www.youtube.com/watch?v=QBFiiEVBWvE" \
  --cookies cookies.txt \
  --request_profile youtube_android \
  --header "Accept-Language: en-US,en;q=0.9"
```

Enable automatic YouTube profile fallback during bootstrap and continuations:

```bash
chat_downloader "https://www.youtube.com/watch?v=QBFiiEVBWvE" \
  --request_profile youtube_web \
  --auto_profile_fallback true
```

Restrict output to a time window:

```bash
chat_downloader "https://www.youtube.com/watch?v=QBFiiEVBWvE" \
  --start_time 00:10:00 \
  --end_time 00:12:30
```

## Output Formats

| Format | Notes |
| --- | --- |
| `jsonl` | One JSON object per line. Best for long or live captures. |
| `txt`   | One physical line per message selected for formatted output. |

TXT and stdout can have fewer lines than JSONL. For example, YouTube can
deliver a paid message in chat and again in the ticker with the same ID.
JSONL keeps both records. Each formatted output shows the first and skips
later eligible records while that ID remains in its cache. This applies to
`paid_message`, `paid_sticker`, `membership_item`, `ticker_paid_message_item`,
`ticker_paid_sticker_item`, and `ticker_sponsor_item`. The ID must be a
nonempty string. The types need not match.

All TXT files share one cache. Stdout has its own. Each holds up to 10,000
IDs and evicts the oldest first. Suppression leaves capture counts and
`--max_messages` unchanged.
The debug summary reports `formatted_duplicates_suppressed` for formatted
files and `records_written` for each writer.

Other extensions, including `.json` and `.csv`, are unsupported. Output paths
must end in `.jsonl` or `.txt`. Every `--output` path is checked before the
first provider request, so an unsupported path fails without network access or
creating any output file. An extension cannot come from a `{title}` or `{id}`
placeholder.

Formatted stdout and TXT output flatten the final rendered string, including
custom-template text. Carriage returns, newlines, and Unicode line separators
render visibly as `\r`, `\n`, `\u0085`, `\u2028`, or `\u2029`, keeping each
rendered message on one line. Horizontal tabs remain intact; other terminal
control characters are removed. JSONL retains the original message characters
for lossless downstream processing.
When redirected stdout uses a non-UTF-8 encoding, characters it cannot represent
are rendered as visible Python-style escapes rather than discarded. Real Windows
consoles use the Unicode console API; JSONL and TXT files remain UTF-8.
Redirected stdout preserves its text encoder across records, including UTF-8
with a signature and UTF-16. JSONL rejects nonfinite numbers such as NaN and
infinity before writing the affected record; earlier records remain intact.

The CLI opens configured `.jsonl` and `.txt` outputs on the first record.
A successful zero-record run leaves missing files uncreated and existing
files unchanged, even in overwrite mode. The info log reports no new records
appended if the path exists and no file created otherwise. This check is
best effort. If the path check fails, the log reports no file created.

The debug summary reports `file_created: False` and `records_written: 0` for
these unopened outputs. A writer that opens an existing file can report
`file_created: True` even though the file predates the run.

Twitch text output preserves system-event descriptions for subscription,
raid, and unraid messages. Deleted messages carry a `[DELETED]` label, followed
by the author and removed text when available, and `[message ID]` for the target
message ID. Even when these optional fields are absent, the deletion label
remains visible. JSONL remains the lossless structured format when downstream
processing needs provider-specific metadata.

Use `--format twitch_events` to opt into `[ANNOUNCEMENT]` and `[ANIMATED]`
labels, paid pinned metadata, and Shared Chat attribution on ordinary Twitch
text messages. Paid amounts retain their exact integer amount, exponent, and
currency in separate brackets: `[PAID PINNED amount=1250] [amount exponent=2]
[currency=USD]` means USD 12.50. Zero amounts and exponents remain visible;
missing components are omitted. Shared Chat uses `[SHARED CHAT]` and the
effective source channel ID when available, including same-channel source
attribution. Other event types keep the standard Twitch rendering. The preset
applies to stdout and TXT; JSONL keeps the original structured data.

Custom format field definitions accept a `template`, optional
`singular_template`, and optional `omit_if_false`. The singular form is selected
only for an exact numeric value of one; zero, other numbers, booleans, and
numeric strings use the normal template. `omit_if_false: true` suppresses the
field's complete rendered fragment for false, zero, empty, or null values,
except that `format: "count"` preserves valid zero counts as `0`.
Format inheritance follows named parents, selecting a parent's matching event
rule when it is a list. When no event rule matches, the formatter tries the
`default` preset, which can also select a rule by event type. Child fields
override parent fields. Inheritance cycles raise an error. Loading a format
file fails when a custom preset inherits a preset that does not exist.

Kick's default text format labels subscription, pin, host, and moderation
events. Host notices include the host name, viewer count, and optional message,
including compact live host payloads without provider IDs or timestamps.
Events without ordinary message text render a bracketed notice instead
of a blank line; JSONL retains their structured identifiers and metadata. When
a user sends a Kick subscription-renewal celebration, it remains an ordinary
`text_message` so message-only captures preserve the chat text. JSONL also
retains its provider ID, renewal type, total-month count, and normalized event
time under `metadata.celebration`. TXT adds `[Subscribed for 9 months]` before
the badges and author's name when a total-month count is available, using
`month` for one.
When a Kick live poll is active, the opt-in `polls` message group emits each poll
state update with its title, countdown, options, and vote counts, followed by a
`poll_deleted` state event when Kick removes it. TXT shows each update as
`[Poll update] Title | Option: 17 votes (25.4%) | Other: 50 votes (74.6%) | Total: 67 | Remaining: 3s`.
Percentages appear when all options have valid vote counts and the total is
positive; zero-vote polls show counts and `Total: 0` without percentages.
Missing or invalid counts display `votes unknown` and suppress totals and
percentages. Remaining seconds appear when available, including zero. Deletions
remain `[Poll deleted]`. JSONL retains the structured changing poll state. When
a Kick live event omits its provider timestamp, JSONL records a separate
`received_timestamp` in UTC microseconds and TXT uses it as a `[received]`
display fallback. This includes current pins loaded from REST. `kicks_gifted`
notices use the same marker alongside the sender, amount in Kicks, gift name,
and attached message when present.
Kick leaderboard notices summarize the first three supplied ranking slots per
period, preserving provider order. Kicks rankings use explicitly enabled weekly,
monthly, and lifetime lists; subscription-gift rankings use Weekly, Monthly,
and Overall lists without enable flags, with enabled legacy lists accepted
when the corresponding ranking field is absent. Valid empty lists show `empty`.
See the [Kick formatting details](kick-integration-guide.md#message-groups-and-types)
for ranking fields and gift counts. Gifted-subscription notices include the
current delivery chunk's recipient count when available. Channel snapshots
show follower totals, including zero, and viewer snapshots distinguish a known
offline channel from an unknown count.
Goal notices show available nonnegative integer current/target values and status,
for example `[goal progress updated] | Followers: 188,912 / 200,000 | Status: active`.
Each event stays on one physical line. JSONL retains the complete payload,
including all leaderboard entries and goal fields.
Ban notices distinguish temporary and permanent bans when Kick supplies the
classification. Temporary notices include the duration in minutes and UTC
expiry when available. AI deletion notices retain their AI-moderated marker and
violated-rule labels in TXT instead of becoming indistinguishable from ordinary
deletions.

YouTube live records without a source timestamp carry a separate UTC-microsecond
`received_timestamp`. Default live TXT and stdout label this fallback `[received]`;
it describes receipt of the continuation batch, including backlog, rather than
the original event time. Replay offsets are unaffected. Capture inspection
reports missing source timing, receive fallbacks, and records without either
timestamp.

YouTube text output renders moderation events without message text as a
bracketed notice. The notice identifies the removed message or affected author
when YouTube supplies that identifier, instead of writing a blank line.
For YouTube replay tickers, a positive offset on the replay wrapper takes
precedence over nested display text rounded to whole seconds.

Capture setup checks the selected format name and validates the structure of
custom presets before opening output files. Built-in JSONL and TXT outputs
check JSON serialization and UTF-8 text encoding for the first record,
then recheck every destination and append tail before truncating or repairing
any file.

Output names may contain `{title}` and `{id}` placeholders. Use `{{` and `}}`
for literal braces. Request validation rejects other fields, conversions,
and nonempty format specifications.

Before substitution, the downloader sanitizes each metadata value. It
prefixes recognized Windows device names, truncates each value to at most
200 UTF-8 bytes, then replaces each remaining `..` in the value with `_`.
The combined filename can still exceed filesystem limits. A path containing
characters unsupported by the filesystem encoding raises an error.
Duplicate targets are removed after expansion and path resolution.
Names containing substituted fields require a new destination, regardless of
`--overwrite`; an existing generated target is an error, not an append target.
Fixed explicit paths are overwritten by default. Use `--overwrite false` to
append, including when an explicit path contains escaped literal braces.
Append setup leaves existing newline-terminated JSONL records in place.
For a checkpointed replay, use `--resume` and `--verify_output` with a matching
JSONL/TXT pair. After an ordinary append, use
[`scripts/audit_capture_parity.py`](../scripts/audit_capture_parity.py) to check
both files. Supply the capture's format. If formatted output deduplicates
across records, repeat the auditor's line reset option for each later run,
as in `audit_capture_parity.py --dedup-reset-before-jsonl-line 451 ...` when
the next run starts at line 451.
Capture destinations must be regular files
with one link. The CLI rejects symbolic links, hard links, special files, and
unverifiable file identities before repair or truncation. New files use mode `0600`
where POSIX permissions apply. On setup failure, the capture tries to release
unused generated names that still identify the empty files it created.
A built-in writer takes an exclusive capture lock on its destination before
changing the file. A second built-in writer targeting an active file fails
before changing any outputs. The lock stays held through record rollback.
Use distinct output paths for simultaneous captures and close the writer before
editing the file with another tool.

Every record is flushed to the OS as it is written. A write also synchronizes
the file to disk when at least 60 seconds have elapsed since the previous sync;
writers perform a final `fsync` during normal shutdown. A power loss can lose
records written since the last sync. A flush or sync failure is reported as an
output error. For captures using multiple built-in writers, a failed record
triggers rollback to the previous record boundary. If truncating or syncing
one file fails during rollback, the capture still tries to restore the other
files and reports the first recovery error. Inspect the files before reuse.
All destinations and append tails are checked before activation.
Append activation rejects files whose size
or modification time changed after tail inspection. A filesystem failure or
a further change to an append tail during activation can leave earlier
destinations changed.

### Append repair

JSONL append samples the first four and last 8,192 bytes for raw null bytes
and common byte order marks (BOMs), even when the file ends in LF. For an
unterminated final record, the tail starts just after the last LF or at the
start of the file if there is no LF. The backward search allows 16 MiB of
record data, an optional trailing CR and one preceding LF boundary byte.
The writer reads up to two bytes at the boundary to identify LF or CRLF and
rereads the bounded tail for validation. The file itself can be larger.

| Existing JSONL content | Action before appending |
| --- | --- |
| Empty file | Skip repair. |
| Encoding check detects a BOM or null byte | Refuse append without changing the file. |
| File ends in LF and passes the encoding check | Keep all records without parsing them. |
| Unterminated tail exceeds the limit, starts with a BOM or contains a null byte | Refuse append without changing the file. |
| Tail raises `UnicodeDecodeError` or `json.JSONDecodeError` | Remove the tail. With no LF, this removes all previous content. |
| `json.loads` accepts the UTF-8 tail | Terminate the record. |
| Other parsing error, such as Python's integer length limit | Propagate the error without changing the file. |

TXT append terminates an unfinished final line. It looks for an LF within
the last 16 MiB of the file. A longer final line can hide the previous
terminator and does not prevent append.

Both writers use the last LF or CRLF found for repair and new records. When
the search finds no LF, the writer uses the host convention unless a trailing
CR selects CRLF. It replaces a partial trailing CR on a retained line with
the selected terminator and leaves existing mixed endings alone.

### Cleanup and input limits

Writer and cached-provider-session cleanup attempts every owned target even
when a custom `close()` raises an unexpected ordinary exception. Existing
handled cleanup errors remain logged; the first unexpected error is propagated
after the remaining targets are closed. Repeated closes do not retry those
already-finalized owners.
Every ordinary writer-close failure is counted, including unexpected failures
encountered while the chat iterator exhausts, so shutdown cannot report a
successful run merely because finalization calls `close()` again.

Offline inspectors and the parity auditor also cap each physical JSONL/TXT
input record at 16 MiB, excluding LF/CRLF, and fail with a content-free input
I/O/resource error on excess rather than parsing a truncated prefix. This is
a reader/tail-repair limit, not a cap on serialized output writes: escaping
or formatting can produce a record too large for these offline readers.

## Common Flags

Run `chat_downloader --help` for the complete argument list or
`chat_downloader --version` for the installed version. For options
shared with the Python API, the parser reads help text and aliases from
dataclass metadata and defaults from the fields themselves. CLI-only options
such as `--logging` are defined in `cli_args.py`.

**Retry controls**

- `--max_attempts` defaults to 15 attempts per retry loop, including the first
  attempt.
- `--retry_timeout` sets the retry delay in seconds. The default uses exponential
  backoff. The base delay starts at zero, then doubles from one second
  up to 60 seconds. Only the default backoff adds up to half a second of
  random jitter per wait. Use `0` to retry immediately or a negative value
  to wait for input from an interactive terminal.
- `--interruptible_retry` defaults to true and lets an interactive user press
  Enter to skip supported timed retry waits. Pass `--interruptible_retry false`
  to disable that shortcut. Timed YouTube HTTP request retries wait out their
  delay regardless of this setting. A negative `--retry_timeout` still prompts
  for Enter in an interactive terminal. On POSIX, if a timed retry expires
  while reading a partial line, the reader discards the rest of that decoded
  line. It preserves any following line already decoded by Python.

HTTP retries honor valid `Retry-After` integer seconds and HTTP dates as a
minimum wait, alongside the configured backoff or fixed retry delay. A
positive server minimum disables the Enter shortcut for the full timed
wait. For manual retries, the prompt appears after the minimum elapses.
Capture cancellation still interrupts the wait, and server hints do not add
attempts to the configured retry budget. Invalid hints use the normal policy.

Filtering and output:

- `--message_groups` and `--message_types` are mutually exclusive CLI filters.
  Pass multiple names as one comma-separated argument.
  Use `--message_groups all` for a provider's complete supported event surface.
  Unknown explicit types are rejected with the provider's valid type names;
  ordinary chat uses `text_message`. If the type list contains `all`, it accepts
  every type and other entries in that list do not restrict or invalidate it.
  In typed API requests, a nonempty `ChatRequest.message_types` list overrides
  `message_groups`, including the `all` group. An empty list uses groups.
- `--format` or `--format_file` — change rendered text output.
- `--output` writes one or more files and can be repeated. Formatted chat still
  goes to stdout unless `--quiet` is set.
- `--sort_keys` defaults to true for JSONL output. Pass `--sort_keys false` to
  write keys in insertion order.
- `--compact_console` — opt into suppressing unchanged supported state updates
  on stdout. Currently this suppresses only complete Kick `prediction_updated`
  payloads with a nonblank prediction ID. Creation notices and incomplete
  snapshots always display. The cache keeps a fingerprint of the latest
  serializable prediction for each of up to 128 IDs. A changed prediction
  displays, as does the first update after its ID was evicted. Unidentified
  updates pass through. An unserializable prediction with an ID displays and
  clears the cache. JSONL/TXT files, capture counts,
  limits, and output parity are unaffected. `--quiet` suppresses stdout entirely.
- `--max_messages`, `--start_time`, `--end_time` — bound the capture.
  Time bounds accept seconds or `hh:mm:ss`; an end before the start is rejected.
  An optional leading `+` or `-` applies to the whole offset, and surrounding
  whitespace is ignored. Signs inside colon-separated components are rejected.
  Twitch and Kick channel URLs reject time bounds because live chat cannot
  seek; use a VOD or clip URL for replay offsets, or `--timeout` to limit how
  long a live capture runs. This also applies to offline Twitch channels.
  YouTube live captures warn and continue without applying replay time bounds.
  Twitch starts negative VOD seeks at zero and applies the requested bounds
  locally. End bounds are inclusive. Kick treats a zero-duration window as an empty
  selection and does not request history for it.
- `--timeout` bounds message retrieval. For a direct YouTube video URL,
  initial video setup happens before the timer starts. Lazy channel discovery
  runs inside the timer. Setup, shutdown and verification can make the full
  command take longer than the requested retrieval time.
  `--inactivity_timeout` stops retrieval
  after the specified number of seconds without an emitted record. Traffic
  excluded by a message filter and transport keepalives do not reset this timer.

Request control:

- `--connect_timeout`, `--read_timeout` — HTTP timeouts.
- `--message_receive_timeout` — live receive polling timeout. Twitch and the
  legacy standalone Kick transport enforce a one-second minimum. Kick's
  negotiated public transport uses one second for both socket and queue polls.
  Messages are delivered immediately when data arrives.
- `--proxy`, `--cookies` — proxy and UTF-8 Netscape-format cookie file. When
  `--proxy` is omitted, standard proxy environment variables apply. An explicit
  proxy URL takes precedence over environment proxies for YouTube and Twitch
  HTTP requests and Twitch IRC. With `--cookies`, the
  [startup check](python-api-reference.md#downloaderconfig) rejects a
  non-loopback explicit proxy or any non-loopback proxy selected from the
  environment for the three provider roots. It warns when only loopback
  proxies are selected. Pass `--proxy ""` to disable environment proxies.
  Use `socks5://host:port` to resolve the destination locally or
  `socks5h://host:port` to let the proxy resolve it.
- `--request_profile` — request-header preset: `youtube_web`,
  `youtube_android`, `youtube_ios`, or `twitch_web`. Unknown names fail during
  configuration.
- `--auto_profile_fallback` — rotate YouTube request profiles when initial
  broadcast status is unknown, playability is generically unavailable, continuation payloads are
  repeatedly incomplete, or an initial live, upcoming, or replay chat request receives
  `INVALID_ARGUMENT`. Applying a profile skips explicitly configured header
  names. Inconsistent User-Agent or client-header overrides can cause HTTP 400.
  Retry with profile defaults to isolate them.
- `--chat_type` selects YouTube's `live` chat by default. Use `--chat_type top`
  for Top Chat.
- `--ignore` skips YouTube video IDs when a plain channel, handle, or user URL
  searches for live or upcoming streams. Pass multiple IDs as one comma-separated
  argument. Use the URL without `/live` to apply this filter. The `/live`
  shortcut and explicit video URLs resolve directly to a video.
- `--youtube_replay_poll_interval` — override YouTube replay polling,
  including `post_live`, with an interval from 0.5 through 8 seconds.
  By default, a usable provider hint sets the delay within that range.
  Otherwise the wait is one second. Faster polling can be rate-limited.
- `--twitch_client_id` — override the public Twitch Client-ID for GraphQL
  and replay requests.
- `--buffer_size` sets the Twitch IRC receive buffer in bytes and defaults
  to 4096.
- A nonempty `--user-agent` sets the User-Agent. Repeat `--header "Name: Value"`
  to set request headers. For each name, the last `--header` wins. A User-Agent set
  this way overrides `--user-agent` in either argument order.
  [YouTube chat and browse requests](youtube-integration-guide.md#header-and-auth-preparation)
  can override some of these session headers.

Kick accepts `--start_time` and `--end_time` for VOD and clip replay URLs.
In-progress VOD errors suggest using the live channel URL. Nondefault YouTube
and Twitch options on Kick produce warnings naming the unused flags.
VOD bounds are relative to the recording; clip bounds are relative to the clip
and clamp to its duration. Kick live channel URLs reject these bounds because
the public live feed cannot seek.

Debug and automation:

- `--logging debug`, `--verbose` — transport and parser debugging.
  CLI logs include UTC dates and clock times. HTTP GET and POST debug records
  report monotonic request duration, including failed requests. Shared
  YouTube/Twitch HTTP durations include bounded response-body reads and any
  permitted redirects, ending before HTML or JSON parsing.
  Log color follows stderr's terminal capability independently of stdout.
  Redirected stderr stays plain text so offline inspectors can read its summaries.
  Each CLI invocation uses its current stderr. `--logging none` disables its
  console diagnostics, including warnings from the HTTP transport.
- To sample unexpected provider data, enable `--logging debug` and set
  `CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1`. See the
  [storage requirements](development-workflow-guide.md#debug-sample-capture).
  Samples can contain public chat data. To sample successfully parsed
  traffic, also set the relevant flag below. Repeated payloads can reuse
  files. Failed writes consume attempts.
  - `CHAT_DOWNLOADER_CAPTURE_YOUTUBE_RESPONSES=1` samples up to the first
    three structurally valid continuation responses per retrieval run.
  - `CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_FRAMES=1` samples up to the first
    three successfully parsed raw IRC frames across reconnects.
  - `CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_EVENT_FRAMES=1` samples up to 12
    distinct event keys across reconnects, with separate limits for
    emote-bearing text and replies. See the
    [Twitch sampling rules](twitch-integration-guide.md#clean-run-raw-frame-sampling).
  - `CHAT_DOWNLOADER_CAPTURE_KICK_FRAMES=1` allows three attempts per
    event type and source, with separate limits for replies, emotes and
    badges. See the
    [Kick sampling rules](kick-integration-guide.md#debug-sample-capture).
- YouTube continuation polls report separate processed-action and
  emitted-message counts. Non-emitting actions are aggregated by bounded
  reason: known ignored controls or renderers, unparsed actions, invalid
  messages, message type/group filtering, and replay time-range filtering or
  stop.
- YouTube terminal continuation responses finish immediately without an
  unnecessary final wait. Empty replay pages continue when the provider
  supplies another continuation token.
- Debug summaries for successful and failed runs include status, total and
  per-type message counts, available provider diagnostics, semantic duplicates
  suppressed across formatted files, and the creation state and completed-record
  count for each output writer. See
  [run manifests](#replay-completion-and-run-manifests)
  for how to interpret the deadline prefetch count and its completion flag.
  Kick live diagnostics include decoded, control, parsed, unsupported,
  unknown-message-type, malformed, and invalid-frame counts, reconnect and
  Pusher-key recovery counts, and separate
  timestamps for the last decoded WebSocket frame and the last changed REST
  snapshot. Twitch live diagnostics include recognized optional metadata
  degradations; connection attempts, successes, setup failures, and
  reconnects; received IRC frames, recognized benign control frames, and
  parsed messages; receive timeouts and idle-watchdog expirations; distinct
  sent and received `PING`/`PONG` counts; and duplicate, filtered, and
  emitted-message counts. Provider summaries
  contain no endpoints, raw frames, error paths/messages, or chat content.
  A duplicate is counted once even when multiple
  formatted writers are attached; raw-only outputs do not increase the
  suppression count. See [Output Formats](#output-formats) for how a
  successful run reports unopened outputs.
- `--quiet`, `--testing`, `--pause_on_debug`, `--exit_on_debug` — automation
  and parser-debug workflows.

### Kick prediction display

Select `--message_groups predictions` or include `predictions` with other
comma-separated groups. Both stdout and TXT show the question, provider state,
outcome vote counts, and a total when every outcome count is a nonnegative
integer. Missing counts display as `votes unknown` and suppress the total.
Resolved predictions show a winner only when the explicit winner ID uniquely
matches an outcome. JSONL retains the entire provider payload.

```bash
chat_downloader "https://kick.com/adinross" --message_groups messages,predictions \
  --compact_console --output chat.jsonl --output chat.txt --verify_output
```

Compaction compares complete prediction payloads, including fields omitted
from text summaries. It suppresses identical updates across intervening chat,
but displays a state that changes away and then returns to an earlier value.
It does not throttle changing updates or change either capture file.

## Troubleshooting

- `403` or `LoginRequired` often means the platform requires cookies; `429`
  means the client is rate-limited and should retry more slowly.
- `KickCountryBlocked` means Kick returned HTTP 423 for the request's
  country or region. This stops channel lookup, connection setup or replay.
  A live capture can continue after a blocked history request or snapshot
  poll. See [Kick HTTP response handling](kick-integration-guide.md#http-response-handling)
  for the differences between operations.
- If the CLI reports `Kick video not found`, look for the recording on the
  channel's Videos page and copy its current link. Older links may use a
  different video ID.
- A cookie/proxy safety error can come from `HTTP_PROXY`, `HTTPS_PROXY`, or
  `ALL_PROXY` even when `--proxy` was not supplied. Remove the remote proxy or
  pass `--proxy ""` if direct connections are intended.
- When the CLI reports that it cannot connect through the proxy, check the
  proxy address, credentials, reachability, and environment proxy settings.
- `CaptchaChallengeRequired` means a platform denied access or returned a
  challenge response. Kick raises it for unclassified HTTP 403 responses
  and recognized HTML challenges. Kick selects an available HTTP backend
  during session construction; it does not retry a denial through every
  installed backend. A validated subscriber-only source VOD can instead
  activate public mobile metadata fallback for clip chat; the VOD itself
  remains restricted.
- Use `.jsonl` for long or live captures.
- If a platform changes its private APIs, rerun with `--logging debug` and
  inspect the site-specific code under `src/chat_downloader/sites/`.
- The CLI exits with a nonzero status on failure or when interrupted
  (`KeyboardInterrupt` / `SIGTERM`); exit status `0` means a clean run.
- If a downstream stdout reader closes early (for example, `head -n 1`),
  the CLI exits with status `1` after capture cleanup. It redirects the broken
  stdout descriptor to the null device so interpreter shutdown does not print
  an ignored `BrokenPipeError` or replace that status with `120`. Output files
  retain the records written before the pipe failure; capture does not continue.
- Where the CLI can install its signal handlers, the first `SIGINT` or
  `SIGTERM` requests a graceful shutdown. The CLI finishes the current record's
  file writes, counts, checkpoint observation and any selected stdout line
  before raising `KeyboardInterrupt`. If a pipe is full, this can wait for
  the reader. A second signal interrupts the write and the CLI skips its
  final stdout flush. Provider reads remain immediately interruptible. A first
  signal during shutdown lets cleanup, checkpoint persistence, and report writing
  finish while marking the run interrupted. Sending a second signal interrupts
  cleanup and restores the default handler for that signal, allowing a subsequent
  signal to force termination. The CLI logs a warning for the second signal
  and, once the interrupt unwinds, ends by that signal without a Python
  traceback. On Windows, or where the signal cannot be re-sent, the exit status
  is 128 plus the signal number.
- Use `timeout --foreground` to limit a capture with GNU `timeout`. For example,
  `timeout --foreground 60s .venv/bin/chat_downloader URL --resume
  checkpoint.json --output chat.jsonl`. To launch through `uv`, use
  `uv run --locked --no-sync timeout --foreground 60s chat_downloader URL` with
  the same options. Without the foreground option, `timeout` signals its child
  and then the whole process group. The CLI can receive both signals and treat
  the second as a request to interrupt cleanup, which can leave the checkpoint
  unsaved and the output unverified. The wrapper returns status `124` whether
  or not cleanup finished.
- Under `timeout --foreground`, Ctrl-C in a terminal signals both `timeout` and
  the CLI, and `timeout` passes its signal on. The CLI can receive two signals
  from one key press and interrupt cleanup. To stop the capture before its time
  limit and let cleanup finish, send one `SIGTERM` to the `timeout` process.
- For deeper platform behavior, see
  [`youtube-integration-guide.md`](youtube-integration-guide.md),
  [`twitch-integration-guide.md`](twitch-integration-guide.md), and
  [`kick-integration-guide.md`](kick-integration-guide.md).

## Replay checkpoints and output verification

```bash
chat_downloader "https://kick.com/examplechannel/videos/<uuid>" \
  --output capture.jsonl --output capture.txt \
  --resume capture.checkpoint.json --verify_output --logging debug
```

`--resume PATH` creates a checkpoint for a completed replay. Run the same command
again to append the remaining chat. The initial output files must be absent;
use explicit filenames without `{title}` or `{id}` placeholders. The checkpoint
and each output must be distinct regular files. At most one JSONL and one TXT
output are accepted. Create the checkpoint's parent directory before running;
the CLI reports a missing directory before starting capture. The checkpoint
takes precedence over `--overwrite` and always uses append mode. Stable message
IDs and finite replay-relative offsets are required; signed offsets are accepted
for YouTube preroll items. Kick VODs and clips provide both fields.
Provider-generated terminal
markers without replay offsets are omitted from checkpointed captures.

At one replay offset, a checkpoint can store up to 10,000 distinct event
identities. Repeated occurrences of the same identity share a counter.
The limit includes identities saved by an earlier run and applies before
the timed worker queues another record. Exceeding it stops capture and
leaves the accepted prefix available for inspection.

After a clean shutdown, the checkpoint can advance to the last accepted
record even if retrieval stopped at a limit, was interrupted, or failed.
The writers must close and synchronize successfully. The checkpoint checks
record counts and output hashes even when a retrieval error prevents a
JSONL/TXT parity check. Resume rounds the saved offset down to a whole
second and requests one second earlier, subject to provider bounds. For
example, a saved offset of 10.9 seconds requests a start at 9 seconds.
The checkpoint skips earlier records and suppresses only the already-written
occurrences of each event at the saved timestamp. The event identity normally
includes message ID, message type, and action type. Paid chat and ticker
events sharing an ID remain separate raw records across a resume boundary.

Twitch and Kick stream opening records in replay order, including those at
second zero. They can reach the checkpoint limit without reading ahead for a
positive offset. Kick still collects the selected pages before emission.
YouTube can read ahead to place opening zero-offset records after negative
preroll messages. More than 10,000 zero-offset records in the opening buffer
stop capture. This limit includes repeats and applies before overlap
suppression. YouTube generates a new ID for its replay welcome notice
on each request. At offset zero the
checkpoint matches [recognized notices](youtube-integration-guide.md#replays-and-completed-streams)
by text, preserving the original ID in JSONL. If an earlier build of the same
version saved the request ID's hash at zero, the first resume with this fix
can append one more copy. Existing records are left intact.

The first CLI signal finishes an in-progress record's writes, checkpoint observation,
and run counts before stopping. An immediate `KeyboardInterrupt` raised by an
embedding application, a second CLI signal, or another record failure rolls
back partial output and prevents acceptance of that record. The next run
retrieves a rolled-back record again. The record limit counts newly written
messages.
The [formatted output rules](#output-formats) can produce fewer TXT lines than
JSONL records without preventing checkpoint saving. The checkpoint keeps hashed
message IDs in eviction order, so TXT deduplication continues across resume.
Stdout starts each run with an empty cache. An older checkpoint without the
TXT cache keeps its existing audit boundaries and starts a fresh cache on
the first append.
Keep the URL, filters, selected bounds, format, output paths and other
request settings unchanged, including `--message_receive_timeout`. You may
change `--max_messages`, `--timeout`, `--inactivity_timeout`, `--max_attempts`,
`--retry_timeout` and `--interruptible_retry`. Resume ignores `--overwrite`.
The overall and inactivity timers start after checkpoint validation.
The timed worker queues at most the requested number of new messages.
Request settings, the package version, built-in format definitions,
and file hashes are checked before append. Checkpoints created before these
version and format checks were added cannot be resumed; start a new capture.
Current checkpoints use schema version 2. Version 1 checkpoints stored only
message IDs and cannot distinguish raw event kinds or repeated occurrences;
they are rejected before append. Start a new capture with new output paths.
The version check applies to releases; avoid resuming across unreleased source
changes that affect output. The checkpoint stays unchanged if a writer fails
to close or the runner receives an error during chat or downloader shutdown.
Best-effort source and provider session cleanup may log and suppress close
errors. In that case the checkpoint can still advance after the output passes
its integrity checks. If capture already failed, its original error remains
reported.
If file rollback fails, the checkpoint also stays unchanged even when writer
counts match; the torn artifacts require inspection before resuming.
If replay offsets move backwards after reaching the saved timestamp or accepting
a new record, the run fails and leaves the previous checkpoint in place.
Before publishing the next checkpoint, the run checks the previously verified
output prefix and hashes newly written bytes against the records it emitted.
When loading or saving a checkpoint, the run rechecks all output paths
after hashing the group. If an output changed or an expected missing file
appeared during the scan, the check can stop a resume before capture or
prevent a new checkpoint from replacing the previous one.
Checkpoint files are limited to 16 MiB.

A process crash, power failure, or shutdown failure that withholds a
checkpoint can leave output newer than its checkpoint.
The next run rejects that mismatch without truncating files. Preserve the
artifacts for inspection and start a fresh capture to recover. A `.lock` file
prevents simultaneous checkpoint writers; after an unclean exit, remove that
lock only after confirming the previous process has stopped. Checkpoints are
shutdown recovery points, not continuous crash journals.

`--verify_output` checks exact formatting, semantic deduplication, UTF-8, and
physical line endings. It also checks the bytes against the writers' accepted
records and any verified checkpoint prefix. See
[run manifests](#replay-completion-and-run-manifests) for when parity and
provider inspection run after an error.

Verification requires one JSONL and one TXT output after duplicate
destinations are removed, including aliases and expanded output templates.
Different formats must use distinct files. Extra distinct
destinations are rejected before writing. Append verification requires a resume
checkpoint so run boundaries are known. A verification error makes the command
fail. A zero-message success can
have no files because writers initialize lazily. The run summary separately
reports success, termination reason, parity status, and writer counts. A parity
pass does not prove complete provider history.

The default Kick text-message format uses `time_text` for replay. The offset
starts at the beginning of the VOD or clip, even when the requested window
starts later. JSONL includes `time_in_seconds`, `time_text` and the absolute
`timestamp`. Replay debug summaries report HTTP statuses and latency, pages,
raw and emitted records, selected and observed time bounds, and the termination
reason.

## Replay completion and run manifests

Add `--require_complete` to fail the command unless a completed recording's
selected window is exhausted without known record loss. Timeouts, inactivity
timeouts, interrupts, and message limits do not qualify, even when file parity
passes. Reaching exactly `--max_messages` is conservatively treated as limited:
exhaustion has not been observed. Live and unknown recording states are rejected
before writing. A provider-confirmed `empty_window` counts as complete in both
the checkpoint and the manifest when the iterator finishes without known loss.
Lazy output files can remain absent. A provider that reports incomplete history
prevents both completion flags from being set. Completion describes traversal
of the available history. It cannot prove that the provider retained every event.
Twitch pagination stalls and known replay record loss prevent a capture from
qualifying as complete. Twitch retains comments with valid offsets even if
their supplied creation times cannot be parsed. Those comments lack a
`timestamp` and count toward `malformed_timestamp` in the run manifest.

`--run_manifest run.json` writes a JSON report after shutdown with program
version, recording identity/window, success, completion, termination, parity,
current/prior run message counts, and output writer counts and SHA-256 hashes.
`format_names` lists the distinct resolved presets used to render chat during
the current run, including any live-format override selected after discovery.
The list is sorted and can be empty, for example when a quiet capture writes
only JSONL or when a resume adds no records. For a single preset, use that name
for the standalone parity auditor's `--format` argument. The auditor accepts
one preset per invocation, while the manifest lists presets for the run as a
whole. The manifest omits names changed by log sanitization. Keep the original
`--format_file` if the run used custom templates.
`selected_window` retains the requested `start_time` and `end_time` as seconds;
`null` means an unspecified bound. `effective_window` records the bounds passed
to retrieval, including resume overlap, with `time_basis` of `recording` or
`clip`. YouTube clip bounds are converted to recording-relative seconds.
Kick replay windows include provider-side duration clamping. Twitch clips with
a usable source offset use clip-relative bounds. A request wholly before zero
or past a known clip duration reports the nearest endpoint for both bounds
and terminates with `empty_window`. The downloader still requests comments
for a window exactly at the endpoint. Without a usable source offset,
Twitch clips use recording-relative bounds.
YouTube live captures report null effective bounds, even if a replay window was
requested.
`effective_window` is `null` when retrieval setup did not return a chat.
`recording.start_time` describes the recording origin separately from these
relative seek bounds. `failure_stage` is `null` on success or names
the failed phase: `initialization`, `bootstrap`, `capture`, `shutdown`,
`verification`, `completion`, or `manifest`.
For Kick, `recording.start_time` contains the absolute livestream, VOD, or
clip start in UTC Unix-epoch microseconds, or `null` when unavailable.
`elapsed_seconds` measures initialization through capture shutdown using a
monotonic clock; output verification and manifest writing are excluded.
`provider_diagnostics` retains supported bounded YouTube action and
continuation counters, including skipped-action reasons and parsing loss, plus
Kick live transport, public-feed, snapshot, and backfill counters and the latest
WebSocket and REST snapshot timestamps. For Kick VODs and clips it includes
[replay page and record counts](kick-integration-guide.md#replay-audit-diagnostics)
and distinguishes out-of-window skips from malformed records.
It also retains the fixed set of
Twitch live metadata, connection, frame, keepalive, filtering,
deduplication, and emission counters. Twitch diagnostics also retain setup and
reconnect outage durations in milliseconds, an optional-metadata field/cause
counter, and recognized negotiated IRC TLS version and cipher labels. These
labels omit peer addresses and proxy credentials. Counter values must be nonnegative
integers; booleans and unknown counter names are excluded. YouTube's initial
and active request-profile names and chat-view label are also retained from
fixed vocabularies. Automatic
YouTube, Twitch live, and Kick live inspection reports remain in
`provider_inspection` when requested.
YouTube bootstrap counters survive failures before a chat is created. Replay
diagnostics also count records missing source timestamps, ambiguous zero
offsets, and attempted/successful initial live or replay profile recovery. A recovered
HTTP error remains counted even though the run succeeds.
YouTube live captures add a `live_timing` group. It reports the capture start,
first and latest batch receipt times, and the first batch's emitted, pre-start,
and receipt-fallback records. Run totals cover records with source timestamps
before capture start, receipt-time fallbacks, and source-timestamp backsteps,
including backsteps over one second. See
[YouTube live timing](youtube-integration-guide.md#live-streams) for the
field definitions, the rules for empty batches and retries, and the
`--verify_output` cross-check.

`prefetched_after_deadline_count` counts source items fetched but excluded at
an overall or inactivity deadline. After bounded shutdown, the run checks this
count once and shares it with provider inspection, the manifest, and the debug
summary. Later worker activity cannot revise it.

- When `deadline_prefetch_count_complete` is `true`, the count was final or
  there was no deadline summary to read. In the latter case the count defaults
  to zero, including when setup never returned a chat.
- With `false`, treat the count as a lower bound. A worker may still be running.
  A source error, interruption, or early close can also leave accounting
  incomplete even after the worker exits.
- If reading the count raises an exception, the run reports zero as a
  placeholder with `false`. It fails with `termination_reason` set to `error`
  and `failure_stage` set to `shutdown`, preserving any earlier nonempty error
  message.

Both fields are available in the manifest without `--logging debug`.
The manifest contains no chat messages, request headers, cookies, or input URL.
Hashes cover whole files, and writer counts cover the current run. Publication checks
the accepted writes against the bytes it hashes. A failure report leaves the
hash empty for an output whose bytes differ from the accepted writes.
After hashing all outputs, the manifest rechecks each file it will certify.
Both checkpoint and manifest scans reject changes they observe in file
identity, type, link count, length or modification time. Keep the files
unchanged until the command exits. A same-size edit with an unchanged
timestamp or a change after the final check can escape detection.
If a writer never activates, the manifest only includes a hash for a file
verified against a resume checkpoint. If shutdown prevents a checkpoint
save, the manifest still checks any resumed append against the saved prefix.
If checkpoint publication fails after output verification, the failure
report can include hashes of the complete files. Those hashes do not imply
that the checkpoint advanced. If the accepted writes match but the whole
file differs from the verified file, the run withholds the manifest.

The manifest must be a new path distinct from outputs, checkpoint, and
checkpoint lock. Use a new manifest filename on
every resume. Create its parent directory before running. The CLI reports a
missing directory before starting capture. Failure to write
the manifest fails the run.
The report is staged privately, synchronized, and published atomically without
replacing an existing destination. A failed pre-publication write leaves
no final manifest. Publication requires hard-link support on the destination
filesystem; unsupported filesystems fail rather than expose a partial report.
On POSIX, the directory is synchronized after publication. A directory-sync
failure can leave a complete report while still failing the run; Windows has
no portable directory-sync equivalent.
POSIX manifests also use a private staging directory and pinned directory
descriptors to protect the source from replacement by other users with write
access to the destination parent. Windows retains atomic publication in ordinary
owned directories, without this hostile shared-directory namespace protection.
With lazy channel discovery, the run checks the resolved filenames before any
writer opens. A collision with the manifest path stops capture before any chat
is written. Manifest hashes use the same resolved filenames after shutdown.

```bash
chat_downloader "https://kick.com/examplechannel/videos/<uuid>" \
  --output capture.jsonl --output capture.txt \
  --resume capture.checkpoint.json --verify_output \
  --require_complete --run_manifest run.json
```

A message limit or interruption alone does not prevent a checkpoint save.
The run needs a bound checkpoint, clean closure, and a successful parity check
if it attempts one.
Known malformed-record loss is retained in the checkpoint and prevents a later
resume from certifying the archive complete. Start a fresh capture after the
provider or parser issue is resolved. Existing checkpoints without this field
have no recorded loss history; this is not a retroactive integrity audit.

Kick replay emits collection progress at info level at most every five seconds
between pages, then announces chronological output. Metadata fallback
and material end-time/duration disagreements are also explained at info level.

With `--verify_output`, provider inspection and parity both require the run
to have registered the JSONL/TXT pair check. The chat and downloader must
also close without reporting errors, including writer close errors.

- **Provider inspection** runs even after retrieval fails for YouTube captures,
  Twitch live channels (including upcoming streams), and Kick live channels
  (including offline chatrooms). Twitch and Kick replays use parity alone.
  YouTube resume inspection includes checkpoint-verified prior records and
  flags known prior parser loss.
- **Parity** runs if the download is still successful at verification time or
  was interrupted. It also runs after a `BrokenPipeError` during capture, such
  as when a stdout reader closed early. Otherwise `parity_status` stays
  `not_run`. Inspection findings and handled inspection errors do not prevent
  an eligible parity check.

An interrupted run still exits unsuccessfully. A failure reading deadline
accounting can change the termination reason to `error`. So can a parity
failure after the first interrupt arrives during shutdown, before the run
has an error message.

`provider_inspection` appears in the run result, debug summary, and manifest.
No debug log is required. The `status` is `ok` on a clean inspection.
A `review` or `error` result fails the run even when parity passes. A normal
report includes content-free JSONL findings, provider accounting, and both
deadline fields. If inspection raises a handled exception, the report contains
only `status` and `error`.
Use the top-level result or manifest for the deadline fields in that case.

Filtering, deduplication, and deadline prefetch can exclude parsed messages
from output. A gap in frame accounting calls for review and may reflect a
deadline. Empty lazy captures are inspected without creating
files. Run manifests identify the recording through its configured provider's
name, or `null` when provider metadata is unavailable.

Twitch live inspection checks JSONL totals and per-type counts against the
run summary. It compares emissions with saved records after allowing for
deadline prefetch. Incomplete prefetch accounting requires review.

Kick inspection additionally reconciles preloaded/live/backfill emission totals
and per-type output counts. It checks parsed live events against emitted,
duplicate, filtered and pending events, includes synthetic REST snapshots, and
flags known parser drops, truncated reconnect backfill, or incomplete deadline
accounting for review. Use `scripts/inspect_kick_capture.py` with each run's
debug log for replay archives.
