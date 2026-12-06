# Maintenance Backlog

This file contains only current, evidence-backed maintainability work.
Completed work and standing design choices do not belong here; their durable
rationale is in
[`maintenance-decisions.md`](maintenance-decisions.md), while implementation
history remains available through Git and `CHANGELOG.md`.

## Adding an item

An item needs:

- an observed failure, recurring maintenance cost, or organically breached
  guardrail;
- a concrete owner or source area;
- a completion signal that can be tested or inspected;
- links to any decision that constrains the solution.

Do not add scheduled cleanup rounds or stale source metrics. Tests and source
code are authoritative for line counts, complexity, coverage, and per-module `Any` caps.

## Open work

### Protect output rollback from concurrent writers

The [output dispatcher](../src/chat_downloader/sites/output_dispatch.py) saves
file lengths and restores them after a failed multi-file record. A second
capture can append to the same file between those operations. The checkpoint
lock is scoped to the checkpoint path, so it does not exclude independent
appenders to the output files.

Define writer ownership for the resolved destinations. Verify with two
independent captures that a failed write cannot remove records accepted by the
other capture. Preserve descriptor-based recovery for the files a capture owns.
See [output destination selection](maintenance-decisions.md#compare-output-destinations-after-expansion)
and [checkpoint ownership](maintenance-decisions.md#keep-checkpoint-verification-and-persistence-together).

### Validate the first JSONL record before activating outputs

The [output dispatcher](../src/chat_downloader/sites/output_dispatch.py)
formats the first TXT record before activating the writer group.
The [JSONL writer](../src/chat_downloader/output/writers.py) serializes its
first record after activation. An unsupported value can therefore fail
serialization after an existing archive has been truncated.

Verify that a rejected first record preserves existing JSONL and TXT files in
overwrite mode. Use the same encoded record for validation and writing. See
[output destination selection](maintenance-decisions.md#compare-output-destinations-after-expansion).

### Give each CLI invocation its own logging handler

The [console handler](../src/chat_downloader/debugging.py) captures stderr at
import time, so an embedded [CLI invocation](../src/chat_downloader/cli.py) can
write to the old stream after its caller redirects stderr. A warning from a
child of the urllib3 logger can also reach the CLI handler with `--logging none`.

Test redirected stderr, a child logger at `--logging none`, and restoration of
host logging configuration after repeated calls to `main()`.

### Exercise the installed wheel and capture I/O on native Windows

The [installation guide](../README.md#installation) covers 64-bit Windows.
The [CI workflow](../.github/workflows/ci.yml) runs on Ubuntu, and the offline
publication tests substitute the operating-system selection for Windows cases.
Run a focused native Windows smoke test for wheel installation, capture writes,
checkpoint resume, and manifest publication without replacing an existing file.
Keep the existing Linux coverage and provider replay jobs.

## Active watchlist

### Kick official Public API

**Status: watch; no implementation work is currently justified.** Use the
official API as a schema reference and possible future authenticated option.
Do not replace the current read-only capture path until Kick exposes a
documented read-chat, replay-chat, or equivalent event stream that covers it.

- Official documentation: <https://docs.kick.com/>
- Documentation source: <https://github.com/KickEngineering/KickDevDocs>
- Relevant current surfaces: channel metadata, paginated livestream metadata,
  per-user live status, and chat, subscription, moderation, and gift webhook
  schemas.
- Current Chat API operations send and delete messages; they do not retrieve
  chat history or provide an unauthenticated live read stream.
- Revisit when the official API adds a read surface that can preserve current
  live, offline-channel, preloaded-history, reconnect-backfill, VOD, and clip
  behavior.
