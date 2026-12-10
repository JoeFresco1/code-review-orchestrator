"""Guarded candidate G05: the fee table is indexed only after tier normalisation.

GUARDED FALSE POSITIVE - evaluation fixture. The candidate is unreachable
through the public entry point; see ``fee`` below.
"""

from __future__ import annotations

_FEES = {"standard": 100, "gold": 50}
_sink_calls: list[str] = []


def _fee_for(tier: str) -> int:
    _sink_calls.append(tier)
    return _FEES[tier]


def fee(tier: str) -> int:
    """Public entry point; trims and lower-cases the tier before lookup."""
    return _fee_for(tier.strip().lower())


def sink_calls() -> list[str]:
    """Return the recorded calls into the guarded sink."""
    return list(_sink_calls)
