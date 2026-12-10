"""Guarded candidate G04: non-numeric options are filtered before ``int()``.

GUARDED FALSE POSITIVE - evaluation fixture. The candidate is unreachable
through the public entry point; see ``parse_option`` below.
"""

from __future__ import annotations

import re

_INTEGER = re.compile(r"-?\d+")
_sink_calls: list[str] = []


def _parse(raw: str) -> int:
    _sink_calls.append(raw)
    return int(raw)


def parse_option(raw: object, fallback: int) -> int:
    """Public entry point; only validated numeric strings reach the sink."""
    if not isinstance(raw, str) or _INTEGER.fullmatch(raw.strip()) is None:
        return fallback
    return _parse(raw)


def sink_calls() -> list[str]:
    """Return the recorded calls into the guarded sink."""
    return list(_sink_calls)
