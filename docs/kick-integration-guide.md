# Kick Integration Guide

This guide explains how the Kick integration works in
`chat-downloader-fork`. It is intended for maintainers debugging the live
public realtime path or the REST-backed VOD and clip replay paths.

The Kick stack is split across two transport families:

- Independently negotiated Pusher or Centrifugo WebSockets for public chat
  and channel events. Anonymous Centrifugo connection tokens are requested and
  renewed automatically; no account, cookie, OAuth token, or login is needed.
- Kick's public web JSON endpoints (`api/v2` for channel, clip, and message data,
  plus `api/v1/video` for VOD metadata), the `web.kick.com` VOD metadata
  fallback, and the `mobile.kick.com` clip metadata fallback. Primary web API calls can use a URL-decoded bearer value from a
  `kick.com` `session_token` cookie applicable to `https://kick.com/`. The
  selector honors cookie port restrictions and requires applicable values to agree.

Kick's OAuth-scoped official Public API is a useful schema reference, but it
does not expose the unauthenticated read-chat or replay stream this tool needs.
See [Official Public API reference](#official-public-api-reference).

The implementation uses REST and negotiated WebSockets. Fragility points
include anonymous connection descriptors and token renewal, public feed names,
WebSocket event payload shapes, and Cloudflare bot-protection on HTTP endpoints.

## What It Covers

The Kick implementation is responsible for:

- matching Kick live channel, VOD, and clip URLs
- retrieving channel, video, and web/mobile clip metadata
- streaming live chat from negotiated public WebSockets (live *and* offline channels —
  the chatroom stays active when the stream is down)
- emitting preloaded recent history and current pin state on connect, then
  deduplicating them against the live feed
- requesting history for the initial connection interval and after
  reconnects, with bounded adjustments for clock skew or delivery delay
- reading historical chat for VODs and clips by paginating the channel message
  API and filtering to the selected replay window
- parsing Kick-specific message, badge, emote, subscription, moderation, pin,
  poll, host, and public lifecycle event data
- polling anonymous channel and viewer snapshots and following category drop
  feeds as the current category changes

Primary entry point:

- `src/chat_downloader/sites/kick/extractor.py`

Public site methods are `get_chat_by_channel`, `get_chat_by_video`, and
`get_chat_by_clip`. URL matching routes live channel, VOD, and clip URLs to
those methods through `BaseChatDownloader.matches()`.

Main implementation areas:

- `src/chat_downloader/sites/kick/`
- `src/chat_downloader/sites/kick/parsing/`

## Supported URLs

| Pattern | Handler | Capture |
| --- | --- | --- |
| `kick.com/{username}` | `_get_chat_by_channel` | Live chat (works while offline) |
| `kick.com/{username}/videos/{uuid}` | `_get_chat_by_video` | VOD chat replay |
| `kick.com/{username}/clips/{clip_id}` | `_get_chat_by_clip` | Bounded clip chat replay |

URL matching lives in `constants.py::VALID_URLS`. Reserved first-path segments
(`about`, `browse`, `videos`, `settings`, …) in `RESERVED_PATHS` are Kick site
routes and are never treated as channel names. The VOD pattern requires a
canonical UUID for the `video_id` group. Clip IDs are restricted to bounded,
path-safe provider identifiers before they are interpolated into an API URL.

## End-to-End Flow

The Kick flow depends on the target type.

### Live channels

1. Resolve the username from the URL.
2. Fetch channel metadata from `api/v2/channels/{username}` (retried on
   transient failures).
3. Resolve the channel ID, chatroom ID, and title. Offline channels are *not*
   rejected — the chatroom is still active.
   For live streams, `Chat.start_time` and manifest `recording.start_time` retain
   the initial livestream start time as UTC Unix-epoch microseconds. The
   parser requires a string of at least 19 characters with `T` or a space
   as the eleventh character. It uses `datetime.fromisoformat`, assumes UTC
   for naive values and converts other times to UTC. A numeric offset can
   satisfy the length check even if the time omits minutes or seconds. Offline
   channels, missing values and failed parsing or conversion yield `None`.
4. Fetch recent messages and the current pin state. Ordinary preload failures
   leave the live feed available. A [resource limit](#resource-limits) stops
   capture. Reverse the newest-first messages before emitting the current pin.
5. Negotiate `web.kick.com/api/v1/realtime/connection` and
   `realtime/channels/{channel_id}/chat/connection` independently. Each selects
   Pusher credentials or a regional Centrifugo endpoint. Sessions are isolated
   from account credentials and redirects are disabled. Open sockets with the
   Kick browser origin and subscribe to the public feeds listed below. Text-only
   filters open only the primary chat connection; other filters retain both.
   `proxy=""` opens a direct TLS socket even when environment proxy variables
   are set; a configured proxy uses the same explicit socket path. Environment
   proxy and `NO_PROXY` rules are evaluated for each negotiated hostname;
   anonymous HTTP sessions retain the explicit proxy configuration separately.
6. Confirm each subscription, answer heartbeats, decode publications, and
   dispatch typed events. Deduplicate recent chat IDs and gift chunk identities,
   filter by message groups/types, and yield. For filters that include events
   beyond text messages, one owned worker polls anonymous channel metadata and
   current viewer counts on a 60-second schedule, honoring longer retry
   delays. Emit only changed snapshots. The metadata fetched for initial feed
   selection seeds the first snapshot without a second metadata request.
7. On primary chat confirmation, request setup history and refresh the
   current pin. Cached preload IDs suppress repeats during recovery, and
   cached recovery IDs suppress later queued live copies. After temporary
   failures, reconnect, renegotiate and request [recent history](#reconnect).
   Reconnect when the polled category changes so drop feeds follow current
   categories. Terminal Centrifugo rejections stop the live loop.
   Deadline cancellation wakes socket and queue readers.

### VODs

1. Resolve the username and video UUID from the URL.
2. Try `api/v1/video/{video_id}`. Only a video HTTP 404 activates the current
   website fallback: resolve the channel and request
   `web.kick.com/api/v1/channels/{channel_id}/videos/{video_id}` through an
   isolated anonymous session. Validate the returned video/channel identity
   and public completed state. Challenges and country restrictions are terminal.
   If both lookups return 404, the error suggests checking the channel's
   Videos page for a current link. The downloader keeps the requested video
   ID for both lookups and never guesses a replacement by date or title.
3. Derive the UTC recording window from `start_time` plus `duration`; legacy
   duration is milliseconds, while the current website reports seconds.
   Do not substitute `end_time`: observed metadata can disagree with media duration.
   A material website `end_time` disagreement is logged and retained as signed
   `metadata_end_disagreement_seconds` in replay diagnostics.
4. Narrow the window using recording-relative request bounds.
5. Page backwards from the inclusive end using the message API's reverse
   `cursor`, buffering the selected messages in a temporary spool that spills
   to disk after one MiB. Empty pages with continuation do not establish exhaustion.
6. Emit chronologically with ID deduplication and relative time fields. Filtering
   precedes the message limit. Reading the selected history before emission
   trades startup latency for verified traversal semantics.

### Clips

1. Resolve the channel slug and clip ID from the URL.
2. Prefer `kick.com/api/v2/clips/{clip_id}` and validate the returned identity,
   source VOD UUID, channel ID, non-negative VOD offset, and positive duration.
3. When that web request, its required replay fields, or its source-VOD metadata
   are unavailable, fetch `mobile.kick.com/api/v1/clips/{clip_id}` and validate
   its `data.id`, `data.channel.id`, and a positive duration no greater than the
   provider's 180-second clip limit. When web metadata established a channel
   or duration, the mobile response must agree with it.
4. Use the legacy clip metadata's source VOD when available and verify that its
   channel matches the clip. This path rejects a clip starting after the VOD
   ends and clamps the requested interval to the VOD duration. A clip starting
   exactly at the VOD end yields an empty window. Check `effective_window` in
   the manifest for the interval actually traversed. On the mobile path,
   `video.id` identifies the recording on `web.kick.com` and `video.offset`
   gives the clip's start in seconds within that recording. Verify that the
   website recording is public,
   completed, and matches the video and channel identities. Require the entire
   clip interval to fit in the VOD, and require the offset to match any usable
   web clip offset. If no usable source VOD is available, use the mobile
   `started_at` after checking its time zone and rejecting known sentinels.
   Challenge and country-block responses remain terminal. A legacy source-VOD
   HTTP 403 JSON response with the matching UUID, `is_private: true`, and
   `status: subscriber_only` selects the public clip timestamp directly.
5. Treat request `start_time` and `end_time` as clip-relative and clamp them to
   the clip duration. Translate them to source-VOD offsets on the web path or
   absolute timestamps on the mobile path.
6. Reverse pagination retrieves the selected clip interval and emits it in
   chronological order with clip-relative offsets.

Kick's web clip `started_at` can include a short HLS keyframe lead-in. The
preferred path therefore uses `vod_starts_at` plus `duration`, which describes
the intended source-VOD interval. The mobile website VOD path preserves this
interval when its offset agrees. The last-resort mobile timestamp can include
the same lead-in, shifting relative times and changing which messages fall at
the edges of the window.

## Module Guide

### Site entry and orchestration

- `extractor.py`: `KickChatDownloader`, URL matching, public site methods
- `live_service.py`: live chat orchestration (metadata, chatroom resolution,
  preloaded history, WebSocket loop, deduplication, reconnect)
- `replay_window.py`: replay bounds, record parsing, and skip-diagnostic updates
- `replay_service.py` builds VOD chats and handles reverse pagination,
  buffering and chronological emission for both VODs and clips.
- `clip_service.py`: web/mobile clip metadata validation and source-VOD or
  absolute-time replay assembly
- `history.py`: bounded reverse pagination, ID deduplication, cursor construction,
  and shared history-page validation for startup/reconnect recovery and replay
- `vod_metadata.py`: legacy/current video identity reconciliation and validated
  current website metadata normalization
- `request_retry.py`: shared retry policy for transient Kick service requests
- `resource_limits.py`: wire, batch, and replay budgets, bounded JSON encoding,
  incremental page hashing, and spool record readback

### Transport and API access

- `api_client.py` handles the public `kick.com/api/v1` and `api/v2` channel,
  history, VOD and clip JSON endpoints, `mobile.kick.com/api/v1` clip metadata
  and `web.kick.com/api/v1` VOD metadata. It classifies endpoint status,
  challenges, JSON and object shape. The mobile and website origins each use
  a separate session with the configured proxy, trust, timeout, browser profile
  and safe custom headers. They exclude credential-shaped headers and cookies
  from the main origin.
- `http_session.py`: constructs the client's isolated curl-cffi,
  cloudscraper, or requests transport and defines its narrow session Protocol.
- `http_response.py` enforces decoded body limits before parsing. Requests
  and cloudscraper use the [shared HTTP reader](python-api-reference.md#chatdownloader)
  with Kick's smaller body limits. On curl-cffi, libcurl handles wire framing
  and a synchronous callback bounds the encoded body. Kick checks the reported
  status, header fields, [content encoding](#cloudflare-dependency) and
  text encoding before applying native cookie changes or interpreting JSON.
  History pages must also be valid UTF-8 regardless of the declared charset.
  Libcurl can normalize folded headers and remove chunk extensions before
  the client sees them. The shared Requests reader checks those bytes directly.
  Framing errors detected by Kick raise a retryable `KickServerError`
  without including reply data.
- `websocket_transport.py`: the *only* module that imports `websocket-client`.
  Exposes a small parsing-free interface (`connect` / `subscribe` / `recv` /
  `send_pong` / `close`) plus the `read_frames` generator. The connector is
  injectable so the live path is fully unit-testable without network access.
  Its pre-payload frame reservations rely on websocket-client 1.9.2 or newer.
  Oversized declared lengths are rejected before payload reads or accumulation.
  A connection must return HTTP 101 from the selected endpoint. The connector
  rejects handshake redirects.

- `anonymous_client.py`: base of the negotiation and snapshot clients. It owns
  their login-free session, refuses redirects and logs outcomes without URLs.
- `realtime_connection.py`: isolated anonymous negotiation and token requests.
- `centrifugo_transport.py`: public protocol replies, publications, and lease renewal.
- `public_transport.py`: independent connections, bounded queues, feed acknowledgements,
  and polling-worker/session ownership.
- `public_state.py`: anonymous channel/viewer requests, changed-only snapshots,
  and category-change detection.
- `live_iterator.py` handles cancellation during Kick setup. The shared
  `sites/_live_iterator.py` signals the active transport and closes the idle source.
- `live_recovery.py`: primary chat progress, provider clock estimates, and
  bounded startup and reconnect history windows.
- `live_counters.py` defines the live counter order, defaults for older
  summaries, and the counters allowed in live and replay run manifests.
- `capture_inspection.py`: content-free Kick record validation and live/replay
  ledger reconciliation shared by automatic live verification and the offline
  command; strict JSONL reading uses `utils/capture_reader.py`.

### Parsing and shared Kick data

- `parsing/common_fields.py`: the id check, base record, timestamp, author, and
  badge normalization shared by Kick event parsers.
- `parsing/public_events.py`: complete public lifecycle payloads and gift chunks.
- `parsing/events.py`: public frame dispatch. Maps raw event names to
  normalized message types via `EVENT_NAME_MAP`, then to parser functions via
  `_PARSER_DISPATCH`. Decodes Kick's double-encoded `data` field. Control
  frames are omitted from output. Unknown event names are logged at debug
  level, eligible for [sampling](#debug-sample-capture) and skipped. A
  `pusher:error` frame raises `KickError`. Live parsing expands compact
  subscriptions, gifted subscriptions and hosts. It supplies namespaced
  receive-time IDs for chat clears without IDs, empty-array pin clears and
  poll state events without IDs.
- `parsing/messages.py`: chat-message normalization for both live
  `ChatMessageEvent` payloads and preloaded history (same shape); badge and
  timestamp handling, including reply context from object- or string-encoded
  metadata. Subscription-renewal `celebration` payloads remain text messages
  while retaining their provider ID, kind, total-month count, and normalized
  event timestamp under `metadata.celebration`. Entry points `parse_chat_message` /
  `parse_preloaded_messages` (eager list) / `iter_preloaded_messages` (streaming).
  Sender badges merge Kick's legacy `badges` and
  image-backed `badges_v2` arrays in stable provider order. Structured output
  retains v2 image URLs, selection state, badge type, provider metadata, and
  sort order without applying the mobile client's display-count limit.
- `parsing/emotes.py`: inline emote-marker parsing (`[emote:ID:NAME]` →
  `:NAME:` in plain text, or `:emote_ID:` when no name is present) and
  structured emote metadata/image URLs.
- `parsing/subscriptions.py`: `SubscriptionEvent` and
  `GiftedSubscriptionsEvent` normalization.
- `parsing/moderation.py`: ban, unban, message-delete, and chat-clear
  normalization, including temporary-ban duration/permanence, Kick's
  AI-moderation flag, and violated-rule labels.
- `deleted_message_cache.py`: bounded original-text and author-name retention
  for live deletion notices.
- `parsing/pins.py`: pinned-message created/deleted normalization.
- `parsing/polls.py`: poll update/delete normalization. Updates retain the poll
  title, countdown, result-display duration, options, vote counts, and optional
  viewer state. Delete payload contents are intentionally ignored because the
  provider frontend treats the event itself as the complete state signal.
- `parsing/hosts.py`: stream-host normalization.
- `constants.py`: URL patterns, REST endpoints, Pusher/event name constants,
  event-to-message-type and
  message-type-to-group maps, emote patterns, and Cloudflare markers.
- `errors.py` defines `KickError` and its subclasses for resource limits,
  access restrictions, protocol rejections and transient server errors.
  [HTTP response handling](#http-response-handling) depends on the caller.

## Official Public API reference

The downloader reads Kick's website endpoints and subscribes to negotiated
chat and channel feeds. For endpoint selection and fallback rules, see
[`api_client.py`](../src/chat_downloader/sites/kick/api_client.py) and
[`realtime_connection.py`](../src/chat_downloader/sites/kick/realtime_connection.py).

Kick documents sending and deleting messages in its [Chat API](https://docs.kick.com/apis/chat).
When investigating parser drift, compare official webhook fields with the
captured website event before changing its parser. See the
[official API documentation](https://docs.kick.com/) and its
[source repository](https://github.com/KickEngineering/KickDevDocs).

### Public API watch criteria

No capture path uses the official API, and nothing published so far justifies a
change. Its operations need an OAuth token, while the current capture needs no account.
An official source would therefore start as an optional authenticated path.

Assess each capture path separately. An operation that covers one row does not
justify replacing the source of another. The middle column records the
[OpenAPI description](https://api.kick.com/swagger/doc.yaml) and the webhook
documentation as read on 2026-12-25.

| Capture path | What the official API offers | Reconsider when it offers |
| --- | --- | --- |
| Live chat | `chat.message.sent` and other webhooks, delivered to a public URL that the app operator hosts. The Chat API only sends and deletes messages | A read stream that a local client can open, covering chat and the other [public feeds](#public-realtime-transports) |
| Offline channel chat | The documentation does not say whether chat webhooks arrive while the channel is offline | A read stream documented to continue without an active livestream |
| Preloaded history | No operation reads past messages or the current pin | Recent messages with stable IDs and timestamps, plus the current pin |
| Startup and reconnect backfill | No history operation, and no documented redelivery of missed webhooks | A time or cursor query whose pages cover a requested interval without gaps |
| VODs | No recording metadata and no replay chat | Recording identity, start time and duration, plus complete chat for that window |
| Clips | No clip operation | Clip identity and its interval in the source recording, plus complete chat for that interval |

Before adopting an operation, compare it with the current path on the same
channel or recording. Check message IDs, timestamps, order and gaps, and keep
the behavior described under [live capture](#live-capture-details) and
[replay capture](#replay-capture-details).

## Live Capture Details

### Metadata and offline channels

The live path begins with an `api/v2/channels/{username}` lookup. A missing
channel ID or chatroom ID is a terminal `KickError`. An absent `livestream`
object means the channel is offline — this is logged but **not** an error,
because the live path keeps the public chat connection available regardless of
stream status. The reported `Chat.status` is `"live"` when a livestream is
present and `"idle"` otherwise.

### Preloaded history

Recent messages are fetched from `api/v2/channels/{id}/messages` before the
WebSocket opens and emitted first. The downloader tries once and skips the
preload on ordinary provider, challenge or transport errors. A
`KickResourceLimit` stops capture and marks history incomplete. Process
interrupts still propagate. Preloaded IDs suppress later copies from the
socket while those IDs remain in the deduplication cache.
The response's current pin state is emitted after recent messages. Current Kick
pin events omit a top-level event ID, so the parser derives a namespaced event
ID from the nested message ID to avoid colliding with the original chat message.
It keeps the nested sender as the message author and the `pinnedBy`/`pinned_by`
actor as pin metadata. A live pin event's top-level `timestamp` is the time of
the pin action. When a current pin loaded or refreshed from REST has no action
time, JSONL records a separate `received_timestamp` and TXT displays it with
`[received]`. In both shapes,
`metadata.original_message_created_at` records the nested chat message's own
creation time; `metadata.pinned_message_created_at` remains as a compatibility
alias with the same value.

### Public realtime transports

Both protocols normalize control frames to shared Pusher-style event names for
dispatch. Debug logs mark these names as normalized and record the negotiated
protocol and scope (`chat` or `global`) for each connection. Ping/pong frames
increment control counters without a debug line for every keepalive.
Recovery logs report the actual UTC history window, clock offset, and page bound.

`public_transport.py` owns the primary chat connection, its single reader, and a
publication queue bounded to 1,024 frames and 64 MiB of wire payload. It adds the independent global
connection, its reader, and one REST polling worker when the selected filters
accept events beyond `text_message`. Changed REST snapshots use a separate queue
bounded to two frames; a slow consumer backpressures polling rather than growing
pending state. Each snapshot endpoint honors its own Retry-After delay while
the other endpoint continues its usual cadence. Snapshot cooldowns survive
reconnects within the capture. While metadata is throttled, reconnect setup
uses the last channel observation to select category feeds. Receiving already
queued socket publications never performs or waits for a metadata/viewer HTTP
request. Text-only captures retain chat
subscription confirmation, heartbeats, cancellation, and reconnect history
recovery without a polling worker or public-state requests. They do not require
public lifecycle events for termination; timeout, inactivity, message limits,
and user interrupts remain available. Other filters keep both connections and
snapshots. Each protocol transport receives complete connection configuration at
construction; the public owner does not change its private socket settings.
Live orchestration uses the same cancellable iterator for production and
injected transports. Cancellation during setup closes late resources before
another connection or subscription can begin, and terminal setup failures close
the transport without retrying.

The website's primary `chatrooms.{chatroom_id}.v2` feed uses
its channel-chat connection; the other feeds use the global connection:

| Public feed | Available events |
| --- | --- |
| `chatrooms.{chatroom_id}.v2` | Chat, deletion, ban/unban, subscription, clear, pin, poll |
| `chatrooms.{chatroom_id}` | Stream hosting |
| `chatroom_{chatroom_id}` | Gifted subscription chunks and reward redemption |
| `channel.{channel_id}` | Stream start/stop and chat movement |
| `channel_{channel_id}` | Settings, Kicks, gift/Kicks leaderboards, goals, participants |
| `predictions-channel-{channel_id}` | Prediction creation and updates |
| `drops_category_{category_id}` | Category drop campaign start |

Anonymous probes on 2026-10-03 confirmed all these subscription families,
including predictions. Subscription confirmation establishes access, not proof
that every rare event occurred during the sample. Curated fixtures distinguish
observed wire contracts from examples reconstructed from website bindings.

Pusher uses negotiated application keys and empty public subscription auth.
Every connection and reconnect performs fresh anonymous negotiation. The
downloader has no compiled application key and does not search Kick's pages
for one.

Centrifugo translates newline-batched replies and publications into the same
internal event envelope. Command acknowledgement waits are bounded. The
client answers an empty JSON ping with an empty JSON pong if the server
requests pongs and no error is pending. It requests anonymous tokens through
`realtime/auth/connection` for connection and lease renewal. The transport
omits these tokens from its diagnostics. For an expiring lease with a
positive integer lifetime in seconds, it schedules renewal at 80% of that
lifetime. The transport drains buffered input before checking the
schedule, so a delayed read can postpone renewal past expiry.

For [Centrifugo JSON](https://centrifugal.dev/docs/transports/client_protocol),
this client treats an error reply to a pending command as retryable only
when `temporary` is the boolean `true`. Other command rejections stop the
live loop. A `disconnect` or `unsubscribe` push stops the loop for integer
codes 3500–3999 and 4500–4999. Other or missing codes allow a retry.
Those ranges apply only to pushes. A WebSocket close frame with the same
status takes the reconnect path. Retryable failures raise `ConnectionError`.
Connection setup and the live receive loop apply the request's retry limit
with separate attempt counts. Terminal rejections raise `KickRealtimeRejected`
and bypass both.

Both negotiated providers use one-second socket and queue receive polls,
bounded subscription waits, and idle watchdogs. Diagnostics count invalid
frame shapes for both transports. Only Pusher captures invalid wire shapes
as opt-in samples. Raw Centrifugo frames can contain tokens. Unsupported
event names can be sampled after dispatch receives a decoded envelope.
Counters include provider connections,
confirmed public subscriptions, snapshot polls/failures, WebSocket frames, and
synthetic REST frames separately. These fixed counters are retained in manifests.

Channel snapshots supply public livestream status, title, category, follower
count, and chat settings. `kick.com/current-viewers` supplies viewer counts for
the current livestream. These are polled observations with receive timestamps,
not private push events. Viewer-count text summaries include the count when the
snapshot contains a single nonnegative integer count, including zero (for
example, `[channel metadata] Viewer count: 42`). An empty public REST viewer
snapshot displays `[channel metadata] Viewer count: offline` when the channel
metadata explicitly has no livestream.
JSONL preserves the empty payload and records `metadata.offline: true` for these
snapshots. Changes between offline and live status emit a viewer snapshot even
if both counts are empty. Other empty or unrecognized snapshots retain the
`[channel metadata] Viewer count` label without assuming a count. JSONL retains
the `viewer_count` message type and its original summary and payload.
Public lifecycle events retain their complete payload under `metadata.data`,
plus event name, channel, and
source. A provider entity ID is not used for deduplication because successive
state updates may share it.
Compact gifts preserve `gifted_total`, `gifter_total`, and `chunk_details` under
`metadata.kick_event.data`; normalized `quantity` counts recipients in that
chunk, preventing the overall gift total from being counted once per chunk.

Frames with missing or non-string event names are counted as unsupported and
skipped before event dispatch; malformed names do not terminate live capture.

Private account, points, notifications, ads, age verification, and
`private-livestream` update feeds remain outside anonymous coverage. Public
metadata polling supplies snapshots of livestream changes. Reconnect history
recovers chat and the current pin; the public APIs do not provide equivalent
history for arbitrary lifecycle events, so transitions during an outage can be
missed. Category changes and reader failures stop further socket reads and
drain accepted publications, including decoded Centrifugo frames and frames
waiting for queue space. The consumer receives accepted REST snapshots and
publications before the reconnect or access error. A separate polling stop
signal prevents new observations after reconnect or cancellation without
interrupting that publication drain. A stalled HTTP poll does not hold terminal
error delivery after the socket readers finish. Close signals and briefly joins
the polling worker and logs at debug level if the worker is still running after
the 0.2-second join. An in-flight request can overlap the replacement transport.
The worker retains its session and closes it in its final cleanup after the
request returns.
Setup metadata uses a separate setup-local session, closed by that request's
owner in `finally`; cancellation never waits for the setup request or closes its
session from another thread. The polling worker constructs and closes its own
fresh session on that worker thread, reusing only the channel metadata rather
than a native HTTP handle. This also releases thread-local curl-cffi handles on
their creating thread. Snapshot polling may miss transitions between polls.
Long in-flight HTTP requests can outlive cancellation. Automatic live
verification flags incomplete deadline accounting, truncated reconnect
windows and uncovered time for review. Offline inspection needs the run's
`--debug-log` for these checks. With only the JSONL file it can check the
records but cannot reconcile them with the live counters. Reconciliation
subtracts counted deadline-prefetched records from emissions before
comparing them with persisted records.

The default filter remains `messages`.
Live URLs cannot seek with `start_time` or `end_time`; use a VOD or clip URL.

### Live diagnostics

Debug HTTP records include resource, origin, response status (or
`transport_error`), and monotonic request duration for channel/history API
requests, public channel/viewer polls, realtime negotiation, and anonymous token
requests, including renewal. They omit URLs, headers, request/response bodies,
client identities, and tokens.

Each live `Chat` exposes this schema in `chat.diagnostics`. Debug run summaries
retain it on success and failure. Run manifests select bounded integer counters
from it. Automatic live inspection uses in-memory run counts and diagnostics;
the offline inspector uses the debug summary for reconciliation.

| Field | Meaning |
| --- | --- |
| `websocket_frame_count` | Decoded socket event envelopes |
| `control_frame_count` | Recognized connection, subscription, and heartbeat controls |
| `parsed_event_count` | Events successfully normalized by the parser |
| `unsupported_event_count` | Unrecognized event names skipped by dispatch |
| `unknown_message_type_count` | Chat payloads with an unrecognized subtype |
| `malformed_event_count` | Known events rejected for malformed payloads |
| `malformed_event_type_counts` | Bounded per-type malformed-event counts |
| `invalid_websocket_frame_count` | Invalid frame JSON or envelope shapes |
| `websocket_reconnect_count` | Successful reconnects after temporary connection failures |
| `pusher_error_count` | Pusher error events |
| `pusher_key_recovery_count` | Historical name for successful reconnects after recoverable Kick provider errors |
| `pusher_connection_count` | Opened negotiated Pusher connections |
| `centrifugo_connection_count` | Opened negotiated Centrifugo connections |
| `public_state_poll_count` | Successful public channel metadata polls |
| `public_state_poll_failure_count` | Channel metadata or viewer poll failures handled by deferring the poll |
| `public_subscription_count` | Confirmed public feed subscriptions |
| `synthetic_frame_count` | Event envelopes generated from REST snapshots |
| `preloaded_emitted_count` | Emitted startup history and current pin records |
| `startup_backfill_emitted_count` | Emitted initial connection history and refreshed pin records |
| `history_recovery_failure_count` | Incomplete startup or reconnect history retrievals |
| `live_emitted_count` | Emitted socket and REST snapshot records |
| `reconnect_backfill_emitted_count` | Emitted reconnect history and current pin records |
| `reconnect_backfill_truncated_count` | Reconnect windows starting after the last chat checkpoint |
| `reconnect_backfill_truncated_microseconds` | Sum of positive gaps between the checkpoint and the rounded history start |
| `preloaded_duplicate_count` | Initial history and pins suppressed by ID |
| `preloaded_filtered_count` | Initial history and pins excluded by filters |
| `startup_backfill_duplicate_count` | Startup recovery records suppressed by ID |
| `startup_backfill_filtered_count` | Startup recovery records excluded by filters |
| `reconnect_backfill_duplicate_count` | Reconnect recovery records suppressed by ID |
| `reconnect_backfill_filtered_count` | Reconnect recovery records excluded by filters |
| `live_duplicate_count` | Socket and synthetic REST events suppressed by ID |
| `live_filtered_count` | Socket and synthetic REST events excluded by filters |
| `live_pending_count` | One parsed live event awaiting a delivery decision during recovery, otherwise zero |
| `last_websocket_frame_timestamp` | UTC receive microseconds of the last decoded WebSocket frame |
| `last_rest_snapshot_timestamp` | UTC receive microseconds of the last synthetic frame from a changed public REST snapshot |

Run manifests include each source's last receipt time once it has delivered
a frame. Socket and REST frames share one sequence. If the local clock
repeats or moves backwards, the service assigns the previous receipt time
plus one microsecond. Provider timestamps are independent of this sequence.
Successful channel metadata polls count even when the snapshot is unchanged.

### Dedup and filtering

Before yielding, the live service:

- deduplicates against a bounded `_SeenMessageCache`
  (`_KICK_LIVE_SEEN_MESSAGE_LIMIT = 10_000`) keyed on `message_id`
- filters through configured message groups and types via `MessageFilter`

Each record reaching this step counts once for its source. The first copy of
a filtered ID counts as filtered. A repeat while the ID remains cached counts
as a duplicate. Overlaps removed while assembling history never reach this
step. Only live decisions reconcile with `parsed_event_count`. A confirming
text event can remain pending when capture stops during a backfill yield.
Deadline prefetch is separate and applies to records already emitted.
When verification runs after a user interruption during backfill, automatic
inspection and offline inspection with the run log both report
`run_interrupted`. That stop explains the pending event. Other findings
still require review.

### Startup recovery

The primary chat acknowledgement or first primary text message triggers
reverse history retrieval before that message is emitted. A primary frame
names the `chatrooms.{chatroom_id}.v2` channel. Global feed
acknowledgements, REST snapshots and frames with a missing or different
channel cannot trigger recovery or advance its progress. Messages in such
frames are still delivered unless filtered or already seen. If the connection
drops before confirmation, the first confirmation on the replacement
connection still counts as startup.

The service takes the latest provider timestamp from preloaded history
before deduplication and filtering. It excludes the current pin and uses
capture startup if no timestamp is available. It clamps this checkpoint
to the ten seconds ending at startup, then rounds down to a whole second.
The query can therefore reach almost eleven seconds before startup. It
spans setup even when negotiation takes longer than ten seconds, subject
to the [recovery limits](#recovery-limits). Startup records no gap.

### Reconnect

On `ConnectionError` the receive loop closes the transport. If a stop has
already been requested, the loop returns. Otherwise it logs a debug line
before checking the retry limit, so this line can precede `RetriesExceeded`.
With attempts left, the loop waits before trying to reopen and resubscribe.
The debug line takes the form
`Kick WebSocket disconnected unexpectedly (scope=chat, protocol=centrifugo,
close_code=1001); reconnecting: ...`. `scope` is `chat` for the chatroom
connection or `global` for the channel-event connection. `protocol` is the
negotiated `centrifugo` or `pusher` transport. `close_code` is the numeric
status from the server's WebSocket close frame. Without a valid peer
status, `close_code` is `unavailable`. That includes reconnects triggered
by a push, a protocol timeout or a temporary command error. Missing scope
or protocol appears as `unknown`. The exception message follows these
fields. Built-in WebSocket close handling omits the peer's reason text.

A recoverable provider error allows one reconnect within the retry budget
until another socket event parses into a message. A second provider error
before then ends the capture. The reconnect renegotiates the primary chat
connection. It also renegotiates the global connection if the filter accepts
any non-text event type, including when all types are selected. A successful
reconnect does not identify the cause of the error. Recovery waits for the
primary chat feed acknowledgement or a primary text message.

Both startup and reconnect use the later of local confirmation time and
estimated provider time as the inclusive query end. Each primary message
with an integer provider timestamp updates the estimate, including the
confirming message. The service adds the latest difference between provider
and receipt time to the local clock. Differences over ten seconds in either
direction reset the adjustment to zero. A missing or invalid timestamp
leaves the adjustment unchanged.

Reconnect uses the newest provider timestamp from earlier primary chat
messages or chat history. If none exists, it uses the last parsed primary
message's receipt time. Other feeds, REST snapshots and HTTP current pins
do not advance this checkpoint. The confirming message advances progress
only after the service chooses the window.

The default reconnect window starts ten seconds before the earlier of the
two clocks. A checkpoint strictly between that start and the earlier clock
narrows the window to start at the checkpoint. The service rounds
the start down to a whole second before measuring any positive gap from
the checkpoint. A gap can include quiet time before disconnection. Zero
does not prove coverage. For example, a future provider timestamp can
advance the checkpoint even when its clock adjustment is discarded.

### Recovery limits

Startup and reconnect each allow 100 reverse pages and 10,000 raw records.
Retries of one page share a page slot. Reaching either limit is allowed if
retrieval finishes there. Truncating a page or needing another page beyond
the limits makes recovery incomplete.

The service follows empty pages with a continuation cursor. It rejects a
repeated nonempty message list or an attempt to request a cursor twice.
When consecutive cursors both contain only ASCII digits, the next value
must be numerically smaller.

An ordinary reverse history failure increments `history_recovery_failure_count`
and retains the newest pages already collected. Automatic inspection and
offline inspection with the run log flag the failure even if output parity
passes. A later reconnect may start past the missing interval.

After either success or an ordinary failure, the service tries one preload
refresh. It adds messages from the refresh within the recovery window until
the combined list reaches 10,000 parsed records. Reverse history takes
precedence for matching nonempty IDs.
The service sorts recovered messages by timestamp and then emits any usable
refreshed pin, subject to deduplication and filtering. An ordinary refresh
failure leaves the reverse results intact and does not increment the
history failure counter.

Cancellation detected during collection or refresh discards the buffered
results. Cancellation checks between pages and after a failed request
prevent further requests or retry prompts. A `KickResourceLimit` during
collection or refresh stops capture before the buffer is emitted.

## Replay Capture Details

VOD and clip chat use `api/v2/channels/{id}/messages`. Reverse pagination
passes the returned cursor unchanged and emits the selected history from a
bounded-memory spool with individual record readback. Replay follows empty
pages with continuation. Retrieval fails on a repeated nonempty message
list, an attempt to request the same cursor twice or a non-decreasing
pair of ASCII decimal cursors. Replay also enforces separate
[cursor and spool limits](#resource-limits).

The final debug summary includes the protocol, page and record counts,
selected/observed timestamps, HTTP status totals and latency, and an explicit
termination reason. Deadline cancellation is checked between requests and
through hashing, record preparation, classification, encoding, and readback.
An in-flight fetch remains subject to configured HTTP timeouts and retry policy.
Routine `max_messages` closure preserves its message-limit outcome and does not
invalidate successfully collected history.

Replay uses the same UTC timestamp for ordering, window selection, and output.
A timestamp without a time zone is treated as UTC. An invalid timestamp or a
date that overflows during UTC conversion increments `malformed_timestamp`.
The downloader skips that record and continues the page. It subtracts the
recording or clip origin in integer microseconds before converting the offset
to seconds.

### Resource limits

`max_messages` limits chronological output. Reverse history collection has
its own limits. A `KickResourceLimit` stops the affected operation. During
live preload, history recovery, socket processing or replay collection it
stops capture and leaves history incomplete. Periodic public polls defer
instead. Oversized web clip or source-VOD metadata can trigger the
[clip fallback](#clips), which must satisfy its own response limits.
Kick bounds decoded HTTP bodies before JSON parsing. Its curl-cffi path also
limits the encoded body after HTTP transfer framing.
The smaller HTTP limit applies to channel, VOD and clip metadata, public
snapshots, and realtime negotiation and token responses. String escaping and
hashing use bounded chunks, and the spool checks expansion limits before writing.

| Resource | Limit |
| --- | --- |
| WebSocket payload per completed data message, including interleaved controls | 8 MiB |
| WebSocket frames per completed data message | 4,096 |
| Centrifugo entries per batch | 4,096 |
| Centrifugo queued publications | 4,096 |
| Merged socket publication queue | 1,024 frames and 64 MiB of wire payload |
| Decoded history HTTP response | 8 MiB |
| Decoded metadata, snapshot, or realtime HTTP response | 2 MiB |
| Encoded curl-cffi HTTP body | Corresponding decoded limit plus 64 KiB |
| Serialized replay record, including newline | 16 MiB |
| Serialized replay page | 64 MiB |
| Total replay spool | 512 MiB |
| Replay pages | 100,000 |
| Raw replay records | 10,000,000 |
| Characters per replay cursor | 4,096 |
| Cumulative retained cursor bytes | 8 MiB |

The [MCP server](mcp-server-guide.md) keeps replay pages in memory, without a
spool on disk, and its own [limits](mcp-server-guide.md#limits) are lower. There
a `KickResourceLimit` always ends the call, also where a capture would go on.

Forward `start_time` queries are capped and can omit messages within a
five-second interval on busy channels. The returned cursor
is not a forward continuation token: converting it into the next query start
skipped most messages in an observed recording. All history recovery now uses
reverse cursors within its page and record limits. Curated dense-page fixtures
and real-client composition tests document the capped-response failure.

Replay messages include `time_in_seconds` and `time_text` relative to the VOD
or clip origin. Request-relative bounds do not reset that origin. Absolute
`timestamp` values and provider metadata remain in JSONL.

For recoverable shutdown checkpoints and automatic JSONL/TXT verification, see
[the CLI guide](cli-usage.md#replay-checkpoints-and-output-verification).

## Message Groups and Types

`constants.py::MESSAGE_GROUPS` maps `--message_groups` names to normalized
message types:

| Group | Message types |
| --- | --- |
| `messages` | `text_message` |
| `subscriptions` | `subscription`, `gifted_subscriptions` |
| `activity` | `chat_message_sent`, `channel_subscription`, `activity_feed` |
| `moderation` | `user_banned`, `user_unbanned`, `message_deleted`, `chat_clear` |
| `pins` | `pinned_message`, `pinned_message_deleted` |
| `hosts` | `stream_host` |
| `polls` | `poll_update`, `poll_deleted` |
| `channel` | `stream_started`, `stream_stopped`, `chat_moved`, `chat_settings_changed`, `chatroom_updated`, `channel_metadata`, `subscriber_count_updated` |
| `rewards` | `reward_redeemed` |
| `kicks` | `kicks_gifted`, `kicks_gifted_deleted` |
| `leaderboards` | `gifts_leaderboard_updated`, `kicks_leaderboard_updated` |
| `goals` | `goal_created`, `goal_updated`, `goal_progress_updated`, `goal_achieved`, `goal_canceled` |
| `events` | `event_participant_joined`, `event_participant_left` |
| `drops` | `drops_campaign_started` |
| `viewers` | `viewer_count` |
| `predictions` | `prediction_created`, `prediction_updated` |

The default message group surfaces only `messages`. Use `--message_groups all`
for full-spectrum diagnostics, or pass a comma-separated subset such as
`messages,subscriptions,moderation` when only selected non-text events are
needed. `all` is the shared unfiltered selector rather than an entry in the
site-specific group map. Kick `celebration` chat payloads remain in `messages`
because they carry user-authored chat text; their subscription-renewal details
remain available as structured JSONL metadata.
TXT shows the total-month count before the badges and author's name, for example
`[Subscribed for 9 months]`, with `month` for one. Celebrations without a
total-month count keep the ordinary chat rendering.

Supplemental public feeds preserve `App\Events\ChatMessageSentEvent`,
`App\Events\ChannelSubscriptionEvent`, and `App\Events\NewActivityFeedEvent`
as `chat_message_sent`, `channel_subscription`, and `activity_feed` in the
opt-in `activity` group. `App\Events\NewSubscriberUpdatedEvent` becomes
`subscriber_count_updated` in `channel`. Select `activity,channel,subscriptions`
or `all` to retain these alongside canonical subscription events.

An observed subscription produced all four supplemental frames as well as a
canonical `SubscriptionEvent`. Supplemental frames keep their own message
types and receive-time IDs, preserving each feed occurrence without emitting
additional `subscription` records or guessing identity from usernames and time
proximity. JSONL retains the entire decoded payload in `metadata.data`, with
the original event name, channel, and source alongside it. Nested provider
timestamps stay in that payload; top-level `received_timestamp` records arrival.
TXT labels each feed and shows the available username, action, subscription
months, activity type, or subscriber count. Counts are snapshot totals, not
increments. Missing optional details leave a labeled notice.
Subscriber counts and month counts render only for nonnegative integers,
including zero; malformed values stay in JSONL but are omitted from TXT.

`tests/fixtures/kick/subscription_activity_recorded.json` retains curated raw
event envelopes from the eight-minute live capture on 2026-10-17. Its provenance
records source sample hashes, synthetic identity replacements, and the separately
reconstructed matching canonical subscription frame. Composition tests cover
both data encodings, both canonical/supplemental arrival orders, group filtering,
exact TXT/JSONL parity, and clean live-inspection accounting.

### Prediction text and compact console display

Prediction creation and update notices show `Question`, the provider's `State`,
and each outcome's vote count in provider order. Counts use comma grouping and
singular/plural vote labels. A total is shown only when all supplied outcomes
are objects with nonnegative integer `vote_count` values, including zero.
Malformed or missing counts show `votes unknown`; missing outcome titles use
`Outcome N` based on their original list position. Non-object outcomes are
skipped and prevent a total. A `RESOLVED` prediction shows a winner only when
its nonblank `winning_outcome_id` exactly matches one outcome ID. Popularity
never determines the winning outcome. Missing details retain the event label.

`--compact_console` (or `run(..., compact_console=True)`) optionally suppresses
unchanged `prediction_updated` displays on stdout. The extractor selects
prediction snapshots with a nonblank string ID.
Creation notices always display and refresh the cached state. Updates with
missing question/state fields, empty/malformed outcomes, untitled outcomes or
invalid counts also always display and refresh that state. Shared runtime code
compares the
entire decoded prediction payload with its latest value for that ID, using an
LRU cache of at most 128 fixed-size fingerprints per run. It preserves creation
notices, changed states, transitions back to earlier states, and other messages.
Unserializable state remains visible and clears the compact cache. Eviction can cause an old state
to display again. `--quiet` takes precedence. Capture files, per-type counts,
message limits, and verification retain their normal behavior; the mode does
not rate-limit changing updates or alter raw events.

`tests/fixtures/kick/predictions_recorded.json` preserves observed active,
locked, resolved, and creation payloads from the 2026-10-17 capture. It retains
counts, timestamps, outcome order and the explicit winner association, with
synthetic identifiers and titles. Formatting tests compose both wire-data
encodings through dispatch, formatting, file writes and exact parity; compact
console tests compose the runtime with both capture writers.

Kick TXT replies include `[replying to NAME]`, preferring the parent author's
display name and falling back to their name. When only a parent message or
thread ID is available, TXT uses `[reply to message ID]`. Ordinary messages
retain their existing rendering; JSONL retains the full reply context.

Kick's default text formatter labels subscription, pin, host, and moderation
events. Empty-message events such as deletions and chat clears render bracketed
notices rather than blank lines. Live WebSocket events without a valid provider
`timestamp` retain a distinct UTC-microsecond `received_timestamp`; the Kick
formatter uses it only as a fallback and marks it `[received]` in TXT.
Ban notices add `(permanent)` or `(temporary)` when Kick supplies that
classification. Temporary notices also show the available duration in minutes
and expiration time in UTC. Older records without a classification keep the
plain ban notice. JSONL retains the structured ban metadata.
For captured `kicks_gifted` records, TXT shows `[Kicks gifted]`, the sender,
amount in Kicks, gift name, and attached message when present. This notice uses
the same `[received]` fallback marker; JSONL keeps the separate receive time
and original gift metadata.
Gifted-subscription TXT notices include `Gifted subs: N` when
`metadata.quantity` is a nonnegative integer or an ASCII decimal string.
Missing or invalid counts are omitted; zero remains visible. For compact gift
events, this is the number of recipients in the current delivery chunk, not the
overall batch total or the gifter's cumulative total. Any message is retained.

Leaderboard TXT notices show at most the first three supplied entries per period.
Kicks rankings use the weekly, monthly, and lifetime `gifts_*` lists whose
matching `*_enabled` flag is boolean `true`. Subscription-gift rankings use
`weekly_leaderboard`, `monthly_leaderboard`, and `leaderboard`, labeled Weekly,
Monthly, and Overall. These lists do not require enable flags. For each absent
subscription ranking field, the formatter also accepts the corresponding enabled
`gifts_*` list. Quantities use comma grouping and are labeled `Kicks` for
`kicks_leaderboard_updated` and `gifts` for `gifts_leaderboard_updated`. Entries
retain provider order; missing names, invalid or negative integer quantities,
and disabled or unusable periods are omitted. A valid empty list displays
`empty`. JSONL keeps every original entry and flag. Goal TXT notices show
nonnegative integer `current_value` and `target_value`, the goal `type` label,
and a string `status` when available. A missing current value with a valid target
displays `target N` rather than guessing zero. Goal events without usable details
keep their event label. Summaries stay on one physical line through the shared
formatter's text sanitization and do not modify event payloads.

Compact subscriptions containing only `chatroom_id`, `username`, and `months`
retain the username and month count; empty-array pin deletions emit an ID-less
provider state change as `[Pinned message removed]`. Both receive namespaced
IDs derived from their live receive timestamp so JSONL records remain complete.
Preloaded history plus VOD and clip replay do not receive this live-arrival
field.
AI-moderated deletion notices append `[AI moderated]` and any violated-rule
labels, while ordinary deletion notices stay compact.
When the original message is cached, deletion notices also append its author
name and text, for example `[Message deleted: ID] [AI moderated] (rules: hate)
Author: Original text`. JSONL retains these values in
`metadata.deleted_message_text` and, when available,
`metadata.deleted_message_author`; the deletion event's `message` stays empty.
The per-chat FIFO cache stores only message IDs, normalized text, and author
names from preloaded history, live messages, and reconnect backfill, including
text messages excluded by output filters. It survives reconnects and holds up
to 10,000 messages with a 16 MiB budget for retained strings and their Python
object overhead; entry/container overhead is additional and bounded by the
message limit. Oldest entries are evicted when either limit is reached, and a
single message exceeding the byte budget is skipped without truncation.
Messages never received, empty text, and evicted or oversized entries retain
the existing ID-only deletion notice. This cache applies to live chat only.
Poll events are live-only and opt-in through `polls` or `all`. Kick does not
supply IDs or provider timestamps for the observed poll frames, so both event
types receive monotonic, namespaced receive-time IDs and
`received_timestamp`. Poll updates preserve each changing state rather than
deduplicating by title. TXT updates show the title, each option's votes,
one-decimal percentages when the complete vote total is positive, the total,
and remaining seconds when available. Zero-vote polls omit percentages;
incomplete vote counts display `votes unknown` and omit totals and percentages.
Missing option labels fall back to `Option` plus the option ID or its one-based
position. Deletions remain `[Poll deleted]`. JSONL retains the structured option
and vote data.

## Cloudflare Dependency

The REST endpoints sit behind Cloudflare. `http_session.py` uses a three-tier
session strategy for the client-owned transport. Standard installations include
all three dependencies; the fallbacks also keep degraded or partial
environments diagnosable:

1. **curl-cffi with its current Chrome TLS impersonation alias** — tracks the
   dependency's supported browser identity without a stale version pin.
2. **cloudscraper** — JS-challenge solver for simpler challenges (used if
   curl-cffi cannot be imported).
3. **Plain requests session** with browser-like headers — last resort when
   neither specialized backend can be imported.

The package requires curl-cffi 0.17.1 or later. The offline transport checks
require libcurl 8.23.0 or later. When the corresponding decoders are
available, they also require at least Brotli 1.2.1 and Zstandard 1.6.0.
They exercise the session's native identity, gzip, Brotli and supported
Zstandard decoders directly. Standard installations require certifi
2026.11.20 or later.
Curl-cffi also honors custom CA configuration and can select Python's default
trust store. Refresh any configured operating-system or custom bundles
separately; upgrading certifi does not replace those stores.

Kick JSON requests through curl-cffi set a single `Accept-Encoding: gzip`
header, overriding custom encoding preferences for those requests. They accept
uncompressed replies or one complete gzip member. The client checks its
checksum, size and end of stream before parsing JSON. A truncated member,
trailing data or a second member on HTTP 200 raises `KickServerError` under
the existing retry policy. An empty, stacked or unsupported coding on HTTP 200
raises `KickError` without an HTTP retry. Repeated encoding fields are framing
errors. The client never falls back to automatic decompression.

The native client discards cookie changes on framing, decoding, text and size
failures, redirects and HTTP 423. Cookie updates precede JSON schema checks.
On overflow, a bounded decoded prefix may still
identify an HTML challenge. The client requires a verified body for
subscriber-only and forward-history JSON checks. A corrupt body on HTTP 429
or 5xx preserves status handling and the parsed `Retry-After` delay.

### HTTP response handling

API, anonymous negotiation and public snapshot requests share
`api_client.py::_classify_response`. It rejects redirects (`3xx`) as
`KickServerError` without following them and maps HTTP 423 to
`KickCountryBlocked` before inspecting the body for challenges.

Next, `_body_looks_like_challenge` checks a verified body or a retained
overflow prefix. After leading whitespace, a case-insensitive `<html` or
`<!doctype html` prefix is enough. A `text/html` content type also qualifies
when the body contains a recognized Cloudflare marker. A match raises
`CaptchaChallengeRequired` even on statuses such as 404, 429 and 503.
Check endpoint availability and access restrictions before attributing a
denial to IP reputation. The client does not try every installed backend.

For responses that pass those checks, status handling precedes any deferred
body error.

| Response | Result |
| --- | --- |
| Forward history `400` or `422` with `errors.start_time` in verified JSON | `KickForwardHistoryRejected`, even if the field is empty |
| Video `403` with matching canonical UUID, `is_private: true` and `status: subscriber_only` in verified JSON | `KickVideoRestricted` stops VOD replay but allows the public mobile metadata fallback for clips |
| Other `403` | `CaptchaChallengeRequired` |
| Channel lookup `404` | `UserNotFound` |
| Video `404` | `KickVideoNotFound`, which triggers the website lookup for a missing legacy video |
| `429` or `5xx` | `KickServerError` |
| Other non-`200` status, including clip and history `404` | `KickError` |

Channel lookup, connection setup, reverse history and replay metadata
requests retry transient errors within the configured budget. A country
block stops channel lookup, setup and replay. Live capture handles some
failed requests separately.

- Preload and pin refresh try once. Ordinary errors, including a challenge
  or country block, leave the live feed available. Failed reverse history
  recovery increments `history_recovery_failure_count` when capture continues.
- Periodic snapshot polls defer ordinary request failures, oversized
  responses and HTTP 423. They increment `public_state_poll_failure_count`.
  An HTTP 403 or recognized challenge ends capture without incrementing
  that counter.
- An HTTP 423 during Centrifugo lease renewal can trigger one reconnect
  within the retry budget. Another provider error before the next parsed
  socket message ends capture. REST snapshots do not reset this count.
  An HTTP 423 during renegotiation or the initial lease request stops
  capture immediately.

The isolated REST transport follows the downloader's proxy configuration. With
no explicit proxy it also preserves the backend's normal environment-proxy
behavior. Set `proxy=""` to disable it. When configured with a cookie file,
`ChatDownloader` rejects selected non-loopback proxies
[during construction](python-api-reference.md#downloaderconfig).

## Common Failure Points

The Kick stack is most sensitive to changes in:

- anonymous realtime negotiation, which supplies each Centrifugo endpoint or
  Pusher application key and cluster
- Pusher event names and the double-encoded `data` payload shapes
- Cloudflare bot-protection on the REST endpoints
- channel/video metadata structure (`chatroom.id`, `livestream`, `start_time`,
  `duration`)
- web clip metadata identity, source-VOD, channel, `vod_starts_at`, and
  `duration` fields, plus mobile fallback `data`, `started_at`, and channel
  fields
- divergence between official webhook schemas and live Pusher payloads; the
  official docs are schema hints, not authoritative contracts for the Pusher
  path

When debugging Kick breakage, inspect modules in this order:

1. `api_client.py` — REST status mapping and challenge detection
2. `http_session.py` — optional backend selection and session setup
3. `realtime_connection.py` — anonymous connection negotiation and token requests
4. `public_transport.py`, `centrifugo_transport.py`, and `websocket_transport.py`
   — public subscriptions, framing, heartbeats, snapshots, and reconnect signals
5. `constants.py` — endpoints and event/group maps
6. `live_service.py` or `replay_service.py` — service-layer orchestration
7. `parsing/events.py` and per-event parsers — dispatch and field assembly

## Debug Sample Capture

Kick can capture sanitized diagnostic samples for unsupported event names,
unknown chat-message types, malformed event/preloaded payloads, Pusher errors,
and invalid Pusher WebSocket shapes. Capture requires both debug logging and explicit
opt-in:

```bash
CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1 \
chat_downloader "https://kick.com/xqc" --logging debug
```

For clean-run schema review, a second opt-in allows three capture attempts
per normalized event type and source for successfully parsed frames. WebSocket
frames use `kick-websocket-frame-` labels, and synthetic frames from public
REST snapshots use `kick-rest-snapshot-` labels. Per-run attempt bounds
survive reconnects and exclude Pusher control, unknown, and malformed frames.

Replies, emote-bearing text, and badge-bearing text each have an additional
independent three-attempt quota under `text-shape-in-reply-to`,
`text-shape-emotes`, and `text-shape-badges` labels. Shape detection uses the
normalized reply, emote, and author-badge fields. These quotas add up to nine
attempts per source per run. The current REST snapshots carry public state
and viewer counts. A single WebSocket text frame can qualify under multiple
labels. All quotas span reconnects, run before deduplication and message
filtering, and retain the shared capture opt-in, redaction, and private-file
requirements. Failed writes consume an attempt. Shared per-label limits can
reduce the number of new samples when reusing a directory in one process.

Example:

```bash
CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1 \
CHAT_DOWNLOADER_CAPTURE_KICK_FRAMES=1 \
chat_downloader "https://kick.com/xqc" --logging debug
```

Set `CHAT_DOWNLOADER_DEBUG_SAMPLE_DIR` to retain samples in a chosen private
directory. With debug sampling enabled, CLI and public API retrieval preflight
this directory before opening a provider session. Existing directories must be
owned by the current user, have mode `0700`, and not be symlinks; an unsafe
directory stops retrieval with an actionable error before sampling quotas are
consumed. Missing directories are created privately. Each write still checks
directory and file safety. Most anomaly labels allow ten unique payloads per
process and directory.

For unsupported event names, the label uses the part after the last backslash.
The sampler lowercases the label, replaces runs outside `a-z` and `0-9` with a
hyphen and strips leading and trailing hyphens. Names with the same nonempty
normalized suffix share a three-sample limit. The group has ten slots in
total, shared with missing and non-string event names.

If the suffix disappears during normalization, the label and group both use
`kick-unknown-event`. Each new sample needs two slots in the same counter,
one for the group and one for the label. The label limits that counter to
three during this check, so at most one such sample can be saved. Two slots
already in use block it entirely.

The shared sanitizer masks known sensitive values before writing private
`0600` files. Filenames can include normalized event names and samples can
contain public chat content. Check both filenames and contents before sharing
or promoting a sample into `tests/fixtures/kick/`.

Compact live `StreamHostEvent` payloads carry `host_username`, `number_viewers`,
`chatroom_id`, and optional `optional_message` without an event ID. Valid shapes
receive a namespaced `kick-stream-host:` ID based on monotonic receive-time
microseconds. JSONL preserves host/viewer metadata and a separate
`received_timestamp`; no provider timestamp is invented. TXT includes the host,
viewer count, and any optional message. Existing wrapped host payloads keep
their provider IDs and timestamps. Blank IDs are rejected rather than repaired.

The default Kick TXT format displays `channel_metadata` snapshots as
`[channel metadata] Followers: <followers_count> Title: <session_title> Start_time: <start_time>`,
using the current follower count and livestream fields and omitting missing or
empty fields. Follower counts appear even while the channel is offline, including
zero counts; they are snapshot totals rather than changes since the previous
snapshot. Only nonnegative integers and ASCII decimal strings are displayed as
follower counts; malformed values are omitted. Start times
use UTC `YYYY-MM-DD HH:MM:SS`; invalid start times are omitted. Each snapshot
stays on one physical line and retains the `[received]` timestamp marker when
no provider timestamp is available. JSONL preserves the full metadata object,
including stream details, viewer and follower counts, chat settings, IDs, and
thumbnail URLs when present.

For offline inspection of a completed all-groups live capture, run:

```bash
uv run python scripts/inspect_kick_capture.py capture.jsonl --debug-log debug.log
```

This detects recorded parser drops as well as output/diagnostic count gaps;
it supplements exact TXT/JSONL parity. See the
[capture inspection workflow](development-workflow-guide.md#kick-capture-inspection)
for report and exit-code semantics.

For live capture, `--verify_output` automatically runs this inspector after
shutdown using the same record checks and counter reconciliation without a
debug log. The content-free report appears in the run result, debug summary,
and manifest under `provider_inspection`; `review` or `error` fails the run
even when JSONL/TXT parity passes. Offline-channel chat uses the same behavior.
Partial captures after retrieval errors are inspected while preserving the
original error. Kick VOD and clip verification remains parity-only: replay
inspection uses the offline command with one debug log per appended run.

## Testing

The Kick suite is offline by default. The WebSocket connector, frame iterator,
and HTTP session are injectable, so the live and replay paths run without
network access. Injected transports follow the same recovery rules as negotiated
ones. Build a fake chat frame that must drive recovery with `primary_frame`, which
sets its channel; `pusher_frame` leaves the channel out. Fixtures live under
`tests/fixtures/kick/`; shared fakes live in `tests/kick_helpers.py`.

`kicks_gifted_event_recorded.json` retains an observed gift payload from a live
JSONL capture. Its provenance records the source line and hash, replaced user
identity and chat text, and the event envelope reconstructed from JSONL
metadata; the original wire encoding was not retained. The formatting suite
dispatches this fixture as both decoded and JSON-encoded event data before
checking gift details and the `[received]` timestamp marker in TXT.

To add coverage for a new event type:

1. Add a raw fixture under `tests/fixtures/kick/`.
2. Add the event name to `constants.py` (`*_EVENT`, `EVENT_NAME_MAP`, and the
   relevant `MESSAGE_GROUPS` entry).
3. Write the parser under `parsing/` and register it in
   `events.py::_PARSER_DISPATCH`.
4. Add a parser unit test and run `make ci`.

### Public realtime validation

Choose a currently active public channel with people posting in chat. Replace
`your-active-channel` with its slug when running the strict realtime check:

```bash
KICK_TEST_CHANNEL=your-active-channel \
  uv run pytest -q tests/test_kick_network.py --run-network
```

Without `KICK_TEST_CHANNEL`, the test skips before making a request. A configured
channel that Kick cannot find fails the check. Kick challenge blocks and a
realtime HTTP 403 are environmental skips. The test requires confirmation of
the public socket subscription and receipt of an application publication. A
missing confirmation and a confirmed subscription without a publication produce
different failures. History and REST-recovered records cannot prove delivery.

The CLI smoke matrix accepts the same `KICK_TEST_CHANNEL` setting or an explicit
`--channel`, which takes precedence. It requires `--run-network` and a fresh
`--artifacts` directory. The directory is created with mode `0700`. Keep its
captures and logs private and use the aggregate report to share results.

### External replay validation

`tests/test_kick_recorded_replay_unit.py` composes the real metadata client,
reverse paginator, parser, and recording-relative timing against curated
responses from a public Sam recording. The fixture retains four cursor-linked
pages, same-second messages, two records before the selected window, emotes,
and string-encoded reply metadata. Its provenance records the source URL,
capture time, original page counts and hashes, and all curation steps.

The external replay check requires an explicitly selected contract because
Kick assets can expire. A contract contains a VOD or clip URL, its matching
recording ID, relative start/end, independently observed message IDs and
timestamps, and plain-text probes. Clip bounds are relative to the clip start.
The Sam network example uses a different recording from the offline fixture.
Its provenance records when the history was checked in both directions.
The offline tests also compare the bundled examples' offsets with their UTC
origins. While the selected Sam VOD or Destiny clip remains available, run
the corresponding contract.

```bash
KICK_TEST_REPLAY_CASE=tests/fixtures/kick/replay_network_case_sam.json \
  uv run pytest -q tests/test_kick_replay_network.py --run-network

KICK_TEST_REPLAY_CASE=tests/fixtures/kick/replay_network_case_destiny_clip.json \
  uv run pytest -q tests/test_kick_replay_network.py --run-network
```

This test uses the `network_environment` scope because the asset must be
configured and refreshed. The CI replay job selects only `network_replay`.
For a clip, the test checks the same contract again with primary source-VOD
lookup disabled and the mobile and website endpoints live.
Before reading chat, each clip check compares the resolved UTC origin with
the timestamp minus the clip offset of an independently recorded message.
If the source VOD expires, the fallback to `started_at` can shift both
boundaries. Verify the source metadata and renew the example with a clip
whose VOD is still available. For a message mismatch with an unchanged
origin, compare fresh forward and reverse history before updating the contract.
Without a configured contract it reports a skip; with one, expired assets,
challenge blocks, missing messages, and protocol failures fail the check.

### Renew the external example

Choose a recently completed public VOD or clip with a chat-active interval.
For a clip, derive the UTC origin independently from the source VOD start
and the clip offset. Use clip-relative offsets in the contract and select
known messages close to both clip boundaries. For a VOD, replace the selected
slug, website video ID, and inclusive recording offsets in the example below.
These commands use Bash, GNU `date`, `jq`, and direct `curl-cffi` HTTP
requests. The temporary directory stores private responses.

```bash
umask 077
kick_case_dir=$(mktemp -d)
slug=sam
video_id=01a28de4-48b0-772b-bdfd-2efb9ced2c31
begin=714
end=734

kick_get() {
  uv run python -c 'import sys; from curl_cffi import requests
response = requests.get(sys.argv[1], impersonate="chrome", timeout=20)
response.raise_for_status()
sys.stdout.buffer.write(response.content)' "$1"
}

kick_get "https://kick.com/api/v2/channels/$slug" > "$kick_case_dir/channel.json"
channel_id=$(jq -er --arg slug "$slug" 'select(.slug == $slug) | .id' "$kick_case_dir/channel.json")
metadata="https://web.kick.com/api/v1/channels/$channel_id/videos/$video_id"
kick_get "$metadata" > "$kick_case_dir/video.json"
origin=$(jq -er --arg id "$video_id" --argjson end "$end" '
  .data | select(.id == $id and .status == "public" and .is_live == false and .duration >= $end)
  | .start_time' "$kick_case_dir/video.json")
origin=$(date -u -d "$origin" '+%FT%T.%6NZ')

history="https://kick.com/api/v2/channels/$channel_id/messages"
cursor=$(date -u -d "$origin + $((end + 1)) seconds" '+%s%6N')
kick_get "$history?cursor=$cursor" > "$kick_case_dir/reverse-$cursor.json"

for ((offset=begin; offset<=end; offset+=5)); do
  start_time=$(date -u -d "$origin + $offset seconds" '+%FT%TZ')
  kick_get "$history?start_time=$start_time" > "$kick_case_dir/forward-$offset.json"
done
```

The metadata start time is the UTC origin. The first reverse cursor is the
inclusive end in Unix microseconds plus one second. If the first reverse
page does not reach a message earlier than the selected start, read the
page's `.data.cursor` and repeat the reverse request. Stop after crossing
the start or reaching a page with no cursor. A repeated cursor or an empty
page with continuation leaves completeness unverified.

The forward requests cover consecutive five-second windows using UTC
`YYYY-MM-DDTHH:MM:SSZ` start times. Check that each response covers its
requested window. Treat a page with 25 or more messages as potentially
truncated. If a page may be incomplete or the two directions disagree,
choose a quieter interval.
If Kick returns HTTP 403 or a challenge page, retry from a network where
the public endpoints are accessible.

Filter both sets to the inclusive window and compare exact message IDs,
UTC timestamps, and text. In the contract, store timestamps as Unix
microseconds and `time_in_seconds` as seconds since the replay origin.
Keep a few innocuous text probes keyed by their expected IDs. Record the
asset URL, capture time, and source endpoints, then run the test against
your curated contract before updating the checked-in example. Keep raw
responses private. The test requires chronological timestamps and exactly
one occurrence of each expected ID. Same-second messages can arrive in any
relative order.

For external validation, capture a bounded window with `--require_complete`,
`--verify_output`, `--run_manifest`, and debug logging, then inspect it with
`scripts/inspect_kick_capture.py`. Compare all selected IDs and timestamps
against separate HTTP history requests and confirm text probes directly from
those responses. Keep raw responses privately, review their contents, and
promote only curated fixtures. API agreement establishes correct retrieval of
the history Kick currently supplies; it cannot prove that every original live
message was retained by the provider.

## Replay audit diagnostics

For each VOD or clip run, the manifest's `provider_diagnostics` includes
the counters recorded during that run. `pages` includes `empty_pages`.
For fully processed pages, `raw_records` is the sum of `skipped_records`,
`filtered_records`, `duplicate_records`, and `selected_records`. An error or
interruption during page processing can leave the raw count above that sum.
`emitted_records` counts messages yielded by the provider, including any
later suppressed by a checkpoint. Counters absent from the summary are
omitted from the manifest.

Replay summaries break down `skipped_records` into
`before_start`, `after_end`, `malformed_timestamp`, `malformed_object`, and
`parse_error` reason counts. `selected_records` counts eligible buffered records
before message limits or checkpoint overlap suppression. Expected boundary
exclusions do not imply parser loss. Collection progress is emitted at info
level, with page/record counts, elapsed time, and the earliest timestamp on the
current page; no message content is logged.

`scripts/inspect_kick_capture.py capture.jsonl --debug-log run.log` detects replay
summaries and reconciles raw, skipped, filtered, duplicate, selected, emitted,
and written counts independently of live Pusher accounting. It reports transport
statuses, selected/observed time bounds, termination and parity.
The inspector compares bounds in integer microseconds. An `empty_window`
summary may omit `history_complete`, but an explicit `false` or any nonzero
replay page or record count requires review. Older runs that set the flag to
`false` even for an empty window will therefore be flagged for review.
The inspector reconciles records that Kick emitted but a deadline excluded
from output, using each run's `prefetched_after_deadline_count`. A run whose
`deadline_prefetch_count_complete` is false requires review, because its count
is only a lower bound. So does a nonzero count on a run that did not stop at a
deadline. Logs without these fields count as zero and complete. For appended
replay output, repeat `--debug-log` with every run log in append order. Each log
must contain exactly one summary. Missing runs cause accounting mismatches;
incomplete captures require review even when their JSONL/TXT parity passed.
Logs alone cannot authenticate archive provenance or provider completeness.

The generic `--require_complete` and `--run_manifest` controls are documented in
[CLI usage](cli-usage.md#replay-completion-and-run-manifests). Reverse pagination
and duration-derived VOD cutoffs remain authoritative; progress and metadata
notices do not change traversal behavior.
