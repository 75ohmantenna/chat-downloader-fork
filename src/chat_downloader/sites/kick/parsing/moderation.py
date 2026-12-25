# SPDX-License-Identifier: MIT

r"""Normalize Kick moderation events: ban, unban, message-delete, and chat-clear.

Handles ``App\Events\UserBannedEvent``, ``App\Events\UserUnbannedEvent``,
``App\Events\MessageDeletedEvent``, and
``App\Events\ChatClearMessagesEvent`` Pusher payloads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from chat_downloader.sites.kick.parsing.common_fields import (
    _opt_str,
    _parse_timestamp,
    _start_event,
)
from chat_downloader.utils.json_types import get_bool, get_int, get_list

if TYPE_CHECKING:
    from collections.abc import Mapping


def _parse_moderator(raw_mod: object) -> dict[str, Any]:
    """Extract moderator/user ``id`` and ``username`` from a dict when present."""
    result: dict[str, Any] = {}
    if not isinstance(raw_mod, dict):
        return result

    mod_id = _opt_str(raw_mod.get("id"))
    if mod_id is not None:
        result["id"] = mod_id

    username = _opt_str(raw_mod.get("username"))
    if username is not None:
        result["username"] = username

    return result


def _parse_ban_timing(raw: Mapping[str, object]) -> dict[str, object]:
    """Normalize optional temporary/permanent ban timing metadata."""
    metadata: dict[str, object] = {}
    expires_at = raw.get("expires_at")
    if expires_at is not None:
        if isinstance(expires_at, str) and expires_at:
            parsed_expires_at = _parse_timestamp(expires_at)
            if parsed_expires_at is not None:
                metadata["expires_at"] = parsed_expires_at
        else:
            metadata["expires_at"] = expires_at

    duration = get_int(raw, "duration", -1)
    if duration >= 0:
        metadata["duration"] = duration

    if isinstance(raw.get("permanent"), bool):
        metadata["permanent"] = get_bool(raw, "permanent")
    return metadata


def parse_user_banned_event(raw: object) -> dict[str, Any]:
    """Normalize decoded ``UserBannedEvent`` with ``message_type="user_banned"``.

    Raises:
        ParsingError: If ``raw`` is not an object or lacks an ``id``.
    """
    event, info = _start_event(raw, "user-banned", "user_banned")

    metadata: dict[str, Any] = {}

    target = _parse_moderator(event.get("user"))
    if target:
        metadata["user"] = target

    banned_by = _parse_moderator(event.get("banned_by"))
    if banned_by:
        metadata["banned_by"] = banned_by

    metadata.update(_parse_ban_timing(event))

    if metadata:
        info["metadata"] = metadata

    return info


def parse_user_unbanned_event(raw: object) -> dict[str, Any]:
    """Normalize decoded ``UserUnbannedEvent`` with ``message_type="user_unbanned"``.

    Raises:
        ParsingError: If ``raw`` is not an object or lacks an ``id``.
    """
    event, info = _start_event(raw, "user-unbanned", "user_unbanned")

    metadata: dict[str, Any] = {}

    target = _parse_moderator(event.get("user"))
    if target:
        metadata["user"] = target

    unbanned_by = _parse_moderator(event.get("unbanned_by"))
    if unbanned_by:
        metadata["unbanned_by"] = unbanned_by

    if metadata:
        info["metadata"] = metadata

    return info


def parse_message_deleted_event(raw: object) -> dict[str, Any]:
    """Normalize a decoded ``MessageDeletedEvent``.

    The result carries ``message_type="message_deleted"``.

    Raises:
        ParsingError: If ``raw`` is not an object or lacks an ``id``.
    """
    event, info = _start_event(raw, "message-deleted", "message_deleted")

    metadata: dict[str, object] = {}

    raw_message = event.get("message")
    if isinstance(raw_message, dict):
        deleted_msg_id = _opt_str(raw_message.get("id"))
        if deleted_msg_id is not None:
            metadata["deleted_message_id"] = deleted_msg_id

    ai_moderated = event.get("aiModerated")
    if isinstance(ai_moderated, bool):
        metadata["ai_moderated"] = ai_moderated

    raw_rules = event.get("violatedRules")
    if isinstance(raw_rules, list):
        metadata["violated_rules"] = [
            rule for rule in get_list(event, "violatedRules") if isinstance(rule, str)
        ]

    if metadata:
        info["metadata"] = metadata

    return info


def parse_chat_clear_event(raw: object) -> dict[str, Any]:
    """Normalize decoded ``ChatClearMessagesEvent`` with ``message_type="chat_clear"``.

    Raises:
        ParsingError: If ``raw`` is not an object or lacks an ``id``.
    """
    event, info = _start_event(raw, "chat-clear", "chat_clear")

    chatroom_id = event.get("chatroom_id")
    if chatroom_id is not None:
        info["metadata"] = {"chatroom_id": chatroom_id}

    return info
