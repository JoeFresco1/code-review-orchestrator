"""Seeded true defect T03: average() divides by zero for an empty sequence.

SEEDED DEFECT - evaluation fixture. Do not repair this file.
"""

from __future__ import annotations

from collections.abc import Sequence


def average(values: Sequence[float]) -> float:
    """Return the arithmetic mean of ``values``."""
    total = sum(values)
    return total / len(values)
