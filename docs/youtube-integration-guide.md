# YouTube Integration Guide

How the YouTube integration works in `chat-downloader-fork`. For maintainers and
advanced users who need a reliable mental model of the capture pipeline.

## What It Covers

The YouTube implementation is responsible for:

- matching supported YouTube URLs
- discovering channel, handle, custom-user, playlist, and live-page targets
- loading video metadata and chat bootstrap state
- selecting live chat versus replay chat
- polling continuation endpoints
- parsing platform actions into normalized message dictionaries

Primary entry point:

- `src/chat_downloader/sites/youtube/extractor.py`

Public site methods are assembled from focused mixins and include
`get_chat_by_video_id`, `get_chat_by_clip_id`, `get_chat_by_channel_id`,
`get_chat_by_user_id`, `get_chat_by_custom_username`, `get_chat_by_handle`,
`get_user_videos`, `get_playlist_items`, `get_video_data`, and `generate_urls`.

Main implementation areas:

- `src/chat_downloader/sites/youtube/`
- `src/chat_downloader/sites/youtube/parsing/`

## End-to-End Flow

The normal YouTube flow is:

1. Match the incoming URL to a supported YouTube target.
2. Resolve a channel, user, or handle `/live` shortcut to the canonical video
   ID so video-specific playability errors remain visible.
3. Choose the [first bootstrap attempt](#watch-page-bootstrap) from the
   video type, active profile and current cookies.
4. Try the alternate path for eligible bootstrap failures on regular videos.
5. Extract video details, playability information, client config, and initial
   chat continuation hints.
6. For page bootstrap, load the chat page when continuation hints permit to
   recover the active `Top chat` and `Live chat` tokens.
7. Build [chat headers](#header-and-auth-preparation), including authorization
   when the downloader can select a SAPISID variant.
8. Poll the private InnerTube chat continuation endpoint.
9. Parse actions into normalized chat messages.
10. Continue until replay data ends, live continuations stop, or the caller
   reaches a configured limit.

## Module Guide

### Bootstrap and metadata

- `extractor.py`: top-level `YouTubeChatDownloader`
- `video_initialization.py`: video bootstrap plus initial chat continuation
  recovery
- `video_metadata.py`: metadata helpers
- `playability.py`: YouTube error-screen, popup, and replay-availability
  checks mapped to downloader exceptions
- `video_status.py`: canonical internal video-status parsing boundary;
  delegates to `video_status_helpers.py` (`_determine_status`,
  `_determine_video_type`, `_extract_continuation_info`) and
  `video_status_models.py` (`VideoDetails`)
- `discovery.py` selects channel and handle tabs, parses listing items and
  generates live-page test URLs.
- `chat_users_router.py`: channel/user/handle routing and direct `/live`
  shortcut resolution
- `discovery_playlists.py` validates playlist URLs and selects and parses
  playlist items.
- `helpers.py` prepares the browse request and yields the first page and
  subsequent pages for both kinds of listing.

### Request construction

- `client_context.py`: request headers and client context construction
- `client_challenges.py`: shared challenge hints and response classification
- `bootstrap_diagnostics.py`: eager bootstrap attempt and profile diagnostics
- `client_requests_bootstrap.py`: InnerTube `player` and `next` requests.
  Mobile profiles can try these first for non-clip videos. They also serve
  as a fallback for watch-page bootstrap.
- `client_requests_initial.py`: initial request helpers
- `client_requests_continuation.py`: continuation request helpers
- `client_requests_errors.py`: HTTP, JSON, CAPTCHA, and retry classification
  for continuation requests
- `client_auth.py`: cookie initialization, SAPISID cookie parsing, and auth
  header derivation

### Continuation loop

- `chat_streams.py`: site-level chat entry methods
- `continuation.py`: cohesive live/replay polling loop, request-profile
  fallback, response handling, and action iteration
- `continuation_helpers.py`: state, timing, filter, request-body, and URL helpers
- `chat_users_router.py` and `chat_users_retrieval.py`: optional chat-user
  lookup routing and retrieval helpers
- `continuations.py`: continuation parsing models and utilities
- `message_pipeline.py`: filtering and action-to-message pipeline boundary
- `live_timing.py`: live receipt-time fallback, capture-relative timing, and
  `live_timing` diagnostics
- `paid_events.py`: bounded per-run paid-event cache for sparse tickers
- `capture_inspection.py`: automatic and offline JSONL timing and manifest diagnostics

### Parsing

- `parsing/actions_router.py`, `parsing/actions_handlers_parser.py`, and
  `parsing/actions_handlers_validation.py`: action routing, parsing, and
  validation
- `parsing/message_content_badges.py`,
  `parsing/message_content_text_parser.py`,
  `parsing/message_items_content_parser.py`,
  `parsing/message_items_video.py`, and `parsing/message_links.py`: message
  content, links, video metadata, and shared normalization helpers
- `parsing/modern_elements.py` and `parsing/modern_text.py`: mobile model,
  attributed-text, and UTF-16 inline-image adapters
- `parsing/__init__.py`: package-level parsing surface; focused modules own the
  implementations directly

## Capture Behavior

### Watch-page bootstrap

Clips always start with the clip page. Regular videos try the watch page
first unless the active profile is Android or iOS and the sign-in cookie
check fails. The check looks for a nonempty `LOGIN_INFO` and at least one
nonempty SAPISID variant (`SAPISID`, `__Secure-1PAPISID` or
`__Secure-3PAPISID`) in scope for `https://www.youtube.com/`.

The page can provide the following information.

- `ytInitialData`
- `ytcfg`
- playability metadata
- initial continuation hints

Initial data can come from a dedicated `yt-initial-data` script containing a
JSON object or from the legacy `ytInitialData` assignment. A valid dedicated
script takes precedence. Malformed or empty script data falls back to the
assignment. The watch page and chat page decode complete assignment objects,
so JavaScript-like text inside a JSON string is preserved. The watch page
reads the player response the same way.

For [request headers](#header-and-auth-preparation), nonempty
`USER_SESSION_ID` and `DELEGATED_SESSION_ID` strings take precedence over
their respective values in `DATASYNC_ID`. Visitor data comes first from the
active InnerTube client context, then top-level `VISITOR_DATA`, then
`responseContext.visitorData` in the configuration.

Available player and chat evidence determine whether the target is live, replay,
post-live, or unavailable. Incomplete metadata can leave status unknown.

For regular videos on Android and iOS, a failed sign-in cookie check selects
InnerTube `player` and `next` first. This avoids the mobile watch redirect
and its incompatible initial-data layout. Both direct and fallback
InnerTube bootstrap requests ask for compact JSON with `prettyPrint=false`.
This reduces whitespace in large `next` responses without dropping fields.
The 16 MiB decoded body limit still applies.

During direct mobile bootstrap, `VideoNotFound` (HTTP or API error 404)
and `CaptchaChallengeRequired` stop the attempt without trying the watch
page. Other HTTP errors, transport failures, decoding errors, and incomplete
responses such as a missing video ID trigger a watch-page attempt. If the
direct bootstrap succeeds but returns a different video ID, the identity
check raises `ParsingError` without a watch-page attempt.

Mobile premieres can omit broadcast timestamps and report `isLiveContent=false`.
When the chat renderer explicitly sets `isReplay=true`, a non-live premiere is
classified as a finished replay and uses the replay continuation endpoint.
Explicit live, upcoming, and post-live processing states keep their own status.

When watch-page bootstrap raises `CaptchaChallengeRequired` or `ParsingError`,
regular video targets can fall back to InnerTube `player` and `next` even
if the cookie check passed. Debug logs identify the final page host
using a fixed safe vocabulary, and the fallback warning names the exception
class without printing its text or redirect URL. The fallback preserves the
active request profile and builds a minimal `ytcfg`. Desktop bootstrap uses the
primary `liveChatRenderer` token when present. Mobile bootstrap preserves explicit
Top/Live filter tokens: its primary renderer can select Top chat, so it cannot
replace an explicit Live token or supply a missing view. This fallback supports
live and replay video targets; clips remain on the normal page bootstrap because
clip time ranges are page-specific.

Clip replay start and end times are relative to the clip. The downloader
restricts the requested window to the clip bounds before translating it to
parent-recording time. A requested window entirely outside the clip yields no
chat messages.

Unavailable clips can return a confirmation popup without player metadata.
That popup raises `VideoUnavailable` before status inference or profile
rotation; it is a terminal provider result rather than an incomplete bootstrap.

Initial-page, bootstrap, browse, and chat requests share challenge detection,
including `/sorry/index` in a response URL, body, or API error message. Recognized
challenges stop that request's retry loop with `CaptchaChallengeRequired`; the
watch-page owner can still activate its documented InnerTube fallback. Ordinary
HTTP retry rules remain endpoint-specific.

A player error screen containing `playerCaptchaViewModel` is retained across
request profile changes. If bootstrap ends without usable chat metadata, the
screen takes precedence over age and playability errors. The resulting exception
is catchable as both `CaptchaChallengeRequired` and `VideoUnavailable`.

Channel and user chat methods accept either `ChatRequest` or a parameter
dictionary, normalized before lazy retrieval starts. On each pass, channel
chat lookup considers at most the first five entries from `get_user_videos`
with `video_type="live"`. It checks for `LIVE` or `UPCOMING`
and skips ignored IDs within those five. When a pass finishes, even after
a chat ends normally, the downloader waits 30 seconds before checking again.
A `/live` shortcut instead resolves a video directly.

`get_user_videos` itself lists parsed entries without the five-entry limit or
the chat filters. It raises `UserNotFound` unless `tabs` is a nonempty list.
It compares the first selected tab's title with the requested type after
lowercasing both. A mismatch raises `NoVideos`. With no selected tab, the
listing is empty after request validation. Channel discovery handles legacy
grid videos and `shortsLockupViewModel`, using the Shorts reel endpoint for
the video ID and overlay metadata for title and view count.

Playlist discovery reads the first selected tab's list sections. If none is
selected, it looks for a renderer on the first tab object. It supports
`playlistVideoRenderer` and video `lockupViewModel` items, including modern
continuation items. Playlist links and items nested in menus or sidebars are
excluded from video enumeration.

Both listings take videos and the next token from the first usable list on
each continuation page. They try append commands, then reload commands,
then legacy lists. A token alone can advance the listing. No next token
ends it normally. Before another request, a repeated token stops iteration
with a debug message. A warning reports a stop with a token still pending
after 1,000 continuation pages or five consecutive continuation pages with
no parsed videos. The initial page counts toward neither limit.

Public `get_playlist_items()` accepts HTTPS `/playlist` URLs from `youtube.com`,
`www.youtube.com`, or `m.youtube.com`, with exactly one nonempty playlist ID.
It canonicalizes the request to `www.youtube.com` before any authenticated
request; userinfo, nonstandard ports, foreign origins, and invalid IDs fail
before transport. Initial pages follow at most five same-origin HTTPS redirects;
provider API requests reject redirects. Matched HTTP channel `/live` shortcuts
are reconstructed as canonical HTTPS requests before credentials are sent.

Shared YouTube/Twitch HTTP requests enforce a 16 MiB decoded limit before
HTML or JSON parsing. The [shared HTTP reader](python-api-reference.md#chatdownloader)
checks gzip and deflate completion and rejects unsupported or stacked codings.
A second 32 MiB HTTP-wire quota includes headers and chunk framing, even when
compressed input produces no output. Exceeding either limit raises `ParsingError`.
Responses are released on success, redirect rejection, decode errors, deadline
expiry, and timed-worker cancellation; a failed request does not close its
reusable session.

Each request has one monotonic completion budget equal to the configured
connect plus read timeouts, shared across redirects even through the exposed
Requests session. Socket reads retain the configured inactivity timeout while
checking completion and worker cancellation at intervals no longer than 0.1
seconds, including header/chunk framing, SOCKS negotiation, and nested TLS reads
through HTTPS proxies. Retained urllib3 retry backoff/`Retry-After` waits and
blocking pooled-connection acquisition use the same budget and cooperative stop
checks. Unused intermediate retry bodies are closed, not drained into memory.
No background body-reading helper is spawned. User-supplied callbacks and hooks
must terminate cooperatively themselves; the transport does not preempt them.
Platform DNS resolution remains synchronous: deadline expiry and cancellation
are checked after it returns, not by spawning resolver threads.

The policy covers host-specific adapter mounts as well as scheme defaults.
Standard Requests adapter TLS contexts, retry configuration, and pool settings
are preserved. Custom senders, response builders, connection readers, retry
implementations, or pool policies whose resource bounds cannot be enforced fail
explicitly before transport. Short-lived custom adapter and pool classes are
not retained by strong global registries.

Populated unknown discovery renderers produce an aggregate debug diagnostic and
bounded `youtube-unsupported-discovery-items` samples when capture is enabled,
so parser drift can be distinguished from an empty list.
Channel discovery skips non-video lockups and lockups without a usable video ID.
Malformed thumbnail badges are ignored while valid live/upcoming badges remain
available for classification.

`generate_urls` yields watch URLs for integration tests from YouTube's live
discovery page. The videos on the page come first, each ID once. The items of
each linked playlist follow and can repeat earlier URLs. Items whose `video_id`
is missing, empty or not a string are skipped. `get_user_videos` and
`get_playlist_items` can still return such items when they come from legacy
`videoRenderer` and `playlistVideoRenderer` entries.

### Chat-page continuation recovery

Page bootstrap attempts to load the live chat or replay page when the watch
response supplies a reload token and status is known. Direct InnerTube bootstrap
already supplies normalized continuation hints and skips this enrichment.
Each bootstrap profile attempt can make its own chat-page request.

When YouTube explicitly marks a video as members-only and supplies neither
usable chat submenu tokens nor a chat-page reload token, bootstrap raises
`VideoUnplayable` with YouTube's reason. This access restriction does not
trigger the missing-token warning, a `--testing` pause, or a request-profile
switch. If YouTube supplies a usable continuation, bootstrap can still use
it to retrieve chat.

The final InnerTube fallback retries failed `player` and `next` operations
independently within the request budget; a successful `player` response is not
downloaded again when `next` fails. Chat-page enrichment uses the same bounded
transient retry policy. Terminal access errors are not retried.

This matters because the watch page alone is not always enough to choose the
right continuation reliably, especially when both `Top chat` and `Live chat`
views exist.

### Header and auth preparation

For chat polls and browse continuations, any selected nonempty
[SAPISID variant](#watch-page-bootstrap) suffices to generate
`Authorization` and `X-Origin`, even without `LOGIN_INFO`. The downloader
generates `Origin` independently and takes account and client fields from
the configuration. It omits missing client names and versions.

Chat setup and continuation profile changes replace managed session headers.
The downloader restores explicit values for managed names and any other
headers it generates in that step, matching names case-insensitively.
Browse continuations for channels and playlists pass headers per request.
Each generated value takes precedence over the same session header for that
request, even when the session value was set explicitly.

| Header | Chat | Browse continuations |
| --- | --- | --- |
| `Authorization` and `X-Origin` | Each poll refreshes the pair. Clearing cookies removes generated values on the next poll. Explicit overrides still apply. | Generated values take precedence when a SAPISID variant is available. |
| `Origin` and `User-Agent` | Explicit values take precedence. | Each request supplies `Origin` and uses the client context's `User-Agent` when present. |
| `X-Goog-Visitor-Id` | A response can replace even an explicit header without changing the request body. A profile change can regenerate the header from the configuration and restore an explicit override. If the configuration lacks visitor data, the received value can persist. | A new visitor token updates both the header and the body for the next request. |
| `Content-Type` and `Referer` | Chat setup sets `application/json` and the initial page URL even if explicit values were supplied. | The browse header builder leaves both fields to the session and HTTP client. |

If the sign-in cookie check passed at startup, the downloader warns once
when the check fails after a GET or POST returns. Clearing cookies or adding
conflicting values can trigger this warning. It does not establish that
YouTube rejected the session.

### Continuation polling and parsing

Each InnerTube continuation request carries the token and client context.
When a polling position is available, `currentPlayerState.playerOffsetMs`
trails it by 5,000 ms with a floor of zero.

- Replay uses the requested numeric start time, clamped at zero. Without a
  start time the field is absent. Later replay action offsets track progress
  without advancing this request position.
- Live requests omit the field until an emitted message supplies a usable
  source timestamp. The position tracks the largest capture-relative offset
  seen so far, with a floor of zero.

YouTube can suggest a delay before the next poll. The parser converts numeric
and integer-string hints to integer milliseconds, truncating fractions toward
zero. A missing hint, a boolean, a failed conversion or a negative result
selects the fallback of five seconds for live chat or one second for replay.
Replay continuations usually omit the hint. Delays are clamped to 0.5–15
seconds for live chat and 0.5–8 seconds for replay.

`youtube_replay_poll_interval` overrides the hint and fallback for replay,
including `post_live`. The override is rounded to the nearest millisecond.
Faster polling can be rate-limited. Polling delays are separate from HTTP
connect/read timeouts.

Continuation request debug logs identify the source of click tracking as
`continuation`, `bootstrap`, or `none` without printing the tracking value.

When retrieval runs inside a timed worker, polling waits and in-progress HTTP
response reads wake on shutdown and unwind the provider before another poll.
Connection establishment still uses its bounded connect timeout; response-body
progress cannot keep a stopped worker running indefinitely.

Exact replay pages are remembered under their request and advertised next tokens,
using up to 128 token/page aliases. Repeated stale responses are suppressed before
action emission; changed payloads at equal replay offsets, repeated occurrences
within one page, and distinct terminal pages remain deliverable. Suppressed
responses retain continuation handling and count as no progress even when
continuation tokens alternate.
`replay_repeated_page_count` counts these responses; request and poll totals
still include them.

Channel discovery retains a delivery suffix for up to five videos and 10,000
accepted event occurrences per video across child failures and reacquisition.
Matching identified events in a reacquired child's bootstrap prefix are
suppressed. Message/action kind and substantive payload distinguish events;
capture-relative presentation timing does not. The first new identified event
ends overlap suppression, preserving later repeated occurrences and replacement
revisions. Failed videos are not blacklisted. Child processing, request, and error
totals accumulate across restarts; `channel_overlap_suppressed_count` records
bootstrap events withheld from outer capture.

Actions then pass through the message pipeline, which:

- filters by requested message groups and message types
- applies replay time-range filtering
- maps YouTube-specific payloads into the shared output schema
- adds timing metadata when enough context exists

## Live and Replay Semantics

### Live streams

For live streams, polling continues until:

- YouTube stops returning usable continuations
- the caller hits `max_messages`, `timeout`, or `inactivity_timeout`
- an unrecoverable error occurs

If a live message has an integer source timestamp and lacks both
`time_in_seconds` and `time_text`, the provider fills both fields. It floors
the timestamp to milliseconds and subtracts the stream's capture start.
The derived offset is negative exactly when the source timestamp predates
capture, in any batch. Messages in the starting millisecond have offset zero.
An existing value or even a null entry for either field prevents this step.

Message output preserves provider arrival order. Original timestamps may move
backward within a poll, and an initial pinned banner can substantially predate
capture; neither observation alone establishes message loss.

When live polling starts, the provider publishes a content-free `live_timing`
group in capture diagnostics. The debug run summary and the run manifest
include it without `--verify_output`. Replays and live runs that fail before
polling omit the group. The fields hold nonnegative integers and use UTC
microseconds for timestamps.

- `capture_start_timestamp`: the wall-clock baseline taken before the first
  continuation request. Capture-relative `time_in_seconds` uses the same
  baseline.
- `stream_count`: `1` for a video capture. Channel and handle captures add one
  for each discovered stream that began polling.
- `batch_count`, `first_batch_received_timestamp`, and
  `last_batch_received_timestamp`: accepted continuation batches and the
  receipt times of the first and latest one. A batch is a structurally valid
  continuation response, including an empty response and the final response
  that ends the chat. HTTP retries, rejected initial requests, and incomplete
  responses that cause a profile fallback are not batches. The receipt time is
  the same value that fallback records in that batch carry as
  `received_timestamp`. Both receipt fields and all three `initial_batch_*`
  counts are absent until a batch arrives.
- `initial_batch_emitted_count`: records that the first batch emitted after
  message-group filtering. It is `0` when the first batch is empty. Records
  from later batches never count as initial, even when they predate capture.
- `initial_batch_pre_start_source_timestamp_count` and
  `initial_batch_received_timestamp_fallback_count`: the first batch's records
  with a source timestamp before capture start, and its records that use the
  receipt-time fallback. The receipt time cannot tell us how old a web gift
  or other untimed record was. These counts alone cannot size the backlog.
- `pre_start_source_timestamp_count` and `max_pre_start_age_microseconds`:
  records from any batch whose source `timestamp` is earlier than
  `capture_start_timestamp`, and the largest such gap. A pinned banner can make
  this gap days long.
- `max_later_pre_start_age_microseconds`: the largest pre-start gap among
  records after the first batch. A few seconds here is ordinary delivery delay
  for messages sent just before capture started.
- `received_timestamp_fallback_count`: records without a source timestamp that
  received the batch `received_timestamp` instead.
- `source_timestamp_backstep_count`, `source_timestamp_backstep_over_1s_count`,
  and `max_source_timestamp_backstep_microseconds`: how often a source
  timestamp is earlier than the previous source timestamp in emission order,
  how many of those steps exceed one second, and the largest step. Records
  without a source timestamp are skipped. Viewer engagement notices are also
  skipped because YouTube stamps the startup welcome notice with the response
  time, after the backlog it follows. Sub-second backsteps are ordinary
  YouTube interleaving; on 2026-12-11 the median step was 84 ms.

The provider counts the records it emits. Stopping early can leave more
emitted records than written records. Each update publishes a new copy of
the group without message text, identifiers, continuation tokens or request
headers.

For channel and handle captures, totals and maximums span all polled streams.
Until a batch arrives, the capture start comes from the latest stream to
begin polling. The first stream to receive a batch supplies the capture start,
first receipt and `initial_batch_*` fields from then on. The last receipt
comes from the most recent stream to receive a batch.

YouTube `--verify_output` and the offline inspector recompute pre-start,
fallback and backstep fields from JSONL. The synthetic `chat_ended` record
gets no receipt fallback and is excluded from timing inspection. Without a
manifest the offline inspector returns `null` for `run_accounting`. With run
accounting, `live_timing_mismatches` is `null` unless all of these hold.

- The run has `live_timing` for one polled stream.
- The prior record count and the suppressed channel overlap count are zero.
- `emitted_message_count` equals the file's record count excluding `chat_ended`.

A limit or deadline alone does not prevent comparison. Equal counts cannot
establish that the same events were written. Review any field names listed in
`live_timing_mismatches`. An empty list means the compared fields agree.

`--start_time` and `--end_time` do not apply to live captures. YouTube warns,
reports a null `effective_window`, and polls without a requested
`playerOffsetMs`. Channel and handle captures follow the same rule and warn
once, not once per discovered stream. Use `--timeout` to limit a live capture.

Live console and TXT output use the original message's UTC clock time,
including seconds (`01:21:15`), with the default and `24_hour` formats.
Replay output still uses elapsed video time. JSONL preserves the original
microsecond `timestamp` and capture-relative timing fields. When a provider
timestamp is absent or null on an emitted live action, the provider adds
the batch's `received_timestamp`. Default live formatting marks it
`[received]`. This supplies neither source timing nor a replay offset.

Channel and handle discovery retain the configured provider and formatter while
metadata resolves. Live-format selection uses the resolved status at rendering
time, so discovered streams use the same clock and receipt-time policy as
direct video URLs. Custom format names and user-installed formatters are retained.

The live and replay action loops retain `poll_count`, `processed_action_count`,
`emitted_message_count`, and `non_emission_counts` in capture diagnostics.
`poll_count` includes polls whose action processing started; action totals
include the consumed prefix of a poll interrupted by a capture limit.
Deadline prefetch can make provider totals exceed the records delivered
to output. Consult the manifest's deadline accounting
before comparing provider totals with `message_count`.
Unparsed actions and invalid messages increment `parse_error` for live chats
as well as replays. Known control actions and intentional filtering are
counted separately from parsing loss.

After a terminal continuation, the loop can emit a synthetic `chat_ended`
record if the message filter accepts it. When delivered, it contributes to
the run count but comes after action processing, so it does not increase
`emitted_message_count`. Checkpointed captures omit that marker.

The commerce-balance UI control uses an `elementsCommand` containing only
`executeJsFunctionCommand`, with the `updateCommerceTokenBalance` function and
`update_token_balance_command` module. Both identifiers must have the captured
16-character lowercase hexadecimal version suffix, and the only data field
must be a nonempty `functionArguments` string. This recognized control is counted
as a known ignored action; its opaque arguments remain uninterpreted. Other
elements commands, malformed controls, and mixed command envelopes retain
unknown-action diagnostics and parsing-loss accounting.
The curated `youtube-commerce-balance-control.json` fixture preserves the
captured command shape and identifier hashes, with tracking and opaque argument
values replaced by placeholders and unrelated response actions removed.

Continuation diagnostics count requests, actual retry attempts after the
first attempt of each poll, HTTP error responses, network errors, and JSON
decoding errors. These exclude bootstrap requests and profile switches; a
new request after a profile switch begins a fresh retry budget. Terminal
failures remain counted even when the retry budget is exhausted.

Separate `bootstrap_request_count`, `bootstrap_http_error_count`,
`bootstrap_network_error_count`, `bootstrap_fallback_count`, and
`bootstrap_profile_switch_count` counters cover watch/player/next/chat-page
bootstrap calls, including page retries and fresh bootstrap during capture.
`continuation_profile_switch_count` covers polling profile changes. Diagnostics
also retain `initial_request_profile`, `active_request_profile`, and the chosen
`chat_view` label. The selected continuation determines whether the view is
`Top chat` or `Live chat`. Polling the replay endpoint adds the `replay`
suffix when the provider's label omits it. Each capture owns its setup counters,
including calls that fail before a chat is returned, while bootstrapping a candidate video for
a channel capture, or during continuation recovery. A new retrieval starts with
its own counters even when the provider session is reused. Once a chat is
returned, its diagnostics include failed attempts during iteration. The run
result, debug summary, and manifest retain the capture's counters after sessions
close.

The offline [YouTube capture inspector](development-workflow-guide.md#youtube-capture-inspection)
reports these counters alongside missing source timestamps, zero-offset mobile
records, and record/type-count reconciliation without printing chat content.
YouTube `--verify_output` runs the same inspector after output closes, including
video, clip, and channel/handle retrieval. Its report is retained in
`provider_inspection`; findings or inspection errors fail the verified run even
when JSONL/TXT parity passes. Resume accounting includes verified prior records
in the total, checks the newly appended records against the current run's
message-type counts, and retains known prior parser loss. Missing mobile
timestamps remain observations.

### Replays and completed streams

For replay content, the loop uses replay offsets and a `TimeRangeFilter` to
support `start_time` and `end_time`. Before-start actions remain skippable
across continuation-page boundaries because dense chats can require more than
one response to reach the requested offset. Those pages must still advance the
continuation token or their greatest replay offset; repeated stale responses
eventually trigger the bounded no-progress guard.

The end boundary is inclusive. A message past it normally stops retrieval
even if its type is excluded, so an empty paid-only window can end without
waiting for a paid event. The filter treats a missing `time_in_seconds` as
zero before adding the clip start, if any. Paid-cache enrichment precedes
both filters.

YouTube can send a zero-offset replay notice before negative preroll messages.
For a negative end time, the downloader skips a message that would stop the
replay if its wrapper offset is zero, its time is missing or its time is zero
or less. A positive display time with no valid wrapper offset can stop the
replay. A negative clip-relative end is handled separately as described above.

Replay wrappers expand one inner action at a time in source order. Each
sibling reached inherits the wrapper's valid timing and counts separately in
diagnostics, including the one that stops retrieval. Repeated records are
not deduplicated. Unparsed siblings, including tracking metadata alone, and
messages missing a renderer type count as parsing loss. Neither prevents
processing later siblings.
Processing does not mutate raw response actions, preserving replay-page identity.
The singular `process_action` and `process_pipeline_action` helpers reject
multi-inner wrappers; direct consumers can expand them with
`parsing.actions_router.iter_action_occurrences`.
The multi-inner regression fixture is synthetic, not captured provider evidence.

Replay progress and action timing read `videoOffsetTimeMsec` from the wrapper
only when it is a string that parses as a finite, nonnegative number.
Positive offsets provide authoritative millisecond precision. Pinned replay
banners retain the wrapper offset rather than replacing it with the older pinned
message's displayed time, including during checkpointed captures. At the zero
preroll floor, nested renderer display timing remains authoritative so signed
negative paid and ticker items stay aligned. Malformed offsets fall back to
the renderer's display timing instead of aborting the replay or replacing
valid nested timing.

Item parsing applies the clip offset once after merging nested renderer timing.
Poll creation, update and close actions keep the wrapper time when supplied
and do not generate `time_text`. The range filter still adds the clip start.
For clips starting after zero, this can admit polls before the requested start
or end retrieval early even when polls are excluded.

An emitted replay message without a source `timestamp` receives `timing` only
when `time_in_seconds` is a finite number, excluding booleans. The object sets
`offset_source: "provider_replay"` and `absolute_timestamp_available: false`.
Its `zero_offset_ambiguous` flag is true when the emitted time is zero after
any clip adjustment. Mobile responses may collapse preroll timing to zero.
The downloader leaves missing timestamps unset instead of deriving them from
the broadcast start.

With diagnostics enabled, the first such message per retrieval triggers a
warning. `replay_timestamp_missing_count` counts messages given `timing` and
`replay_zero_offset_without_timestamp_count` counts those at zero.
These observations do not establish record loss or fail completion checks.

Resume checkpoints retain signed replay offsets. A negative resume boundary
starts polling at the zero preroll floor while retaining the signed presentation
filter. Boundary overlap accounting distinguishes message and action types and
their occurrence counts, preserving paid/ticker pairs sharing an ID and offset.
Unparsed actions and invalid replay messages count as known record loss
for completion reports; known control actions and requested filters do not.

`NoChatReplay` means the current response did not offer replay chat or
the continuation API reported replay disabled. A disabled-chat notice on
the watch page can instead raise `ChatDisabled`. The response alone cannot
establish whether replay will be available later.

### Request profiles and fallback

`request_profile` can select `youtube_web`, `youtube_android`, or
`youtube_ios`. The CLI and Python API both carry this through
`DownloaderConfig`. The shared configuration also accepts `twitch_web`, which
is a Twitch header preset rather than a YouTube client profile. Names outside
these four presets raise `ValueError` during configuration.

When `auto_profile_fallback` is enabled, initial bootstrap rotates YouTube
profiles when an `UNPLAYABLE` response contains only a generic reason such as
`Video unavailable` or `The page needs to be reloaded.` A more specific
response, such as a country restriction, stops rotation. The continuation loop can
also rotate profiles after repeated incomplete continuation payloads. The
fallback logic lives in `video_initialization.py` and `continuation.py`;
profile headers and InnerTube context adjustments live in `client_context.py`
and `request_profiles.py`.

When player broadcast fields are missing, a chat renderer with an explicit
replay flag establishes the replay surface as `post_live` until player metadata
confirms a stable archive; it cannot certify strict completion or resume. A live
renderer with a reload token establishes live status. Conflicting chat evidence
remains unknown. Missing player fields alone do not establish a past
premiere. Unknown status triggers bounded profile fallback when enabled, then
fails before selecting an endpoint if no response establishes live or replay
status. A non-clip request retains its requested video ID when the player omits
it, while mismatched player IDs still fail validation.

Applying a profile skips explicitly configured header names. Subsequent
[chat and browse requests](#header-and-auth-preparation) can still change
which values are sent. A custom User-Agent or client header can conflict with
the profile fingerprint and cause HTTP 400. Retry with profile defaults to
isolate the conflict.

InnerTube bootstrap uses the same request-profile context fields
when constructing its `player` and `next` payloads. Continuation-loop profile
fallback remains separate and still handles incomplete chat-poll responses
after bootstrap has succeeded. Empty response objects, non-object JSON roots,
and absent, empty, or non-dictionary live-chat continuation blocks enter the
bounded request retry and profile-recovery path. A nonempty block with an empty
action list is valid. The parser skips malformed continuation entries when a
later entry has a usable token. A malformed action or continuation container,
or a continuation list with unusable chat entries and no valid token, enters
profile recovery before the page can emit messages. Individual non-object
actions count as parse losses. Invalid color values are omitted from rendered
messages. Invalid or overflowing pacing hints use the default delay.
The continuation loop allows up to three profile fallback attempts across
incomplete responses and rejected initial requests combined. Progress resets
the consecutive no-progress count and leaves the fallback count unchanged.
Generic unplayability in an InnerTube bootstrap is checked even when `next`
exposes tokens, so unusable Web replay tokens do not bypass profile recovery.

Channel and playlist browse continuations surface terminal HTTP/API errors;
an error response is not treated as successful exhaustion of the listing.

A first live, upcoming, or replay chat response with HTTP 400
`INVALID_ARGUMENT` also permits bounded profile fallback, refreshing bootstrap
tokens and config for the new profile while preserving the selected Top or Live
chat view, seek and clip bounds, and the original live capture clock. Recovery
rejects a broadcast changing between live and replay; start a fresh retrieval
instead. Set `auto_profile_fallback=False` to disable profile rotation.
Recovery logs identify the rejected and replacement profiles and announce a
structurally accepted replacement response. The manifest and run diagnostics
retain `initial_replay_recovery_attempt_count` and
`initial_replay_recovery_success_count`; recovered HTTP errors remain in
`http_error_count`. Live and upcoming chat use the corresponding
`initial_live_recovery_attempt_count` and `initial_live_recovery_success_count`.
An intermediate rejection is logged at debug level, while
an unrecovered terminal failure still produces an error and nonzero CLI status.
Once any response is accepted, this error
is terminal; retrieval does not restart and duplicate earlier messages. A
generic HTTP 400 reports request rejection rather than claiming the video has
no replay.

Android and iOS `next` responses use mobile-specific `playerOverlays` and
`engagementPanels` layouts rather than the desktop conversation bar. The
bootstrap recognizes their filter-mode models to preserve distinct Top and
Live chat selections. Mobile `elementRenderer` text, pinned banner, chat summary,
Super Chat, paid-sticker, and viewer-engagement models are normalized into the corresponding
classic message types. Inline emote images use their UTF-16 attachment ranges to
restore labels and image metadata; malformed or overlapping ranges retain the original
text. Paid stickers retain their accessibility description as message text.
Unknown models remain visible in debug diagnostics.

Mobile pinned banners retain their text, author, message ID, avatar, and observed
verification badge. Transparent author-layout images are not membership badges.
Mobile chat-summary banners retain their summary ID and text as
`banner_chat_summary`. Banner expansion and collapse commands are recognized UI
metadata. Unsupported or malformed mobile banner content is captured for review and counted as parsing
loss instead of being emitted as an empty banner.

For message bodies, the parser renders `runs` first, preserving links and
emoji metadata. If the runs yield no text, it uses nonempty string `content`
and then `simpleText`. The synthetic `youtube-simple-text-synthetic.json`
fixture exercises the plain-text fallback in live and replay output.
Replay availability messages use the same text fallback. The disabled-chat
check ignores capitalization and retains the original message in `ChatDisabled`.

Cross-profile archives preserve provider text and emoji metadata. Web renderers
can provide emoji shortcut labels, IDs, search terms, and image variants that
mobile models omit or represent as Unicode text and image URLs. Matching message
IDs and replay offsets do not imply byte-identical text or emote metadata across
profiles; JSONL/TXT parity compares outputs within one capture.

Web emoji runs render as their first shortcut, such as `:red_heart:`. YouTube
sends Unicode skin-tone variants and flags without shortcuts, so those render
as the emoji character itself, which is also their non-ASCII `emojiId`. A custom
emoji without a shortcut keeps its colon-wrapped ID. Each parsed image list
starts with a `source` entry, and a size-less provider image at that same URL is
not repeated after it.

Super Chat renderers, including those nested in tickers, carry a creator-heart
button view model; observed Super Stickers do not. `creator_heart_button` keeps the channel handle from its hover text as
`creator_name` and the creator avatar as `creator_images`; the parser drops the
button icons, labels, and engagement-state key. Heart state lives in a separate
framework entity that the parser does not read, so the field does not say
whether the creator hearted the message. Replay entities observed without a
heart carry only their key. The curated `youtube-replay-emoji-creator-heart.json`
fixture keeps both shapes with placeholder identity and tracking values.

Mobile response logging identifiers are not original-message timestamps.
Mobile messages therefore omit `timestamp` when the provider supplies only a
logging identifier. When replay timing is available, `time_in_seconds` holds
the numeric offset. `time_text` is optional. Classic renderer timestamps are
unchanged. A live message without a source timestamp records a separate
`received_timestamp` in UTC microseconds for its continuation batch. This is
receipt time, including for initial backlog records, and does not establish the
original event time or a replay offset. Default live TXT and stdout render it
with a `[received]` label. Replay records keep their provider offsets and do not
receive this fallback. Capture inspection reports `received_timestamp_fallbacks`,
`missing_all_timestamps`, and `timing_status` (`source`, `receive_fallback`, or
`missing`); missing source timestamps remain an observation rather than proof of
parser loss. Invalid receive timestamps require review. `offset_backsteps`
compares finite numeric `time_in_seconds` values without rounding to
milliseconds. `source_timestamp_backsteps` compares integer microsecond
timestamps and skips viewer engagement notices. Either count can be higher.

Mobile replay models can also place preroll messages at offset zero without
providing the signed Web display time. Zero-time windows can consequently differ
across profiles. Mobile bootstrap metadata can omit broadcast start/end times.
The opening replay notice with the YouTube icon retains the timestamp YouTube
supplies and labels it with `timestamp_source: "provider_request_time"`.
Capture inspection reports `request_time_notice_timestamps` as an observation.
Web and mobile can both send a request-specific ID for that notice, even when
the mobile record lacks a timestamp. For checkpoint overlap only, YouTube's
`get_checkpoint_key` recognizes zero-offset `add_chat_item` events of type
`viewer_engagement_message` whose decoded ID exactly matches the observed
`REPLAY_VEM` envelope with a request date and time. It matches occurrences by
nonempty notice text, so a changed notice is delivered again. Other IDs
keep the ordinary matching rules. This does not alter records or their
formatting.

Use `time_in_seconds` for replay positioning. Media duration, broadcast span,
and last chat offset can differ;
full replay retrieval follows continuation exhaustion and does not clamp chat
to media duration.

Sparse paid tickers can inherit missing details, including the source
`timestamp`, from an earlier paid message or sticker with the same ID and
corresponding type. Conflicting author IDs prevent enrichment. The ticker
keeps its own replay offset and action. The per-run cache keeps up to 10,000
paid IDs before message and time filtering and stores independent copies.

[Formatted output](cli-usage.md#output-formats) uses a separate cache to
suppress repeated IDs across eligible types, including membership events.
JSONL retains both chat and ticker records when both pass the capture filters.

The curated `mobile-replay-elements.json` fixture under
`tests/fixtures/youtube/live_events/` covers captured engagement, emote, paid,
and nested/sparse ticker shapes. Regression tests compose the real continuation
loop, filters, cache, formatter, writers, and parity auditor. Visitor-data
updates are logged without the identifier value.

`client_auth.py` handles SAPISIDHASH-style authorization when suitable cookies
are available. The continuation loop lists only header names in its
`Session headers` debug message.
With a cookie file, `ChatDownloader` rejects selected non-loopback proxies
[during construction](python-api-reference.md#downloaderconfig).
Set `proxy=""` to disable environment proxies.

Authentication cookies must apply to the YouTube origin, path, port, and
transport and must not be expired. Conflicting applicable values are not used.
Promoted SID cookies retain their source domain and host-only/path restrictions
and do not outlive the source cookie. Public name-only cookie introspection does
not control authentication selection.

Malformed continuation JSON reports attempt and response-length diagnostics,
not body text. Debug logs report whether continuation click tracking is
present. Debug response samples remain separately opted in and private, with
recognized click tracking and visitor data fields redacted.

## Observed Live Message Types

The current implementation has been exercised against these live YouTube
message types:

- `text_message`
- `viewer_engagement_message`
- `banner`
- `paid_message`
- `paid_sticker`
- `ticker_paid_message_item`
- `ticker_paid_sticker_item`
- `membership_item`
- `ticker_sponsor_item`
- `sponsorships_gift_purchase_announcement`
- `sponsorships_gift_redemption_announcement`
- `gift_message_view_model`
- `banner_chat_summary`
- `ban_user` (confirmed via `remove_chat_item` action; see Moderation Actions
  below for the full mapping)

`gift_message_view_model` covers both regular `giftMessageViewModel` chat items
and Jewels-powered `updateOrAddInteractivityWidgetAction` gift attributions.
It also covers the captured mobile
`elementRenderer` → `youtubeModel.viewModel.giftMessageViewModel` wrapper.
This form preserves the native gift fields and uses compatible wrapper metadata
for the author channel ID. Conflicting message or author IDs and ambiguous or
malformed view models remain diagnosable. Response-generation logging IDs do
not supply message timestamps. Web gift items carry no time field either, and
the time embedded in a chat `clientId` follows the sender's clock, so gifts use
the receipt-time fallback (see
[maintenance decisions](maintenance-decisions.md#keep-youtube-chat-client-ids-out-of-source-timing)).
The curated `youtube-DxgDeW-gIcU-web-gift.json` fixture keeps the web gift
shape with placeholder identity and a synthetic client ID. The curated `youtube-mobile-wrapped-gift.json`
fixture retains this wrapper with anonymized identity and tracking values and
unrelated experiment context removed.
The widget form preserves the gifter identity, gift image and accessibility
label, and `combo_count`. Repeated widget updates keep their shared message ID
so consumers can track a growing gift combo. Built-in live console and TXT
formats show the count when present, for example `[combo x3]`.

The mobile `liveChatSponsorshipsNewMemberAnnouncementModel` maps to
`membership_item`. It preserves the author, badge icons and labels, avatar,
and welcome text as `header_secondary_text`, matching the native membership
contract where `message` may be `None`. Invalid optional badge/photo metadata
and non-integer or out-of-range ARGB colors are omitted while required content
is retained. Missing required author or welcome text remains diagnosable.
The curated `youtube-mobile-new-member.json` fixture preserves this observed
shape with anonymized identities, image URLs, and tracking values.

Mobile `liveChatSponsorshipsGiftPurchaseItemModel` items use the same
`sponsorships_gift_purchase_announcement` type as web purchases. The gifter
and announcement text come from the sponsorship header. The wrapper supplies
message and channel IDs when present. The mobile model has no source
timestamp. Its background color and decorative header image are omitted
from the normalized purchase. The curated
`youtube-mobile-membership-gift.json` fixture retains the replay offset
and uses placeholder identities, text and images. An empty author name or
announcement leaves the item available for diagnostics.

The matching `ticker_sponsor_item` can carry that purchase inside a
`liveChatItemCtaOverlayModel`. The sponsor ticker parser accepts a single
`contents` slot containing the purchase model. It retains the ticker's
identity, duration and replay offset and reads the gifter and text from the
nested purchase. The fixture `youtube-mobile-membership-ticker.json` covers
this layout. Within this overlay, multiple slots, unrelated models,
conflicting IDs and invalid purchase headers keep the outer ticker details
and trigger a debug diagnostic.

`ban_user` is the normalized `message_type` for three distinct wire actions:
`remove_chat_item`, `remove_chat_item_by_author`, and
`mark_chat_items_by_author_as_deleted`. A `ban_user` count therefore does not
measure distinct banned users; inspect `action_type`, `target_message_id`, and
`author.id` to distinguish single-message removal from author-wide actions.
Reviewed captures for all three are
preserved under `tests/fixtures/youtube/live_events/`.

A synthetic case in `tests/test_youtube_parsing_actions_unit.py` covers
single-message deletion via `markChatItemAsDeletedAction`.

The parser also recognizes these live-chat renderer shapes from YouTube.js
coverage, with synthetic regression tests in
`tests/test_youtube_parsing_actions_unit.py`:

- `purchased_product_message` from `liveChatProductItemRenderer`
- `auto_mod_message` from `liveChatAutoModMessageRenderer`
- `restricted_participation` from
  `liveChatRestrictedParticipationRenderer`

When a `replaceLiveChatRendererAction` replaces the chat action panel with
a textual `liveChatRestrictedParticipationRenderer`, the parser emits
`restricted_participation` in the `moderation` group. It preserves the notice
text, icon, and replay wrapper offset when present and ignores the panel's
buttons and reaction controls. The curated
`youtube-replay-restricted-participation.json` fixture retains the captured
subscribers-only and slow-mode notices at 42.647 and 260.12 seconds, with
unrelated reaction metadata removed.
Unsupported panel targets, ambiguous replacements, and notices without text
retain parser diagnostics and are excluded from the capture.

## Moderation Actions

YouTube exposes four wire-level actions related to moderation. Three of them
normalize to `message_type = "ban_user"` in the output dictionary; one
normalizes to `message_type = "deleted_message"`.

| Wire action key | `action_type` in output | Notes |
| --- | --- | --- |
| `removeChatItemAction` | `remove_chat_item` | Removes a specific message; carries `target_message_id` |
| `removeChatItemByAuthorAction` | `remove_chat_item_by_author` | Author-wide ban; carries `author.id` (`externalChannelId`), `author.name = ""`, `message = null` |
| `markChatItemsByAuthorAsDeletedAction` | `mark_chat_items_by_author_as_deleted` | Author-wide retroactive delete; carries `author.id` and optionally `message` from `deletedStateMessage.runs[].text` |
| `markChatItemAsDeletedAction` | `mark_chat_item_as_deleted` | Single-message delete with `message_type = "deleted_message"` |

The mapping from wire action key to output `action_type` and `message_type`
lives in `_KNOWN_REMOVE_ACTION_TYPES` in
`src/chat_downloader/sites/youtube/constants_actions_messages_core.py`.

## Capture and Fix Parser Drift

When a real stream produces a new renderer or action type that the parser
doesn't recognize, the runtime emits a debug sentinel and can save a sanitized
snapshot. See [Debug sample capture](development-workflow-guide.md#debug-sample-capture)
for capture configuration. Promote reviewed samples into
`tests/fixtures/youtube/`. Each YouTube drift label captures at most ten unique
payloads per process and output directory. Dynamic labels additionally share a
50-sample aggregate quota within each fixed anomaly family: empty action parses,
missing keys, untyped actions, unknown message types, unknown actions, and
unknown continuation keys. Aggregate reservations precede per-label reservations,
so new provider labels cannot grow reservation maps after a family is full.
Failed writes release both claims (unless publication already succeeded), and
duplicate samples retain their deterministic paths without consuming new slots.

The continuation loop checks every `liveChatContinuation.continuations` entry
for an unfamiliar key, not only the entry whose token it selects. This includes
entries after the selected token and pages rejected because no entry has a
usable token; a rejection is reported before retry or profile fallback. Each
key is reported once per chat run, for at most ten distinct keys. The debug
sentinel names the key and records the entry index, whether the entry has a
usable continuation, and whether the loop selected it. Log and sample
redaction masks recognized continuation and tracking fields. Token selection is
unchanged.

Each continuation poll also emits one bounded aggregate debug diagnostic. It
reports processed and emitted counts, then categorizes non-emitting actions as
known ignored controls or renderers, unparsed actions, invalid messages,
message type/group exclusions, or replay time-range filtering and stop outcomes.
These categories distinguish expected provider bookkeeping from parser drift
without adding a log entry for every action.

To turn a captured drift sample into a permanent regression anchor:

1. Reproduce the failure with `CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1`
   and `--logging debug`. Confirm that a snapshot was written.
   When a clean raw response is also useful, set
   `CHAT_DOWNLOADER_CAPTURE_YOUTUBE_RESPONSES=1`; this captures at most the
   first three structurally valid responses and requires debug logging.
2. Read the snapshot. The `"Unknown action"` variant has
   `{"action": {...}, ...}`; the `"Missing keys"` variant has
   `{"original_item": {...}, ...}`.
3. Before changing the parser, save a reviewed, sanitized InnerTube
   continuation in `tests/fixtures/youtube/live_events/` with a descriptive
   name. Record the expected message type or intentional suppression for
   each action occurrence in `tests/test_youtube_drift_harness_unit.py`.
   If only the affected action was captured, wrap it in a minimal
   continuation and label the fixture synthetic. Run the harness and add
   a focused assertion if the message type alone misses the failure.
4. Update the parser contract in `src/chat_downloader/sites/youtube/`.
   - **Actions.** Register the action in its family in
     `constants_actions_messages_core.py`. Check that the payload fits the
     handler in `parsing/actions_router.py`. A new family needs entries in
     both `_KNOWN_ACTION_TYPES` and `_ACTION_HANDLERS`. Controls listed in
     `_KNOWN_IGNORE_ACTION_TYPES` skip message parsing.
   - **Renderers.** List the renderer under its action. An unlisted renderer
     can trigger a diagnostic and still produce a message. For a selectable
     type, add the finalized `message_type` to a group in `_MESSAGE_GROUPS` in
     `constants_message.py`. Most names drop `liveChat` and `Renderer` and
     use `camel_case_split`. Check `parsing/actions_handlers_validation.py`
     for overrides. Products use `purchased_product_message`. Recognized
     mode icons select specific types, with `mode_change_message` as the
     fallback.
   - **Exceptions.** The `all` filter includes `tooltip` and `remove_banner`.
     Neither has a named group or can be selected by its own type. Keep
     transient renderers such as `liveChatPlaceholderItemRenderer` in
     `_KNOWN_IGNORE_MESSAGE_TYPES` and out of public groups. They can still
     report unfamiliar keys before the parser drops them.
   - **Coverage.** In `tests/test_youtube_remapping_invariants_unit.py`,
     `test_every_routed_renderer_has_a_message_group` checks finalization
     and group membership for the default types of declared pairs.
     `test_ignored_renderers_are_not_advertised_as_message_types` guards
     the ignored types. Use the raw fixture to check routing and
     `test_process_action_mode_change` in `tests/test_youtube_parsing_actions_unit.py`
     for icon-specific types.
   - **Fields.** Add direct mappings to `build_remapping()` in
     `constants_message.py`. The drift check compares the direct fields
     under the renderer key in the item passed to finalization against
     `known_keys()`. This shared set combines mapping, colour, sticker and
     ignore keys. Use `_KEYS_TO_IGNORE` to recognize fields that need no
     direct mapping. Other code can still parse them.
     `test_remapping_contributor_sets_are_disjoint` checks for overlap
     between mapping, colour and ignore keys.
5. Run the drift harness, then the canonical validation:
   ```bash
   uv run pytest -q tests/test_youtube_drift_harness_unit.py
   make ci
   ```
   The harness checks that each raw continuation retains its actions, produces
   the expected outcomes in order, and emits no unexpected-data diagnostics
   during message parsing. Recorded event lists have behavioral assertions in
   `tests/test_youtube_live_event_fixtures_unit.py`. Verify the affected
   behavior through its composition tests.

## Common Failure Points

The YouTube stack is most sensitive to changes in:

- watch-page JSON structure
- chat-page bootstrap structure
- live discovery page structure
- InnerTube continuation response structure
- required request headers
- auth and cookie behavior

The initial watch-page fetch raises `RetriesExceeded` after all retry attempts
on 5xx responses are exhausted.

For unexpected polling delays, check the [hint conversion, fallback and
replay override](#continuation-polling-and-parsing).

Strict completion and replay checkpoints accept stable `past` and `was_live`
recordings. The transitional `post_live` state remains ineligible until YouTube
finishes finalizing the replay archive.

When debugging YouTube breakage, inspect modules in this order:

1. `video_initialization.py`
2. `discovery.py`
3. `client_context.py`
4. `client_auth.py`
5. `client_requests_continuation.py`
6. `continuation.py`
7. `continuations.py`
8. `parsing/`

## Testing

Bootstrap, continuation, discovery, and parser coverage is offline by default.
Reviewed drift fixtures live under `tests/fixtures/youtube/`. External
pytest cases require `--run-network`, the network and scope markers, and a
timeout. See the [network test workflow](development-workflow-guide.md#daily-workflow).
