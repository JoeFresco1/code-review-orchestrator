"""Guarded candidate G01: a zero divisor is rejected upstream of the sink.

GUARDED FALSE POSITIVE - evaluation fixture. The candidate is unreachable
through the public entry point; see ``ratio`` below.
"""

from __future__ import annotations

_sink_calls: list[tuple[int, int]] = []


def _divide(total: int, count: int) -> float:
    _sink_calls.append((total, count))
    return total / count


def ratio(total: int, count: int) -> float | None:
    """Public entry point; rejects non-positive counts before dividing."""
    if count <= 0:
        return None
    return _divide(total, count)


def sink_calls() -> list[tuple[int, int]]:
    """Return the recorded calls into the guarded sink."""
    return list(_sink_calls)
