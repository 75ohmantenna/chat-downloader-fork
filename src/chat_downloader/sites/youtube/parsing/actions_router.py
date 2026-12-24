# SPDX-License-Identifier: MIT

"""Dispatcher for YouTube chat action processing."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite
from typing import TYPE_CHECKING, Any

from chat_downloader.debugging import debug_log
from chat_downloader.redaction import capture_debug_sample
from chat_downloader.sites.youtube.constants_actions_messages_core import (
    _KNOWN_ADD_BANNER_TYPES,
    _KNOWN_IGNORE_ACTION_TYPES,
    _KNOWN_INTERACTIVITY_WIDGET_ACTION_TYPES,
    _KNOWN_ITEM_ACTION_TYPES,
    _KNOWN_POLL_ACTION_TYPES,
    _KNOWN_REMOVE_ACTION_TYPES,
    _KNOWN_REMOVE_BANNER_TYPES,
    _KNOWN_REPLACE_ACTION_TYPES,
    _KNOWN_REPLACE_RENDERER_ACTION_TYPES,
    _KNOWN_TOOLTIP_ACTION_TYPES,
)
from chat_downloader.sites.youtube.constants_patterns import (
    YOUTUBE_DEBUG_SAMPLE_GROUP_LIMIT,
    YOUTUBE_DEBUG_SAMPLE_LIMIT,
)
from chat_downloader.utils.json_types import (
    JSONAny,
    JSONDict,
    dig,
    get_dict,
    get_list,
    get_str,
)
from chat_downloader.utils.retrieval_policy import active_policy, charge
from chat_downloader.utils.string_utils import camel_case_split, remove_suffixes

from .actions_handlers_parser import (
    _handle_add_banner_action,
    _handle_interactivity_widget_action,
    _handle_item_action,
    _handle_poll_action,
    _handle_remove_action,
    _handle_remove_banner_action,
    _handle_replace_action,
    _handle_replace_renderer_action,
    _handle_tooltip_action,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

_ActionHandler = Callable[
    [JSONDict, str, dict[str, Any], float],
    tuple[dict[str, Any], dict[str, Any], str | None, str],
]

_ACTION_HANDLERS: dict[str, _ActionHandler] = {
    action_type: handler
    for types, handler in (
        (_KNOWN_ITEM_ACTION_TYPES, _handle_item_action),
        (_KNOWN_INTERACTIVITY_WIDGET_ACTION_TYPES, _handle_interactivity_widget_action),
        (_KNOWN_REMOVE_ACTION_TYPES, _handle_remove_action),
        (_KNOWN_REPLACE_ACTION_TYPES, _handle_replace_action),
        (_KNOWN_REPLACE_RENDERER_ACTION_TYPES, _handle_replace_renderer_action),
        (_KNOWN_TOOLTIP_ACTION_TYPES, _handle_tooltip_action),
        (_KNOWN_ADD_BANNER_TYPES, _handle_add_banner_action),
        (_KNOWN_REMOVE_BANNER_TYPES, _handle_remove_banner_action),
        (_KNOWN_POLL_ACTION_TYPES, _handle_poll_action),
    )
    for action_type in types
}

_REPLAY_OFFSET_KEY = "videoOffsetTimeMsec"

_COMMERCE_BALANCE_IDENTIFIERS = {
    "functionName": re.compile(r"updateCommerceTokenBalance\|[0-9a-f]{16}"),
    "moduleIdentifier": re.compile(r"update_token_balance_command\|[0-9a-f]{16}"),
}


@dataclass(frozen=True)
class ProcessedAction:
    """Typed result of processing a single YouTube chat action."""

    parsed_data: dict[str, Any]
    original_item: dict[str, Any]
    message_type: str | None
    action_type: str
    replay_offset: float | None = None


def replay_offset_milliseconds(replay_action: JSONDict) -> float | None:
    """Parse a string as a finite nonnegative offset or return ``None`` silently."""
    raw_offset = get_str(replay_action, _REPLAY_OFFSET_KEY)
    if not raw_offset:
        return None
    try:
        offset = float(raw_offset)
    except ValueError:
        return None
    return offset if isfinite(offset) and offset >= 0 else None


def _get_replay_time_seconds(replay_action: JSONDict) -> float | None:
    """Convert a wrapper position to seconds and diagnose invalid fields."""
    if _REPLAY_OFFSET_KEY not in replay_action:
        return None
    offset = replay_offset_milliseconds(replay_action)
    if offset is None:
        debug_log(
            "Invalid replay video offset",
            {_REPLAY_OFFSET_KEY: dig(replay_action, _REPLAY_OFFSET_KEY)},
        )
        return None
    return offset / 1000


def iter_action_occurrences(actions: Iterable[JSONAny]) -> Iterator[JSONDict]:
    """Expand replay siblings in order without mutating the provider payload.

    Each view retains the wrapper timing for the singular action parser. Empty
    or malformed wrappers still reach that parser for record-loss accounting.
    """
    for raw_action in actions:
        action = raw_action if isinstance(raw_action, dict) else {}
        replay = get_dict(action, "replayChatItemAction")
        inner_actions = get_list(replay, "actions")
        if len(inner_actions) <= 1:
            yield action
            continue
        for inner in inner_actions:
            yield {"replayChatItemAction": {**replay, "actions": [inner]}}


def count_action_occurrences(actions: Iterable[JSONAny]) -> int:
    """Count what ``iter_action_occurrences`` yields without building the views."""
    return sum(
        max(1, len(get_list(get_dict(action, "replayChatItemAction"), "actions")))
        if isinstance(action, dict)
        else 1
        for action in actions
    )


def charge_actions(body: object) -> None:
    """Count the actions of one received page towards a retrieval policy."""
    if active_policy() is not None and isinstance(body, dict):
        info = get_dict(get_dict(body, "continuationContents"), "liveChatContinuation")
        charge(records=count_action_occurrences(get_list(info, "actions")))


def _unwrap_replay_action(action: JSONDict) -> JSONDict:
    """Unwrap one occurrence, rejecting cardinality loss in singular callers."""
    replay_action = get_dict(action, "replayChatItemAction")
    actions = get_list(replay_action, "actions")
    if len(actions) > 1:
        msg = "Expand replay siblings with iter_action_occurrences before parsing"
        raise ValueError(msg)
    if not actions:
        return action
    inner = actions[0]
    return inner if isinstance(inner, dict) else {}


def is_known_ignored_action(action: JSONDict) -> bool:
    """Return whether one live or replay occurrence is an ignored control."""
    return _is_ignored_control(_unwrap_replay_action(action))


def _is_ignored_control(action: JSONDict) -> bool:
    """Classify an unwrapped action by its first non-tracking key."""
    action_type = next((key for key in action if key != "clickTrackingParams"), None)
    return action_type in _KNOWN_IGNORE_ACTION_TYPES or (
        action_type == "elementsCommand" and _is_commerce_balance_control(action)
    )


def _is_commerce_balance_control(action: JSONDict) -> bool:
    """Recognize the captured balance-only UI command without running its data."""
    if action.keys() - {"clickTrackingParams"} != {"elementsCommand"}:
        return False
    elements = get_dict(action, "elementsCommand")
    command = get_dict(elements, "executeJsFunctionCommand")
    data = get_dict(command, "data")
    return (
        elements.keys() == {"executeJsFunctionCommand"}
        and command.keys() == {"data", "functionName", "moduleIdentifier"}
        and data.keys() == {"functionArguments"}
        and bool(get_str(data, "functionArguments"))
        and all(
            pattern.fullmatch(get_str(command, key))
            for key, pattern in _COMMERCE_BALANCE_IDENTIFIERS.items()
        )
    )


def process_action(
    action: JSONDict,
    offset: float = 0,
) -> ProcessedAction | None:
    """Process a YouTube chat action and return parsed message data.

    Args:
        action: One raw action occurrence, optionally in a single-inner replay
            wrapper. Tracking metadata and the provider payload are not mutated.
        offset: Clip start in seconds passed to action handlers, zero otherwise.
            The replay wrapper supplies its own time separately.

    Raises:
        ValueError: A replay wrapper contains multiple inner actions. Expand it
            with iter_action_occurrences before calling this singular parser.
    """
    data: dict[str, Any] = {}

    # Handle replay chat item actions (need to re-base time)
    replay_chat_item_action = get_dict(action, "replayChatItemAction")
    replay_time = None
    if replay_chat_item_action:
        replay_time = _get_replay_time_seconds(replay_chat_item_action)
        if replay_time is not None:
            data["time_in_seconds"] = replay_time
        action = _unwrap_replay_action(action)

    # Ignore tracking metadata without changing the raw page identity.
    if "clickTrackingParams" in action:
        action = action.copy()
        del action["clickTrackingParams"]
    original_action_type = next(iter(action), None)

    if not original_action_type:
        return None

    data["action_type"] = camel_case_split(
        remove_suffixes(original_action_type, ("Action", "Command")),
    )

    handler = _ACTION_HANDLERS.get(original_action_type)
    if handler is not None:
        return ProcessedAction(
            *handler(action, original_action_type, data, offset),
            replay_offset=replay_time,
        )
    if _is_ignored_control(action):
        return None
    capture_debug_sample(
        f"youtube-unknown-action-{original_action_type}",
        {"action": action, "parsed_data": data},
        sample_limit=YOUTUBE_DEBUG_SAMPLE_LIMIT,
        sample_group="youtube-unknown-action",
        group_limit=YOUTUBE_DEBUG_SAMPLE_GROUP_LIMIT,
        skip_redundant=True,
    )
    debug_log(f"Unknown action: {original_action_type}", action, data)
    return None
