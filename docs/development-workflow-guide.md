# Development Workflow Guide

Canonical local-development reference for `chat-downloader-fork`. For module
ownership and dependency rules, use [`architecture.md`](architecture.md). For
user-facing commands, use [`cli-usage.md`](cli-usage.md).

This is a personal fork of `xenova/chat-downloader`; it does not accept support
requests or contributions. See the [README](../README.md) for the complete
support and AI-assistance disclosures.

## Tooling baseline

- Python support: 3.12+; the CI matrix targets 3.12, 3.13, and 3.14.
- Dependency and build metadata: `pyproject.toml` and `uv.lock`.
- Tests and coverage: pytest and coverage.py.
- Formatting and linting: Ruff, with an 88-character line length.
- Ruff checks `src/chat_downloader`, `tests`, and `scripts` in local hooks and
  Makefile commands.
- Spelling: codespell over every Git-tracked file and filename.
- Astral's ty checks types using the configuration in `pyproject.toml`.
- Import boundaries: import-linter, configured in `pyproject.toml`.
- CLI/API parameter definitions: `src/chat_downloader/models/`.

The source-module inventory and layer contracts live only in
[`architecture.md`](architecture.md); do not duplicate that inventory here.

## Setup

Install dependencies and Git hooks:

```bash
make setup
```

The equivalent explicit commands are:

```bash
uv run pre-commit install --install-hooks --hook-type pre-commit --hook-type pre-push
uv sync
```

The pre-commit stage runs Ruff lint and format checks plus codespell over every
tracked file. The pre-push stage runs ty and rejects fork-history commit
messages that could notify an upstream issue tracker. Avoid bare issue-number
syntax in commit subjects and bodies; describe the local change without an
issue reference instead. Hooks use `uv run --locked` so they match the
committed lockfile.
The history guard requests and strictly decodes UTF-8 independently of the locale
and Git's configured log-output encoding. Invalid UTF-8 fails the check with an
ASCII diagnostic. Violation subjects preserve Unicode on compatible stdout
streams and escape characters that the destination cannot encode.

## Daily workflow

1. Check the branch and preserve unrelated work.
2. Make the smallest cohesive code or documentation change.
3. Run the narrowest relevant offline test while iterating.
4. Run the standard validation appropriate to the changed surface.
5. Update the document that owns any changed behavior or public contract.

Network tests remain opt-in locally. Each external pytest case carries
`@pytest.mark.network`, one scope marker (`network_replay`, `network_live`, or
`network_environment`), and a hard timeout. Parser and transport regressions
should normally use curated fixtures under `tests/fixtures/`. GitHub Actions runs
stable `network_replay` contracts weekly, on manual dispatch, and on pushes to
`75ohmantenna/chat-downloader-fork`. Each provider scenario declares its scope.
Use `network_environment` for checks that depend on an account's access, the
continued availability of an asset, or an operator-selected replay contract.
An unavailable-asset scenario must raise its expected error during
setup or before the first delivered record. The scenario runner propagates
`CaptchaChallengeRequired`, even when the asset allows `LoginRequired`.
The dedicated Kick socket probe reports a recognized challenge or handshake
HTTP 403 as a skip.

YouTube channel discovery requires a resolved video after iteration. A quiet
chat can pass once its video metadata is available. The separate streams-tab
checks exercise channel aliases directly. YouTube text records can carry a
provider replay offset or a live receive timestamp when the source timestamp
is absent. The default-view replay probe checks the message limit, compares
JSONL with the delivered records, and audits TXT rendering with duplicate
suppression. The 50-second all-message replay window uses a one-second poll
interval. Other replay probes exercise the provider's default pacing.

Select channels with recent public chat activity before running the delivery
probes. Set `TWITCH_TEST_CHANNEL` to a Twitch channel login,
`YOUTUBE_TEST_CHANNEL_ID` to a YouTube channel ID, and `KICK_TEST_CHANNEL` to
a Kick channel slug. Each probe skips when its setting is missing. Twitch and
YouTube stop after one application message and allow up to thirty seconds of
iteration. Kick requires a confirmed subscription and a socket publication.
Preloaded history alone leaves the Kick delivery check unsatisfied.

The separate Kick missing-channel probe expects `UserNotFound` for a missing
slug. Offline timed-generator tests check inactivity against a blocked source.

Offline initialization tests use a loopback HTTPS origin and HTTP proxy to
verify proxy behavior, custom headers, and cookies on the wire. Invalid,
missing, and unsupported URLs are also tested offline through the public facade.

## Commands

Focused tests:

```bash
uv run pytest tests/FILE.py -q
uv run pytest tests/FILE.py::test_name -q
```

### Capture parity audit

After collecting the same run as `.jsonl` and `.txt`, audit the artifacts
offline with the formatter version and exact format name used by the capture:

```bash
uv run python scripts/audit_capture_parity.py \
  capture.jsonl capture.txt --format twitch
```

`--format` takes the resolved name that produced the text, such as
`twitch`, `kick`, or `youtube_live_default_v2`. Recent run manifests list these
names in `format_names`. If a resume adds no records, that list can be empty.
Use the manifest from the run that rendered the text.
Pass `--format-file path/to/formats.json` when the capture
used custom formatting. Leave `--max-seen-message-ids` at its default for
CLI and `run()` captures. `RunConfig.max_seen_message_ids` controls stdout
deduplication only. If you constructed a `Chat` with a custom TXT cache
limit, pass that nonnegative limit to the auditor. Zero selects the default.

YouTube live default and `24_hour` output show UTC `HH:MM:SS` clock time,
including seconds. The automatically selected live presets end in `_v2` and
display the gift combo count when present. Older preset names such as
`youtube_live_default` remain available by explicit selection. Use the name
recorded in the manifest for each capture. Use the same format when
appending to an existing pair. For older date-inclusive or minute-only live
formats, supply a custom format file matching the original capture.

By default, the JSONL input represents one logical retrieval run. For JSONL
and TXT files formed by appending separate runs, repeat
`--dedup-reset-before-jsonl-line LINE` in strictly increasing order at each
later run's first one-based JSONL line. A reset beyond the input is an audit
failure. Checkpointed resumes with a saved formatted-message cache continue
deduplicating across the append. For an older checkpoint, use the reset
positions recorded in its `resets` field.

The auditor parses every JSONL line as an object, applies the same bounded
paid/ticker semantic deduplication as formatted production outputs, renders
with `ItemFormatter`, and compares exact physical TXT content. Nonempty JSONL
and TXT files must end in LF or CRLF, must use one newline style consistently,
and must agree on the capture-origin style, so a Windows capture audits
correctly on a POSIX host and vice versa. Each physical JSONL/TXT input record
is limited to 16 MiB (16,777,216 bytes), excluding its LF/CRLF terminator.
The byte read is bounded before UTF-8 decode or JSON parsing; exact-limit
records are accepted, including a final record without a newline (which still
fails the separate trailing-newline audit). Memory scales with the largest
accepted record plus the bounded dedup cache and explicitly supplied reset
list, rather than with total capture size.

Reports contain only counts, completeness state, and first issue/mismatch
indices; captured chat and rejected argument values are never printed. A JSON
parse, deduplication, or formatting error makes exact realignment unsafe, so
`comparison_complete=no` and `comparison_skipped` report how many JSONL lines
were not compared from that point onward. The tool still scans subsequent
JSONL/TXT physical lines for bounded diagnostics unless a record exceeds the
input limit. Oversized input stops the audit, closes both inputs, and reports
only `ERROR kind=input_io` with exit status `2`; no partial record is decoded,
silently skipped, truncated, or included in a passing audit.

Only a truly absent artifact is treated as empty, matching lazy writers that
retrieve no records. Permission failures, dangling links, nonregular files,
and two input paths that open the same device/inode are usage/I/O errors. A
missing artifact still fails parity when its counterpart contains records.

Exit status `0` means parity passed, `1` means the artifacts failed audit, and
`2` means command usage, format configuration, or input I/O failed. Invalid
UTF-8, malformed or blank JSONL lines, non-object JSON, formatting failures,
line-count differences, mixed/missing/mismatched physical newlines, and invalid
dedup reset boundaries are audit failures.

The YouTube, Twitch, and Kick JSONL inspectors use the same 16 MiB physical
record read limit and stop with a content-free input I/O error (exit `2`) on
excess. Their input descriptors and temporary inspection storage are released
on that path. The limit applies to reads, not serialized writer output; JSON
escaping or custom formatting can make a newly written record exceed it.
JSONL append repair separately bounds its unterminated final-record scan/read
to this limit and rejects excess without modifying existing capture bytes.

### YouTube capture inspection

YouTube captures using `--verify_output` run this inspector after outputs close.
The run result, debug summary, and manifest retain the content-free report in
`provider_inspection`. Findings or inspection errors fail the verified run even
when output parity passes. Missing mobile timestamps remain observations.
Resumed files include checkpoint-verified prior records; known prior parser
loss remains a finding. Empty lazy captures are inspected without creating files.

Inspect a closed YouTube JSONL capture without printing messages or identifiers:

```bash
uv run python scripts/inspect_youtube_capture.py capture.jsonl \
  --manifest capture.manifest.json
```

The optional manifest adds profile/view provenance, bootstrap and continuation
connection counters, parser-loss counts, and record/type-count reconciliation.
For live captures it also compares the manifest's `live_timing` pre-start,
fallback, and backstep fields with the file and lists differing fields in
`run_accounting.live_timing_mismatches`. A non-empty list requires review;
`null` means the file and provider records were not comparable.
Use the matching manifest from one retrieval run. A resumed file can contain
prior records. Total counts include `prior_message_count`, while the manifest's
type counts describe only the current run. With a nonempty prefix,
`type_counts_comparable` stays false for the whole file. The inspector compares
the records after that prefix with the current run's type counts and reports
the number of differing types in `run_accounting.resumed_type_count_mismatches`.
Only recognized types contribute to the per-type counts. Unknown types are
separate findings.
A nonzero count requires review. This field is `null` without prior records or
when malformed lines or an incorrect total prevent a reliable comparison.
The offline check relies on the manifest's boundary. It does not verify file
hashes. The type comparison cannot detect changes within the prefix or
replacements that preserve type counts.

The fixed report recognizes supported tooltip and banner-removal controls even
though they have no selectable message group. It includes unknown message types,
duplicate text-message IDs, invalid source timestamps or replay offsets, and
strict JSONL findings. Missing
source timestamps, zero-offset records without timestamps, signed preroll, and
offset backsteps are observations rather than automatic failures. Paid events
and their tickers may share IDs. Manifest input is limited to one MiB and must
contain an object with unique keys. Exit codes are `0` for clean inspection, `1`
for review, and `2` for usage or input errors. This offline inspector supplements
output parity; it does not establish provider delivery completeness.

### Twitch capture inspection

Live Twitch captures using `--verify_output` automatically include these
diagnostics in `provider_inspection` on the run result, debug summary, and run
manifest. To inspect a previously closed single live retrieval run offline:

```bash
uv run python scripts/inspect_twitch_capture.py capture.jsonl \
  --debug-log debug.log
```

The JSON report contains fixed diagnostic names, counts, and first issue line
numbers. It checks unknown message types, duplicate message IDs, missing text
identity/timestamp fields, malformed or ambiguous JSONL (including duplicate
keys, non-finite numbers, and lone Unicode surrogates), and every emote
location against its parsed name. It also reports badge/emote/reply counts and timestamp
backsteps without treating arrival-order timestamp reversals as errors.
Absent timestamps on control events such as room state are counted normally.
This supplements exact TXT parity; it does not prove the provider's original
payload was parsed correctly or that Twitch delivered every message.

`--debug-log` is optional. When supplied, it requires exactly one standard
`[DEBUG] Run summary:` line from the same run, with or without the current
UTC timestamp prefix, and reports received IRC frames
minus benign controls minus parsed messages. A nonzero gap warrants review;
unparsed frames at the retrieval deadline can explain a positive gap. The
report does not equate this gap with lost output messages, and cannot verify
that a supplied log belongs to the supplied capture. Appended multi-run logs
are rejected. Summary lines are limited to 64 KiB.

The `run_accounting` section checks available summary totals and per-type
counts against the JSONL records. It also compares live emissions minus
deadline prefetch with saved records when both counts are available and
prefetch accounting is complete. Failed runs and incomplete deadline counts
require review. Older logs omit unavailable checks. Without a summary or
with frame counts alone, `run_accounting` is `null`.

Exit `0` means no findings requiring review, `1` means findings or an
accounting gap, and `2` means input, summary, or temporary-storage failure.
An empty existing file reports zero records and requires review if the
summary reports saved messages. Missing or nonregular
input files are I/O errors. Chat contents, IDs, unknown type names, and rejected input values are
never printed. Exact duplicate detection uses a temporary SQLite database,
with disk usage proportional to unique IDs; other state scales with at most
one accepted 16 MiB input record. Use this on one completed run, with closed files.
The existing parity auditor remains responsible for physical newline checks.

### Kick capture inspection

Kick live captures with `--verify_output` automatically run the same inspector
after outputs close, using in-memory diagnostics and run counts. No debug log
is required. The report is retained in `provider_inspection` on the run result,
debug summary, and run manifest. Review findings or inspector errors fail the
run independently of TXT parity. Closed partial captures retain findings
without replacing their original retrieval error. Empty lazy captures are
inspected without creating output files.

Interrupted captures also receive automatic TXT parity checks when cleanup
succeeds. A passing parity result certifies the captured prefix's formatting,
while the run remains interrupted and unsuccessful. The inspector can still
require review for an interrupted run or incomplete deadline accounting.
The additive `review_reasons` list explains that status with fixed codes:
`run_interrupted`, `run_failed`, `deadline_accounting_incomplete`,
`record_issues`, `accounting_gaps`, `provider_anomalies`, and
`replay_incomplete_or_inconsistent`. An interrupted run can have valid captured
records and passing TXT parity; its interruption alone does not establish
corruption. Record issues, provider anomalies, and accounting gaps remain
reported alongside interruption. Status and exit-code rules are unchanged.

To inspect an existing live capture or replay archive offline:

```bash
uv run python scripts/inspect_kick_capture.py capture.jsonl --debug-log debug.log
```

For live inspection, use one completed run, preferably captured with
`--message_groups all`, and its debug log. The log is optional. The content-free
JSON report checks
record IDs, text author IDs and timestamps, unknown types, invalid JSON,
duplicates, and named/unnamed emote spans in messages and replies. Timestamp
backsteps and absent provider timestamps on system events are informational.
Receive timestamps, when present, must be nonnegative integers.

With a log, it reconciles decoded frames against control, parsed, unsupported,
malformed, and Pusher-error counts. Unknown chat subtypes overlap parsed events
and are not subtracted twice. For current logs, `unaccounted_live_events`
subtracts live emissions, duplicates, filtered events and any pending event
from parsed events. A pending event requires a message limit, deadline or
interruption. Older logs omit this check when the entire group of delivery
counters is absent. A partial group is invalid.

The inspector compares combined preloaded, startup, live and reconnect
emissions, the run message count and per-type counts with JSONL. Recorded parser drops,
unknown types, invalid frames, incomplete history recovery, failed runs, and
inconsistent totals require
review even when frame accounting balances and TXT parity passes. Truncated
backfill windows and their uncovered time require review; reconnects and fully
recovered backfill alone are informational. Older logs lacking the truncation
counters default them to zero and cannot establish that no historical gap
occurred. Filters, deduplication, and deadline prefetch can make parsed counts
differ from output; a count gap is
evidence to investigate, not proof of message loss.

For the opt-in Kick CLI smoke matrix, set `KICK_TEST_CHANNEL` to a channel
with active public chat and run:

```bash
uv run python scripts/smoke_kick_live.py --run-network \
  --duration 480 --artifacts /tmp/kick-smoke-new
```

Use `--channel` to override the environment selection for one run.
The artifact directory must not exist. The runner creates it with mode `0700`
and checks CLI help and version output. It runs an all-groups capture and a
separate messages-only `realtime` capture, each for eight minutes by default.
Each capture requests JSONL, TXT, and a manifest with output verification.
The `compact` and `headers` cases require a successful, verified, nonempty
capture. They do not check whether stdout suppressed unchanged state updates
or whether the server received the custom headers.

The quiet case checks stdout and the five-message cap. The filtered case
checks text-only records and sorted JSON keys. The inactivity case requires
an inactivity timeout and checks any delivered records against its goal-event
filter. A zero-record run can leave both output files uncreated. Separate
cases check rejection of unsupported output extensions and replay-only
options on channel URLs.

Child processes have independent wall-clock limits and cannot wait for stdin.
Short cases default to ten seconds. The inactivity case allows at least six
seconds for its five-second inactivity timer when `--case-duration` is shorter.
Very short durations can expire during connection setup and require review for
incomplete deadline accounting.
Live availability and event delivery can also cause the smoke run to fail.

Repeat `--proxy socks5://host:port` to add bounded all-groups proxy captures.
Proxy arguments apply only to those extra cases; other cases use the normal
environment proxy policy. The runner does not read a proxy config or persist
proxy arguments in its aggregate report. Shell arguments and history can still
contain credentials. Raw child logs and chat captures stay in the private
directory. Stdout and `report.json` contain only case names, exit codes, fixed
statuses, and validated aggregate counts. The runner prints the summary before
publishing the complete `report.json` atomically. Exit zero means every case
passed, and exit one means at least one case failed or required review. A nonempty capture
is required except for quiet and inactivity cases.

The `realtime` case additionally requires a negotiated connection, confirmed
subscription, complete deadline accounting, and consistent provider/inspection
counters, including the live delivery check. Its conservative lower bound
subtracts every synthetic REST frame and
discarded deadline prefetch from live emissions; the result must be positive.
Preload, startup/reconnect history, and protocol controls alone cannot satisfy
this gate. The report includes `realtime_delivery`, `confirmed_subscriptions`,
and `socket_records_min`. These observations cannot prove server-side
completeness or exercise every rare event.

`tests/test_kick_connection_drop_unit.py` supplements live observation with
real loopback WebSocket connections. Abrupt TCP closure and a WebSocket close
frame both drive reconnect, history backfill, duplicate suppression, verified
writers, and manifest finalization without external network access.

For a Kick VOD or clip replay, the same command detects reverse-history
diagnostics from the run summary and reconciles replay pages, records, skips,
filters, duplicates, emissions, and output counts. For appended replay captures,
repeat `--debug-log` once per run in append order. Each log must contain exactly
one bounded (64 KiB) standard run summary. Multiple logs are rejected for live
captures. Missing replay runs, any failed run or incomplete history read,
and a final run that stops short of exhaustion all require review.
For a planned checkpoint stop
with `--max_messages`, reserve `--require_complete` for the final run.
Otherwise the planned stop counts as a failed run even after a successful
resume. Counts cannot authenticate that logs belong to a capture.

Exit `0` means no review findings, `1` means review required, and `2` means an
input, summary, or temporary-storage error.
Reports never echo chat content, identifiers, unknown type names, or rejected
arguments. Exact duplicate tracking uses temporary SQLite storage. Memory
scales with the largest JSONL record, not total capture length. Missing or
nonregular inputs fail; an empty existing capture is valid. Run the separate
parity auditor to check exact TXT rendering and physical newlines.

### Staged module report

After staging source changes, compare them with HEAD:

```bash
git add src/chat_downloader/PATH.py
make module-report
```

The report covers staged `.py` files under `src/`. It reads the index, so
unstaged edits and untracked files do not appear. It has three sections:

- **Module size.** Each line shows the old and new line count, including comments
  and blank lines. A module over 400 lines is marked, with `now` when this change
  crossed the mark. The last line is the net change over all modules, which stays
  near zero when code only moves.
- **New uses of `Any`.** Each entry gives the file, line, enclosing function,
  class or `module`, the name that has the type, and the type itself. A type
  without a name of its own is shown as `expression`. Import aliases,
  `typing.Any` and quoted types all read as `Any`. A changed type counts as new
  even when it contained `Any` before, so a widened type stays visible. Justify
  each entry in a comment beside it or in the commit message.
- **Moved uses of `Any`.** An added use is listed here when the same name and type
  disappeared elsewhere in the staged change. Common names such as `return` and
  `cast` can match unrelated code, so check that the entry really moved.

Size and `Any` never change the exit status. Exit `2` means that Git could not
read the changes or that a module does not parse. The report follows only names
imported from `typing` or `typing_extensions`. A use that reaches a module through
an alias defined elsewhere is listed only where that alias is defined.

### Offline suite and static checks

Offline suite:

```bash
uv run pytest -q -p no:rerunfailures -m "not network"
```

Static checks:

```bash
uv run --locked ruff check src tests scripts
uv run --locked ruff format --check src tests scripts
git ls-files -z | xargs -0 uv run --locked codespell
uv run --locked ty check
uv run --locked lint-imports
```

ty checks `src/`, `scripts/`, `tests/fixtures/`, and the Twitch and YouTube drift
harnesses. It takes the target Python version from `project.requires-python`
and analyzes platform-specific code across platforms. Ruff requires function
annotations in the same files.

Documentation and release contracts:

```bash
uv run pytest -q \
  tests/test_documentation_contract_unit.py \
  tests/test_architecture_doc_contract_unit.py \
  tests/test_mcp_guide_unit.py \
  tests/test_release_metadata_unit.py
```

Opt-in network tests:

```bash
# Stable replay and immutable-resource contracts
uv run pytest -v -m network_replay --run-network

# Volatile live-channel and WebSocket smoke checks
uv run pytest -v -m network_live --run-network

# Asset and access conditions, including the KICK_TEST_REPLAY_CASE contract
uv run pytest -v -m network_environment --run-network

# All network pytest cases, including reasons for skipped probes
uv run pytest -v -rs -m network --run-network
```

### Make targets

| Target | Purpose |
| --- | --- |
| `make setup` | Install Git hooks and synchronize dependencies |
| `make lock` | Update `uv.lock` |
| `make lock-check` | Verify that `uv.lock` matches project metadata |
| `make test` | Run the offline test suite |
| `make lint` | Run Ruff and import-linter |
| `make spell` | Run codespell over every tracked file and filename |
| `make fmt` / `make fmt-check` | Apply or check Ruff formatting |
| `make typecheck` | Run ty |
| `make module-report` | Compare staged source modules with HEAD for review |
| `make coverage` | Run the offline suite with 100% line coverage enforced |
| `make build` | Build the wheel and source distribution |
| `make smoke` | Build and install the wheel in an isolated environment, check the CLI version and typing marker, and render a message with a bundled format. Check the MCP command of the same wheel without the `[mcp]` extra, and with it in a second environment |
| `make check` | Run local lint, spelling, format, type, and offline test checks |
| `make ci` | Run the complete canonical validation path |
| `make clean` | Remove caches, coverage data, build output, and package metadata |

`make ci` runs `lock-check`, `lint`, `spell`, `fmt-check`, `typecheck`,
`coverage`, and `smoke`. The Linux test matrix runs this target after
`uv sync --locked`. CI pins uv to `0.14.0` and `astral-sh/setup-uv` to
`v10.4.2` by full commit SHA. Checkout `v7.0.1` and setup-python `v7.1.0` are
also pinned by full commit SHA. Python setup checks for the latest patch in
each supported minor series. Installation and validation pass the selected
interpreter path through `UV_PYTHON`, so the local `.python-version` cannot
override the CI matrix or the scheduled job's Python version. Use the same uv
version locally when validating tooling changes. For standalone installations,
run `uv self update 0.14.0`.

`make ci` needs Linux, like the MCP server. On other systems pytest leaves out
the tests of the server, so `make coverage` cannot reach 100% there. The tests of
all other code, and of the server's refusal to start, run on every system.

The `[mcp]` extra accepts a range of SDK versions, and `uv.lock` pins one of them.
After a change to the MCP server, run its tests with the lowest version as well,
in an environment of their own:

```bash
(
  set -e
  directory=$(mktemp -d)
  trap 'rm -r "$directory"' EXIT
  export UV_PROJECT_ENVIRONMENT="$directory/venv"
  uv sync --locked
  uv pip install --python "$UV_PROJECT_ENVIRONMENT" 'mcp==2.0.0'
  "$UV_PROJECT_ENVIRONMENT/bin/python" -m pytest -q tests/test_mcp_*_unit.py
)
```

## Dependency refreshes

Preview compatible updates with `uv lock --upgrade --dry-run`. Run
`uv audit --locked` as a separate network check for known dependency
vulnerabilities and adverse package statuses. The audit command is experimental.
Check the maintainers' security advisories too. Newly announced fixes may
be missing from the audit results.

To check the minimum versions published in the wheel, put its runtime
requirements in a temporary project. Run `uv lock --resolution lowest-direct`,
then `UV_RESOLUTION=lowest-direct uv audit --locked` there to keep the same
resolution mode during the audit.

Run the offline HTTP policy, SOCKS, Kick HTTP backend, and Twitch transport
tests against the locked versions and any proposed transport upgrade. Use
`uv run --isolated --locked --with PACKAGE==VERSION python -m pytest` with the
relevant test files to check a candidate without changing the project lockfile.

Run `uv lock --upgrade` to refresh dependencies within the version constraints
in `pyproject.toml`, then `uv sync --locked` and `make ci`. Review the resolved
versions and release notes, especially for networking libraries. Commit the
generated `uv.lock` when intentionally updating dependencies. Wheel installers
use the requirements in `pyproject.toml`, not this lockfile. Raise minimum
versions there when a fix must reach installed users.

The project requires requests 2.34.2 or later and pins the build dependency
setuptools to 84.2.1. The HTTP transport requirements include these fixes.

- urllib3 2.8.1 prevents proxy header leaks when the low-level connection
  pool follows an HTTPS-to-HTTP redirect through a tunnel. It also fixes
  denial of service involving multi-member gzip, malformed chunk sizes, or
  chunked Brotli responses decoded with `brotlicffi`.
- certifi 2026.11.20 includes the November root removals.
- cloudscraper 1.2.71 excludes older releases that can install Js2Py
  affected by CVE-2024-28397.
- curl-cffi 0.17.1 replaces the beta used for the Zstandard security fix.
  The offline Kick checks exercise response decoding and inspect the loaded
  libcurl, Brotli, and Zstandard versions. When Zstandard is available,
  they require version 1.6.0 or later to cover CVE-2026-124851.

Use the November 24, 2026 or newer managed builds of Python 3.12.16, 3.13.18,
and 3.14.10. The Python releases block compromised certificate authority keys
in `ssl`. The November rebuilds update the bundled Expat and Zstandard
libraries with the same Python patch numbers. After updating uv, install the
refreshed builds with
`uv python install --reinstall 3.12.16 3.13.18 3.14.10`, then recreate the
project environment with `uv venv --python 3.12.16 --clear` and
`uv sync --locked`. Existing environments do not automatically switch to an
updated interpreter. The `.python-version` file selects the 3.12 series;
installed environments still need to be recreated after a patch update.
Upgrade pip to at least 26.2.2 wherever it is installed; updating the project's
certifi alone does not replace pip's bundled trust store. It also does not
refresh operating-system or custom CA bundles:
curl-cffi honors CA environment overrides and can use Python's default trust
store. Refresh those stores separately when they are configured. The locked
virtualenv also bundles patched pip for supported Python versions. Keep TLS
verification enabled and verify release checksums when bootstrapping tools
from an environment with an older trust store.

## Architecture and test guardrails

[`AGENTS.md`](../AGENTS.md) defines the binding rules;
[`architecture.md`](architecture.md) lists the layer, API, size, complexity,
typing, coverage, and inventory checks. Treat them as change
detectors, not substitutes for design judgment.
[`maintenance-decisions.md`](maintenance-decisions.md) gives the rationale for
non-obvious choices. It separates the behavior to protect from the design,
which can be simplified.

Source conventions:

- Python modules use `from __future__ import annotations`. Ruff enforces the
  88-column, double-quoted format. Put type-only imports under `TYPE_CHECKING`.
- Add user-facing init, request or runtime fields to the matching dataclass in
  `src/chat_downloader/models/` first. CLI help comes from dataclass metadata,
  while `cli_args.py` registers each flag explicitly.
- Keep `chat_downloader.py` a thin facade and put orchestration in `runtime/`.
- Preserve documented public import paths, including compatibility re-exports.
  Use direct imports inside the package, and avoid forwarding methods that add
  no behavior.
- Avoid `Any` for raw payloads. Reserve `dict[str, Any]` for heterogeneous
  records that the code assembles.
- McCabe complexity is capped at 10. Use `# noqa: C901` only for an
  intrinsically branchy function and include a short rationale.
- Use `--logging debug` or `--verbose` to investigate parsers and transports.
  `--testing` also pauses on debug conditions. Reserve `debug_log()` for
  unexpected data-quality conditions.
- `.git-blame-ignore-revs` records the repository-wide formatting commit. Set
  `git config blame.ignoreRevsFile .git-blame-ignore-revs` to skip it in blame.

Name tests `test_<behavior>.py` or `test_<area>_unit.py`. Coverage pragmas are
only for defensive or unreachable branches and require a one-line reason.

`make ci` enforces line coverage only. After changing control flow, review the
branches that the offline suite leaves untaken:

```bash
uv run --locked coverage run --branch -m pytest -q -p no:rerunfailures \
  -m "not network"
uv run --locked coverage report --fail-under=0
```

Keep detailed diagnostic CLI scenario matrices in-process, restoring logger
state and asserting return codes, stdout, stderr, and content-free errors.
Retain subprocess representatives for script entry points, process exit codes,
and nonblocking rejection of special files. Test streaming by checking that
processing begins before the entire input has been consumed; record counts
alone do not establish bounded-memory behavior.

Use controlled clocks for polling assertions and events to coordinate blocked
workers. Keep real timer composition checks, but avoid narrow elapsed-time
limits that depend on scheduler speed. Before removing a test, identify the
remaining assertions that preserve its behavior and failure modes.

## Documentation ownership

The actual checked-in codebase is the single source of truth for all
documentation of implemented behavior, public interfaces, defaults, project
structure, and executable tooling. Derive claims from source code, bundled
data, and configuration. Give each explanation one owning document and link to
it elsewhere; ownership identifies where prose is maintained, not a second
source of truth.

This rule also applies to code comments, docstrings, CLI help, examples, and
configuration comments. Describe units, mutation, side effects, retry bounds,
and lifecycle ownership from the actual implementation; do not retain claims
from an earlier architecture merely because a test still passes.

Before adding or changing a claim, inspect its implementation using the source
map below. When prose and implementation disagree, correct the prose. Change
code only for a separately established bug or requested behavior change, with
the relevant regression test. Tests verify behavior and protect intended
contracts; fixtures and upstream documentation provide evidence to investigate,
not definitions of this fork's behavior. Historical changelog entries describe
the code at their release; proposals must be clearly identified as
unimplemented. Workflow policies and design rationale record decisions rather
than establish runtime behavior.

| Claim | Codebase source to inspect |
| --- | --- |
| Public API and typed fields/defaults | `src/chat_downloader/__init__.py`, `src/chat_downloader/chat_downloader.py`, `src/chat_downloader/models/`, `src/chat_downloader/runtime/` |
| CLI flags, help, and argument handling | `src/chat_downloader/cli.py`, `src/chat_downloader/cli_args.py`, `src/chat_downloader/models/` |
| Provider URLs, message groups, parsing, and transport | The matching package under `src/chat_downloader/sites/` |
| Output extensions, writing, and text rendering | `src/chat_downloader/output/`, `src/chat_downloader/formatting/`, `src/chat_downloader/sites/output_dispatch.py` |
| Optional stdout compaction and provider state eligibility | `src/chat_downloader/models/_runconfig.py`, `src/chat_downloader/runtime/runner.py`, `src/chat_downloader/sites/_message_dedup.py`, `src/chat_downloader/sites/base.py`, and the matching provider implementation |
| MCP tools, arguments, limits, results, and archive rules | `src/chat_downloader_mcp.py`, `src/chat_downloader/mcp_server/`, and `public_access.py` of each provider |
| Module layout and import boundaries | The source tree and `[tool.importlinter]` in `pyproject.toml` |
| Package metadata, Python requirements, and dependencies | `pyproject.toml`, `src/chat_downloader/metadata.py`, `uv.lock` |
| Development commands, hooks, checks, and hosted CI | `Makefile`, `.pre-commit-config.yaml`, `.github/workflows/ci.yml`, and the relevant tool configuration and check implementation |

Documentation contract tests keep module
inventories, literal repository paths, typed field/default tables, CLI flags
and retrieval examples, request profiles, output formats, public exports, and
provider message-group, live-diagnostic, Kick resource-limit, and MCP tool,
argument, result and limit tables aligned with those sources.
Run the documentation and release contracts listed under Commands, plus
`make spell`, after documentation changes. Passing these checks covers their
specific assertions; review narrative claims against code as well.

| Document | Owns |
| --- | --- |
| `README.md` | Project identity, installation, first run, support policy |
| [`GLOSSARY.md`](../GLOSSARY.md) | Chat capture terminology |
| `docs/cli-usage.md` | CLI recipes, flags, output behavior, user troubleshooting |
| `docs/mcp-server-guide.md` | MCP installation, client setup, archives, tools, limits, privacy |
| `docs/python-api-reference.md` | Public Python objects, configuration, exports |
| Site integration guide | Provider flow, fragility points, drift workflow, open provider watch items |
| `docs/architecture.md` | Module ownership and dependency rules |
| `docs/capability-inventory.md` | Behavior-preservation checklist |
| `docs/maintenance-decisions.md` | Current design rationale and the behavior it protects |
| `CHANGELOG.md` | User-observable and release-relevant changes |
| `AGENTS.md` / nested `AGENTS.md` | Binding agent workflow constraints |

Record open maintenance work in the document that owns the area. State the
observed failure or recurring cost, the source area, and a completion signal
that can be tested or inspected. Kick's
[Public API watch criteria](kick-integration-guide.md#public-api-watch-criteria)
are an example.

The changelog is not a commit diary. Internal refactors, test churn, and doc
maintenance belong in Git history unless they materially change behavior,
compatibility, packaging, validation, or contributor workflow.

When the public import surface changes, keep package `__all__` declarations,
`docs/python-api-reference.md`, and public-API tests aligned.

## Debug sample capture

Unexpected provider payloads can be captured as sanitized JSON while debug
logging is enabled:

```bash
CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1 \
chat_downloader "https://www.youtube.com/watch?v=QBFiiEVBWvE" --logging debug
```

For clean-run diagnosis, YouTube can attempt to capture the first three
structurally valid continuation responses per retrieval run. This requires a
separate opt-in because successful responses contain ordinary public chat data.

```bash
CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES=1 \
CHAT_DOWNLOADER_CAPTURE_YOUTUBE_RESPONSES=1 \
chat_downloader "https://www.youtube.com/watch?v=QBFiiEVBWvE" --logging debug
```

The per-run attempt limit avoids repeatedly sanitizing large responses after
the cap. The shared per-label limit also prevents more than three unique
successful-response files in one process and output directory. API-error and
structurally incomplete response bodies are not classified or captured as
successful responses.

Callers with several related anomaly labels can also provide `sample_group`
and `group_limit` to enforce an aggregate bound. Use distinct normalized names
for groups and labels. See the
[Kick event quotas](kick-integration-guide.md#debug-sample-capture) for an
example where different inputs share a quota.

Snapshots default to a temporary directory. Set
`CHAT_DOWNLOADER_DEBUG_SAMPLE_DIR` to choose a stable location. Review captures
before promoting them into `tests/fixtures/`; captured data is evidence, not an
automatically trusted fixture.

On supported POSIX systems, the capture directory must be owned by the current
user with mode `0700`; sample files use mode `0600`. Capture rejects symbolic
links, unexpected file types, foreign ownership and other permission modes.
With sampling enabled, retrieval checks the directory before opening a site
session. An unsafe directory or missing secure directory-relative no-follow
support can stop retrieval here. Later sample I/O errors cause a warning
and `capture_debug_sample()` returns `None`.
Samples are staged privately and published atomically without replacement only
after the complete file is synchronized. Publication requires same-filesystem
hard-link support. Reusing a deterministic filename validates the stored bytes
against the sanitized payload; incomplete or different contents are rejected,
not reported as a successful capture. Preserve a rejected sample for inspection
and remove it explicitly before retrying. An abrupt stop can leave a private
staging file, but not a partially published sample.
Failures before publication release quota claims for retry. A complete published
or verified existing sample retains its label and group quota slots even if
persistence confirmation fails; capture still warns and returns no successful
path.

Capture applies the [shared redaction rules](python-api-reference.md#debugging-helpers)
and checks the serialized sample for additional patterns such as JWT-shaped
strings. Review logs and samples before sharing them. Unrecognized fields and
parts of plain-text credentials can remain visible. Successful YouTube samples
can also retain public chat contents.

With debug logging and the shared capture flag enabled, these additional
flags sample parsed frames before live deduplication and message filtering.
Attempts span reconnects and count even when a write fails. Repeated payloads
can reuse files. The shared limits apply across runs in the same process and
output directory.

- `CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_FRAMES=1` makes one attempt for each of
  the first three parsed IRC frames. `CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_EVENT_FRAMES=1`
  uses event keys and separate text quotas. Both retain the `\r\n` terminator.
  See the [Twitch rules](twitch-integration-guide.md#clean-run-raw-frame-sampling)
  for limits, key selection and the second attempt on a later matching frame.
- `CHAT_DOWNLOADER_CAPTURE_KICK_FRAMES=1` allows up to three attempts per
  normalized event type and source. See the
  [Kick rules](kick-integration-guide.md#debug-sample-capture) for the labels,
  separate text quotas and anomaly sampling.

When reading urllib3 request targets, expect the query filter to mask
Google API key patterns under `key`. Even an ordinary `key` value can
disappear if it follows a sensitive label in the same query.

Provider-specific diagnosis and fixture-promotion steps live in the
[YouTube](youtube-integration-guide.md),
[Twitch](twitch-integration-guide.md), and
[Kick](kick-integration-guide.md) integration guides.

## Release procedure

1. Confirm `master` is clean and synchronized with `origin/master`. Resolve the
   publication repository from `pyproject.toml`'s `Repository` URL and confirm
   it agrees with `metadata.py::__url__`. A development checkout's `origin`
   can point to a different repository. Check local tags and remote tags and
   releases in the publication repository; metadata or a changelog heading
   alone does not establish that a version was released.
2. Select the next semantic version from the user-visible changes since the
   latest `v*` tag.
3. Move relevant `Unreleased` entries under a new numbered release heading,
   update `src/chat_downloader/metadata.py::__version__`, and keep that version
   as the topmost numbered `CHANGELOG.md` heading. Update every install and
   update command in `README.md` to use the new `v<version>` tag. Setuptools
   reads the package version dynamically from `metadata.py`.
4. Run `uv lock`, `uv lock --check`, `uv sync --locked`, and `make ci`.
5. Inspect the built wheel metadata and confirm the expected version, then
   create and verify the signed release commit.
6. Validate that exact commit across Python 3.12–3.14. Workflow files alone do
   not prove execution: GitHub Actions must be enabled in the validation
   repository, and successful runs must cover the release commit. A candidate
   branch can run hosted checks before publication. Record local matrix and
   opt-in network validation separately from hosted results. After validation,
   create and verify the signed annotated `v<version>` tag at that commit.
7. If the release was prepared in a second checkout, fetch its branch into the
   target checkout, prove the target `master` is an ancestor, and merge with
   `--ff-only`. A fast-forward preserves the reviewed commit identities and is
   preferable to replaying a linearly related branch through cherry-picks.
8. Push `master` and the new tag to the verified publication repository, then
   confirm both remote refs resolve to the expected commits.

`tests/test_release_metadata_unit.py` enforces agreement between the package
version, the topmost numbered changelog release, and the README installation
and update refs.

## Hosted CI

GitHub Actions is the only supported hosted CI platform. The workflow defines
a `test` job for `make ci` on Python 3.12, 3.13, and 3.14 on branch and tag pushes,
pull requests targeting `master`, and manual dispatch. The
[Windows job](#windows-job) has the same triggers. The separate
Python 3.14 `network-replay` job runs stable replay contracts on the weekly
schedule, on manual dispatch, and on branch and tag pushes to
`75ohmantenna/chat-downloader-fork`. All jobs use locked dependencies, read-only
contents permission, concurrency cancellation, and a 20-minute timeout. The `test`
checkout retains full Git history so the fork-history issue-reference guard can
inspect every commit after its recorded baseline. Repository-level Actions
settings control whether these jobs execute; check actual run results before
claiming hosted validation.

Preserve these triggers, the locked sync, the read-only permission, the
concurrency cancellation and the job timeouts when editing the workflow. Do not
add Gitea, Forgejo, Codeberg, or Woodpecker CI configuration.

### Windows job

The `windows-smoke` job runs on native Windows x64 with Python 3.14. It builds
and checks the installed wheel and exercises output locking, rollback,
checkpoint resume, manifest publication, and console behavior.
The console test starts a child process with its own Windows console and checks
that buffered text stays in order when written through either the project or
Python's standard stream. The screen-buffer reader may return a replacement
character for emoji. The console unit tests cover exact encoding, redirected
streams, and partial write failures.

The [installation guide](../README.md#installation) covers Windows support for
users. The MCP server and `make ci` need Linux.
