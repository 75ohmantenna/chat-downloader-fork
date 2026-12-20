# SPDX-License-Identifier: MIT

"""Kick manifest counters and defaults for older live summaries."""

from __future__ import annotations

from chat_downloader.sites._manifest_fields import ManifestFields

# Keep the published counter order. None marks counters required in every summary.
LIVE_COUNTER_DEFAULTS: dict[str, int | None] = {
    "websocket_frame_count": None,
    "control_frame_count": None,
    "parsed_event_count": None,
    "unsupported_event_count": None,
    "unknown_message_type_count": None,
    "malformed_event_count": None,
    "invalid_websocket_frame_count": None,
    "websocket_reconnect_count": None,
    "pusher_error_count": None,
    "pusher_key_recovery_count": None,
    "pusher_connection_count": 0,
    "centrifugo_connection_count": 0,
    "public_state_poll_count": 0,
    "public_state_poll_failure_count": 0,
    "public_subscription_count": 0,
    "synthetic_frame_count": 0,
    "preloaded_emitted_count": None,
    "startup_backfill_emitted_count": 0,
    "history_recovery_failure_count": 0,
    "live_emitted_count": None,
    "reconnect_backfill_emitted_count": None,
    "reconnect_backfill_truncated_count": 0,
    "reconnect_backfill_truncated_microseconds": 0,
}

# Keep this group fixed. Older summaries lack the entire group and cannot
# establish that the run filtered or suppressed zero records.
DELIVERY_COUNTERS = (
    "preloaded_duplicate_count",
    "preloaded_filtered_count",
    "startup_backfill_duplicate_count",
    "startup_backfill_filtered_count",
    "reconnect_backfill_duplicate_count",
    "reconnect_backfill_filtered_count",
    "live_duplicate_count",
    "live_filtered_count",
    "live_pending_count",
)
LIVE_OUTCOMES = ("live_emitted_count", "live_duplicate_count", "live_filtered_count")
PARTIAL_LIVE_STOPS = ("message_limit", "timeout", "inactivity_timeout", "interrupted")

REPLAY_COUNTERS = (
    "pages",
    "empty_pages",
    "raw_records",
    "skipped_records",
    "before_start",
    "after_end",
    "malformed_timestamp",
    "malformed_object",
    "parse_error",
    "filtered_records",
    "duplicate_records",
    "selected_records",
    "emitted_records",
)

MANIFEST_FIELDS = ManifestFields(
    counters=(
        *LIVE_COUNTER_DEFAULTS,
        *DELIVERY_COUNTERS,
        "last_websocket_frame_timestamp",
        "last_rest_snapshot_timestamp",
        *REPLAY_COUNTERS,
    )
)
