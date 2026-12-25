# Kick Site Notes

Scope: `src/chat_downloader/sites/kick/`.

- Keep Kick REST, anonymous realtime negotiation, Pusher/Centrifugo transports,
  public snapshots, VOD/clip replay, and event-parser behavior inside this package.
- Before parser reshaping, add or promote a raw fixture under
  `tests/fixtures/kick/`.
- Keep compact-console eligibility in the extractor's `get_console_state`
  capability. Identified prediction snapshots update the display cache;
  creation notices and incomplete snapshots always display. Only unchanged
  complete updates may be compacted. JSONL retains each accepted prediction event.
  The bundled formats select how TXT renders it.
- Use `utils/json_types` accessors for incoming Kick JSON; keep `Any` only for
  opaque transport objects and assembled heterogeneous output.
- Preserve offline-channel chat, preloaded-history/current-pin ordering,
  reconnect backfill, and chronological VOD/clip output unless focused
  regression tests document a behavior change.
- Endpoint status classification is in `api_client.py`, transport construction
  in `http_session.py`, anonymous connection negotiation in
  `realtime_connection.py`, and public-feed orchestration in
  `public_transport.py`. These are the current locations, not requirements.
- Build Pusher and Centrifugo transports from negotiated endpoints. Do not add a
  compiled Pusher key or scan Kick pages for one.
- Run focused checks after edits: `uv run pytest -q tests/test_kick_*`.

Canonical references:

- [`docs/kick-integration-guide.md`](../../../../docs/kick-integration-guide.md)
- [`docs/capability-inventory.md`](../../../../docs/capability-inventory.md)
- [`docs/maintenance-decisions.md`](../../../../docs/maintenance-decisions.md)
