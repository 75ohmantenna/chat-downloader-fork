# SPDX-License-Identifier: MIT

"""JSON parsing and deep-merge helpers."""

from __future__ import annotations

import collections.abc
import json
from typing import Any


def try_parse_json(text: str, default: Any = None) -> Any:
    """Parse ``text`` as JSON, returning ``default`` on JSONDecodeError or TypeError."""
    try:
        return json.loads(text)
    except (json.decoder.JSONDecodeError, TypeError):
        return default


def nested_update(
    d: dict[str, Any],
    u: collections.abc.Mapping[str, Any],
) -> dict[str, Any]:
    """Recursively merge mapping ``u`` into dict ``d``, returning ``d``.

    Merge an incoming mapping recursively when its key is missing or the target
    value is a dict. In every other case, assign the incoming value directly.

    Args:
        d: Target dict updated in place.
        u: Mapping of values to merge into ``d``.

    Returns:
        The updated ``d``.
    """
    for k, v in u.items():
        if isinstance(v, collections.abc.Mapping):
            a = d.get(k, {})
            if isinstance(a, dict):
                d[k] = nested_update(a, v)
            else:
                d[k] = v
        else:
            d[k] = v
    return d
