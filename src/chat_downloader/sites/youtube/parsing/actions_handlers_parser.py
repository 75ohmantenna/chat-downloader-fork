# SPDX-License-Identifier: MIT

"""YouTube chat action parsing handlers."""

from __future__ import annotations

from chat_downloader.debugging import debug_log
from chat_downloader.redaction import capture_debug_sample
from chat_downloader.sites.youtube.constants_actions_messages_core import (
    _PATH_BANNER_RENDERER,
    _PATH_ITEM,
    _PATH_REPLACEMENT,
    _PATH_REPLACEMENT_ITEM,
    _PATH_TOOLTIP,
    _RENDERER_BANNER_CHAT_SUMMARY,
    _RENDERER_RESTRICTED_PARTICIPATION,
)
from chat_downloader.sites.youtube.constants_message import (
    REPLAY_NOTICE_TIMESTAMP_SOURCE,
)
from chat_downloader.sites.youtube.constants_patterns import YOUTUBE_DEBUG_SAMPLE_LIMIT
from chat_downloader.utils.dict_utils import multi_get, try_get_first_key
from chat_downloader.utils.json_types import (
    JSONDict,
    get_dict,
    get_int,
    get_list,
    get_str,
)
from chat_downloader.utils.time_utils import seconds_to_time

from .message_content_text_parser import _get_simple_text, _parse_runs
from .message_items_content_parser import _parse_item, _reconcile_time_fields
from .modern_elements import normalize_element


def _handle_item_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,
) -> tuple[JSONDict, JSONDict, str, str]:
    """Handle add item and ticker actions."""
    original_item = get_dict(get_dict(action, original_action_type), _PATH_ITEM)
    original_item = normalize_element(original_item)
    original_message_type = try_get_first_key(original_item)
    is_replay_notice = (
        original_action_type == "addChatItemAction"
        and original_message_type == "liveChatViewerEngagementMessageRenderer"
        and data.get("time_in_seconds") == 0
    )
    data = _parse_item(
        original_item,
        data,
        offset,
        preserve_wrapper_time="time_in_seconds" in data,
    )
    if (
        is_replay_notice
        and data.get("icon") == "YOUTUBE_ROUND"
        and data.get("timestamp") is not None
    ):
        data["timestamp_source"] = REPLAY_NOTICE_TIMESTAMP_SOURCE
    return (data, original_item, original_message_type, original_action_type)


def _image_sources_as_thumbnails(image: JSONDict) -> JSONDict:
    """Adapt a modern image source list for the shared thumbnail parser."""
    sources = get_list(image, "sources")
    return {"thumbnails": sources} if sources else {}


def _handle_interactivity_widget_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,
) -> tuple[JSONDict, JSONDict, str | None, str]:
    """Normalize a Jewels gift widget into the existing gift message shape."""
    action_data = get_dict(action, original_action_type)
    widget_renderer = get_dict(action_data, "widgetRenderer")
    widget = get_dict(widget_renderer, "interactivityWidgetRenderer")
    content = get_dict(widget, "content")
    attribution = get_dict(content, "giftAttributionItemViewModel")
    if not attribution:
        return (data, {}, None, original_action_type)

    element = get_dict(attribution, "elementRenderer")
    compatibility = get_dict(element, "compatibilityOptions")
    message_id = get_str(attribution, "id") or get_str(compatibility, "liveChatId")
    author_name = get_dict(attribution, "authorName")
    detail_text = get_dict(attribution, "detailText")
    if (
        not message_id
        or not _parse_runs(author_name).get("message")
        or not _parse_runs(detail_text).get("message")
    ):
        debug_log("Incomplete Jewels gift attribution", attribution)
        return (data, {}, None, original_action_type)

    gift_item: JSONDict = {
        "id": message_id,
        "authorName": author_name,
        "text": detail_text,
    }
    author_channel_id = get_str(
        compatibility,
        "liveChatAuthorExternalChannelId",
    )
    if author_channel_id:
        gift_item["authorExternalChannelId"] = author_channel_id

    combo_count = get_int(attribution, "comboCount", default=-1)
    if combo_count >= 0:
        gift_item["comboCount"] = combo_count

    gift_label = get_str(attribution, "giftA11yLabel")
    if gift_label:
        gift_item["giftImageA11yLabel"] = gift_label

    author_avatar = get_dict(attribution, "authorAvatar")
    avatar_view_model = get_dict(author_avatar, "avatarViewModel")
    author_photo = _image_sources_as_thumbnails(get_dict(avatar_view_model, "image"))
    if author_photo:
        gift_item["authorPhoto"] = author_photo

    gift_image = _image_sources_as_thumbnails(get_dict(attribution, "attributionImage"))
    if gift_image:
        gift_item["giftImage"] = gift_image

    original_item: JSONDict = {"giftMessageViewModel": gift_item}
    data = _parse_item(original_item, data, offset)
    return (
        data,
        original_item,
        "giftMessageViewModel",
        original_action_type,
    )


def _handle_remove_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,
) -> tuple[JSONDict, JSONDict, str, str]:
    """Handle remove/delete/ban actions."""
    original_item = action
    if original_action_type == "markChatItemAsDeletedAction":
        original_message_type = "deletedMessage"
    else:
        original_message_type = "banUser"
    data = _parse_item(original_item, data, offset)
    return (data, original_item, original_message_type, original_action_type)


def _handle_replace_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,
) -> tuple[JSONDict, JSONDict, str, str]:
    """Handle message replacement actions."""
    original_item = normalize_element(
        get_dict(get_dict(action, original_action_type), _PATH_REPLACEMENT_ITEM)
    )
    original_message_type = try_get_first_key(original_item)
    data = _parse_item(original_item, data, offset)
    return (data, original_item, original_message_type, original_action_type)


def _handle_replace_renderer_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,
) -> tuple[JSONDict, JSONDict, str | None, str]:
    """Capture a textual participation notice from the chat action panel."""
    action_data = get_dict(action, original_action_type)
    target = get_str(action_data, "toReplace")
    replacement = get_dict(action_data, _PATH_REPLACEMENT)
    renderer = _RENDERER_RESTRICTED_PARTICIPATION
    if target != "REPLACE_LIVE_CHAT_ACTION_PANEL" or replacement.keys() != {renderer}:
        return (data, action, None, original_action_type)

    item = get_dict(replacement, renderer)
    message = get_dict(item, "message")
    text = "".join(
        get_str(run, "text")
        for run in get_list(message, "runs")
        if isinstance(run, dict)
    ) or _get_simple_text(message)
    if not text or not text.strip():
        return (data, action, None, original_action_type)

    data["message"] = text
    icon = get_str(get_dict(item, "icon"), "iconType")
    if icon:
        data["icon"] = icon
    _reconcile_time_fields(data, offset)

    # Button controls are presentation metadata for this action panel.
    notice_item = item.copy()
    notice_item.pop("buttons", None)
    return (data, {renderer: notice_item}, renderer, original_action_type)


def _handle_tooltip_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,
) -> tuple[JSONDict, JSONDict, str, str]:
    """Handle tooltip display actions."""
    original_item = get_dict(get_dict(action, original_action_type), _PATH_TOOLTIP)
    original_message_type = try_get_first_key(original_item)
    data = _parse_item(original_item, data, offset)
    return (data, original_item, original_message_type, original_action_type)


def _handle_add_banner_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,
) -> tuple[JSONDict, JSONDict, str | None, str]:
    """Handle add banner actions."""
    original_item = get_dict(
        get_dict(action, original_action_type), _PATH_BANNER_RENDERER
    )
    if original_item:
        original_message_type = try_get_first_key(original_item)
        renderer = get_dict(original_item, original_message_type or "")
        contents = normalize_element(get_dict(renderer, "contents"))
        content_message_type = try_get_first_key(contents)
        if not renderer or content_message_type == "elementRenderer":
            capture_debug_sample(
                "youtube-unsupported-banner-content",
                {"contents": contents},
                sample_limit=YOUTUBE_DEBUG_SAMPLE_LIMIT,
            )
            debug_log("Unsupported banner content")
            return (data, original_item, None, original_action_type)
        parsed_contents = _parse_item(
            contents,
            data.copy(),
            offset=offset,
            preserve_wrapper_time="time_in_seconds" in data,
        )
        wrapper_time = data.get("time_in_seconds")
        if isinstance(wrapper_time, (int, float)) and wrapper_time > 0:
            parsed_contents["time_text"] = seconds_to_time(
                parsed_contents["time_in_seconds"]
            )
        data.update(parsed_contents)
        if content_message_type == _RENDERER_BANNER_CHAT_SUMMARY:
            original_item = contents
            original_message_type = content_message_type
    else:
        debug_log("No bannerRenderer item", f"Action type: {original_action_type}")
        original_message_type = None
    return (data, original_item, original_message_type, original_action_type)


def _handle_remove_banner_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,
) -> tuple[JSONDict, JSONDict, str, str]:
    """Handle remove banner actions."""
    original_item = action
    original_message_type = "removeBanner"
    data = _parse_item(original_item, data, offset)
    return (data, original_item, original_message_type, original_action_type)


def _handle_poll_action(
    action: JSONDict,
    original_action_type: str,
    data: JSONDict,
    offset: float,  # noqa: ARG001 — uniform action-handler callable signature
) -> tuple[JSONDict, JSONDict, str, str]:
    """Handle poll create, update, and close actions."""
    if original_action_type == "closeLiveChatActionPanelAction":
        action_data = get_dict(action, "closeLiveChatActionPanelAction")
        data["poll_id"] = action_data.get("targetPanelId")
        return (data, action, "pollClosedEvent", original_action_type)

    if original_action_type == "showLiveChatActionPanelAction":
        panel = multi_get(
            action,
            "showLiveChatActionPanelAction",
            "panelToShow",
            "liveChatActionPanelRenderer",
        )
        poll_renderer = multi_get(panel or {}, "contents", "pollRenderer") or {}
        if panel:
            data["poll_id"] = panel.get("id")
    else:
        poll_renderer = (
            multi_get(
                action,
                "updateLiveChatPollAction",
                "pollToUpdate",
                "pollRenderer",
            )
            or {}
        )

    if poll_renderer.get("liveChatPollId"):
        data["poll_id"] = poll_renderer["liveChatPollId"]

    header = multi_get(poll_renderer, "header", "pollHeaderRenderer") or {}
    question = header.get("pollQuestion")
    if question:
        data["poll_question"] = _parse_runs(question).get("message")

    data["poll_choices"] = [
        {
            "text": (_parse_runs(c["text"]).get("message") if c.get("text") else None),
            "vote_ratio": c.get("voteRatio"),
            "selected": c.get("selected", False),
        }
        for c in (poll_renderer.get("choices") or [])
    ]

    return (data, action, "pollRenderer", original_action_type)
