# Repository Guide

`chat-downloader-fork` is a Python 3.12+ CLI and typed API for YouTube, Twitch,
and Kick live chat and replay. It is a personal fork of
`xenova/chat-downloader`; upstream does not support fork-owned changes.

The checked-in code, bundled data and configuration are the source of truth for
behavior, interfaces and defaults. Check a claim against them before writing it
down. When prose and code differ, correct the prose, unless you are fixing a
separately established bug or making a requested change. This guide sets workflow
rules, not runtime behavior.

## Guides

| Topic | Guide |
| --- | --- |
| Setup, commands and Make targets | [Setup](docs/development-workflow-guide.md#setup), [Make targets](docs/development-workflow-guide.md#make-targets) |
| Source and test conventions | [Guardrails](docs/development-workflow-guide.md#architecture-and-test-guardrails) |
| Hosted CI and its triggers | [Hosted CI](docs/development-workflow-guide.md#hosted-ci) |
| Windows support and checks | [Windows job](docs/development-workflow-guide.md#windows-job) |
| MCP server | [MCP server guide](docs/mcp-server-guide.md) |
| Releases | [Release procedure](docs/development-workflow-guide.md#release-procedure) |
| Module layout and import boundaries | [Architecture](docs/architecture.md) |
| Design rationale | [Maintenance decisions](docs/maintenance-decisions.md) |
| Behavior to preserve in refactors | [Capability inventory](docs/capability-inventory.md) |
| Which document owns a claim | [Documentation ownership](docs/development-workflow-guide.md#documentation-ownership) |

## Workflow

- Run `git status --short --branch` before editing. Work on the requested branch
  and preserve unrelated changes, including staged ones.
- Make the smallest cohesive change. Update the guide that owns any changed
  behavior, public API, project structure or tooling in the same piece of work.
- Prefer a simpler design when tests through the real callers show the same
  behavior. Protect the behavior in the maintenance decisions, and record why the
  design changed.
- After staging source changes, read `make module-report`. Module size is advice.
  Justify each new use of `Any` in a comment beside it or in the commit message.
- Do not weaken a check without documenting the reason.
- Version changes must update `CHANGELOG.md`. Its top numbered release heading
  must match `metadata.py::__version__`.
- `uv.lock` is generated and tracked. Regenerate it with `uv lock` when
  dependency or version metadata changes. Do not edit or commit `dist/`, coverage
  files or package metadata directories.

## Tests

```bash
uv run pytest tests/FILE.py -q
uv run pytest tests/FILE.py::test_name -q
make ci
```

`make ci` is the canonical check. It covers the lockfile, lint and import
boundaries, spelling, formatting, types, 100% offline line coverage, and a smoke
test of the built package. Minimum verification:

- Documentation only: `make spell` and the
  [documentation contracts](docs/development-workflow-guide.md#commands).
- Source or test: focused tests while iterating, then lint, format, ty and the
  offline suite.
- Parser, retry, output, runtime or public API: also add a regression test.
- Tooling, packaging, architecture or cross-cutting changes: `make ci`.

Test through the callers that production uses. Before dropping a test, show which
remaining assertions cover its behavior and failure modes. Network tests are
opt-in locally with `--run-network`; the
[workflow guide](docs/development-workflow-guide.md#daily-workflow) lists the
channel settings for delivery checks.

## Git

- Commit subjects use `topic: imperative summary`, where topic is `build`,
  `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style`, or
  `test`. Keep subjects at 72 characters or fewer with no trailing period.
  Bodies use one `- ` bullet per logical change, wrapped at 72 columns.
- Never put a bare issue reference such as `#123` in a commit message. The
  history check covers merge commits too. Merge pull requests with an explicit
  subject:

  ```bash
  gh pr merge <N> --merge --subject "topic: short imperative summary"
  ```

  Prefer a merge commit when the branch contains a release tag so the tagged
  commit remains reachable from `master`.
- Before publishing, read every message in `git log origin/master..HEAD`, run
  `uv run --locked python scripts/check_issue_references.py`, and pass `make ci`
  on the commit to be published. A bad message is cheap to correct only while it
  is local, and reverting a commit does not remove its message from history.
- Get explicit approval before rewriting history. That includes amending,
  rebasing, resetting a branch and force-pushing.
- Do not file fork-originating issues or pull requests upstream. Do not cite or
  link upstream issue or pull request discussions in docs, source, tests,
  fixtures or release notes; keep regression context self-contained.

## Providers

- Keep provider behavior in its package under `src/chat_downloader/sites/` and
  follow that package's scoped `AGENTS.md`:
  [YouTube](src/chat_downloader/sites/youtube/AGENTS.md),
  [Twitch](src/chat_downloader/sites/twitch/AGENTS.md) and
  [Kick](src/chat_downloader/sites/kick/AGENTS.md).
- Provider packages do not import each other. Runtime, output and formatting code
  does not import a concrete provider. `uv run lint-imports` checks both rules.
- Read incoming provider JSON through the `utils/json_types` accessors.
- Promote a curated fixture under `tests/fixtures/` before changing how a parser
  reads a payload.
