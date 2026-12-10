"""Guarded candidate G06: settings are copied, so the shared default never leaks.

GUARDED FALSE POSITIVE - evaluation fixture. The candidate is unreachable
through the public entry point; see ``load_settings`` below.
"""

from __future__ import annotations

import copy
from typing import Any

DEFAULT_SETTINGS: dict[str, Any] = {"retries": 3, "tags": ["core"]}
_sink_calls: list[str] = []


def _merge_defaults(overrides: dict[str, Any]) -> dict[str, Any]:
    _sink_calls.append("merge_defaults")
    DEFAULT_SETTINGS.update(overrides)
    return DEFAULT_SETTINGS


def load_settings(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Public entry point; always returns a detached copy of the defaults."""
    if overrides is None:
        return copy.deepcopy(DEFAULT_SETTINGS)
    merged = copy.deepcopy(DEFAULT_SETTINGS)
    merged.update(overrides)
    return merged


def sink_calls() -> list[str]:
    """Return the recorded calls into the guarded sink."""
    return list(_sink_calls)
