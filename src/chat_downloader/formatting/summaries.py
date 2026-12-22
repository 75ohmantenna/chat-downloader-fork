# SPDX-License-Identifier: MIT

"""Pure text summaries for chat event details."""

from __future__ import annotations

from typing import TYPE_CHECKING

from chat_downloader.utils.json_types import get_bool, get_int, get_list, get_str
from chat_downloader.utils.time_utils import microseconds_to_timestamp

if TYPE_CHECKING:
    from collections.abc import Mapping

    from chat_downloader.utils.json_types import JSONDict


def format_nonnegative_integer(value: object) -> str | None:
    """Render integer counts, retaining zero and rejecting malformed values."""
    return str(value) if type(value) is int and value >= 0 else None


def format_count(value: object) -> str:
    """Render nonnegative integer counts, including decimal strings and zero."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return value
    return ""


def format_viewer_count(value: object) -> str:
    """Render a viewer snapshot while distinguishing offline and unknown counts."""
    if not isinstance(value, dict):
        return "Viewer count"
    payload = value.get("data")
    if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
        count = get_int(payload[0], "viewers", -1)
        if count >= 0:
            return f"Viewer count: {count}"
    if (
        payload == []
        and value.get("source") == "public_rest"
        and value.get("offline") is True
    ):
        return "Viewer count: offline"
    return "Viewer count"


def format_ban_details(value: object) -> str | None:
    """Describe explicitly classified bans with optional temporary timing."""
    if not isinstance(value, dict):
        return None
    permanent = value.get("permanent")
    if permanent is True:
        return "permanent"
    if permanent is not False:
        return None

    details = ["temporary"]
    duration = get_int(value, "duration", -1)
    if duration >= 0:
        unit = "minute" if duration == 1 else "minutes"
        details.append(f"{duration} {unit}")
    expires_at = get_int(value, "expires_at", -1)
    if expires_at >= 0:
        try:
            expires = microseconds_to_timestamp(expires_at)
        except OverflowError:
            pass
        else:
            details.append(f"expires {expires} UTC")
    return ", ".join(details)


def _leaderboard_entries(entries: list[object], unit: str) -> str:
    """Render valid leaders within the first three supplied ranking slots."""
    leaders = []
    for entry in entries[:3]:
        if not isinstance(entry, dict):
            continue
        name = get_str(entry, "username").strip()
        quantity = get_int(entry, "quantity", -1)
        if name and quantity >= 0:
            leaders.append(f"{name} ({quantity:,} {unit})")
    return ", ".join(leaders)


def format_leaderboard(
    value: object, unit: str, *, subscription_gifts: bool = False
) -> str:
    """Show supplied subscription rankings or explicitly enabled gift periods."""
    if not isinstance(value, dict):
        return ""
    periods = (
        ("week", "Weekly", "weekly_leaderboard"),
        ("month", "Monthly", "monthly_leaderboard"),
        ("lifetime", "Lifetime", "leaderboard"),
    )
    fragments = []
    for period, period_label, subscription_key in periods:
        label = period_label
        key = f"gifts_{period}"
        if subscription_gifts and subscription_key in value:
            key = subscription_key
            if period == "lifetime":
                label = "Overall"
        elif not get_bool(value, f"{key}_enabled"):
            continue
        entries = value.get(key)
        if not isinstance(entries, list):
            continue
        leaders = _leaderboard_entries(entries, unit)
        if leaders or not entries:
            fragments.append(f"{label}: {leaders or 'empty'}")
    return "".join(f" | {fragment}" for fragment in fragments)


def _format_poll_option(
    option: JSONDict, position: int, votes: int, total: int | None
) -> str:
    """Render an option with explicit fallbacks for missing data."""
    option_id = get_int(option, "id", -1)
    label = get_str(option, "label") or (
        f"Option {option_id if option_id >= 0 else position + 1}"
    )
    if votes < 0:
        return f"{label}: votes unknown"
    unit = "vote" if votes == 1 else "votes"
    text = f"{label}: {votes} {unit}"
    if total:
        text += f" ({votes / total:.1%})"
    return text


def format_poll(value: object) -> str:
    """Render poll state, deriving totals only from complete valid counts."""
    if not isinstance(value, dict):
        return ""
    options = get_list(value, "options")
    counts = [
        get_int(option, "votes", -1) if isinstance(option, dict) else -1
        for option in options
    ]
    total = sum(counts) if counts and min(counts) >= 0 else None
    fragments = [
        _format_poll_option(option, position, counts[position], total)
        for position, option in enumerate(options)
        if isinstance(option, dict)
    ]
    if total is not None:
        fragments.append(f"Total: {total}")
    remaining = get_int(value, "remaining", -1)
    if remaining >= 0:
        fragments.append(f"Remaining: {remaining}s")
    return "".join(f" | {fragment}" for fragment in fragments)


def format_goal(value: object) -> str:
    """Show available nonnegative integer progress and status without guessing."""
    if not isinstance(value, dict):
        return ""
    kind = get_str(value, "type").strip().replace("_", " ").capitalize() or "Progress"
    current = get_int(value, "current_value", -1)
    target = get_int(value, "target_value", -1)
    fragments = []
    if current >= 0:
        progress = f"{current:,} / {target:,}" if target >= 0 else f"{current:,}"
        fragments.append(f"{kind}: {progress}")
    elif target >= 0:
        fragments.append(f"{kind}: target {target:,}")
    status = get_str(value, "status").strip()
    if status:
        fragments.append(f"Status: {status}")
    return "".join(f" | {fragment}" for fragment in fragments)


def _prediction_outcome_label(outcome: Mapping[str, object], position: int) -> str:
    """Use a supplied title or an explicit positional label."""
    return get_str(outcome, "title").strip() or f"Outcome {position + 1}"


def _prediction_votes(count: int) -> str:
    """Keep unavailable counts distinct from a valid zero."""
    if count < 0:
        return "votes unknown"
    return f"{count:,} {'vote' if count == 1 else 'votes'}"


def format_prediction(value: object) -> str:
    """Summarize outcomes without inferring missing counts or a winning result."""
    if not isinstance(value, dict):
        return ""
    fragments = []
    for field, label in (("title", "Question"), ("state", "State")):
        text = get_str(value, field).strip()
        if text:
            fragments.append(f"{label}: {text}")
    outcomes = get_list(value, "outcomes")
    counts = [
        get_int(outcome, "vote_count", -1) if isinstance(outcome, dict) else -1
        for outcome in outcomes
    ]
    for position, outcome in enumerate(outcomes):
        if not isinstance(outcome, dict):
            continue
        label = _prediction_outcome_label(outcome, position)
        fragments.append(f"{label}: {_prediction_votes(counts[position])}")
    if counts and min(counts) >= 0:
        fragments.append(f"Total: {_prediction_votes(sum(counts))}")
    winner = get_str(value, "winning_outcome_id")
    matches = [
        (position, outcome)
        for position, outcome in enumerate(outcomes)
        if isinstance(outcome, dict) and get_str(outcome, "id") == winner
    ]
    if (
        get_str(value, "state").strip() == "RESOLVED"
        and winner.strip()
        and len(matches) == 1
    ):
        position, outcome = matches[0]
        fragments.append(f"Winner: {_prediction_outcome_label(outcome, position)}")
    return "".join(f" | {fragment}" for fragment in fragments)
