# SPDX-License-Identifier: MIT

from __future__ import annotations

from copy import deepcopy
from itertools import product
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import pytest

from chat_downloader.sites.filters import MessageFilter, TimeRangeFilter
from chat_downloader.sites.youtube.constants_message import _MESSAGE_GROUPS
from chat_downloader.sites.youtube.message_pipeline import (
    NonEmissionReason,
    PipelineResult,
    _check_time_filter,
    process_pipeline_action,
)
from tests.youtube_third_helpers import item_action

if TYPE_CHECKING:
    from chat_downloader.utils.json_types import JSONDict

_PIPELINE_DISPOSITIONS = ("yield", "skip", "stop", "unknown")
_PIPELINE_MESSAGES = (None, {"message": "hello"})
_PIPELINE_REASONS = (
    None,
    *NonEmissionReason,
    *(reason.value for reason in NonEmissionReason),
    "unknown",
)
_VALID_PIPELINE_STATES = {
    ("yield", True, None),
    ("skip", False, NonEmissionReason.KNOWN_IGNORED_ACTION),
    ("skip", False, NonEmissionReason.KNOWN_IGNORED_MESSAGE),
    ("skip", False, NonEmissionReason.UNPARSED_ACTION),
    ("skip", False, NonEmissionReason.INVALID_MESSAGE),
    ("skip", False, NonEmissionReason.MESSAGE_FILTERED),
    ("skip", False, NonEmissionReason.TIME_RANGE_FILTERED),
    ("stop", False, NonEmissionReason.TIME_RANGE_STOPPED),
}


@pytest.mark.parametrize(
    ("disposition", "message", "reason"),
    tuple(product(_PIPELINE_DISPOSITIONS, _PIPELINE_MESSAGES, _PIPELINE_REASONS)),
)
def test_pipeline_result_accepts_only_valid_state_combinations(
    disposition,
    message,
    reason,
) -> None:
    state = (disposition, message is not None, reason)
    reason_has_valid_runtime_type = reason is None or isinstance(
        reason, NonEmissionReason
    )
    if reason_has_valid_runtime_type and state in _VALID_PIPELINE_STATES:
        result = PipelineResult(
            disposition=cast("Any", disposition),
            message=message,
            non_emission_reason=reason,
        )
        assert result.disposition == disposition
        assert result.message is message
        assert result.non_emission_reason is reason
        return

    with pytest.raises(ValueError):
        PipelineResult(
            disposition=cast("Any", disposition),
            message=message,
            non_emission_reason=reason,
        )


def test_check_time_filter_defaults_to_yield_without_filter() -> None:
    assert _check_time_filter({"message": "hello"}, None, None) == "yield"


@pytest.mark.parametrize(
    ("action", "reason"),
    [
        ({"clickTrackingParams": "x"}, NonEmissionReason.UNPARSED_ACTION),
        ({"addChatItemAction": {"item": {}}}, NonEmissionReason.INVALID_MESSAGE),
    ],
)
def test_missing_action_or_renderer_never_reaches_filters(
    monkeypatch, action, reason
) -> None:
    monkeypatch.delenv("CHAT_DOWNLOADER_CAPTURE_DEBUG_SAMPLES", raising=False)
    messages = MessageFilter({})
    times = TimeRangeFilter()
    with (
        patch.object(messages, "should_add") as select,
        patch.object(times, "check") as check,
    ):
        result = process_pipeline_action(action, 0, messages, times)

    assert result.disposition == "skip"
    assert result.message is None
    assert result.non_emission_reason is reason
    select.assert_not_called()
    check.assert_not_called()


def test_process_pipeline_action_categorizes_known_ignored_control_action() -> None:
    result = process_pipeline_action(
        {
            "replayChatItemAction": {
                "actions": [{"addInteractivityWidgetAction": {}}],
            },
        },
        0,
        MessageFilter({}),
        None,
    )

    assert result.disposition == "skip"
    assert result.message is None
    assert result.non_emission_reason is NonEmissionReason.KNOWN_IGNORED_ACTION


def test_process_pipeline_action_categorizes_known_ignored_renderer() -> None:
    result = process_pipeline_action(
        {
            "addChatItemAction": {
                "item": {"liveChatPlaceholderItemRenderer": {}},
            },
        },
        0,
        MessageFilter({}),
        None,
    )

    assert result.disposition == "skip"
    assert result.message is None
    assert result.non_emission_reason is NonEmissionReason.KNOWN_IGNORED_MESSAGE


@pytest.mark.parametrize(
    ("group", "time_filter", "disposition", "reason"),
    [
        ("messages", TimeRangeFilter(1, 3), "yield", None),
        (
            "superchat",
            TimeRangeFilter(1, 3),
            "skip",
            NonEmissionReason.MESSAGE_FILTERED,
        ),
        (
            "messages",
            TimeRangeFilter(3, skip_mode="always"),
            "skip",
            NonEmissionReason.TIME_RANGE_FILTERED,
        ),
        ("messages", TimeRangeFilter(3), "stop", NonEmissionReason.TIME_RANGE_STOPPED),
        (
            "superchat",
            TimeRangeFilter(3, skip_mode="always"),
            "skip",
            NonEmissionReason.MESSAGE_FILTERED,
        ),
        (
            "superchat",
            TimeRangeFilter(end_time=1),
            "stop",
            NonEmissionReason.TIME_RANGE_STOPPED,
        ),
        ("messages", None, "yield", None),
        ("superchat", None, "skip", NonEmissionReason.MESSAGE_FILTERED),
    ],
    ids=[
        "in-range",
        "message-filtered",
        "too-early",
        "stop-without-end",
        "message-before-skip",
        "stop-before-message",
        "no-time-result",
        "excluded-no-time-result",
    ],
)
def test_pipeline_filters_the_finalized_replay_message(
    group, time_filter, disposition, reason
) -> None:
    item = item_action(
        "liveChatTextMessageRenderer", {"message": {"simpleText": "hello"}}
    )
    action: JSONDict = {
        "replayChatItemAction": {"videoOffsetTimeMsec": "7000", "actions": [item]}
    }
    before = deepcopy(action)
    expected = {
        "action_type": "add_chat_item",
        "message_type": "text_message",
        "message": "hello",
        "time_in_seconds": 2.0,
        "time_text": "0:02",
    }
    messages = MessageFilter(_MESSAGE_GROUPS, groups_to_add=[group])
    times = time_filter or TimeRangeFilter()
    with (
        patch.object(messages, "should_add", wraps=messages.should_add) as select,
        patch.object(times, "check", wraps=times.check) as check,
    ):
        if time_filter is None:
            # Exercise a custom filter that supplies no time decision.
            check.return_value = None
        result = process_pipeline_action(action, 5, messages, times)

    assert action == before
    select.assert_called_once_with(expected)
    check.assert_called_once_with(expected)
    assert result.disposition == disposition
    assert result.message == (expected if disposition == "yield" else None)
    assert result.non_emission_reason is reason


def test_process_pipeline_action_tolerates_thumbnail_shape_drift() -> None:
    result = process_pipeline_action(
        {
            "addChatItemAction": {
                "item": {
                    "liveChatTextMessageRenderer": {
                        "id": "message-1",
                        "timestampUsec": "1700000000000000",
                        "authorName": {"simpleText": "Author"},
                        "authorPhoto": {
                            "thumbnails": [
                                {
                                    "url": "https://img.example/avatar=s32",
                                    "width": 32,
                                    "height": 32,
                                    "newField": "ignored",
                                },
                                {"width": 64, "height": 64},
                            ]
                        },
                        "message": {"runs": [{"text": "hello"}]},
                    }
                }
            }
        },
        0,
        MessageFilter({}),
        None,
    )

    assert result.disposition == "yield"
    assert result.message is not None
    assert result.message["author"]["images"] == [
        {"url": "https://img.example/avatar", "id": "source"},
        {
            "url": "https://img.example/avatar=s32",
            "width": 32,
            "height": 32,
            "id": "32x32",
        },
    ]


def test_process_pipeline_action_tolerates_malformed_emoji() -> None:
    result = process_pipeline_action(
        {
            "addChatItemAction": {
                "item": {
                    "liveChatTextMessageRenderer": {
                        "id": "message-1",
                        "timestampUsec": "1700000000000000",
                        "authorName": {"simpleText": "Author"},
                        "message": {"runs": [{"emoji": None}]},
                    }
                }
            }
        },
        0,
        MessageFilter({}),
        None,
    )

    assert result.disposition == "yield"
    assert result.message is not None
    assert result.message["message"] == ":emoji:"
