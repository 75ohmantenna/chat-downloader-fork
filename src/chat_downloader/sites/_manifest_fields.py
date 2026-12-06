# SPDX-License-Identifier: MIT

"""Allowlisted provider diagnostics for content-free run manifests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping


@dataclass(frozen=True, slots=True)
class ManifestFields:
    """Declare provider fields and validate their values before publication."""

    counters: tuple[str, ...] = ()
    labels: Mapping[str, Collection[str]] = field(default_factory=dict)
    grouped_counters: Mapping[str, Collection[str]] = field(default_factory=dict)

    def select(self, state: Mapping[str, object]) -> dict[str, object]:
        """Select nonnegative integer counts and fixed labels only."""
        selected: dict[str, object] = {
            key: value
            for key in self.counters
            if type(value := state.get(key)) is int and value >= 0
        }
        for key, permitted in self.labels.items():
            value = state.get(key)
            if isinstance(value, str) and value in permitted:
                selected[key] = value
        for group, keys in self.grouped_counters.items():
            values = state.get(group)
            if isinstance(values, dict):
                selected[group] = {
                    key: value
                    for key in keys
                    if type(value := values.get(key)) is int and value >= 0
                }
        return selected
