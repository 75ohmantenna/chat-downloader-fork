# Maintenance Decisions

Current rationale for architectural choices that are not obvious from the code
alone. These are constraints with reopen criteria, not a chronological work
log. Git and `CHANGELOG.md` preserve implementation history; source and tests
are authoritative for metrics.

## Split by cohesion, not phase or size

**Decision:** A module boundary must concentrate a behavior or remove coupling.
Do not split setup, iteration, and response handling into separate phase modules
that a reader must mentally reassemble. Pure helpers are good extraction
candidates; helpers that accept an entire parent object usually belong on that
object.

The 400-line test is a smell detector. A cohesive module may be allowlisted with
an inline rationale instead of being fragmented to satisfy a metric.

**Revisit when:** a feature or defect demonstrates a new ownership boundary, or
a module accumulates a second independent responsibility.

## Keep provider implementations independent

**Decision:** YouTube, Twitch, and Kick parsing, badges, transports, retry
decisions, and payload normalization remain in their site packages. Similar
output shapes do not justify a shared parser when the source protocols and
failure modes differ.

Generic runtime, output, and formatting layers remain provider-neutral. Shared
behavior belongs there only when it has a provider-independent contract and
more than one real consumer.

**Revisit when:** a new provider or repeated cross-provider change shows that a
shared abstraction would remove knowledge rather than merely move code.

## Keep checkpoint verification and persistence together

**Decision:** `runtime/capture_checkpoint.py` owns request and output matching,
event-kind and occurrence boundaries, accepted-record rollback, and atomic
checkpoint persistence. A reproduced inconsistent boundary (`offset: null`
with recorded events) allowed duplicate appends despite matching output hashes.
Validate the offset, event identities, occurrence counts, and total together
before binding a source. The module is narrowly allowlisted above 400 lines;
separating validation from this state would obscure the append contract.

Parity, checkpoints, and manifests share the rules for interpreting
[capture evidence](../GLOSSARY.md#capture-evidence) in
`runtime/capture_evidence.py`. Each checks the bytes it reads during its
own scan. The checkpoint decides which outputs belong to the request and
when progress can advance.

After binding, the manifest retains the prefixes verified at checkpoint
load even when shutdown errors prevent a save. Without them a failure
report could certify an edit to the earlier part of a resumed file. Once
checkpoint verification succeeds, the manifest rechecks the complete
files, including when publishing the checkpoint fails. Comparing those
files with the shorter startup prefixes would reject a valid append.

**Revisit when:** checkpoint validation has an independent consumer or a new
ownership boundary removes coupling without splitting its integrity checks.

## Keep Kick clip fallback evidence together

**Decision:** `sites/kick/clip_service.py` owns web and mobile clip-contract
validation, cross-endpoint evidence reconciliation, source-VOD fallback policy,
and bounded replay assembly as one cohesive security boundary. It is
intentionally allowlisted above 400 lines rather than split into temporal
lookup and response phases whose ordering would hide when identity and bounds
must fail closed.

**Revisit when:** a pure metadata-validation component gains another real
consumer, or a new ownership boundary can remove state and fallback coupling.

## Keep Kick HTTP response classification together

**Decision:** `sites/kick/api_client.py` owns origin-scoped HTTP requests and
their resource-specific status, challenge, identity, and JSON classification.
The recorded subscriber-only VOD response demonstrates why HTTP 403 alone
cannot identify a challenge: a validated video denial may enable public clip
metadata fallback, while challenge documents must remain terminal. The client
is narrowly allowlisted above 400 lines to keep that precedence and its
diagnostics in one place.

**Revisit when:** response policy gains an independent consumer or a new
boundary removes coupling without separating status from resource identity.

## Keep Twitch replay identity and pagination together

**Decision:** `sites/twitch/replay_service.py` owns VOD/clip metadata, bounded
cursor pagination, edge validation, and creator identity used during replay
parsing and badge lookup. It is narrowly allowlisted above 400 lines rather
than split into request phases that would obscure cursor and creator-ID state.

**Revisit when:** creator identity or edge validation becomes a pure component
with another real consumer, or a new boundary removes replay-loop coupling.

## Share Twitch discovery cursor progression

**Decision:** The private edge iterator in `sites/twitch/discovery.py` owns
page sizing, returned-edge quotas, cursor progress, and validation before page
emission for clip, video, and livestream discovery. Query construction,
connection lookup, missing-user errors, missing-stream warnings, and remapping
remain endpoint-specific in the same module.

Quotas count returned edges even when endpoint mapping skips a malformed edge
or empty node. Terminal pages and pages satisfying the quota require no fresh
cursor; overdelivered pages retain all returned edges. Initial cursors and page
sizes remain operation-specific inputs. Tests exercise the existing discovery
functions through the injected GraphQL transport rather than the iterator.

**Revisit when:** an actual discovery protocol change requires different quota
or continuation semantics. Do not generalize this iterator across providers
based only on similar response shapes.

## Distinguish raw JSON from assembled output

**Decision:** Incoming platform payloads use `utils/json_types` aliases and
narrowing accessors such as `get_str`, `get_int`, `get_dict`, `get_list`, and
`dig`. Heterogeneous dictionaries assembled by parsers and formatters may retain
`dict[str, Any]` when a `TypedDict` would require a large optional-field schema
or fight incremental construction.

The test caps references to the imported `Any` type in each source module.
It includes qualified and aliased imports and quoted type expressions. Lower
the cap when related typing work removes references.

**Revisit when:** a stable output schema or a low-boilerplate typed accumulator
can replace an existing heterogeneous boundary.

## Enforce line coverage, inspect branch coverage

**Decision:** `make ci` enforces 100% deterministic offline line coverage.
Branch coverage is useful as an investigative report but is not a gate. The
remaining uncovered branches observed during the 2026 hardening pass were
defensive, platform-specific, or shutdown-race paths where forcing 100% would
reward artificial tests or broad exclusions.

Coverage pragmas are limited to defensive or unreachable branches and require
an inline reason.

**Revisit when:** meaningful branch gaps accumulate or the test architecture
can cover the remaining paths without implementation-shaped tests.

## Keep the YouTube continuation loop cohesive

**Decision:** `sites/youtube/continuation.py` owns the stateful live/replay
continuation behavior as one unit: context construction, request-profile
fallback, response handling, progress guards, and iteration. The loop decides
when to rebuild the request context. `client_context.py` combines visitor data,
profile fields and locale settings without accessing loop state.
Downloader-independent timing, filter, URL, and state helpers remain in
`continuation_helpers.py`.

The loop is intentionally allowlisted above 400 lines. Its integration tests
must exercise the assembled path, not only isolated helper stages.

**Revisit when:** a genuinely independent behavior emerges that does not need
the loop's state or downloader/session ownership.

## Keep YouTube browse items with their continuation token

**Decision:** Channel and playlist browse pagination select one item list per
response. They look for append commands before reload commands, then legacy
list responses. A candidate supplies the page when its endpoint parser finds
videos or a next token. Reading tokens separately from fallback pages let the
iterator advance while silently skipping their videos.

**Revisit when:** a captured response establishes that a listing must combine
multiple command targets or choose among them using explicit target identity.

## Keep transport ownership explicit

**Decision:** The downloader owns the shared provider sessions and closes
them in `ChatDownloader.close()`. Each returned `Chat` owns its iterator and
output writers. Twitch owns its IRC transport and reconnect
policy; Kick owns its HTTP clients and negotiated Pusher/Centrifugo transports;
YouTube owns its HTTP continuation retry and profile-fallback behavior.
Transport-specific recovery is not hidden behind a generic cross-site retry
facade.

Twitch IRC and Kick realtime use the same `LiveIterator` in
`sites/_live_iterator.py`. A stop request prevents new advances and signals
the current transport. The caller closes the source when it is idle.
After each factory call, both providers register the returned transport
and check for cancellation. On cancellation, Twitch unwinds IRC setup
without retrying. Kick closes the connection before advancing setup.
Each generator still owns final transport cleanup.

Kick live orchestration accepts a structural feed lifecycle rather than a
concrete Pusher parent. The public owner configures negotiated protocol
transports through construction, including each endpoint's proxy and origin.
Every Pusher or Centrifugo transport requires an endpoint URL. The package keeps
no compiled Pusher key and does not scan Kick's scripts for one, because
negotiation supplies the key for each connection.

Injected transports use the same cancellation owner as production. Setup retains
HTTP client ownership until its reader starts successfully, and checks
cancellation after blocking negotiation and connection operations before
advancing setup.

Early termination must propagate `close()` through runtime wrappers before
writers are finalized. Reconnect loops remain bounded and reset failure streaks
only after useful traffic.

Recovery from provider rejection is bounded too. A `pusher:error` on either Kick
protocol permits one reconnect with fresh negotiation. A second error before
another socket event parses into a message is terminal. This keeps recovery
close to the protocol that defines the signal and prevents infinite reconnect
loops.

Kick's low-level WebSocket module also owns pre-payload frame/fragment
reservations and installation of the bounded dependency frame buffer.
It is narrowly allowlisted above 400 lines so the reservation hook, real socket
construction, and receive/close contract remain visible together. The supported
dependency floor is websocket-client 1.9.2, whose framing/timeout behavior is
covered by the transport composition regressions.

**Revisit when:** a live source needs a different stop or close order, or
sharing that sequence would require provider-specific policy.

## Compare output destinations after expansion

**Decision:** Output configuration groups unresolved names by their original
template. For resolved names it compares device and inode when available,
falling back to the canonical path. Generated destinations require exclusive
creation even when aliased with an explicit path. Fixed explicit paths retain
overwrite/append semantics.
The output group checks the complete target set before destructive initialization.
Built-in writers hold exclusive file locks from preflight through writing and
any rollback. Each lock already owns a duplicate of the validated descriptor.
Record recovery retains those locks across buffered close and uses the same
descriptors to restore file lengths. This avoids opening another descriptor
per file for every record. A failed truncate or sync still allows recovery
of the other files. Rollback can only restore the lengths observed after
activation. A newly attached file therefore needs the same record checks as
its already open peers before any file changes.
The group prepares the record once per JSONL writer and shares one formatting
decision. It rechecks pending paths and append tails after those steps because
formatting can change a destination. Once activation starts, repairs use the
held streams and recheck append tails without looking up paths again.
Validated regular files must have exactly one link; symlinks, hard links, and
unverifiable identities fail closed. Repair, writes, and interrupted rollback
use validated descriptors, never pathname reopens.

The private output-target collection owns template provenance, alias selection,
and filename observation. Runtime configuration uses that selection before
attachment; dispatch uses the same policy when metadata is final. Manifest and
verification readers observe each selected path together with its writer's
creation state, record count, and file identity. Observing an output preserves
provisional templates and treats finalized names as literal, including after
writer initialization fails. Checkpoints match requested paths to those outputs
by name, so writer attachment order can differ from checkpoint request order.

Channel discovery marks its initial metadata as provisional. Distinct templates
remain attached until real video metadata is available. The output group checks
the entire resolved set before opening lazy writers. Verification checks the
selected JSONL/TXT pair after alias selection. The manifest checks its path
against settled destinations at binding and the full selection at activation.
Report publication rechecks separation against the observed artifacts.

**Revisit when:** output targets grow beyond local files or a writer backend
provides a stronger destination-identity contract.

## Keep capture parity alignment in one state machine

**Decision:** `output/capture_parity.py` owns the provider-neutral streaming
relationship among opened artifact identity, JSONL validity, physical newline
style, formatted-message deduplication, rendering, and TXT alignment. It is
narrowly allowlisted above 400 lines because splitting those coupled checks by
scan phase would make comparison completeness and first-mismatch positions
implicit. Privacy-safe argument parsing and summary rendering remain in the
separate `scripts/audit_capture_parity.py` command layer.

Automatic verification supplies recorded file identities, the writers'
accepted-byte digests, and any verified checkpoint prefix. The parity module
checks identities on the open descriptors, hashes the same bytes it compares,
and rechecks paths at the end. Unopened destinations with no checkpoint
artifact must stay absent. The offline command audits the pair supplied by
the caller.

**Revisit when:** input reading or semantic comparison gains an independent
production consumer with a contract that removes shared alignment state.

## Share strict capture reading across provider inspectors

**Decision:** `utils/capture_reader.py` owns regular-file opening, physical
JSONL line traversal, duplicate-key rejection, recursive finite-number and
Unicode validation, and content-free findings. YouTube, Kick, and Twitch
inspectors share this contract. Each provider defines its record checks and
reconciles its own counters. Kick and Twitch also share bounded, exactly-one
debug-summary framing and duplicate-key-safe literal decoding in the same
input module. Literal summaries remain separate from strict JSONL validation
and provider-specific accounting.

The parity auditor retains its own artifact identity and JSONL policy. Sharing
its decoder would change that contract rather than remove duplicate knowledge.
Reader tests use real temporary files and cover continuation and resource
closure; each provider retains a composition test through its inspector.

**Revisit when:** another capture consumer needs this same strict contract.

## Share Kick capture inspection with its offline command

**Decision:** `sites/kick/capture_inspection.py` owns Kick record validation
and live/replay counter reconciliation. The offline command and automatic live
verification use the same content-free report. The module remains allowlisted
above 400 lines because the live and replay ledgers depend on the same
inspection results. The command layer handles arguments and exit codes.

Kick and Twitch both check nonempty message IDs across the entire capture
and compare consecutive valid source timestamps. These two consumers justify
sharing the pass in `sites/_capture_records.py`, including the temporary SQLite
table, physical line counts and first findings. Both inspectors also check
lists of emotes and their inclusive code point ranges. The shared module
validates their shape, bounds the indices before conversion, and checks the
text at every location. Each provider chooses the allowed text from its
emote metadata, which records need IDs, and the order and names of findings.
Kick also checks emotes in replies. YouTube checks IDs only for text message
additions and retains its own timing and membership rules.

Generic runtime passes run counts, provider diagnostics, and deadline accounting
to an inspector attached by the owning provider. It does not import a concrete
provider. Kick replay remains offline because appended archives require the
ledger from every resumed run, not just the current run's counters.

**Revisit when:** an independent integrity check gains a second production
consumer, or replay checkpoints retain enough ledger history for automatic
inspection of an appended archive.

## Keep orchestration and session ownership deep

**Decision:** Runtime callers cross two orchestration interfaces:
`dispatch_chat` constructs a configured chat, while `configure_chat` applies
the provider-neutral pipeline. URL correction, site-default resolution,
wrapper ordering, formatting, and writer setup remain implementation details.

The run result owns one deadline-accounting observation after bounded shutdown.
Provider inspection, manifest writing, and debug logging consume that same
observation: a worker can remain active after close, so an incomplete count is
a lower bound rather than a value to resample independently in each report.
Checkpoint ownership computes reset positions for both parity verification and
checkpoint saving; the runner does not reconstruct append arithmetic.
Observation failures retain an incomplete lower bound, preserve an earlier
capture error, and allow safe checkpoint and manifest persistence.
Tests drive these interfaces instead of treating each stage as a separate
caller surface.

Successful binding and failed cleanup remain distinct eligibility facts within
the cohesive run lifecycle. A controller that only forwards those facts and
their ordering would not deepen the interface. Revisit this ownership if
another production caller or an eligibility defect demonstrates a useful seam.

Checkpointed record consumption owns emission and replay-position observation
as one operation. The output dispatcher restores accepted counts and digests
even if a file cannot be restored to its previous length. Checkpoint saving,
automatic parity, and manifest publication verify the same accepted-write
evidence. For a non-checkpoint append, the digest covers the new records from
the writer's activation offset.
The runner counts only accepted records. Failed consumption ends the capture,
so its formatted deduplication cache is not reused after rollback.
Failed file recovery remains sticky even when accepted-record counts match;
it must prevent saving a checkpoint that certifies a torn output pair.

Shared provider HTTP state belongs to `ChatDownloaderSession`, while cached
site instances and explicitly propagated cookies belong to `_SiteSessionPool`.
Neither module accepts its whole owning downloader or a protocol that
redeclares it. Provider-specific authentication checks and retry policy remain
with the provider and `BaseChatDownloader`.

**Revisit when:** a second production caller requires an existing internal
stage independently, or a new session implementation demonstrates a real seam
that cannot be expressed by the current internal adapter factory.

## Use reverse history for Kick replay completeness

**Decision:** VODs and clips use reverse cursors and a temporary spool before
chronological emission. Startup and short reconnect recovery also use reverse
cursors, with bounded in-memory collection. The cursor returned beside a
forward response is not a forward continuation token.

Live recovery uses primary chat events and chat history to track progress.
REST snapshots and other WebSocket feeds can continue while primary chat is
disconnected, so their timestamps can cause a recovery query to skip retained
messages. Current pin state is emitted independently of history progress.

**Evidence:** A public recording's current website ID returned 404 from the
legacy video endpoint while the web gateway returned valid public metadata.
The legacy alias then returned an empty opening history page. Advancing its
forward cursor recovered only 201 records; overlapping its rounded cursor
recovered 408, with different IDs. Reverse pagination recovered 4,148 records,
including all records from both experiments. A bounded forward request returned
two of five available records. The website queries five-second windows.

This evidence replaces the earlier forward-streaming assumption. The cost is
higher time to first output and temporary storage proportional to the selected
replay. Message limits apply after history collection and filtering. Keep
source/clip identity checks, bounded-memory spooling, and explicit failure on
pagination loops. Do not restore cursor-derived forward traversal from
synthetic fixtures alone.

**2026-10-17 live evidence:** A ten-minute adinross capture omitted 193 retained
messages between its stale preload snapshot and first live delivery, including
39 sent after capture startup. Initial subscription now triggers history
recovery. A separate twenty-second audit retrieved 373 messages with reverse
cursors; five-second forward requests omitted 257 of those IDs because each
response held only 25 messages spanning about one or two seconds. Reverse
pagination now covers both recovery paths; budget exhaustion and retrieval
failures are recorded for inspection. A curated dense-page fixture preserves
page order, timestamps and cursors with replaced identities and text.

## Keep optional console compaction separate from capture output

**Decision:** `RunConfig.compact_console` defaults to false and applies only to
stdout. Providers select eligible state updates through `get_console_state`;
the shared runtime stores a fingerprint of the latest serializable payload for
each selected identity in a per-run LRU cache capped at 128 entries. Kick selects
identified prediction snapshots. Creation notices and incomplete snapshots
always display and refresh the cache. Changed payloads remain visible, including
a return to a previously observed state. Uncomparable
payloads remain visible and reset the cache. File writers, accepted-message
counts, limits, and JSONL/TXT verification do not use this state cache.

**Evidence:** The 2026-10-17 ten-minute Kick capture included 8,939 prediction
updates, 22% of records and 34% of JSONL bytes. Of these, 1,332 repeated an
identical payload somewhere in the capture. This is evidence for an optional
console view, not permission to discard provider events from an archive.
Prediction text summaries expose observed question, state and vote fields;
resolved winner labels require an explicit, unique outcome identity.

## Keep YouTube chat client IDs out of source timing

**Decision:** YouTube records without `timestampUsec` keep only the per-batch
`received_timestamp` fallback. The downloader does not derive a source
`timestamp` from the leading varint in an `addChatItemAction.clientId`, from a
view-model `id`, or from mobile logging identifiers.

**Evidence:** On 2026-12-11, three raw `DxgDeW-gIcU` continuation responses
carried 186 web `giftMessageViewModel` items with no time, date, or offset
field. Only `liveInteractivityQueueTimings` mentioned time, and it describes
UI insertion pacing (250 ms interval, 750 ms limit). The `clientId` of 193 text
messages in the same responses began with a microsecond time a median 3.8 ms
before `timestampUsec`, but one ran 161 seconds early. The value follows the
sending client's clock, so it is not a provider event time. It does show that
first-batch gifts are backlog: one decoded to about two hours before capture.
The `initial_batch_received_timestamp_fallback_count` diagnostic reports that
backlog instead. The curated `youtube-DxgDeW-gIcU-web-gift.json` fixture keeps
the web gift shape with placeholder identity and a synthetic time-bearing
client ID.
