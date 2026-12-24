# SPDX-License-Identifier: MIT

"""Twitch live startup/IRC diagnostics and clean-run sample capture."""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import contextmanager
from time import monotonic
from typing import TYPE_CHECKING, cast

from chat_downloader.debugging import log
from chat_downloader.redaction import (
    IrcDebugFrame,
    capture_debug_sample,
    sanitize_for_log,
)
from chat_downloader.sites._manifest_fields import ManifestFields
from chat_downloader.sites.proxy import TLS_DIAGNOSTIC_CIPHERS, TLS_DIAGNOSTIC_VERSIONS
from chat_downloader.utils.retrieval_policy import counting

from .constants import (
    ACTION_TYPE_REMAPPING,
    IRC_ANONYMOUS_NICK,
    MESSAGE_GROUPS,
    MESSAGE_TYPE_REMAPPING,
)
from .irc_framing import DamagedLine

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

_EVENT_FRAME_CAPTURE_ENV = "CHAT_DOWNLOADER_CAPTURE_TWITCH_IRC_EVENT_FRAMES"
_EVENT_FRAME_CAPTURE_LIMIT = 12
_EVENT_FRAME_CAPTURE_ATTEMPTS_PER_KEY = 2
_EVENT_FRAME_CAPTURE_GROUP = "twitch-irc-event-frames"
_TEXT_SHAPE_CAPTURE_LIMIT = 3
_EVENT_KEY_COMPONENT_LIMIT = 48
_EVENT_KEY_COMPONENT_RE = re.compile(r"[^a-z0-9]+")
_KNOWN_NORMALIZED_MESSAGE_TYPES = frozenset(
    message_type
    for message_types in MESSAGE_GROUPS.values()
    for message_type in message_types
)
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_CONTROL_FRAME_PREFIX_LIMIT = 128
_BENIGN_NUMERIC_COMMANDS = frozenset(
    {
        "001",  # welcome
        "002",  # host information
        "003",  # server creation time
        "004",  # server/version information
        "353",  # channel names
        "366",  # end of channel names
        "372",  # message of the day
        "375",  # start of message of the day
        "376",  # end of message of the day
    },
)
_BENIGN_CONTROL_COMMANDS = frozenset({"PING", "PONG", "JOIN", "PART", "CAP"}) | (
    _BENIGN_NUMERIC_COMMANDS
)


def _irc_command(frame_prefix: str) -> str | None:
    """Return an IRC command from a bounded frame prefix."""
    parts = frame_prefix.split(maxsplit=3)
    if not parts:
        return None
    command_index = 1 if parts[0].startswith("@") else 0
    if command_index < len(parts) and parts[command_index].startswith(":"):
        command_index += 1
    if command_index >= len(parts):
        return None
    return parts[command_index]


def _control_command(frame_prefix: str) -> str | None:
    """Return an incoming IRC keepalive command from a bounded frame prefix."""
    command = _irc_command(frame_prefix)
    return command if command in {"PING", "PONG"} else None


def _is_benign_control_frame(frame_prefix: str) -> bool:
    """Return whether a complete frame is recognized benign control traffic."""
    if frame_prefix.lstrip().startswith("@"):
        # Tagged frames can match MESSAGE_REGEX and contribute to parsed
        # message counts, so they are not part of this disjoint control count.
        return False
    command = _irc_command(frame_prefix)
    if command not in _BENIGN_CONTROL_COMMANDS:
        return False
    return _is_benign_unmatched_irc_frame(frame_prefix)


MANIFEST_FIELDS = ManifestFields(
    counters=(
        "optional_metadata_degradation_count",
        "optional_metadata_primary_team_service_error_count",
        "connection_setup_duration_ms",
        "connection_setup_max_duration_ms",
        "reconnect_outage_duration_ms",
        "reconnect_outage_max_duration_ms",
        "connection_attempt_count",
        "connection_success_count",
        "join_confirmation_count",
        "connection_setup_failure_count",
        "reconnect_count",
        "server_reconnect_requested_count",
        "received_irc_chunk_count",
        "received_irc_frame_count",
        "benign_irc_control_frame_count",
        "parsed_irc_message_count",
        "parsed_room_state_count",
        "parsed_text_message_count",
        "receive_timeout_count",
        "idle_watchdog_expiration_count",
        "keepalive_ping_sent_count",
        "keepalive_ping_received_count",
        "keepalive_pong_sent_count",
        "keepalive_pong_received_count",
        "duplicate_message_suppressed_count",
        "filtered_message_count",
        "live_emitted_count",
    ),
    labels={
        "irc_tls_version": TLS_DIAGNOSTIC_VERSIONS,
        "irc_tls_cipher": TLS_DIAGNOSTIC_CIPHERS,
    },
)

# Periodic snapshots repeat only integer counters, never frames or endpoints.
_LIVE_SNAPSHOT_COUNTERS = (
    "received_irc_frame_count",
    "parsed_irc_message_count",
    "live_emitted_count",
    "receive_timeout_count",
    "keepalive_ping_sent_count",
    "keepalive_pong_received_count",
    "keepalive_ping_received_count",
    "keepalive_pong_sent_count",
    "reconnect_count",
)


class _TwitchLiveDiagnostics:
    """Fixed-schema counters for one Twitch live IRC run."""

    def __init__(self) -> None:
        self.summary: dict[str, object] = dict.fromkeys(MANIFEST_FIELDS.counters, 0)
        self._outage_started: float | None = None
        self._join_replies: tuple[str, ...] = ()
        # Snapshot timing spans reconnects; it is not part of the manifest.
        self._snapshot_started: float | None = None
        self._last_snapshot: float | None = None

    def start_snapshot_clock(self, now: float) -> None:
        """Anchor periodic snapshots at the first receive loop of the run."""
        if self._snapshot_started is None:
            self._snapshot_started = now
            self._last_snapshot = now

    def due_snapshot(self, now: float, interval: float) -> str | None:
        """Return a content-free counter snapshot once per elapsed interval."""
        if self._snapshot_started is None or self._last_snapshot is None:
            return None
        if now - self._last_snapshot < interval:
            return None
        self._last_snapshot = now
        elapsed = round(now - self._snapshot_started)
        counters = " ".join(
            f"{name}={self.summary[name]}" for name in _LIVE_SNAPSHOT_COUNTERS
        )
        return f"Twitch IRC live snapshot: elapsed_s={elapsed} {counters}"

    @contextmanager
    def measure_connection_setup(self) -> Generator[None]:
        """Measure only connection work, excluding cleanup and retry waits."""
        started = monotonic()
        try:
            yield
        finally:
            self.record_duration("connection_setup", started)

    def record_duration(self, name: str, started: float) -> None:
        """Accumulate a bounded-schema monotonic duration in milliseconds."""
        if name not in {"connection_setup", "reconnect_outage"}:
            return
        elapsed = max(0, round((monotonic() - started) * 1000))
        total = f"{name}_duration_ms"
        maximum = f"{name}_max_duration_ms"
        self.summary[total] = cast("int", self.summary[total]) + elapsed
        self.summary[maximum] = max(cast("int", self.summary[maximum]), elapsed)

    def start_outage(self) -> None:
        """Start one outage, retaining its origin across unsuccessful reconnects."""
        if self._outage_started is None:
            self._outage_started = monotonic()

    def finish_outage(self) -> None:
        """Measure through the first parsed frame or shutdown if recovery failed."""
        if self._outage_started is not None:
            self.record_duration("reconnect_outage", self._outage_started)
            self._outage_started = None

    def increment(self, name: str) -> None:
        """Increment a known integer counter without growing the schema."""
        counting()
        value = self.summary.get(name)
        if isinstance(value, int):
            self.summary[name] = value + 1

    def record_optional_metadata_degradation(self) -> None:
        """Record one content-free recognized metadata degradation."""
        self.increment("optional_metadata_degradation_count")
        # The GraphQL optional-service-error allowlist currently has one field.
        self.increment("optional_metadata_primary_team_service_error_count")

    def expect_join_reply(self, channel: str) -> None:
        """Watch for the server's end-of-names reply once per connection."""
        nick = IRC_ANONYMOUS_NICK
        reply = f"tmi.twitch.tv 366 {nick} #{channel.lower()} :"
        self._join_replies = (f":{nick}.{reply}", f":{reply}")

    @property
    def join_confirmed(self) -> bool:
        """Whether the server has answered this connection's JOIN."""
        return not self._join_replies

    def record_received_frame(self, frame: str | None) -> bool:
        """Count one completed physical line and identify server PINGs."""
        self.increment("received_irc_frame_count")
        if frame is None or "\r" in frame or "\n" in frame:
            return False
        prefix = frame[:_CONTROL_FRAME_PREFIX_LIMIT]
        confirms = self._join_replies and prefix.lower().startswith(self._join_replies)
        if confirms and not isinstance(frame, DamagedLine):
            self._join_replies = ()
            self.increment("join_confirmation_count")
            log("debug", "Received Twitch IRC end-of-names reply (366) after JOIN.")
        control_command = _control_command(prefix)
        if _is_benign_control_frame(prefix):
            self.increment("benign_irc_control_frame_count")
        if control_command == "PING":
            self.increment("keepalive_ping_received_count")
        elif control_command == "PONG":
            self.increment("keepalive_pong_received_count")
        return control_command == "PING"


def _bounded_event_component(value: str) -> str:
    """Return a readable, collision-resistant component for a provider value."""
    normalized = _EVENT_KEY_COMPONENT_RE.sub("-", value.casefold()).strip("-")
    digest = hashlib.sha256(
        value.encode("utf-8"),
    ).hexdigest()[:12]
    prefix_limit = _EVENT_KEY_COMPONENT_LIMIT - len(digest) - 1
    prefix = normalized[:prefix_limit].rstrip("-") or "unknown"
    return f"{prefix}-{digest}"


def _action_event_component(raw_action: str) -> str:
    """Return a readable known action or opaque sanitized unknown identity."""
    if raw_action in ACTION_TYPE_REMAPPING:
        return _bounded_event_component(raw_action)

    sanitized_action = str(sanitize_for_log(raw_action))
    digest = hashlib.sha256(sanitized_action.encode("utf-8")).hexdigest()[:12]
    return f"unknown-{digest}"


def _irc_msg_id(raw_tags: str) -> tuple[bool, str]:
    """Return whether raw IRC tags contain ``msg-id`` and its exact value."""
    found = False
    msg_id = ""
    for raw_tag in raw_tags.split(";"):
        name, separator, value = raw_tag.partition("=")
        if name == "msg-id":
            found = True
            msg_id = value if separator else ""
    return found, msg_id


def _event_capture_key(
    parsed_item: Mapping[str, object],
    raw_action: str,
    raw_tags: str,
) -> str:
    """Classify an event from recognized raw IRC provenance."""
    has_msg_id, raw_msg_id = _irc_msg_id(raw_tags)
    if has_msg_id:
        normalized_message_type = MESSAGE_TYPE_REMAPPING.get(raw_msg_id)
        if normalized_message_type is not None:
            return f"message-{_bounded_event_component(normalized_message_type)}"
        return f"action-{_action_event_component(raw_action)}"

    message_type = parsed_item.get("message_type")
    if (
        raw_action in ACTION_TYPE_REMAPPING
        and isinstance(message_type, str)
        and message_type in _KNOWN_NORMALIZED_MESSAGE_TYPES
    ):
        return f"message-{_bounded_event_component(message_type)}"
    return f"action-{_action_event_component(raw_action)}"


class _EventDiverseIrcFrameCapture:
    """Limit event-key samples and text-shape attempts across reconnects."""

    def __init__(self) -> None:
        self._enabled = (
            os.environ.get(_EVENT_FRAME_CAPTURE_ENV, "").strip().lower()
            in _TRUTHY_ENV_VALUES
        )
        self._captured_event_keys: set[str] = set()
        self._event_key_attempts: dict[str, int] = {}
        self._shape_attempts = {"emotes": 0, "in-reply-to": 0}

    def _capture_text_shapes(
        self,
        raw_frame: str,
        parsed_item: Mapping[str, object],
        raw_action: str,
        raw_tags: str,
    ) -> None:
        """Keep independent, fixed quotas even after the text event was saved."""
        if (
            raw_action != "PRIVMSG"
            or parsed_item.get("message_type") != "text_message"
            or _irc_msg_id(raw_tags)[0]
        ):
            return
        for field in ("emotes", "in_reply_to"):
            shape = field.replace("_", "-")
            if not parsed_item.get(field):
                continue
            if self._shape_attempts[shape] >= _TEXT_SHAPE_CAPTURE_LIMIT:
                continue
            self._shape_attempts[shape] += 1
            capture_debug_sample(
                f"twitch-irc-text-shape-{shape}",
                {"raw": IrcDebugFrame(raw_frame)},
                sample_limit=_TEXT_SHAPE_CAPTURE_LIMIT,
                sample_group="twitch-irc-text-shapes",
                group_limit=2 * _TEXT_SHAPE_CAPTURE_LIMIT,
            )

    def capture(
        self,
        raw_frame: str,
        parsed_item: Mapping[str, object],
        raw_action: str,
        raw_tags: str,
    ) -> None:
        """Sample this frame if eligible, allowing two attempts per event key."""
        if not self._enabled:
            return

        self._capture_text_shapes(raw_frame, parsed_item, raw_action, raw_tags)
        event_key = _event_capture_key(parsed_item, raw_action, raw_tags)
        if event_key in self._captured_event_keys:
            return

        attempts = self._event_key_attempts.get(event_key)
        if attempts is None:
            if len(self._event_key_attempts) >= _EVENT_FRAME_CAPTURE_LIMIT:
                return
            attempts = 0
        if attempts >= _EVENT_FRAME_CAPTURE_ATTEMPTS_PER_KEY:
            return
        self._event_key_attempts[event_key] = attempts + 1

        path = capture_debug_sample(
            f"twitch-irc-event-{event_key}",
            {"raw": IrcDebugFrame(raw_frame)},
            sample_limit=1,
            sample_group=_EVENT_FRAME_CAPTURE_GROUP,
            group_limit=_EVENT_FRAME_CAPTURE_LIMIT,
        )
        if path is not None:
            self._captured_event_keys.add(event_key)


def _is_benign_unmatched_irc_frame(frame: str) -> bool:
    """Return True for an empty line or recognized unmatched IRC traffic."""
    if "\r" in frame or "\n" in frame:
        return False
    if not frame.strip():
        return True
    command = _irc_command(frame)
    if command in {"PING", "PONG", "JOIN", "PART"}:
        return True
    if "tmi.twitch.tv" not in frame:
        return False
    if command in _BENIGN_NUMERIC_COMMANDS:
        return True
    parts = frame.split(maxsplit=4)
    return command == "CAP" and len(parts) >= 4 and parts[2:4] == ["*", "ACK"]
