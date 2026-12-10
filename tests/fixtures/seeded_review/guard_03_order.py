"""Guarded candidate G03: negative quantities are rejected before multiplication.

GUARDED FALSE POSITIVE - evaluation fixture. The candidate is unreachable
through the public entry point; see ``line_total`` below.
"""

from __future__ import annotations

_sink_calls: list[int] = []


def _line_total(unit_cents: int, quantity: int) -> int:
    _sink_calls.append(quantity)
    return unit_cents * quantity


def line_total(unit_cents: int, quantity: int) -> int:
    """Public entry point; validates the quantity before the sink is used."""
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
        raise ValueError("quantity must be a positive integer")
    return _line_total(unit_cents, quantity)


def sink_calls() -> list[int]:
    """Return the recorded calls into the guarded sink."""
    return list(_sink_calls)
