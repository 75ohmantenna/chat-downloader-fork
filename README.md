# chat-downloader-fork

Maintained YouTube, Twitch, and Kick live and replay chat CLI and Python API.
This is a personal fork of
[`xenova/chat-downloader`](https://github.com/xenova/chat-downloader),
targeting Python 3.12+; the CI workflow defines Python 3.12, 3.13, and 3.14 checks.

The supported file formats are JSON Lines (`.jsonl`) and formatted text
(`.txt`). Network tests are opt-in locally; the default suite is fully offline.

## Personal Fork — No Support

I maintain this fork for my own use and publish it in case it is useful to
others. Accordingly:

- **No support is offered.** Issues, pull requests, and feature requests are
  not accepted.
- **Do not file issues or PRs against
  [`xenova/chat-downloader`](https://github.com/xenova/chat-downloader)** for
  problems originating in this fork.
- **No warranty.** See [`LICENSE`](LICENSE).

## Development Notes

Development of this fork has been AI-assisted, primarily with Anthropic's
Claude and OpenAI's Codex. The GitHub Actions workflow configures the canonical
`make ci` quality gate for pushes, pull requests targeting `master`, and manual
runs. Its checks include codespell, Ruff lint and format checks, ty,
import-linter, the offline test suite with 100% line coverage, a package build,
and an isolated installation smoke test. A separate Windows x64 job checks
the installed wheel, output files, replay resume and console behavior on
Python 3.14. These checks do not constitute a
security audit and do not replace your own review.
**Use at your own risk.** A separate Python 3.14 job checks stable replay network
contracts weekly, on manual dispatch, and on branch and tag pushes to
`75ohmantenna/chat-downloader-fork`. Hosted checks require GitHub Actions to be
enabled. Inspect the runs for the commit being released.

## Supported Platforms

| Platform | Current focus |
| --- | --- |
| YouTube | Live and replay chat, including paid messages and memberships |
| Twitch | Live IRC events plus text-message replay for VODs and clips |
| Kick | Negotiated Pusher/Centrifugo live events plus bounded, chronological VOD and clip replay |

## Installation

On 32-bit Windows, the default source build of the required curl-cffi
does not support native x86. On 64-bit Windows, use a 64-bit Python installation
to use a prebuilt curl-cffi wheel.

The commands below install the tagged release.

```bash
uv tool install git+https://github.com/75ohmantenna/chat-downloader-fork.git@v2.9.1
```

Or with pipx:

```bash
pipx install git+https://github.com/75ohmantenna/chat-downloader-fork.git@v2.9.1
```

## Updating

Use the same tool that owns the existing installation. For an installation
managed by `uv`:

```bash
uv tool install --force git+https://github.com/75ohmantenna/chat-downloader-fork.git@v2.9.1
```

For an installation managed by pipx:

```bash
pipx install --force git+https://github.com/75ohmantenna/chat-downloader-fork.git@v2.9.1
```

**Verify the installed command:**

```bash
chat_downloader --version
which chat_downloader
```

## First Run

```bash
chat_downloader "https://www.youtube.com/watch?v=QBFiiEVBWvE"
```

Kick prediction notices include the question, state, outcome vote counts,
complete totals, and an explicit resolved winner when available. To suppress
unchanged prediction updates on stdout while retaining every event in files:

```bash
chat_downloader "https://kick.com/adinross" --message_groups messages,predictions \
  --compact_console --output chat.jsonl --output chat.txt --verify_output
```

Compact console display is opt-in and does not change capture counts or file
verification. Other message types keep their normal display behavior.

Full CLI examples, output-format details, options, and troubleshooting are in
[`docs/cli-usage.md`](docs/cli-usage.md).

## Documentation

The actual checked-in codebase is the single source of truth for all
documentation of implemented behavior. The guides describe the source code,
bundled data, and configuration; tests check their contracts. When a guide
disagrees with the code, verify the implementation and correct the guide.
The [documentation source map](docs/development-workflow-guide.md#documentation-ownership)
identifies where to verify each kind of claim.

- [`docs/cli-usage.md`](docs/cli-usage.md) — CLI recipes, flags, output
  formats, troubleshooting
- [`docs/python-api-reference.md`](docs/python-api-reference.md) — embeddable
  Python API and typed dataclass reference
- [`docs/capability-inventory.md`](docs/capability-inventory.md) — behavior
  preservation checklist for refactors
- [`docs/youtube-integration-guide.md`](docs/youtube-integration-guide.md) —
  YouTube capture flow and module map
- [`docs/twitch-integration-guide.md`](docs/twitch-integration-guide.md) —
  Twitch capture flow and transport map
- [`docs/kick-integration-guide.md`](docs/kick-integration-guide.md) —
  Kick negotiated public live capture plus VOD and clip replay flow
- [`docs/development-workflow-guide.md`](docs/development-workflow-guide.md) —
  development workflow and validation commands
- [`docs/architecture.md`](docs/architecture.md) — package ownership,
  lifecycle, and dependency rules
- [`CHANGELOG.md`](CHANGELOG.md) — user-visible changes grouped by release
- [`docs/maintenance-backlog.md`](docs/maintenance-backlog.md) and
  [`docs/maintenance-decisions.md`](docs/maintenance-decisions.md) — current
  watch items and durable design rationale

## Credit

This fork is maintained by
[`75ohmantenna`](https://github.com/75ohmantenna). Fork-specific
modifications, enhancements, documentation, and packaging changes are credited
to `75ohmantenna`.

Credit for the core idea and the original YouTube and Twitch implementations
belongs to [`xenova`](https://github.com/xenova) and the upstream
[`chat-downloader`](https://github.com/xenova/chat-downloader) contributors.
Their original MIT license notice is preserved in [`LICENSE`](LICENSE).

## License

[MIT](LICENSE)
