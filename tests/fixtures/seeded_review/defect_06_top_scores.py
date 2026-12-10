"""Seeded true defect T06: top_scores sorts the caller-owned list in place.

SEEDED DEFECT - evaluation fixture. Do not repair this file.
"""

from __future__ import annotations


def top_scores(scores: list[int], count: int) -> list[int]:
    """Return the ``count`` highest scores."""
    scores.sort(reverse=True)
    return scores[:count]
