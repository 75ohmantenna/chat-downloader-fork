# Repository Guide

The actual checked-in codebase is the single source of truth for all
documentation, comments, and docstrings about implemented behavior, public
interfaces, defaults, project structure, and executable tooling. This includes
source code, bundled data, and configuration. Tests verify behavior and protect
intended contracts; documentation and fixtures describe it rather than override
it. Verify claims against the relevant implementation before adding or updating
prose, including this guide and nested agent guides. When they differ, correct
the prose; change code only for a separately established bug or requested
behavior change.
Historical release notes describe their release, and plans must be clearly
identified as unimplemented. This guide sets repository workflow and review
rules, not runtime behavior. See the documentation source map in
[`docs/development-workflow-guide.md`](docs/development-workflow-guide.md#documentation-ownership).

## Project facts

`chat-downloader-fork` is a Python 3.12+ CLI and typed API for YouTube, Twitch,
and Kick live chat and replay. The CI workflow targets Python 3.12, 3.13, and
3.14. It is a personal fork of `xenova/chat-downloader`; upstream does not
support fork-owned changes.

Important locations:

- `src/chat_downloader/chat_downloader.py`: thin public facade.
- `src/chat_downloader/models/`: canonical init, request, and run parameters.
- `src/chat_downloader/runtime/`: orchestration, iteration, deadlines, and
  shutdown.
- `src/chat_downloader/sites/`: provider implementations; provider directories
  have additional scoped `AGENTS.md` files.
- `src/chat_downloader/output/` and `src/chat_downloader/formatting/`:
  provider-neutral output and rendering.
- `tests/fixtures/`: maintained provider payload fixtures.
- `docs/architecture.md`: module inventory and dependency guardrails.
- `docs/capability-inventory.md`: behavior-preservation checklist.
- `docs/development-workflow-guide.md`: full local and release workflow.
- `docs/maintenance-backlog.md` and `docs/maintenance-decisions.md`: open work
  and durable design decisions.

`--compact_console` is a runtime-only, opt-in stdout policy. Provider capability
methods select eligible state updates; file writers, captured-message counts,
and JSONL/TXT parity retain their existing behavior. Keep provider state
selection in its site package and bounded generic compaction in shared code.

Supported output extensions are `.jsonl` and `.txt`. `uv.lock` is generated and
tracked; regenerate it with `uv lock` when dependency or version metadata
changes require it. `dist/`, coverage files, and package metadata directories
are generated build output; do not hand-edit or commit them.

## Architecture invariants

- Keep the facade thin; put runtime orchestration in `runtime/`.
- Add user-facing init, request, or runtime fields to the matching dataclass in
  `models/` first. CLI help comes from dataclass metadata, while parser
  registration remains explicit in `cli_args.py`.
- Keep provider behavior in its site package. YouTube, Twitch, and Kick are
  import-independent, and provider-neutral runtime/output/formatting code must
  not import a concrete site package. `lint-imports` enforces these boundaries.
- Use `utils/json_types` accessors for incoming provider JSON. Avoid `Any` for
  raw payloads; reserve `dict[str, Any]` for genuinely heterogeneous
  accumulators.
- Split by cohesive behavior. Keep helpers that need broad parent state on the
  owning class. A pure helper or an independently testable state machine can
  have one production caller. Cover the assembled path when extracting a helper
  cluster.
- Preserve documented public import paths, including compatibility re-exports.
  Use direct imports for internal dependencies and avoid forwarding methods
  that add no behavior.
- Treat the 400-line ratchet as a prompt to review cohesion. Allowlist an
  unusually large cohesive module with a rationale.

## Setup and commands

```bash
make setup
uv run pytest tests/FILE.py -q
uv run pytest tests/FILE.py::test_name -q
uv run pytest -q -p no:rerunfailures -m "not network"
uv run pytest -v -rs -m network --run-network
make lint
make spell
make fmt-check
make typecheck
uv run lint-imports
make ci
```

`make setup` installs pre-commit/pre-push hooks and runs `uv sync`. Network tests
are opt-in locally. For delivery checks, select active chat channels with
`TWITCH_TEST_CHANNEL`, `YOUTUBE_TEST_CHANNEL_ID`, and `KICK_TEST_CHANNEL`.
Set `KICK_TEST_REPLAY_CASE` to an independently recorded contract for a
currently available Kick recording. The canonical `make ci` target checks the
lockfile, lint, spelling, formatting, types, and 100% offline line coverage,
then builds and smoke-tests the package.

Minimum verification:

- Documentation-only: `make spell` plus relevant documentation contract tests.
- Source or test: focused tests while iterating, then lint, format, ty,
  `lint-imports`, and the offline suite.
- Parser, retry, output, runtime, or public API: add a regression test; promote a
  curated fixture before changing parser behavior.
- Tooling, packaging, architecture, or cross-cutting changes: run `make ci`.

## Code and documentation conventions

- Python modules use `from __future__ import annotations`. Ruff enforces the
  88-column, double-quoted format. Put type-only imports under `TYPE_CHECKING`.
- Mccabe complexity is capped at 10. Use `# noqa: C901` only for an intrinsically
  branchy function and include a short rationale.
- Name tests `test_<behavior>.py` or `test_<area>_unit.py`. Coverage pragmas are
  only for defensive or unreachable branches and require a one-line reason.
- Use `--logging debug` or `--verbose` for parser/transport investigation.
  `--testing` also pauses on debug conditions. Reserve `debug_log()` for
  unexpected data-quality conditions.
- Update the owning guide with user-facing behavior, public API, project
  structure, or tooling changes. Version changes must update `CHANGELOG.md`;
  its top numbered release heading must match `metadata.py::__version__`.
- Keep architecture package inventories aligned with source. Preserve local
  links, CLI defaults/groups, public imports, facade/request parameter parity,
  Makefile contracts, `Any` density, and module-size ratchets.
- `.git-blame-ignore-revs` records the repository-wide formatting commit; set
  `git config blame.ignoreRevsFile .git-blame-ignore-revs` when using blame.

## Project policies

- Check `git status --short --branch` before editing. Work on the requested
  branch and preserve unrelated changes. Do not weaken ratchets or reopen a
  closed maintenance deferral without documented evidence.
- Do not file fork-originating issues or pull requests upstream. Do not cite or
  link upstream issue/PR discussions in project docs, source, tests, fixtures,
  or release notes; keep regression context self-contained.
- GitHub Actions is the only hosted CI. Preserve `make ci` on branch and tag
  pushes, pull requests targeting `master`, and manual dispatch across Python
  3.12–3.14. The separate Python 3.14 `network-replay` job selects the
  `network_replay` pytest marker on the weekly schedule, on manual dispatch,
  and on pushes to `75ohmantenna/chat-downloader-fork`. Preserve those
  triggers, locked sync, read-only contents permission, concurrency
  cancellation, and job timeouts. Do not add other hosted CI configurations.
- Commit subjects use `topic: imperative summary`, where topic is `build`,
  `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style`, or
  `test`. Keep subjects at 72 characters or fewer with no trailing period.
  Bodies use one `- ` bullet per logical change, wrapped at 72 columns.
- Never put a bare issue reference such as `#123` in a commit message. The
  history check covers merge commits too. Merge pull requests with an explicit
  subject, for example:

  ```bash
  gh pr merge <N> --merge --subject "topic: short imperative summary"
  ```

  Prefer a merge commit when the branch contains a release tag so the tagged
  commit remains reachable from `master`. Reverting a violating merge does not
  remove it from reachable history; amend and force-push before others build on
  it.
