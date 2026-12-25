# SPDX-License-Identifier: MIT

"""String manipulation helpers."""

from __future__ import annotations

import re
from typing import Any


def regex_search(text: str, pattern: str) -> str | None:
    """Return the first group of the first ``pattern`` match in ``text``."""
    match = re.search(pattern, text)
    return match.group(1) if match else None


def get_title_of_webpage(html: str) -> str | None:
    """Extract the text content of the first ``<title>`` tag in ``html``."""
    return regex_search(html, "<title(?:[^>]*)>(.*?)</title>")


def wrap_as_list(item: Any) -> list[Any] | tuple[Any, ...]:
    """Wrap an item in a list unless it is already a list or tuple.

    Args:
        item: Value to wrap.
    """
    if isinstance(item, (list, tuple)):
        return item
    return [item]


def remove_prefixes(text: str, prefixes: str | list[str] | tuple[str, ...]) -> str:
    """Remove each ``prefixes`` entry from the start of ``text`` in order."""
    for prefix in wrap_as_list(prefixes):
        text = text.removeprefix(prefix)
    return text


def remove_suffixes(text: str, suffixes: str | list[str] | tuple[str, ...]) -> str:
    """Remove each suffix in ``suffixes`` from the end of ``text`` in order."""
    for suffix in wrap_as_list(suffixes):
        text = text.removesuffix(suffix)
    return text


def camel_case_split(word: str) -> str:
    """Convert a camelCase or PascalCase string to snake_case."""
    return "_".join(re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)", word)).lower()


def contains_any_hint(text: str, hints: tuple[str, ...]) -> bool:
    """Return True if any hint string appears in the lowercased ``text``."""
    return any(hint in text.lower() for hint in hints)
