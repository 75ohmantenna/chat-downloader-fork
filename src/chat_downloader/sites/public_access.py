# SPDX-License-Identifier: MIT

"""Describe the public URLs and live states that bounded callers may use.

Each provider declares its own routes. Callers match a parsed URL against them
and continue with the canonical URL, so no other part of the input survives.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from urllib.parse import parse_qsl, urlsplit

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

RouteKind = Literal["channel", "video", "clip"]

_MAX_URL_CHARS = 2048
# Printable ASCII without whitespace, escapes, quotes or backslashes.
_URL_CHARS = re.compile(r"[!#$&'()*+,\-./0-9:;=?@A-Z\[\]_a-z~]+")


@dataclass(frozen=True, slots=True)
class PublicRoute:
    """One accepted URL form and the canonical URL built from its identifiers.

    ``path`` must match the whole path. With ``query`` set, that parameter must
    occur exactly once and fully match ``query_value``. ``accepts_window`` is
    false if the provider refuses a replay window for these URLs.
    """

    kind: RouteKind
    hosts: frozenset[str]
    path: str
    canonical: str
    query: str | None = None
    query_value: str = ""
    accepts_window: bool = True

    def resolve(self, host: str, path: str, query: str) -> str | None:
        """Return the canonical URL, or None if this route does not match."""
        if host not in self.hosts:
            return None
        match = re.fullmatch(self.path, path)
        if match is None:
            return None
        parts = {name: value or "" for name, value in match.groupdict().items()}
        if self.query is not None:
            values = [
                value
                for name, value in parse_qsl(query, keep_blank_values=True)
                if name == self.query
            ]
            if len(values) != 1 or not re.fullmatch(self.query_value, values[0]):
                return None
            parts["id"] = values[0]
        return self.canonical.format_map(parts)


@dataclass(frozen=True, slots=True)
class PublicAccess:
    """One provider's public routes, message filters and live semantics."""

    routes: tuple[PublicRoute, ...]
    message_groups: Mapping[str, Sequence[str]]
    # Statuses that mean a broadcast is running now.
    broadcasting_statuses: frozenset[str]
    # Statuses whose chat can still deliver new messages.
    monitor_statuses: frozenset[str]
    # Statuses whose chat is a recording. Only then do messages have offsets that
    # mean something, and does the provider limit a clip or a window.
    replay_statuses: frozenset[str]
    # Raw diagnostics whose nonzero value means missed live messages.
    live_loss_fields: tuple[str, ...] = ()

    @property
    def message_types(self) -> frozenset[str]:
        """Return every type that a request can select by its name."""
        return frozenset(
            kind for kinds in self.message_groups.values() for kind in kinds
        )

    def resolve(self, url: str) -> tuple[PublicRoute, str] | None:
        """Match one absolute HTTPS URL without credentials or a port."""
        if len(url) > _MAX_URL_CHARS or not _URL_CHARS.fullmatch(url):
            return None
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        host = parsed.netloc.lower()
        if not url.lower().startswith("https://"):
            return None
        for route in self.routes:
            canonical = route.resolve(host, parsed.path, parsed.query)
            if canonical is not None:
                return route, canonical
        return None
