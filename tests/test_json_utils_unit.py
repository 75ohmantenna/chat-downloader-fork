# SPDX-License-Identifier: MIT

"""JSON parsing and recursive updates."""

from __future__ import annotations

from collections import OrderedDict, UserDict

import pytest

from chat_downloader.utils.json_utils import (
    nested_update,
    try_parse_json,
)


def test_try_parse_json_valid_dict() -> None:
    """Test parsing valid JSON object."""
    result = try_parse_json('{"key": "value", "num": 123}')
    assert result == {"key": "value", "num": 123}


def test_try_parse_json_valid_array() -> None:
    """Test parsing valid JSON array."""
    result = try_parse_json('[1, 2, 3, "four"]')
    assert result == [1, 2, 3, "four"]


def test_try_parse_json_invalid() -> None:
    result = try_parse_json("not valid json")
    assert result is None


def test_try_parse_json_with_default() -> None:
    result = try_parse_json("invalid", default={})
    assert result == {}

    result = try_parse_json("invalid", default=[])
    assert result == []

    result = try_parse_json("invalid", default="error")
    assert result == "error"


def test_try_parse_json_none_input() -> None:
    result = try_parse_json(None)
    assert result is None

    result = try_parse_json(None, default="default")
    assert result == "default"


def test_try_parse_json_type_error() -> None:
    # Integer input should trigger TypeError
    result = try_parse_json(123, default="error")
    assert result == "error"


def test_nested_update_nested_dict() -> None:
    original = {
        "user": {"name": "John", "age": 30},
        "settings": {"theme": "light"},
    }
    update = {
        "user": {"age": 31, "city": "NYC"},
        "settings": {"notifications": True},
    }

    result = nested_update(original, update)

    # Original nested values should be preserved
    assert result["user"]["name"] == "John"
    # Updated values should be changed
    assert result["user"]["age"] == 31
    # New nested values should be added
    assert result["user"]["city"] == "NYC"
    # Original nested dict should be preserved
    assert result["settings"]["theme"] == "light"
    # New nested values should be added
    assert result["settings"]["notifications"]


def test_nested_update_replace_non_dict() -> None:
    original = {"a": 1, "b": "string"}
    update = {"b": {"nested": "value"}}
    result = nested_update(original, update)

    # Non-dict value should be replaced with dict
    assert result["a"] == 1
    assert result["b"] == {"nested": "value"}


def test_nested_update_replace_dict_with_non_dict() -> None:
    original = {"a": 1, "b": {"nested": "value"}}
    update = {"b": "string"}
    result = nested_update(original, update)

    # Dict value should be replaced with non-dict
    assert result["a"] == 1
    assert result["b"] == "string"


def test_nested_update_deep_nesting() -> None:
    original = {"level1": {"level2": {"level3": {"value": 1}}}}
    update = {"level1": {"level2": {"level3": {"value": 2, "new": 3}}}}

    result = nested_update(original, update)

    assert result["level1"]["level2"]["level3"]["value"] == 2
    assert result["level1"]["level2"]["level3"]["new"] == 3


def test_nested_update_empty_dict() -> None:
    """Test nested update with empty dictionaries."""
    original = {}
    update = {"a": 1}
    result = nested_update(original, update)
    assert result == {"a": 1}

    original = {"a": 1}
    update = {}
    result = nested_update(original, update)
    assert result == {"a": 1}


def test_nested_update_modifies_original() -> None:
    original = {"keep": 1, "change": 2}
    result = nested_update(original, {"change": 3, "new": 4})

    assert result is original
    assert original == {"keep": 1, "change": 3, "new": 4}


@pytest.mark.parametrize("mapping", [OrderedDict, UserDict])
def test_nested_update_recursively_merges_mapping_types(mapping):
    original = {"a": {"keep": 1, "change": 2}}
    result = nested_update(original, {"a": mapping({"change": 3, "new": 4})})

    assert result == {"a": {"keep": 1, "change": 3, "new": 4}}
