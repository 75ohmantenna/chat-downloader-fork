# SPDX-License-Identifier: MIT

"""Dictionary access and merge helpers used across the downloader."""

from __future__ import annotations

from typing import Any, cast


def copy_containers[T](value: T) -> T:
    """Detach built-in container graphs without iterating live mutable views."""
    memo: dict[int, object] = {}

    def copy_item(item: object) -> object:
        identity = id(item)
        if identity in memo:
            return memo[identity]
        if type(item) is dict:
            snapshot = item.copy()
            copied_dict: dict[object, object] = {}
            memo[identity] = copied_dict
            for key, child in snapshot.items():
                copied_dict[copy_item(key)] = copy_item(child)
            return copied_dict
        if type(item) is list:
            snapshot_items = item.copy()
            copied_list: list[object] = []
            memo[identity] = copied_list
            copied_list.extend(copy_item(child) for child in snapshot_items)
            return copied_list
        if type(item) is tuple:
            copied_tuple = tuple(copy_item(child) for child in item)
            # A tuple/list cycle can have completed this tuple recursively.
            return memo.setdefault(identity, copied_tuple)
        # Adapter values may be uncopyable or implement arbitrary copy hooks.
        return item

    return cast("T", copy_item(value))


def multi_get(
    dictionary: dict[Any, Any] | list[Any] | tuple[Any, ...],
    *keys: Any,
    default: Any = None,
) -> Any:
    """Traverse a nested structure by a sequence of keys/indices.

    Args:
        dictionary: The root dict, list, or tuple to traverse.
        *keys: Sequence of keys (for dicts) or integer indices (for
            lists/tuples) to follow in order.
        default: Substitute this value for a missing dict key and continue
            traversal. A container default can supply later keys or indices.

    Returns:
        The final value, or the original input for an empty key sequence.
        An invalid list or tuple index or a step into an unsupported type
        returns ``default`` immediately.
    """
    current = dictionary
    for key in keys:
        if isinstance(current, dict):
            current = current.get(key, default)
        elif isinstance(current, (list, tuple)) and isinstance(key, int):
            try:
                current = current[key]
            except IndexError:
                return default
        else:
            return default
    return current


def try_get_first_key(dictionary: dict[Any, Any], default: Any = None) -> Any:
    """Return the first key of ``dictionary``, or ``default`` if empty."""
    try:
        return next(iter(dictionary))
    except (StopIteration, TypeError):
        return default


def try_get_first_value(dictionary: dict[Any, Any], default: Any = None) -> Any:
    """Return the first value of ``dictionary``, or ``default`` if empty."""
    try:
        return next(iter(dictionary.values()))
    except (StopIteration, TypeError, AttributeError):
        return default


def move_to_dict(
    info: dict[str, Any],
    dict_name: str,
    *,
    replace_key: str | None = None,
    create_when_empty: bool = False,
    info_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Collect prefixed keys from *info* into a nested sub-dict.

    Remove matching keys from *info* and strip their prefix. Drop values
    equal to None, an empty list, or an empty dict. Merge the collected
    entries into *info[dict_name]* if that dict already exists.

    Args:
        info: The source dict, mutated in place.
        dict_name: Name of the sub-dict key to create or update.
        replace_key: Prefix to match and strip from keys.
            Defaults to ``dict_name + "_"``.
        create_when_empty: When ``True``, create the sub-dict even if no
            matching keys were found.
        info_keys: Consider only these keys when nonempty, or all keys when
            empty. The prefix must still match.

    Returns:
        A dict containing only the entries collected by this call.
    """
    if replace_key is None:
        replace_key = dict_name + "_"

    new_dict: dict[str, Any] = {}
    keys_to_check = list(info_keys) if info_keys else list(info.keys() if info else [])

    for key in keys_to_check:
        if key.startswith(replace_key):
            info_item = info.pop(key, None)
            new_key = key.removeprefix(replace_key)
            if info_item not in (None, [], {}):
                new_dict[new_key] = info_item

    if dict_name in info:
        info[dict_name].update(new_dict)
    elif create_when_empty or new_dict != {}:
        info[dict_name] = new_dict

    return new_dict
