# SPDX-License-Identifier: MIT

"""Dispatch Kick events from normalized Pusher-style realtime envelopes.

Pusher frames, Centrifugo publications and synthetic REST snapshots share
the same event envelope. ``EVENT_NAME_MAP`` resolves event names to message
types. Public events use ``parse_public_event`` and other recognized types
use the parser dispatch table. Control frames are counted and omitted from
message output. Non-heartbeat controls are debug-logged. Unknown events can
be logged and sampled through the sanitized opt-in mechanism before skipping.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from chat_downloader.debugging import logger
from chat_downloader.errors import ParsingError
from chat_downloader.redaction import capture_debug_sample
from chat_downloader.sites.kick.constants import (
    EVENT_NAME_MAP,
    KICK_DEBUG_SAMPLE_LIMIT,
    KICK_UNKNOWN_EVENT_SAMPLE_LIMIT,
    MESSAGE_TYPE_REMAPPING,
    PUSHER_CONNECTION_ESTABLISHED,
    PUSHER_ERROR,
    PUSHER_PING,
    PUSHER_PONG,
    PUSHER_SUBSCRIPTION_SUCCEEDED,
)
from chat_downloader.sites.kick.errors import KickError
from chat_downloader.sites.kick.parsing.hosts import (
    normalize_compact_host,
    parse_stream_host_event,
)
from chat_downloader.sites.kick.parsing.messages import parse_chat_message
from chat_downloader.sites.kick.parsing.moderation import (
    parse_chat_clear_event,
    parse_message_deleted_event,
    parse_user_banned_event,
    parse_user_unbanned_event,
)
from chat_downloader.sites.kick.parsing.pins import (
    parse_pinned_message_created_event,
    parse_pinned_message_deleted_event,
)
from chat_downloader.sites.kick.parsing.polls import (
    parse_poll_deleted_event,
    parse_poll_update_event,
)
from chat_downloader.sites.kick.parsing.public_events import (
    PUBLIC_MESSAGE_TYPES,
    normalize_compact_gifts,
    parse_public_event,
)
from chat_downloader.sites.kick.parsing.subscriptions import (
    parse_gifted_subscriptions_event,
    parse_subscription_event,
)
from chat_downloader.utils.json_types import get_int, get_str

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

#: Expected Pusher-style controls counted and omitted from message output.
_KNOWN_CONTROL_EVENTS = frozenset(
    {
        PUSHER_CONNECTION_ESTABLISHED,
        PUSHER_SUBSCRIPTION_SUCCEEDED,
        PUSHER_PING,
        PUSHER_PONG,
    }
)

MALFORMED_EVENT_TYPE_DIAGNOSTIC_PREFIX = "malformed_event_type:"

#: Maps normalized message types to their parser functions.
_PARSER_DISPATCH: dict[str, Callable[[object], dict[str, Any] | None]] = {
    "text_message": parse_chat_message,
    "subscription": parse_subscription_event,
    "gifted_subscriptions": parse_gifted_subscriptions_event,
    "user_banned": parse_user_banned_event,
    "user_unbanned": parse_user_unbanned_event,
    "message_deleted": parse_message_deleted_event,
    "pinned_message": parse_pinned_message_created_event,
    "pinned_message_deleted": parse_pinned_message_deleted_event,
    "stream_host": parse_stream_host_event,
    "chat_clear": parse_chat_clear_event,
    "poll_update": parse_poll_update_event,
    "poll_deleted": parse_poll_deleted_event,
}


def _decode_event_data(data: object) -> object:
    """Decode the ``data`` field of a normalized Kick event.

    Parse JSON strings once more and pass through already decoded payloads.

    Args:
        data: The event's raw ``data`` field.

    Returns:
        The decoded payload.

    Raises:
        ParsingError: If ``data`` is a string that is not valid JSON.
    """
    if isinstance(data, str):
        try:
            return json.loads(data)
        except (json.JSONDecodeError, ValueError) as error:
            msg = "Kick event 'data' was not valid JSON."
            raise ParsingError(msg) from error
    return data


def _record_diagnostic(
    callback: Callable[[str], None] | None,
    name: str,
) -> None:
    """Record one event-dispatch diagnostic when a callback is configured."""
    if callback is not None:
        callback(name)


def _normalize_compact_live_payload(  # noqa: C901 — independent compact provider event shapes
    message_type: str,
    payload: object,
    received_timestamp: int | None,
) -> object:
    """Expand observed compact live shapes into canonical parser inputs."""
    if (
        not isinstance(received_timestamp, int)
        or isinstance(received_timestamp, bool)
        or received_timestamp < 0
    ):
        return payload

    if message_type == "stream_host":
        return normalize_compact_host(payload, received_timestamp)

    if message_type == "gifted_subscriptions":
        return normalize_compact_gifts(payload, received_timestamp)

    if message_type == "chat_clear" and (payload == [] or isinstance(payload, dict)):
        normalized = dict(payload) if isinstance(payload, dict) else {}
        normalized.setdefault("id", f"kick-chat-clear:{received_timestamp}")
        return normalized

    if message_type == "pinned_message_deleted" and payload == []:
        return {"id": f"kick-unpin:{received_timestamp}"}

    if message_type == "poll_deleted":
        normalized = dict(payload) if isinstance(payload, dict) else {}
        if normalized.get("id") is None:
            normalized["id"] = f"kick-poll-deleted:{received_timestamp}"
        return normalized

    if message_type == "poll_update" and isinstance(payload, dict):
        normalized = dict(payload)
        if normalized.get("id") is None:
            normalized["id"] = f"kick-poll-update:{received_timestamp}"
        return normalized

    if (
        message_type != "subscription"
        or not isinstance(payload, dict)
        or payload.get("id") is not None
        or "sender" in payload
        or "metadata" in payload
    ):
        return payload

    username = get_str(payload, "username").strip()
    months = get_int(payload, "months")
    chatroom_id = get_int(payload, "chatroom_id")
    if not username or months < 1 or chatroom_id < 1:
        return payload

    normalized = dict(payload)
    normalized.update(
        {
            "id": f"kick-subscription:{received_timestamp}",
            "sender": {"username": username},
            "metadata": {"subscription": {"months": months}},
        }
    )
    return normalized


def dispatch_event(  # noqa: C901 — protocol, dispatch, and malformed-event accounting
    frame: Mapping[str, object],
    *,
    record_diagnostic: Callable[[str], None] | None = None,
    received_timestamp: int | None = None,
) -> dict[str, Any] | None:
    """Dispatch one normalized Kick event to its handler.

    Args:
        frame: Event envelope containing an ``event`` name and ``data`` payload.
        record_diagnostic: Optional named live-run counter callback.
        received_timestamp: UTC receive time in microseconds; live-only
            compact payloads use it for namespaced fallback event IDs.

    Returns:
        Normalized chat message for a recognized event, or ``None`` for
        control frames, unknown events, and unparsable payloads (skipped,
        not raised).

    Raises:
        KickError: The frame is a ``pusher:error`` event.
    """
    event_name = frame.get("event")

    # Validate the event name before hash-based protocol and parser lookups.
    if not isinstance(event_name, str):
        _record_diagnostic(record_diagnostic, "unsupported_event_count")
        capture_debug_sample(
            "kick-unknown-event",
            {"raw": frame, "reason": "missing or non-string event name"},
            sample_limit=KICK_DEBUG_SAMPLE_LIMIT,
        )
        logger.debug("Skipping Kick frame with a missing or non-string event name.")
        return None

    # --- Pusher protocol errors -----------------------------------------------
    if event_name == PUSHER_ERROR:
        _record_diagnostic(record_diagnostic, "pusher_error_count")
        capture_debug_sample(
            "kick-pusher-error",
            {"raw": frame},
            sample_limit=KICK_DEBUG_SAMPLE_LIMIT,
        )
        msg = "Kick Pusher returned an error event (subscription/protocol failure)."
        raise KickError(msg)

    # --- Pusher-style controls (count and omit from message output) -----------
    if event_name in _KNOWN_CONTROL_EVENTS:
        _record_diagnostic(record_diagnostic, "control_frame_count")
        if event_name not in (PUSHER_PING, PUSHER_PONG):
            logger.debug(
                "Ignoring normalized Kick realtime control event: %s", event_name
            )
        return None

    # --- Resolve the event name to a normalized message type ------------------
    message_type = EVENT_NAME_MAP.get(event_name)
    if message_type is None:
        _record_diagnostic(record_diagnostic, "unsupported_event_count")
        event_label = "kick-unknown-event-" + event_name.rsplit("\\", 1)[-1]
        capture_debug_sample(
            event_label,
            {"raw": frame, "event_name": event_name},
            sample_limit=KICK_UNKNOWN_EVENT_SAMPLE_LIMIT,
            sample_group="kick-unknown-event",
            group_limit=KICK_DEBUG_SAMPLE_LIMIT,
            skip_redundant=True,
        )
        logger.debug("Skipping unsupported Kick event: %s", event_name)
        return None

    # --- Look up the parser and run it ----------------------------------------
    parser = _PARSER_DISPATCH.get(message_type)
    if message_type in PUBLIC_MESSAGE_TYPES:

        def parser(payload: object) -> dict[str, object]:
            return parse_public_event(frame, payload, message_type, received_timestamp)

    if parser is None:  # pragma: no cover — programming error guard
        _record_diagnostic(record_diagnostic, "malformed_event_count")
        _record_diagnostic(
            record_diagnostic,
            MALFORMED_EVENT_TYPE_DIAGNOSTIC_PREFIX + message_type,
        )
        capture_debug_sample(
            "kick-malformed-event",
            {
                "raw": frame,
                "message_type": message_type,
                "reason": "no registered parser",
            },
            sample_limit=KICK_DEBUG_SAMPLE_LIMIT,
        )
        logger.debug("No parser registered for message type: %s", message_type)
        return None

    try:
        raw_payload = _decode_event_data(frame.get("data"))
        payload = _normalize_compact_live_payload(
            message_type,
            raw_payload,
            received_timestamp,
        )
        if (
            message_type == "text_message"
            and isinstance(payload, dict)
            and str(payload.get("type")) not in MESSAGE_TYPE_REMAPPING
        ):
            _record_diagnostic(record_diagnostic, "unknown_message_type_count")
        message = parser(payload)
        if message is not None and event_name in {
            "GiftedSubscriptionsEvent",
            "App\\Events\\StreamHostedEvent",
            "App\\Events\\ChatroomClearEvent",
        }:
            metadata = cast("dict[str, object]", message.setdefault("metadata", {}))
            metadata["kick_event"] = {
                "event_name": event_name,
                "channel": frame.get("channel"),
                "data": raw_payload,
            }
    except (
        ParsingError,
        ValueError,
        TypeError,
        OverflowError,
        KeyError,
        IndexError,
    ) as error:
        _record_diagnostic(record_diagnostic, "malformed_event_count")
        _record_diagnostic(
            record_diagnostic,
            MALFORMED_EVENT_TYPE_DIAGNOSTIC_PREFIX + message_type,
        )
        # Skip recognized malformed payloads without reconnecting the feed.
        capture_debug_sample(
            "kick-malformed-event",
            {
                "raw": frame,
                "message_type": message_type,
                "error": str(error),
            },
            sample_limit=KICK_DEBUG_SAMPLE_LIMIT,
        )
        logger.debug("Skipping malformed Kick %s: %s", message_type, error)
        return None
    else:
        if message is not None:
            _record_diagnostic(record_diagnostic, "parsed_event_count")
        return message
