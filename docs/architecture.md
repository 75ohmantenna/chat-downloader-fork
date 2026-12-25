# Architecture

High-level guide to `chat_downloader`'s module layout and layer contracts.
For day-to-day development conventions see [`AGENTS.md`](../AGENTS.md);
for deferred refactor decisions see
[`docs/maintenance-decisions.md`](maintenance-decisions.md).
For behavior-preservation coverage see
[`docs/capability-inventory.md`](capability-inventory.md).

## Layer diagram

```
┌──────────────────────────────────────────────────────────┐
│  cli.py / cli_args.py            (CLI entry point)       │
└─────────────────────────┬────────────────────────────────┘
                          │
┌─────────────────────────▼────────────────────────────────┐
│  chat_downloader.py              (public facade)          │
└─────────────────────────┬────────────────────────────────┘
                          │
┌─────────────────────────▼────────────────────────────────┐
│  runtime/                        (orchestration)          │
│    dispatch · pipeline · sessions · runner               │
│    checkpoints · manifests · verification                │
└──────┬──────────────────┬───────────────────────────┬────┘
       │                  │                           │
┌──────▼──────┐   ┌───────▼──────────────┐   ┌───────▼────┐
│  sites/     │   │  output/             │   │ formatting/│
│  base · ... │   │  ContinuousWriter    │   │ templates  │
│  youtube/   │   │  writers.py          │   │            │
│  twitch/    │   └──────────────────────┘   └────────────┘
│  kick/      │
└──────┬──────┘
       │
┌──────▼──────────────────────────────────────────────────┐
│  utils/                          (leaf; no upward deps)  │
│  models/                         (typed configuration)  │
└─────────────────────────────────────────────────────────┘
```

### Layer rules (enforced by `lint-imports` in `make lint`)

| Contract | Rule |
|----------|------|
| `youtube` ⊥ `twitch` ⊥ `kick` | Independence — no site package imports another |
| `utils` is a leaf | No imports from `sites`, `runtime`, `output`, `formatting`, or `models` |
| `models` isolation | No imports from `runtime`, `output`, `cli`, `cli_args`, or `sites` |
| `mcp_server` is optional | No module imports `mcp_server`. Only the launcher `src/chat_downloader_mcp.py`, which lies outside the package, starts it |
| `mcp_server` uses the facade | No direct imports from `cli`, `output`, or a concrete site package |
| Generic layers stay provider-neutral | `runtime`, `output`, and `formatting` must not import a concrete site package (`sites.youtube`/`twitch`/`kick`). The lone exception is the site registry `runtime.site_dispatch`, which imports the `sites` aggregate to enumerate downloaders. Provider-specific behavior (e.g. live and completed-replay status classification, live-format overrides) lives behind capability methods on `BaseChatDownloader` (`is_live_status`, `is_completed_replay_status`, `resolve_live_format`, `get_checkpoint_key`, `get_console_state`) that sites override. |

### Core interfaces

| Interface | Responsibility |
| --- | --- |
| `ChatDownloader.get_chat_request()` | Stable typed facade for one retrieval request |
| `dispatch_chat()` | Resolve and normalize the URL, acquire the provider, resolve site defaults, and return a configured `Chat` |
| `configure_chat()` | Apply limits, timeouts, formatting, and output writers in lifecycle-safe order |
| `ChatDownloaderSession` | Own one provider's shared HTTP adapter and policy state |
| `_SiteSessionPool` | Own provider reuse, explicit-cookie propagation, replacement, and shutdown |

The stage helpers behind these interfaces are implementation details. Tests may
use narrow internal seams for adapter mechanics, but composition tests cross the
same interfaces as production callers.

## Network lifecycle

| Transport | Open/read path | Retry/reconnect owner | Close path |
|-----------|----------------|-----------------------|------------|
| Base HTTP session | `ChatDownloaderSession` owns the requests adapter, headers, cookies, effective proxy state, and configured connect/read timeouts; YouTube and Twitch use it for provider requests, while Kick uses it for proxy resolution and legacy rejected-key discovery; `runtime/config_guards.py` rejects selected non-loopback proxies at downloader construction when a cookie file is configured (see [proxy checks](python-api-reference.md#downloaderconfig)) | YouTube request modules and Twitch live/replay services classify retryable request/status failures; Kick API retries stay in its dedicated client and services | `BaseChatDownloader.close()`; `_SiteSessionPool` replaces closed cached site sessions rather than reusing them |
| Twitch live IRC | `twitch/irc_transport.py` opens TLS and bounds registration with the configured connect timeout, then uses a one-second minimum receive poll, keepalive probes, a 180-second idle watchdog, and fixed-schema transport counters | `twitch/live_service.py` reconnects with capped backoff and a consecutive-failure budget, reset after useful traffic | Cancellation wakes the active socket; setup failures and generator exit close the connection |
| Kick API HTTP | `kick/http_session.py` builds the transports with the configured proxy policy. `KickApiClient` can use a scoped `session_token` for main-origin bearer authentication and owns separate anonymous sessions for the mobile host and web gateway | Channel lookup, reverse history and replay metadata requests retry transient failures. The initial preload and each refresh run without retries. A preload resource limit stops capture. Clip replay can use validated mobile v1 metadata when web or source-VOD metadata is unavailable, checking known channel and duration evidence. [HTTP error handling](kick-integration-guide.md#http-response-handling) distinguishes setup and replay failures from live recovery and polling | `KickChatDownloader.close()` closes the client sessions and base session exactly once |
| Kick live WebSocket | `kick/public_transport.py` negotiates anonymous chat and channel connections independently; Pusher and Centrifugo readers confirm public feeds, answer heartbeats, and bound acknowledgement waits; Centrifugo renews anonymous connection tokens | `kick/live_service.py` creates a fresh transport after bounded, backed-off consecutive failures, waits for confirmed resubscription, and requests reverse history with a ten-second baseline, bounded clock adjustment and page and record limits; public transports renegotiate descriptors, while the legacy Pusher seam permits one forced key-discovery reconnect before a repeated `pusher:error` becomes terminal | Cooperative deadline cancellation wakes socket and queue readers; owned transports and sessions close on setup failure, reconnect, and exit |

Direct API callers own each returned `Chat` independently of the downloader's
shared provider sessions. A `Chat` context manager closes its source and writers
on early exit without closing the reusable provider session. Downloader closure
alone does not finalize returned chats.

`Chat.close()` requests closure through message-limit and timeout wrappers before
output writers are finalized. When the timeout worker is actively advancing the
provider iterator, its join is intentionally bounded; writer finalization may
finish first, and the worker closes the provider iterator as soon as that active
advance returns or raises. Kick replay signals its pagination cancellation flag
immediately, and Twitch live cancellation shuts down the active IRC socket to
wake its receive without reconnecting. Chat configuration validates formatting
and output paths before starting a timed worker; failed setup closes the
partially configured chat. The message limit sits inside the timed worker, so
the worker cannot read past it. A resume checkpoint keeps that order by
applying the timeouts after it wraps the source with overlap suppression and
its own limit. By default the checkpoint buffers opening zero-offset records
to place them after any negative preroll. Twitch and Kick set
`_REORDER_INITIAL_PREROLL` to false so their first zero-offset message can
reach the limit without pulling another provider record. Both paths still
check for backwards offsets and bound the IDs saved at a timestamp.

After bounded shutdown, the runner calls `RunResult.observe_shutdown` once
before copying provider counters. `TimedGenerator` reports outstanding source
items only for an overall or inactivity deadline. It marks accounting complete
only when the consumer has reached `_finish` and the worker has exited. Errors
or early closure can bypass `_finish`. With incomplete accounting the provider
copy may already include newer emissions.

The run result, provider inspection, manifest, and debug summary use these
observations, including on failed runs. See
[run manifests](cli-usage.md#replay-completion-and-run-manifests) for missing
summaries and observation failures. Provider diagnostics remain available on
the returned `Chat`.

Timed retry waits observe the owning worker's stop event, including zero-delay
retries and manual terminal prompts. Console reads serialize ownership with
cancellable acquisition, preserve decoded and partially entered input between
polls, and restore descriptor state on exit. Finite POSIX input waits use the
same nonblocking deadline-aware reader even outside a timed worker, so partial
terminal input cannot extend a retry delay indefinitely. If a timeout occurs
mid-line, the reader discards the remainder already decoded by Python without
requesting more bytes from the descriptor. On timeout it also attempts to flush
the terminal input queue. Cancellation does not flush the terminal.

Twitch replay checks cancellation around page and fallback
requests and between filtered edges, so a non-yielding page does not bypass stop
delivery. Shared Requests reads observe cancellation and one completion budget
across redirects, with separate decoded-body and wire-byte ceilings. Kick
uses smaller decoded limits for JSON responses. Its native client bounds
encoded input and checks the request deadline between gzip decoding calls.

The first CLI interrupt is deferred across output dispatch and run/checkpoint
accounting so a signal cannot split successful writes from their counters.
It is also deferred across shutdown, checkpoint persistence, and report writing;
the run records interruption immediately while its owners finish releasing.
A privately staged manifest corrects an outcome changed before its post-flush
commit comparison; signals after that point do not revise the report. Only
complete, synchronized reports are published, without replacing an existing
destination.
`Chat` temporarily enables immediate interruption around provider reads; nested
record boundaries share one pending interrupt. Other failures retain priority,
and a second signal can still interrupt protected records or finalization.
After verification is bound, a clean close allows parity even for an
interruption or a capture-phase `BrokenPipeError`. Reported writer or
session close errors prevent verification. Automatic output
verification checks that the files it opens match the writer and checkpoint
identities, and rechecks the paths before reporting parity. Lazy destinations
with no writer or checkpoint identity must be absent, including generated
reservations discarded before a writer activates.

JSONL and text writers flush each record, periodically sync the file descriptor,
and perform a final sync at close. [Append repair](cli-usage.md#append-repair)
can terminate an unfinished text line or complete JSON value. Only an
unterminated JSONL tail is eligible for removal on a decoding error.
When a writer needs initialization, the chat resolves output paths after
metadata expansion. It rejects conflicting formats for the same file and
skips uninitialized duplicates. It retains already initialized writers.
Generated destinations use exclusive creation and fail if the file already
exists. Explicit-path files must be regular, singly linked, and
identity-verifiable. When a lazy file
joins an [output group](../GLOSSARY.md#output-group), the group checks the current
record for every built-in writer, including those already open. After
formatting and serialization, writers recheck all pending destinations and
append tails before applying any repairs or truncations. They retain the
inspected streams for repair and output. Built-in multi-output captures and
checkpointed captures use the locked descriptors for
[record recovery](../GLOSSARY.md#record-recovery). They record file lengths
after activation, immediately before writing. A source error before dispatch
therefore leaves previously accepted records alone.
Checkpoint saves and manifests verify file identities before hashing.
Checkpoint loading and saving recheck each output path after hashing the
entire group, including paths expected to be absent. Manifests recheck only
the files they certify. Each scan compares the final directory entry with
the opened file's identity, link count, length and modification time. This
catches a path replaced while another file was being read. Modification
times apply only within a scan. The checkpoint stores whole-file hashes.
Input inspection and parity reads cap physical record content at 16 MiB,
excluding LF/CRLF. JSONL append repair applies the same cap to unterminated
tails before decoding or changing bytes; these are read limits, not a general
serialized-output record-size guarantee.

Append initialization creates missing files exclusively without a truncating
open. This is not a general concurrent-append guarantee: tail repair and record
writes still require exclusive ownership of each output file. Checkpointed runs
retain their checkpoint-name lock through manifest artifact hashing and atomic
no-overwrite report publication, then release it even when publication fails.

Kick VOD and clip replay traverses reverse cursors and buffers the selected
history in a temporary spool before chronological output. Startup and reconnect
backfill also traverse reverse cursors, with bounded in-memory collection;
capped forward responses cannot establish interval coverage. Progress reporting
exposes collection before emission, and skip
reasons distinguish replay boundaries from malformed records. Optional replay
completion enforcement remains independent of file parity; known record loss
persists across shutdown checkpoints.

### Bounded retrieval

`utils/retrieval_policy.py` lets one process put ceilings on a whole retrieval.
It is an internal seam. The CLI and the Python API never install a policy, and
every hook is then inactive. The policy applies to the whole process, because
Kick reads from threads that do not inherit context variables.

With a policy installed:

- HTTP responses, Twitch IRC bytes and all bytes from Kick WebSockets, including
  the upgrade handshake, count towards one byte ceiling. They count as soon as
  they are read, so a request that fails or times out counts as well. A response
  counts at the larger of its received and its decoded size. For YouTube and
  Twitch it counts from its first byte on, with headers and chunk framing, even
  if it is refused or nothing reads its body. For Kick only the body counts,
  because libcurl takes the headers and the framing off first. One response also
  has a ceiling of its own, and so has the answer to a WebSocket upgrade.
  History records, YouTube actions, IRC lines and realtime frames count towards
  one record ceiling, before filtering and deduplication. Passing a ceiling
  calls the owner's stop function and unwinds the provider like a cancelled
  wait.
- Three parts of the report are final from the owner's stop or a ceiling on:
  whether a live source is observed, whether input is outstanding, and whether
  input was lost. The record and byte counts can still grow during cleanup.
  Provider threads learn of a stop at different times, and nothing that they
  still drop changes the report. Input that was outstanding at that moment stays
  outstanding, and later arrivals do not change the report.
- An owner whose own time is over can notice that a little late. The policy
  therefore calls the owner before each change that a provider reports, and
  before Twitch or Kick changes one of its own live counters. A live sample then
  keeps the state that it had at its end, whatever the provider does until the
  owner's next check.
- A resource limit of Kick, such as the size of one message or one response, is
  a ceiling too, whatever the HTTP status of the response. Without a policy it
  is an error that retrieval can handle, for example with other clip metadata or
  by skipping a state poll.
- Kick replay pages and Twitch replay cursors stay in memory.
- No session keeps or sends cookies, and no response keeps the ones it brought,
  not even one that comes with a failed transfer. The list that libcurl fills by
  itself is emptied after each request. YouTube skips its two preference
  cookies, and Kick uses only curl-cffi, without a fallback client.
- `live_only` keeps Kick history, setup snapshots and pins from before the
  confirmed subscription out of the output. They still update recovery state,
  and diagnostics count them as filtered. Chat recovered after a reconnect must
  be newer than the second in which the first live message was sent.
- Providers report when they start and stop receiving a live source, whether
  accepted input still waits for delivery, and when input was lost. For Kick,
  the live source starts with the acknowledgement on the socket that subscribed
  to the chat. For Twitch, it starts after the last line of the read that
  confirmed the join, and for YouTube after the first response that names a
  continuation. Input is outstanding from its first byte on, so an unfinished
  IRC line or WebSocket message counts as well. A WebSocket frame that the
  client library refuses counts like an unfinished message. For YouTube, a
  request that is under way already counts. A Kick state poll counts once it is
  known to bring a change.
- A source that ends reports so before it releases its input. A Twitch source
  also ends when the server removes the client from the channel. A Kick source
  ends when the poll of the channel finds another category, because its
  connection lacks the new category feeds and must be replaced. What tells the
  provider of the end, such as a WebSocket close frame or an expired idle
  deadline, is outstanding input too. An owner that reads the state at any
  moment therefore never finds a source both observed and caught up after its
  provider has learned of the end.
- The policy also says whether what the owner receives now belongs to a
  confirmed live source. A new connection, or the next stream of a channel, can
  deliver messages before it is confirmed. What arrived before a loss still
  belongs to the old source. Kick's reader threads can report a loss while such
  messages wait for the owner, and YouTube reports the end of a chat before the
  event that says so. Both report the loss again after the last message.
- Malformed input is lost, including an IRC line that is not valid UTF-8 and a
  WebSocket frame that the client library refuses. So are publications left
  behind by a reconnect, a message or close frame that the lost connection cut
  off, input whose processing failed, and with `live_only` a later Kick snapshot
  that nobody read, because the next connection takes its first ones as setup
  state.

`sites/public_access.py` describes which public URLs such a caller may use.
Each provider declares its routes in its own `public_access.py`, and also for
which routes it refuses a replay window. It declares which statuses belong to
live chat and which to a recording. Only a recording has message offsets that
mean something, and only then does a provider limit a clip to its own chat.
`runtime.site_dispatch.public_access_policies()` collects them, so callers need
no import of a concrete provider.

### MCP server

`chat_downloader_mcp` serves read-only tools to a local MCP client over standard
input and output. It needs Linux and the `[mcp]` extra.

```
MCP client <-> server process <-> one child process per call <-> provider or archive
               tools · wire       worker · retrieval · archive_scan
```

- The launcher `src/chat_downloader_mcp.py` uses only the standard library. It
  cleans the environment, keeps private copies of the three standard streams and
  points the originals at the null device. Only then does it import the package,
  so nothing that a dependency prints can reach the client.
- The server process checks arguments, runs the MCP SDK and shapes results. It
  never contacts a provider or reads an archive itself.
- Each call runs in a child process of its own with a limit on its address space.
  The child installs the retrieval policy above and calls
  `ChatDownloader.get_chat_request()`, or scans one archive. It sends its result
  as one JSON line and closes the chat before the downloader, also if the server
  is gone and cannot take the result. If the call ended while the child started,
  the child contacts no provider.
- The server ends a call by closing the child's standard input, and kills a child
  that does not finish its cleanup in time. A call therefore ends at its deadline
  even if a provider blocks. A slot is free again only after the child has been
  reaped.
- The server opens the operator's archives once, at its start. A child inherits
  the open descriptor and never sees a path.
- `limits.py` holds every limit.

---

## Package inventory

The inventory contract checks the immediate Python modules in each package
listed below, excluding `__init__.py`. The provider tables also describe
parsing subpackages. The Kick table lists individual parsers.

### Top-level

| Module | Purpose |
|--------|---------|
| `__main__.py` | `python -m chat_downloader` entry-point shim |
| `chat_downloader.py` | Thin public facade; delegates dispatch and session ownership, and exposes `run()` |
| `cli.py` | Argument parsing entry point (`main()`), signal handler, arg-parser builder |
| `cli_args.py` | Parser-construction machinery: `_ParamRegistrar`, all `_add_*_args` helpers, `splitter`/`parse_header`/`str2bool` converters |
| `debugging.py` | Logging setup (colorlog/plain handler), testing modes, color detection |
| `redaction.py` | Recursive secret and authentication-header redaction (`sanitize_for_log`, `REDACTED`), opt-in debug-sample preflight and capture (`preflight_debug_samples`, `capture_debug_sample`), and per-run, per-label attempt quotas (`BoundedSampleCapture`) |
| `errors.py` | Public exception hierarchy |
| `metadata.py` | `__version__`, `__program__`, `__summary__` |
| `request_profiles.py` | Canonical named HTTP request-profile presets used by validation and session setup |
| `debug_sample_utils.py` | Debug-sample naming and fixture-hint helpers |
| `_shared_defaults.py` | Leaf constant (`DEFAULT_MAX_SEEN_MESSAGE_IDS`) shared by runtime and site layers |
| `_timeout_defaults.py` | Leaf HTTP-timeout constants (`DEFAULT_CONNECT_TIMEOUT`, `DEFAULT_READ_TIMEOUT`) shared by models and session helpers |

### `models/`

| Module | Purpose |
|--------|---------|
| `_base.py` | Shared defaults, CLI metadata, and dataclass field helpers (`get_field_default`) |
| `_config.py` | `DownloaderConfig` (init-time settings) |
| `_request.py` | `ChatRequest` (per-request options) |
| `_runconfig.py` | `RunConfig`, `coerce_chat_request` |
| `_site_default.py` | `SiteDefault` marker for site-specific defaults |
| `__init__.py` | Single public surface for `from chat_downloader.models import …` |

### `runtime/`

| Module | Purpose |
|--------|---------|
| `capture_checkpoint.py` | Exclusive shutdown checkpoints, request and output matching, replay overlap suppression, accepted-record consumption, and formatted deduplication state |
| `capture_evidence.py` | Checked file reads, accepted bytes and checkpoint prefixes for parity, checkpoint signatures, and whole-file manifest hashes |
| `capture_manifest.py` | Exclusive JSON run manifests and replay completeness policy |
| `capture_replay_order.py` | Shared replay offset validation and ordering of opening zero-offset notices after negative preroll messages for checkpoints |
| `capture_verification.py` | Output pair selection, provider inspection, and post-shutdown parity using the resolved production formatter |
| `cli_bridge.py` | Categorize `run()` kwargs into init / chat / run param groups |
| `site_dispatch.py` | `dispatch_chat`: HTTPS normalization (including protocol-relative inputs), output-extension preflight, site resolution, defaults, provider invocation, and configured-chat assembly |
| `chat_pipeline.py` | `configure_chat`: close-propagating limits, timeouts, formatting, and output configuration |
| `config_guards.py` | Explicit/environment proxy and cookie-authentication safety validation |
| `runner.py` | Top-level run loop, optional bounded console state compaction, structured `RunResult`, shared shutdown provider/deadline observations for every report, testing-mode selection, and cleanup |
| `session_lifecycle.py` | `_SiteSessionPool`: site-instance cache, shared explicit cookies, replacement, and shutdown |

### `output/`

| Module | Purpose |
|--------|---------|
| `_append_tail.py` | Bounded append inspection, encoding and newline checks, and descriptor-pinned repairs |
| `_artifact_hash.py` | Streaming byte evidence for accepted writes and previously verified checkpoint prefixes |
| `_secure_file.py` | Non-destructive regular-file acquisition, pinned directory/file identity checks, exclusive private capture creation, and locked file length recovery |
| `capture_parity.py` | Internal provider-neutral streaming audit state machine for JSONL/TXT formatting, deduplication, physical-newline, input-identity, and content-safety parity checks |
| `continuous_write.py` | `ContinuousWriter` factory, writer type exports, `validate_output_extension`, and locked prefix recovery across the output group |
| `targets.py` | `ChatOutputWriter` protocol and private target collection for alias selection, generated names, filename observation, and first-record preparation across the output group |
| `writers.py` | `ContinuousFileWriter`, `JsonLinesContinuousWriter`, `TextContinuousWriter`, the `_WRITER_CLASSES` dispatch table, and collective file validation and activation |

### `formatting/`

| Module | Purpose |
|--------|---------|
| `format.py` | `ItemFormatter` handles safe template resolution, matching list-parent inheritance with cycle detection, time/JSON formatting, singular/conditional fragments and output sanitization. `create_capture_renderer` caches resolved presets for one capture. |
| `summaries.py` | Pure count, viewer, ban, poll, bounded leaderboard, goal, and prediction field rendering, composed through `ItemFormatter` without changing structured payloads |
| `custom_formats.json` | Built-in default, provider-specific, live, and time-display format definitions |

### `utils/`

| Module | Purpose |
|--------|---------|
| `_bounded_records.py` | Shared 16 MiB physical-record limit and bounded binary-line reads for append repair, capture inspection, and parity auditing |
| `_source_close.py` | Optional iterator-source cleanup with a reentry guard and retry after `KeyboardInterrupt` for `Chat`, message limits, and replay checkpoints |
| `atomic_files.py` | Private same-directory staging, file synchronization, exclusive hard-link publication, and POSIX directory synchronization for complete JSON artifacts |
| `capture_reader.py` | Strict UTF-8 JSONL object reading from a path or from one bounded line, bounded unambiguous literal run-summary decoding, and nonblocking regular-file ownership shared by provider inspectors |
| `color_utils.py` | ARGB/RGBA color conversion |
| `console_utils.py` | Cross-platform safe console output and pause handling |
| `conversion_utils.py` | Scalar conversion, retry-attempt, and back-off helpers |
| `dict_utils.py` | Nested dictionary lookup, mutation, first-item helpers, and built-in container snapshots preserving opaque adapter values |
| `filename_utils.py` | Output-template placeholder validation, alias-aware path identity, and sanitization of individual metadata values |
| `interrupts.py` | Cooperative CLI interrupt deferral across record persistence and accounting, with immediately interruptible provider reads |
| `json_types.py` | JSON aliases plus typed accessors (`get_str`, `get_int`, `get_float`, `get_bool`, `get_dict`, `get_list`, `dig`) and the diagnostics counter `add_count` |
| `json_utils.py` | JSON parsing and nested update helpers |
| `retrieval_policy.py` | Optional process-wide input ceilings and live observations for one bounded retrieval; inactive in the CLI and the API |
| `retry_utils.py` | Immutable retry policy model |
| `string_utils.py` | Regex, wrapping, prefix/suffix, and name-normalization helpers |
| `time_utils.py` | Timestamp, duration, timezone, and ISO-8601 conversion |
| `timed_generator.py` | Close-propagating timeout and inactivity wrapper with cancellable provider polling waits |
| `timed_input.py` | Interruptible console input with timeout support |

### `sites/` (shared)

| Module | Purpose |
|--------|---------|
| `base.py` | `BaseChatDownloader` shared base class: URL matching, session setup, cookie handling, and provider selection of replay checkpoint keys and console state |
| `common.py` | Stateless mapped-key discovery for site remapping tables |
| `session.py` | `ChatDownloaderSession`: cohesive HTTP adapter, timeout, proxy, header/profile, cookie, and close ownership |
| `cookie_file.py` | UTF-8 Netscape cookie-file parsing with fixed errors for malformed content |
| `http_policy.py` | Provider-neutral Requests adapters and response consumption with decoded-body byte limits, completion deadlines, and cooperative read cancellation |
| `http_content.py` | Bounded decompression with gzip and deflate completion checks |
| `http_framing.py` | HTTP/1.x status, header, chunk and trailer checks, plus header and text validation shared with Kick's native HTTP transport |
| `http_deadline.py` | Shared monotonic request budgets, budgeted socket waits, bounded wire consumption, and cooperative socket-read ownership |
| `http_tls.py` | Budget-aware receive boundary beneath HTTPS-proxy nested TLS |
| `http_socks.py` | Budget-aware SOCKS connection negotiation without process-global socket changes |
| `http_waits.py` | Cooperative retry delays and bounded pooled-connection acquisition that preserve configured retry and pool policies |
| `proxy.py` | Shared proxy validation, resolution, and TLS tunneling for HTTP and live transports |
| `retry.py` | Shared retry and debug-only bounded reconnect back-off orchestration |
| `filters.py` | Canonical message-type/group validation, wildcard selection, and per-message time filtering |
| `public_access.py` | Public URL routes, canonical URLs, and live and replay statuses that providers declare for bounded callers |
| `_capture_records.py` | Single-pass [capture inspection](../GLOSSARY.md#capture-inspection) for Kick and Twitch, including exact ID membership, source time bounds and backsteps, emote ranges, record counts, and findings by physical line |
| `_manifest_fields.py` | Provider schemas that validate content-free counters and labels for run manifests |
| `models.py` | `Chat` (result model: metadata, iteration, close facade), `Image`; compatibility re-export of `models.SiteDefault`. Output and deduplication are delegated to `_ChatOutputDispatcher` |
| `output_dispatch.py` | `configure_outputs` and `_ChatOutputDispatcher` own lazy output configuration, shared rendering and deduplication, record dispatch, artifact observations, accepted-write evidence, recovery policy, and shutdown |
| `remap.py` | `Remapper`: field-rename and transform machinery |
| `_message_dedup.py` | Paid/ticker semantic deduplication for formatted sinks, plus bounded fingerprint-only latest-state compaction used exclusively by stdout |
| `_live_iterator.py` | Twitch and Kick live iteration, stop notification to the current transport, and idle source cleanup |
| `_seen_cache.py` | Bounded FIFO deduplication in `_SeenMessageCache`. Its `is_duplicate_live_id` method registers only nonempty string IDs during Twitch and Kick live delivery |

### `sites/youtube/`

#### `constants_*.py`

| Module | Purpose |
|--------|---------|
| `constants_actions_messages_core.py` | Core action-dict path keys for extracting message items |
| `constants_message.py` | Large remapping table for normalizing YouTube chat message fields |
| `constants_patterns.py` | URL patterns, API endpoint strings, and miscellaneous regex |

#### `client_*.py`

| Module | Purpose |
|--------|---------|
| `client_auth.py` | SAPISIDHASH authentication header generation |
| `client_context.py` | InnerTube context and profile settings, full request headers and the cookie-derived pair refreshed before each chat poll |
| `client_challenges.py` | Shared YouTube challenge vocabulary and response evidence for initial, bootstrap, browse, and chat requests |
| `bootstrap_diagnostics.py` | Bootstrap attempt counts and capture diagnostic updates |
| `client_requests_bootstrap.py` | Direct mobile and fallback InnerTube bootstrap requests (initial video data) |
| `client_requests_continuation.py` | HTTP continuation polling: request dispatch, retry, error surfacing |
| `client_requests_errors.py` | HTTP/JSON error classification and continuation retry helpers using shared challenge detection |
| `client_requests_initial.py` | Initial-page HTTP fetch and HTML/JSON extraction |

#### Continuation loop

| Module | Purpose |
|--------|---------|
| `chat_streams.py` | `YouTubeChatStreamsMixin`; entry points for video and clip chat |
| `continuation.py` | The cohesive continuation request loop: `_ContinuationLoop` owns setup (`_build_context`), response handling (`_handle_continuation_response`), and iteration (`run`); delegates action pages to `message_pipeline.py`. `chat_streams.py` constructs the loop directly |
| `continuation_helpers.py` | Downloader-independent state, timing, request-body, poll-delay, URL, and filter helpers; includes wall-clock observation and in-place message enrichment |
| `continuations.py` | Continuation token-key definitions and response parser (`parse_continuation_response`, `summarize_continuation_payload`, `ContinuationParseResult`), and the unfamiliar-key scan (`find_unknown_continuations`) |
| `delivery_recovery.py` | Bounded replay-page identity, per-video bootstrap overlap, and accumulated child diagnostics for YouTube recovery |

#### Other YouTube modules

| Module | Purpose |
|--------|---------|
| `_protocols.py` | YouTube-specific Protocol definitions |
| `capture_inspection.py` | Content-free automatic/offline YouTube record inspection, mobile timing observations, and single-run manifest reconciliation |
| `chat_users_retrieval.py`, `chat_users_router.py` | User/channel route resolution and live-video chat discovery |
| `discovery.py` | `YouTubeDiscoveryMixin` for channel discovery, tab selection, video parsing and test URL generation |
| `discovery_playlists.py` | Playlist URL validation, list selection and item parsing |
| `extractor.py` | YouTube site extractor class wiring mixins together |
| `helpers.py` | YouTube navigation helpers and the shared browse iterator, including request setup, first-page delivery and bounded pagination |
| `live_timing.py` | Live record timing: per-batch receipt fallback, capture-relative offsets, the bounded, content-free `live_timing` diagnostics group with its channel merge, and the source-timing counter shared with `capture_inspection.py` |
| `message_pipeline.py` | Action parsing/filtering and page emission, including aggregate poll diagnostics; delegates live timing to `live_timing.py`; no downloader or request dependency |
| `paid_events.py` | Bounded per-run enrichment of sparse paid tickers before filtering |
| `parsing/` | Action routing and message content parsers |
| `playability.py` | YouTube playability status classification |
| `public_access.py` | YouTube routes and statuses for bounded public retrieval |
| `video_initialization.py`, `video_metadata.py`, `video_status.py`, `video_status_helpers.py`, `video_status_models.py` | Video bootstrap metadata and status models |

### `sites/twitch/`

| Module | Purpose |
|--------|---------|
| `_protocols.py` | Twitch transport and downloader structural interfaces |
| `constants.py` | URL/IRC constants, Client-ID, persisted operation names and hashes, and message group/remapping tables |
| `discovery.py` | Twitch discovery queries and remapping with one private edge-pagination iterator owning quotas and cursor progress |
| `extractor.py` | Twitch site extractor class |
| `graphql_client.py` | Single GraphQL requests, persisted batches, full-document fallbacks and error handling |
| `badge_client.py` | Badge retrieval, operation fallback, and normalization |
| `capture_inspection.py` | Content-free Twitch record validation and IRC ledger inspection using the shared strict reader; shared by automatic output verification and the offline CLI |
| `irc_diagnostics.py` | Fixed-schema startup GraphQL optional-metadata-degradation and live IRC counters, control-traffic classification, and bounded event/text-shape clean-run capture |
| `irc_framing.py` | Per-connection byte bounds and CRLF framing before UTF-8 decoding |
| `irc_transport.py` | Low-level IRC socket connection and message stream |
| `live_service.py` | Live IRC chat orchestration |
| `parsing/` | Live IRC and replay message parsing, including IRC tags, badges and emotes |
| `public_access.py` | Twitch routes and statuses for bounded public retrieval |
| `remappings.py` | Twitch field remapping tables |
| `replay_service.py`, `_replay_vod_loop.py`, `replay_transport.py` | VOD/clip replay pagination and transport |
| `types.py` | Typed Twitch support containers |
| `url_generation.py` | Twitch URL builders |
| `validation_keys.py` | Known IRC and replay comment keys and checks for unexpected fields in raw replay edges |

### `sites/kick/`

| Module | Purpose |
|--------|---------|
| `extractor.py` | `KickChatDownloader` — URL matching, public API entry point |
| `capture_inspection.py` | Content-free Kick record validation and live/replay ledger reconciliation using the shared strict reader; shared by automatic live verification and the offline CLI |
| `live_counters.py` | Live summary counter order, legacy defaults and manifest counters for live and replay |
| `live_service.py` | Live chat orchestration: channel metadata, preloaded history and pin state, message streaming with deduplication, reconnect backfill with bounded clock adjustment, bounded diagnostics, and rejected-key recovery |
| `live_recovery.py` | Primary chat progress, provider clock estimates, and bounded startup and reconnect history windows |
| `deleted_message_cache.py` | Bounded FIFO original-text and author-name cache for live deletion notices |
| `replay_window.py` | Kick replay bounds, record parsing, and skip-diagnostic updates; reverse cursors are constructed in `history.py` |
| `replay_service.py` | VOD metadata, reverse history spooling, replay-relative timestamps, filtering, and completion diagnostics |
| `resource_limits.py` | Finite wire/batch/replay budgets, bounded JSON encoding, incremental page hashing, and individual spool record readback |
| `http_response.py` | Decoded HTTP body caps across Requests, cloudscraper and curl-cffi, plus bounded native input, gzip verification and deferred cookie updates |
| `vod_metadata.py` | Legacy video lookup and validated, origin-isolated current website metadata fallback |
| `clip_service.py` | Web/mobile clip metadata validation, clip-relative bounds, and source-VOD or absolute-time replay assembly |
| `history.py` | Bounded startup and reconnect history with ID deduplication, plus reverse cursor construction, page validation and retries shared with replay |
| `request_retry.py` | Shared transient-request retry policy for Kick services |
| `api_client.py` | Downloader-owned, origin-scoped sessions and unified status/challenge/JSON policy for Kick channel, history, VOD, and web/mobile clip endpoints |
| `anonymous_client.py` | Session ownership, redirect refusal, content-free request logging and response policy for the login-free snapshot and negotiation clients |
| `http_session.py` | Dedicated curl-cffi/cloudscraper/requests session construction and narrow transport Protocol |
| `pusher_discovery.py` | Default-first Pusher application-key selection, rejected-key refresh, cache ownership, and WebSocket URL construction |
| `websocket_transport.py` | Structural live-feed lifecycle, shared secure socket IO, and legacy Pusher framing; injectable for testing |
| `realtime_connection.py` | Origin-isolated anonymous website negotiation and connection token ownership |
| `centrifugo_transport.py` | Centrifugo acknowledgements, publications, heartbeat deadlines, and anonymous token renewal |
| `public_transport.py` | Independent chat/channel connections with complete protocol construction, cancellation-aware setup, bounded event multiplexing, public feed confirmations, and REST polling |
| `negotiated_pusher_transport.py` | Pusher connection that must confirm every public subscription before a deadline |
| `public_access.py` | Kick routes and statuses for bounded public retrieval |
| `public_state.py` | Anonymous channel and viewer snapshots plus category drop feed discovery |
| `live_iterator.py` | Kick setup cancellation and cleanup on top of the shared live iterator |
| `constants.py` | URL patterns, Pusher config, event names, message types, emote patterns, Cloudflare markers |
| `errors.py` | Terminal, transient, and validated history-fallback error classifications |
| `parsing/events.py` | Public event dispatch to typed parsers |
| `parsing/public_events.py` | Complete public lifecycle payload preservation and compact gifted-subscription chunks |
| `parsing/common_fields.py` | Shared id checks, base records, timestamps, authors, and badges for Kick events |
| `parsing/messages.py` | Chat message normalization (text messages) |
| `parsing/emotes.py` | Inline emote marker parsing and structured metadata |
| `parsing/subscriptions.py` | Subscription and gifted-subscription event normalization |
| `parsing/moderation.py` | Ban, unban, message-delete, and chat-clear event normalization |
| `parsing/pins.py` | Pinned-message created/deleted event normalization |
| `parsing/polls.py` | Poll-update and poll-deleted state normalization |
| `parsing/hosts.py` | Stream-host event normalization |

### `mcp_server/`

| Module | Purpose |
|--------|---------|
| `cli.py` | Command line, SDK check and install help |
| `server.py` | Connects the tools to the MCP SDK, and ends children and session on every shutdown |
| `wire.py` | Checks every protocol line in both directions: size, pending requests, fixed error texts |
| `catalog.py` | Names, descriptions and schemas of the tools |
| `inputs.py` | Strict argument models |
| `outputs.py` | Output models |
| `tools.py` | Turns checked arguments into one child call and its result into tool output |
| `results.py` | Shapes a result until it fits one protocol frame |
| `supervisor.py` | Slots, child processes, deadlines, cancellation and cleanup |
| `worker.py` | Entry point of a child process, which runs one call |
| `retrieval.py` | Runs one URL request through the facade under a retrieval policy |
| `collector.py` | Bounded result of one call, frozen at the first cause to stop |
| `query.py` | Normalizes, matches and projects chat records for providers and archives |
| `stats.py` | Message types, participation and activity in bounded memory |
| `archive_files.py` | Checks and pins the archives that the operator selected |
| `archive_scan.py` | Streams one pinned archive |
| `cursors.py` | Signed positions for continuing an archive scan |
| `errors.py` | Tool failures with fixed texts |
| `diagnostics.py` | Fixed event texts on stderr, and silence for everything else |
| `limits.py` | Every limit of the server |

---

## Guardrails

| Guardrail | Where |
|-----------|-------|
| Spelling | `pyproject.toml [tool.codespell]`; `make spell` checks every tracked file and filename, with exact raw-fixture lines recorded in `.codespell-ignore-lines` |
| Import-layering contracts | `pyproject.toml [tool.importlinter]`; enforced by `uv run lint-imports` (wired into `make lint`). Includes site independence, the `utils`/`models` leaf rules, and the provider-neutral contract keeping `runtime`/`output`/`formatting` free of concrete site packages |
| Public-API snapshot | `tests/test_public_api_unit.py` — frozen `__all__` sets for `chat_downloader`, `chat_downloader.models`, `chat_downloader.errors`, and `chat_downloader.sites`; any intentional surface change must update the snapshot in the same commit |
| Module-size gate | `tests/test_module_size_unit.py` — 400-line ceiling on all source modules (allowlist for intentional data tables and cohesive modules); fails on future bloat |
| McCabe complexity | `ruff C9` rule, gate = 10; intrinsically branchy transport loops carry `# noqa: C901` with rationale |
| 100% line coverage | `pyproject.toml [tool.coverage.report]`; enforced by `make coverage` / `make ci` |
| Any-density ratchet | `tests/test_any_density_unit.py` counts references to the imported `Any` type, including quoted type expressions. Modules without an explicit baseline have a cap of one. Keep each cap at its current value or lower it as typing debt is paid down. |

Current targets: [`docs/maintenance-backlog.md`](maintenance-backlog.md).
Durable rationale: [`docs/maintenance-decisions.md`](maintenance-decisions.md).
