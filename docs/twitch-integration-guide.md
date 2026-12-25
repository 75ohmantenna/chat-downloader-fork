# Twitch Integration Guide

This guide explains how the Twitch integration works in
`chat-downloader-fork`. It is intended for maintainers debugging the live IRC
path or the GraphQL-backed replay path.

The Twitch stack is split across two transport families:

- IRC for live chat.
- GraphQL-backed APIs for metadata, replay comments, clips, and badges.

## What It Covers

The Twitch implementation is responsible for:

- matching Twitch live, VOD, and clip URLs
- retrieving stream or video metadata
- connecting to live IRC chat
- reading replay comments for VODs and clips
- parsing Twitch-specific message, badge, emote, reply, and system-event data

Primary entry point:

- `src/chat_downloader/sites/twitch/extractor.py`

The public chat methods are `get_chat_by_stream_id`, `get_chat_by_vod_id` and
`get_chat_by_clip_id`. URL matching routes live stream, VOD, and clip URLs to
them through `BaseChatDownloader.matches()`. `generate_urls` is also public, but
it only [generates test URLs](#test-url-generation) and takes no part in routing.

Main implementation areas:

- `src/chat_downloader/sites/twitch/`
- `src/chat_downloader/sites/twitch/parsing/`

## End-to-End Flow

The Twitch flow depends on the target type.

### Live streams

Channel URLs reject `start_time` and `end_time` before metadata or IRC access,
including when the channel is offline or broadcasting a rerun. Live IRC cannot
seek. Use `timeout` to bound capture duration, or a VOD or clip URL for replay
offsets. The CLI exposes these as `--start_time`, `--end_time`, and `--timeout`.

1. Resolve the channel from the URL.
2. Query Twitch GraphQL for stream metadata and status.
3. Refresh channel and global badge definitions.
4. Open an IRC connection to Twitch chat.
5. Join the channel and stream parsed IRC messages.
6. Suppress repeated message IDs, then apply the message filters before yielding.

### VODs and clips

1. Resolve the VOD or clip ID from the URL.
2. Query Twitch GraphQL for metadata.
3. Refresh channel and global badge definitions. VODs skip both requests if
   the video owner has no login, even when an owner ID is available.
4. Resolve the replay bounds. A known clip start, including zero, makes the
   bounds clip-relative. Without a source offset, they apply to the VOD.
   See [clip handling](#clip-handling).
5. Request comment pages for the selected window, parse the nodes and apply
   time-range and message-type filters. A disjoint clip window needs no pages.

Replay preserves the order of the comment edges returned by Twitch. Comments
with the same offset and timestamp can arrive in a different order on a later
request. Compare message IDs when checking repeat captures.

Replay retries request and JSON decoding failures, service errors on required
GraphQL fields, and malformed pages. Even the first response must include a
video with a comments object and an `edges` list. The primary query also
requires a boolean `hasNextPage` when the request includes a cursor or the
list is nonempty. For an empty page requested without a cursor, a missing
or nonboolean flag acts like `false`.

The primary query repeats the same request for an empty page with
`hasNextPage=true`. Three consecutive such pages mark pagination as stalled.
For a nonempty page that signals more results, the downloader uses the
last nonempty string cursor among the edges. If none exists or that cursor
was already used, it withholds the page and marks the replay incomplete.
Terminal pages need no new cursor.

Within a page, the downloader skips malformed entries and increments
`parse_error` for each one. These include non-object edges, missing or empty
nodes, unexpected edge or node type names, malformed message containers or
fragment text, and missing or invalid replay offsets. These losses affect
`--require_complete` and run manifests. They do not trigger a page retry
or prevent processing of later valid entries. Extra fields alone do not
count as record loss.

Malformed emote enrichment retains usable message text. A selected comment
with a valid replay offset and an unusable `createdAt` still includes the text
and relative time. Its missing `timestamp` increments `malformed_timestamp`
and prevents strict completion. An omitted `createdAt` is optional. The
manifest retains this count and the `parse_error` count for skipped comments
when present.

Livestream, video, and clip discovery count returned edges rather than requested
page sizes, so short pages do not consume unused limit slots. Continuing pages
without a new usable cursor, including empty pages and historical cursor cycles,
raise `ParsingError` before that page is emitted. Terminal pages and satisfied
finite limits do not require an unused continuation.

### Test URL generation

`generate_urls(livestream_limit, vod_limit, clip_limit)` requests the top
livestreams. For each named broadcaster it yields the channel URL, then that
channel's VOD URLs, then its clip URLs.

The VOD and clip limits are targets for the whole run, not limits per channel.
For a positive `livestream_limit`, each target is divided by that limit and
rounded up. Limits of 2, 3 and 4 request two VODs and two clips from each of the
two channels, so the run can yield four VODs. A page with more items than
requested can also exceed a target.

The divisor is the requested number of livestreams, even if Twitch returns
fewer. A channel with too few items does not raise the limit for the others, so
the total can also fall short. A zero VOD or clip limit skips those requests. A
zero `livestream_limit` sends no requests and yields no URLs, whatever the other
limits are.

A VOD whose ID is missing, null or empty yields no URL. It still counts as one of
the VODs requested for that channel, and no replacement is requested.
`get_user_videos` in `discovery.py` still returns the record and keeps a null ID
as `None`.

## Module Guide

### Site entry and orchestration

- `extractor.py`: `TwitchChatDownloader` and public site methods
- `live_service.py`: live chat orchestration
- `replay_service.py`: VOD and clip orchestration

### Transport and API access

- `irc_transport.py`: low-level Twitch IRC socket lifecycle
- `graphql_client.py`: single GraphQL requests, persisted batches,
  full-document fallbacks and error mapping
- `badge_client.py`: channel/global badge retrieval, operation fallback, and
  response normalization
- `replay_transport.py`: replay comment retrieval
- `discovery.py` and `url_generation.py`: discovery helpers and generated URLs

### Parsing and shared Twitch data

- `parsing/messages.py`: high-level IRC and replay parsing orchestration
  (entry points `_parse_item` / `_parse_irc_item`)
- `parsing/message_emotes.py`: emote regex, image-list generation, and
  text-with-emotes assembly
- `parsing/message_irc_resolve.py`: IRC action type, message type, room-state,
  shared-chat, ban/clearchat, and follower/slow-mode resolution
- `parsing/tag_decoding.py`: IRC tag decoding and boolean parsing
- `parsing/badges.py`: badge parsing and icon shaping helpers
- `remappings.py`: remapping dictionary builders
- `validation_keys.py`: known-key sets and raw replay-shape debug validation
- `types.py`: badge cache and copied lookup snapshots treated as read-only
- `constants.py`: persisted operation keys, names and hashes, message groups,
  IRC constants and known-key builders

Each live IRC or replay message receives its own emote image dictionaries.
The parsers reuse cached image metadata for each emote ID.

## Live Capture Details

IRC ACTION messages remove both framing delimiters before emote lookup and
structured output. A missing closing delimiter is accepted; unrelated message
control characters remain in JSONL and are handled by text formatting.

### Metadata first

The live path looks up the channel through GraphQL. Live streams and reruns
receive `Chat.status = "live"`. An offline channel receives `"upcoming"`.

For an offline channel the downloader warns during setup and attempts to join
chat as soon as iteration starts. It does not poll for the stream to start.
Debug logs distinguish sending `JOIN` from receiving the server's end-of-names
reply for the configured nick and channel. A join or room-state event alone
does not establish that any chat text arrived.

### Badge refresh

Before parsing live traffic, the downloader fetches channel and global badges.
The result is stored in an instance-owned `BadgeCache`. Provider reuse retains
at most 128 recently refreshed channel badge collections and 128 lowercase
login-to-channel-ID mappings; a refresh or mapping lookup updates LRU order.
This fixed internal cap bounds cache growth and snapshot copying independently
of the number of channels previously captured.

The first channel request uses the broadcaster's login. The standalone
global request sends no login. If Twitch reports a missing persisted query,
that source can retry with a mobile operation. Channel fallback requires a
numeric channel ID from stream, VOD or clip metadata or a cached login
mapping. Mobile `imageUrlNormal`, `imageUrlDouble`, and
`imageUrlQuadruple` fields are normalized to the existing cache shape without
discarding legacy click metadata for badges that remain in the collection.

The downloader validates `user.broadcastBadges` separately from global
`badges`. A successful broadcast refresh replaces the channel's badges. An
explicit empty broadcast list clears them only when the channel ID is known.
Legacy and mobile records require nonempty badge sets and versions.

The global cache is replaced by the union of successful global collections
from the channel and standalone requests. An empty list counts as a successful
collection. Missing or null containers and nonempty lists with no usable
records do not. If neither global collection succeeds, the old globals remain.

Handled failures, such as network errors and missing badge lists, allow the
other source to refresh. A reply consisting of `true` or a nonzero number
raises `TypeError`, which can interrupt setup or a live IRC reconnect.
On the channel request this prevents the global request. On the global
request the channel badges may already have changed, but the new globals
have yet to be stored.

Each lazy live, VOD, or clip capture owns its badge snapshot when constructed,
before iteration starts. The parser consumes this copied lookup snapshot
rather than mutating module-level state. Refreshes replace individual badge
records instead of mutating them, preserving older snapshots unchanged.
Live construction also retains the numeric receiving-channel ID for reconnect
fallback, independent of provider-cache eviction. Reconnect restores evicted
receiving-channel metadata from the capture before refreshing it. It updates
only receiving-channel and global metadata in a new capture snapshot while
retaining the original shared-chat source-channel collections. The capture's
channel key set stays fixed, with at most 128 entries; reconnects do not union
unrelated newly cached channels. Source-channel metadata is available when
included in that initial snapshot; evicted channels are fetched again when
subsequently captured.

### IRC transport

Live chat uses Twitch IRC over TLS. The transport:

- requests Twitch IRC tags and commands capabilities
- connects anonymously with a `justinfan`-style nick
- joins the channel
- reads IRC traffic and parses matching messages
- responds to Twitch `PING` frames and sends periodic pings

The live service opens a `TwitchChatIRC` connection. In `irc_transport.py`
the receive loop passes complete lines matching `MESSAGE_REGEX` to
`parsing/messages.py`. The framer finds CRLF in the socket bytes before
decoding UTF-8. It discards any line that exceeds 1 MiB before its delimiter
and resumes with the following line, independent of socket read boundaries.

Each processed chunk resets the idle timer, even a partial line. A receive
timeout after at least 180 seconds without a processed chunk triggers the
idle watchdog. Sending a client `PING` does not reset that timer.

An IRC `RECONNECT` command opens a new connection after delivering any
complete chat frames already read in the same socket batch. The command
initiates recovery even if Twitch keeps the old socket open.
A failed `PONG` write also delivers complete chat frames from that read
before triggering recovery.

Live author names use Twitch's `login` tag or the login from the IRC sender
prefix when available. For notices without either source, the downloader uses
the display name if it has the form of a Twitch login. Localized display names
remain available under `author.display_name`.

Debug logging reports both the requested socket receive timeout and the
effective timeout. Twitch clamps values below one second to one second to
avoid idle CPU churn.

Overall and inactivity deadlines signal the live iterator independently of its
generator lock and shut down the active IRC socket. The receive wakes, cleanup
closes the connection, and cancellation does not trigger a reconnect. Setup
checks cancellation after connection and channel join as well.
IRC registration retains the configured connect timeout until receive polling
is configured, so a stalled registration cannot wait indefinitely before
cancellation ownership is established.

### Live diagnostics

Each live `Chat` exposes fixed-schema connection counters through
`chat.diagnostics`. The same mapping appears under `provider_diagnostics` in a
debug run summary, including failed runs.
`--run_manifest` also retains the complete counter set under
`provider_diagnostics`, without requiring debug logging or output verification.
Only known nonnegative integer counters and recognized TLS labels are retained.

| Field | Meaning |
| --- | --- |
| `optional_metadata_degradation_count` | Non-fatal result items with a recognized optional metadata service error |
| `optional_metadata_primary_team_service_error_count` | Result items degraded by the optional `user.primaryTeam` service error |
| `connection_setup_duration_ms` | Total monotonic milliseconds spent in IRC setup attempts, including failures |
| `connection_setup_max_duration_ms` | Longest individual IRC setup attempt in milliseconds |
| `reconnect_outage_duration_ms` | Total observed outage milliseconds through the first parsed non-reconnect frame, or shutdown |
| `reconnect_outage_max_duration_ms` | Longest observed outage in milliseconds |
| `connection_attempt_count` | IRC setup attempts |
| `connection_success_count` | Completed socket and timeout setup and sent the channel join request |
| `join_confirmation_count` | Connections with a matching IRC 366 end-of-names reply, counted once per connection |
| `connection_setup_failure_count` | Setup attempts that failed before use |
| `reconnect_count` | Runtime disconnects that entered reconnect recovery |
| `server_reconnect_requested_count` | Parsed Twitch reconnect commands |
| `received_irc_chunk_count` | Non-empty socket receive chunks |
| `received_irc_frame_count` | Complete CRLF-delimited IRC frames |
| `benign_irc_control_frame_count` | Recognized setup, join/part, and keepalive frames that do not produce messages |
| `parsed_irc_message_count` | Frames successfully parsed as Twitch messages |
| `parsed_room_state_count` | Parsed `room_state` messages before deduplication and filtering |
| `parsed_text_message_count` | Parsed `text_message` messages before deduplication and filtering |
| `receive_timeout_count` | Socket receive polls that timed out |
| `idle_watchdog_expiration_count` | Idle watchdog expirations that forced reconnect |
| `keepalive_ping_sent_count` | Periodic client `PING` commands sent |
| `keepalive_ping_received_count` | Server `PING` commands received |
| `keepalive_pong_sent_count` | Client `PONG` replies sent |
| `keepalive_pong_received_count` | Server `PONG` replies received |
| `duplicate_message_suppressed_count` | Repeated message IDs excluded from emission |
| `filtered_message_count` | Parsed messages excluded by type/group filters |
| `live_emitted_count` | Live messages emitted by the Twitch source generator |

The mapping does not retain the channel, endpoint,
raw IRC frames, or chat content. Its keys are fixed so unexpected counter names
cannot grow retained state during a long capture.

Setup timing includes socket connection, TLS, anonymous registration, and the
channel-join send; it does not imply that Twitch acknowledged the join. Outage
timing includes retry waits and repeated failed reconnect attempts. A recovery
is observed on the first parsed non-reconnect frame, even if filters suppress
it. An unrecovered outage is measured through capture cleanup; it does not
certify recovery or account for messages Twitch did not deliver while offline.
The downloader rejoins IRC without fetching chat history for the gap. Even
when verification passes, messages sent during disconnection can be absent.
The optional `irc_tls_version` and `irc_tls_cipher` labels describe the latest
successful IRC setup. They use fixed vocabularies; unsupported socket adapters
or unrecognized values omit the labels. A subsequent connection replaces the
prior TLS labels.

`received_irc_frame_count` includes message-bearing frames, benign IRC
setup/control traffic, and oversized lines that ended in CRLF.
`benign_irc_control_frame_count` identifies the
recognized numeric setup replies, capability acknowledgements, joins, parts,
and `PING`/`PONG` frames within that total, so a healthy received-versus-parsed
gap does not need to be inferred. Numeric errors and other unknown traffic are
not counted as benign controls; any remaining received-versus-benign-versus-
parsed gap warrants review of the drift log and captured samples. Oversized
lines produce a warning with the byte limit and are omitted from samples.

Unmatched lines that are all benign controls or empty lines trigger no
sample or debug controls. If any other unmatched line completes in a read,
the loop offers all unmatched lines from that read to bounded sample
capture as one payload, then calls `debug_log()`. Even if no file is written,
`--exit_on_debug` ends the run and `--pause_on_debug` or `--testing` pauses
before chat from that read is delivered. Without those modes, chat delivery
continues normally.

With `--logging debug`, the receive loop also logs a `Twitch IRC live
snapshot` line at most once per 60 seconds of monotonic time. It reports
`elapsed_s` since the first receive loop, plus the current
`received_irc_frame_count`, `parsed_irc_message_count`, `live_emitted_count`,
`receive_timeout_count`, keepalive `PING`/`PONG` sent and received counts, and
`reconnect_count`. These ten fields contain only integer values. The
snapshot omits chat text and channel names. These debug lines never trigger
pause or exit modes and do not change the output, diagnostics mapping or
manifest.

The loop checks for a due snapshot after processing a chunk or handling a
receive timeout, following any due client `PING`. It waits for the caller to
consume the chunk's messages. If the connection or iterator ends first, the
check can be skipped. The interval spans reconnects, but no snapshot is
logged during a reconnect wait. While no traffic arrives, the loop checks
on receive timeouts. Even a timeout below 60 seconds can delay a snapshot.
For example, suppose a JOIN reply arrives one second after the first
receive loop starts and no more data arrives. With
`--message_receive_timeout 50`, the first two timeout checks fall around
51 and 101 seconds. The second logs the first snapshot.

Live records remain in IRC arrival order. Timestamp-bearing Twitch records can
arrive non-monotonically even when their frames arrive in that order, and some
control records have no provider timestamp. The downloader preserves the
provider values and does not buffer or reorder live chat. Consumers that
require a timestamp-sorted view should define a missing-timestamp policy, sort
offline, and use the original record index as a stable tie-breaker; use file
order when arrival sequence matters.

The metadata-degradation counter increments once per GraphQL result item that
contains one or more explicitly recognized optional service errors, but only
after every item in that response has completed error handling without a fatal,
authentication, or persisted-hash failure. Repeated errors for the same optional
field in one result item count once. Separate non-fatal response items across
metadata retries count separately, including an item whose usable-data shape
later causes the caller to retry. A rejected persisted-query response contributes
nothing; an accepted degraded fallback response contributes normally. The
callback carries no path, message, channel, or response content.
The fixed `optional_metadata_primary_team_service_error_count` identifies the
currently recognized field and cause without retaining provider error text.

### Filtering and deduplication

Before yielding live messages, the service:

- deduplicates recent message IDs
- ignores expected control traffic
- validates unexpected keys during debugging
- filters messages through configured message groups and message types

Current Android-client IRC events retain typed provider metadata. Paid pinned
chat remains a `text_message` and exposes its integer amount and exponent as
separate fields, avoiding lossy floating-point currency conversion. Charity
donations use the `charity` group, gift-sub matches use `subscriptions`, one-tap
breakpoint/gift/streak notices use `bits`, and moderator anniversaries use
`mods`. One-tap streak contributor fields are explicitly bounded to the three
positions supported by the client protocol.

Emote chest shares (`emotelevelingchestshare`) and gifted Drops summaries
(`gifteddropssummary`) belong to `notices`. Both Twitch presets display the
system message even when the viewer supplies no text. JSONL preserves the
Drops recipient count as a string in `msg_param_recipient_count`.
For chest shares, JSONL preserves the first emote's ID,
rarity and token as strings under `msg_param_emote_id_0`,
`msg_param_emote_rarity_0` and `msg_param_emote_token_0`. Only index zero
is recognized. Other indices follow the usual unknown-tag handling, which
preserves their values and reports them in debug mode. Mystery gift
notices also preserve the gift match kind, bonus and extra counts, and
gifter display name as strings under the `msg_param_gift_match` prefix.

### Deleted-message formatting

`CLEARMSG` events are emitted as `delete_message` records with the removed text
and `target_message_id`. The default Twitch stdout and TXT format marks them
with `[DELETED]`, includes the available author and removed text, and appends
`[message ID]` to identify the removed message. The label remains visible when
the event lacks text, author, or target ID. JSONL retains the structured record.

### Shared Chat attribution

The optional `--format twitch_events` preset labels Shared Chat source
attribution on ordinary text messages, announcements, and animated messages.
It also labels paid pinned metadata using exact integer amount, exponent, and
currency fields, and distinguishes announcements and animated messages. Other
events retain the default Twitch rendering. See
[text output](cli-usage.md#output-formats) for details.

The IRC parser preserves raw Shared Chat tags and emits derived attribution
fields that are useful for analysis:

- `is_shared_chat_message`
- `shared_chat_effective_source_channel_id`
- `shared_chat_is_cross_channel`

## Replay Capture Details

### Replay pages

Replay chat depends on GraphQL metadata and replay comment pages rather than
IRC. The replay service:

- loads video or clip metadata
- determines duration and replay offsets
- pages through comment edges
- parses each comment node into the shared message schema

The service remembers each cursor that it used to request another page, so that a
repeated one ends the replay. They are in a temporary SQLite database, which can
use a file on disk. The [MCP server](mcp-server-guide.md) keeps this database in
memory.

The legacy `VideoCommentsByOffsetOrCursor` operation remains primary. If
Twitch reports that its persisted hash is unavailable, replay retries through
the Android client's `VideoCommentsQuery` operation. For that fallback,
only a nonempty string cursor on the last edge signals another page. If
Twitch also rejects the mobile persisted hash as unknown, the client retries
that operation once with the bundled full query. The message parser reads
explicit `from`/`to` emote positions or positions encoded in the legacy
emote ID.

Both replay operations round the initial seek down to a whole second and
send zero for a negative seek, including checkpoint overlap at the start of
a VOD. Local filtering still uses the requested time at its original
precision. The reported VOD duration caps the initial seek. Comments can
extend beyond that duration, so only an explicit end bound limits their
offsets.

### Clip handling

Clips use their source VOD's replay comments. The downloader reads
`videoOffsetSeconds` and `durationSeconds` as finite numbers, including
zero. Missing fields, strings, booleans, other nonnumeric values and
nonfinite numbers count as unavailable. An integer too large to convert
to a float raises `ParsingError` before the first comments request.

With a usable source offset, bounds are clip-relative and inclusive. The
downloader clamps the start to at least zero and caps the end at the clip
duration when available. A window wholly before zero or past a known
duration finishes with `empty_window` before requesting comments. The
downloader still requests comments for a single instant at either endpoint.
If both the duration and end time are unavailable, the downloader warns
that replay can continue through the rest of the source VOD chat.

Without a usable offset, the downloader warns that bounds apply to the
recording. A known clip duration remains available as `Chat.duration` but
sets neither a seek limit nor a default end. Use `--end_time` to limit
replay in recording-relative seconds.

Clip lookup checks for GraphQL errors only when the response is an object.
Any other JSON response, including a list containing errors, raises the same
`ParsingError` as a missing or null clip in an error-free object.

If the clip object lacks a source video object or its
video ID is missing or null, the downloader raises `NoChatReplay`. The
error mentions expiration, but the metadata check cannot establish the
cause. A non-null video ID must be a nonempty string or the downloader
raises `ParsingError` before requesting replay comments.

## GraphQL Dependency

Stream metadata, VOD metadata and replay comments use batches of private
persisted queries. Callers supply operation keys and variables. The GraphQL
client sets the operation names and adds persisted-query hashes. Clip lookup
sends a single object containing a full query and a slug. Clip replay then
uses the source VOD's comment requests.

Stream metadata, VOD metadata and the mobile replay-comment operation have a
bounded full-document fallback. The client still sends a list of operations.
The fallback runs only when Twitch explicitly reports a missing persisted
query. Authentication, challenge, availability and other GraphQL errors
retain their normal handling.

Live and VOD metadata use the same envelope validation inside their configured
retry loops. Missing or malformed batches, data containers, and non-null resource
containers raise `ParsingError` and consume that retry budget. An explicit null
video or user remains terminal unavailability rather than a malformed response.

If Twitch rotates a hash or changes required variables, failures usually appear
first in:

- `graphql_client.py`
- `constants.py`
- replay or metadata tests

The default request profile support also includes `twitch_web`. Request profile
headers are built before CLI/user header overrides, so `--user-agent` and
repeatable `--header` values can replace profile defaults.

Request-profile names are validated when `DownloaderConfig` is created;
unknown values fail with `ValueError` instead of silently falling back to
generic headers.

The integration maps several GraphQL failure classes into clearer
downloader exceptions such as:

- `VideoNotFound`
- `VideoUnavailable`
- `LoginRequired`
- `VideoUnplayable`
- `ParsingError`

A `service error` on the optional `user.primaryTeam` field logs at debug
level. It contributes to the live metadata-degradation counter once GraphQL
error handling succeeds for the entire response, even if the caller later
retries because the metadata is malformed. A service error on any other
path logs a warning and raises `ParsingError`. A response rejected during
GraphQL error handling does not increment the degradation counter.

The default public Client-ID is defined in `constants.py`. Chat metadata,
badge and replay requests accept an override via
`DownloaderConfig(twitch_client_id=...)` or `--twitch_client_id`.
`generate_urls` uses the default Client-ID.

An explicit proxy URL takes precedence over environment proxies for both
Twitch HTTP and IRC. When no explicit proxy is supplied, standard environment
proxy variables may apply.
With a cookie file, `ChatDownloader` rejects selected non-loopback proxies
[during construction](python-api-reference.md#downloaderconfig).
Set `proxy=""` to disable environment proxies.

Chat metadata and replay requests can promote a Twitch `auth-token` cookie
to an OAuth header. Selection checks domain, path, port and expiry and skips
conflicting applicable values. Badge requests and `generate_urls` skip this
promotion. GraphQL redirects are rejected before decoding, so custom
authentication headers cannot follow them to another destination. Decoder
retry diagnostics do not extract response-body titles.

### GraphQL hash rotation

When Twitch rotates a persisted-query hash:

1. Update `OPERATION_HASHES` in `src/chat_downloader/sites/twitch/constants.py`.
2. Run `tests/test_twitch_drift_harness_unit.py`. It compares the table keys
   with the explicit `_EXPECTED_OPERATIONS` set. Review that set when adding
   or removing an operation. The GraphQL client raises `ParsingError` if a
   requested operation has no mapping.
3. For `VideoCommentsQuery`, also check the bundled query document against
   the hash with `tests/test_twitch_client_unit.py`.

These are structural offline checks; no network access is required.

## Capture and Fix Parser Drift

### Clean-run raw-frame sampling

For a bounded clean-run inspection of ordinary IRC traffic, enable
`CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1`,
`CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_FRAMES=1`, and debug logging. The first
three successfully parsed raw IRC frames each get one capture attempt across
the live run, including reconnects. Attempts count even when no file is
written. The backend accepts at most three distinct sanitized payloads for
this label across runs in the same process and directory. This second opt-in
is required because valid frames contain ordinary public chat data.
Sample redaction processes IRC tag values individually so redacting one value
preserves neighboring tags and the frame terminator.

For broader event coverage, enable
`CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_EVENT_FRAMES=1` with the shared capture
flag and debug logging. This separate mode captures at most one successfully
parsed raw frame for each recognized event. When a frame carries `msg-id`, only
raw keys present in Twitch's `MESSAGE_TYPE_REMAPPING` qualify for a normalized
message key. An unknown raw value such as `resubscription` or `text_message`
uses the action fallback even though it resembles a normalized output. When
`msg-id` is absent, a known raw action may use its parsed normalized message
type; an unknown action uses the action fallback. Thus different unknown
`USERNOTICE` values share one action key rather than exhausting the quota or
aliasing a genuine normalized event. This classification reads raw tags without
adding provenance fields to normal output records.

Known normalized types and known raw actions retain readable labels with stable
digests. Unknown raw actions are sanitized before hashing and use only an
opaque `unknown-<digest>` component, so provider text or credential fragments
cannot enter event keys, filenames, or capture-path logs. Non-secret unknown
actions retain case- and punctuation-sensitive identity through that digest;
credential variants that sanitize to the same value intentionally share an
opaque key. Labels and in-memory keys are length-bounded and path-safe. Raw
frames remain sanitized and retain their original `\r\n` terminator.

The per-run sampler attempts at most 12 distinct event keys across all
reconnects. Each key takes a slot on its first attempt. If the backend returns
no path, the sampler tries once more on the next frame with that key. It uses
that new frame. This allows at most 24 attempts for event keys, plus the
separate text attempts below. The backend limits the group to 12 samples per
process and absolute output directory. Consequently, a later run in
the same process that reuses that directory may have fewer than 12 group slots
available; 12 is a ceiling, not a guaranteed fresh allowance. The backend's
per-label `sample_limit=1` persists at that same scope: an exact payload from a
later run can resolve to its existing deterministic path, while a different
payload for the same event key is rejected even when aggregate group slots
remain.

Event-diverse mode also captures up to three emote-bearing text frames and
three reply frames under separate fixed labels. These independent attempt
quotas survive reconnects and remain available after the ordinary text event
or the 12 event-key quota has been filled. Only parsed `text_message` records
from `PRIVMSG` without a raw `msg-id` qualify. Each attempt consumes its shape
quota even if writing fails; an overlapping frame can consume one attempt in
each shape. The shared backend caps these labels at three files each and their
group at six, with the same process/output-directory scope and sanitization as
other captures.

| Mode or quota | Maximum samples per run |
| --- | --- |
| First-three mode | 3 |
| Event-diverse event keys | 12 |
| Text shapes | 6 |
| Both modes combined | 21 |

Quotas can retain the same frame, so
review all captured public chat data before sharing it. Drift samples for
unknown types, tags, actions, and shapes use their own limits and are not part
of this clean-traffic maximum. Both raw modes run after parsing but before live
message deduplication and type or group filtering, so they can retain
duplicates or records excluded from normal JSONL/TXT output. An unknown frame
can also appear in both its drift sample and the event mode's raw-action
fallback.

### Drift samples and fixture promotion

With debug logging, the parser collects unknown IRC tags for sampling.
A new tag alone does not trigger debug pause or exit. Unknown IRC actions
and unknown message types passed to `_set_message_type` go through
`debug_log()` after the sample attempt. Both live and replay parsers use
this type check when remapping supplies a type. The built-in replay mapping
leaves it unset, so comments default to `text_message`.

Replay checks for unexpected paths in GraphQL comment edges require debug
logging. Unexpected keys in a parsed comment can trigger debug controls
even without debug logging.

Writing a file requires both debug logging and capture opt-in. Each Twitch
drift label allows up to ten distinct sanitized payloads per process and
output directory. Saved IRC samples preserve the CRLF terminators of
the sanitized lines. An unmatched sample can contain several lines,
including benign controls. Replay shape samples include the GraphQL edge
with fields that normalization can discard.
Review the contents for public chat data and other sensitive details before
promoting a sample.
See [Debug sample capture](development-workflow-guide.md#debug-sample-capture)
for capture configuration. Promote reviewed samples into
`tests/fixtures/twitch/`.

For a bounded full-spectrum inspection of a live channel's message-retrieval
window, use the `all` message group and write both supported output formats:

```bash
capture_dir="$(mktemp -d)"
CHAT_DOWNLOADER_DEBUG_SAMPLE_DIR="${capture_dir}/samples" \
CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1 \
CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_FRAMES=1 \
CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_EVENT_FRAMES=1 \
uv run chat_downloader "https://www.twitch.tv/auronplay" \
  --message_groups all \
  --format twitch_events \
  --logging debug \
  --timeout 240 \
  --output "${capture_dir}/chat.jsonl" \
  --output "${capture_dir}/chat.txt" \
  --verify_output \
  --run_manifest "${capture_dir}/run.json" \
  --quiet \
  2> "${capture_dir}/debug.log"
```

`--quiet` suppresses the duplicate formatted stream on standard output; it does
not disable debug logging or either output writer. After the run, inspect
`debug.log` for warnings, errors, reconnects, and drift diagnostics; inspect the
sanitized samples under `samples/`; and compare `chat.jsonl` with `chat.txt`.
`--timeout 240` bounds chat-message retrieval after setup; metadata and badge
setup plus final output shutdown can make the command's total wall time longer
than four minutes.

JSONL is the lossless record for checking message types and provider metadata,
while TXT verifies user-visible formatting. The raw-frame options can retain
up to 21 samples under the [limits above](#clean-run-raw-frame-sampling). Several
labels can cover the same frame. Review captured public chat data before
sharing it.

Use `--message_groups all` for this output inspection because Twitch's default
`messages` group emits ordinary chat messages but omits known system and
moderation events such as subscriptions, room-state changes, deleted messages,
and bans. Unknown-action, unknown-type, unknown-tag, unmatched-shape, and
unexpected-key diagnostics run during parsing or on the parsed record before
message-group filtering. They therefore remain active with the default filter;
`all` removes message-group filtering from normal parsed output records observed
during the window rather than enabling drift detection itself. Transport-control
records and duplicate message IDs can still be handled internally. The option
also cannot make rare events occur; use curated fixtures or repeated targeted
runs when the complete parser surface needs coverage.

For release validation, repeat the capture in fresh directories during windows
with subscriptions or gifts, moderation, raids, replies, and emote traffic.
Record the observed `provider_inspection.message_types` and `shape_counts` from
each manifest alongside its connection counters, parity result, and drift
findings. An absent event is unverified live even when parity passes; use the
curated fixture suite to supplement it. Retain reviewed new raw shapes as
regression fixtures using the workflow below. Complete frame accounting covers
traffic received by the downloader, not a server-side guarantee that anonymous
IRC delivered every website event.

To turn a captured drift sample into a permanent regression anchor:

1. Reproduce the failure with
   `CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1` and `--logging debug`.
2. Read and review the sanitized snapshot. The harness rejects any
   unexpected-data `debug_log()` call, unmatched IRC fixture, unexpected
   normalized IRC key, or raw GraphQL schema drift.
3. Before changing the parser, promote reviewed IRC samples into
   `tests/fixtures/twitch/live_events/` and replay samples into
   `tests/fixtures/twitch/graphql/`. Record the expected IRC message type
   or replay message ID in `tests/test_twitch_drift_harness_unit.py`.
   Synthetic IRC fixtures can also model reviewed client evidence.
   Run the harness and confirm that the regression is covered. Add a
   focused assertion if the message type or ID alone misses the failure.
4. Update the relevant parser contract:
   - New IRC action type → extend `ACTION_TYPE_REMAPPING` in `constants.py`.
   - New IRC message type → extend `MESSAGE_GROUP_REMAPPINGS` in
     `constants.py` and assign it to the appropriate message group.
   - New IRC tag → add it to `build_irc_remapping()` or
     `build_message_param_remapping()` in `remappings.py`; the known-key set
     derives from those mappings.
   - New replay field or typename → update the VOD edge schema in
     `validation_keys.py`, then update the parser/remapping when the field is
     useful.
   - GraphQL hash rotation → update `OPERATION_HASHES` in `constants.py`; see
     [GraphQL hash rotation](#graphql-hash-rotation).
5. Run the drift harness, then the canonical validation:
   ```bash
   uv run pytest -q tests/test_twitch_drift_harness_unit.py
   make ci
   ```
   The harness checks each parsed IRC message type and replay message ID and
   verifies that parsing emits no drift diagnostics.

## Common Failure Points

The Twitch stack is most sensitive to changes in:

- persisted GraphQL hashes
- replay comment schema
- IRC tags and message variants
- badge payload shape

When debugging Twitch breakage, inspect modules in this order:

1. `graphql_client.py` — GraphQL request structure and error mapping
2. `constants.py` — persisted-query hashes (`OPERATION_HASHES`) and message
   group/remapping tables
3. `validation_keys.py` — raw IRC and replay-shape known-key sets
4. `replay_service.py` or `live_service.py` — service-layer orchestration
5. `irc_transport.py` — low-level IRC socket and capability negotiation
6. `parsing/message_irc_resolve.py` — IRC action/message-type resolution
7. `parsing/message_emotes.py` — emote parsing and image-list assembly
8. `parsing/messages.py` — high-level orchestration and field assembly

## Testing

Parser, GraphQL, replay, and IRC transport tests are offline by default.
Reviewed drift fixtures live under `tests/fixtures/twitch/`. External
pytest cases require `--run-network`, the network and scope markers, and a
timeout. See the [network test workflow](development-workflow-guide.md#daily-workflow).

For Twitch live channels (including upcoming streams), `--verify_output` also
runs the Twitch capture inspector after outputs close. `provider_inspection` in
the run result, debug summary, and run manifest contains the same content-free
JSONL findings, IRC frame accounting and run totals as the offline inspector
with a matching debug log. Its `status`
is `ok`, `review`, or `error`; a review or inspection error makes the run
unsuccessful even when `parity_status` is `passed`. Parity is still checked if
inspection fails, and its independent status remains available. YouTube captures
and Kick live capture attach their own provider inspectors; Twitch and Kick
replays retain parity-only verification. Closed partial captures are also
inspected after retrieval failures when the output pair was validated; the
original error remains authoritative. Interrupted and broken-stdout captures
also run parity after safe cleanup; other retrieval errors leave parity `not_run`.

Kick and Twitch inspection use `utils/capture_reader.py` for strict UTF-8 JSONL
reading, regular-file ownership, and debug-summary framing. Each supplied log
must contain exactly one summary, no larger than 65,536 bytes including its
prefix and line ending. Literal summaries reject duplicate dictionary keys at
every nesting level; long unrelated physical lines are drained in bounded
chunks. Provider record rules and ledger accounting remain in their site packages.

The automatic inspector checks the shutdown snapshot against the JSONL record
total and counts by message type. It compares live emissions after filtering
and deduplication with the records plus deadline prefetch. A failed retrieval
or incomplete prefetch count requires review. The latter prevents a reliable
emission comparison, so the inspector omits that check.

The report also records `prefetched_after_deadline_count` and
`deadline_prefetch_count_complete`. Parsed IRC messages need not equal output
records: filtering, deduplication, and deadline prefetch can exclude messages.
A deadline can leave frame accounting incomplete; a gap requests review rather
than proving lost output. Empty lazy captures are inspected without creating
files. Run manifests identify the recording through its configured provider's
name, or `null` when provider metadata is unavailable.
