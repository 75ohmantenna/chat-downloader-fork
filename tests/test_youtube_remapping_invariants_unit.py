# SPDX-License-Identifier: MIT

"""Check YouTube remapping keys and the filter contract for finalized messages."""

from __future__ import annotations

import pytest

from chat_downloader.errors import InvalidParameter
from chat_downloader.sites.filters import MessageFilter
from chat_downloader.sites.youtube import constants_message as cm
from chat_downloader.sites.youtube.constants_actions_messages_core import (
    _KNOWN_ACTION_TYPES,
)
from chat_downloader.sites.youtube.parsing.actions_handlers_validation import (
    _KNOWN_IGNORE_MESSAGE_TYPES,
    validate_and_finalize_message,
)
from chat_downloader.utils.string_utils import camel_case_split

# The all-types filter includes these controls, but named groups exclude them.
_UNGROUPED_CONTROLS = {"removeBanner": "remove_banner", "tooltipRenderer": "tooltip"}


def _expected_default_type(renderer: str) -> str:
    """Return the expected type without icon-specific overrides."""
    if renderer in _UNGROUPED_CONTROLS:
        return _UNGROUPED_CONTROLS[renderer]
    if renderer == "liveChatProductItemRenderer":
        return "purchased_product_message"
    return camel_case_split(renderer.removeprefix("liveChat").removesuffix("Renderer"))


def test_remapping_contributor_sets_are_disjoint() -> None:
    """No key may appear in both build_remapping() and _KEYS_TO_IGNORE."""
    remap = set(cm.build_remapping())
    colour = set(cm._COLOUR_KEYS)
    ignore = set(cm._KEYS_TO_IGNORE)
    assert remap & ignore == set(), f"in both remap and ignore: {remap & ignore}"
    assert colour & ignore == set(), f"in both colour and ignore: {colour & ignore}"
    assert remap & colour == set(), f"in both remap and colour: {remap & colour}"


def test_known_keys_derived_from_build_remapping() -> None:
    """known_keys() must exactly equal the derived union.

    Guards against any manual entry diverging from build_remapping() keys
    and the three supplemental lists.
    """
    expected = frozenset(cm.build_remapping()) | frozenset(
        cm._COLOUR_KEYS + cm._STICKER_KEYS + cm._KEYS_TO_IGNORE,
    )
    assert cm.known_keys() == expected


@pytest.mark.parametrize(
    ("action", "renderer"),
    [
        (action, renderer)
        for action, renderers in _KNOWN_ACTION_TYPES.items()
        for renderer in renderers
    ],
)
def test_every_routed_renderer_has_a_message_group(action: str, renderer: str) -> None:
    """Check default types, ignored renderers and the two ungrouped controls."""
    message = validate_and_finalize_message(
        {"timestamp": 1}, {renderer: {}}, renderer, action
    )
    if renderer in _KNOWN_IGNORE_MESSAGE_TYPES:
        assert message is None
        return

    assert message is not None
    assert message["message_type"] == _expected_default_type(renderer)
    grouped = renderer not in _UNGROUPED_CONTROLS
    assert (message["message_type"] in cm._MESSAGE_TYPES) is grouped
    named_groups = MessageFilter(
        cm._MESSAGE_GROUPS, groups_to_add=list(cm._MESSAGE_GROUPS)
    )
    assert named_groups.should_add(message) is grouped


def test_ignored_renderers_are_not_advertised_as_message_types() -> None:
    """Transient UI renderers must not expose unreachable filter types."""
    ignored_types = {
        _expected_default_type(renderer) for renderer in _KNOWN_IGNORE_MESSAGE_TYPES
    }
    assert not ignored_types.intersection(cm._MESSAGE_TYPES)
    assert "placeholder" not in cm._MESSAGE_GROUPS
    assert "placeholder_item" not in cm._MESSAGE_TYPES
    with pytest.raises(InvalidParameter, match="Invalid groups specified"):
        MessageFilter(cm._MESSAGE_GROUPS, groups_to_add=["placeholder"])
