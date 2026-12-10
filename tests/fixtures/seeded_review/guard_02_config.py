"""Guarded candidate G02: unknown keys are answered by defaults, never by the sink.

GUARDED FALSE POSITIVE - evaluation fixture. The candidate is unreachable
through the public entry point; see ``setting`` below.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_DEFAULTS: dict[str, Any] = {"timeout": 30}
_sink_calls: list[str] = []


def _lookup(config: Mapping[str, Any], key: str) -> Any:
    _sink_calls.append(key)
    return config[key]


def setting(config: Mapping[str, Any], key: str, default: Any = None) -> Any:
    """Public entry point; membership is checked before the sink is used."""
    if key not in config:
        return _DEFAULTS.get(key, default)
    return _lookup(config, key)


def sink_calls() -> list[str]:
    """Return the recorded calls into the guarded sink."""
    return list(_sink_calls)
