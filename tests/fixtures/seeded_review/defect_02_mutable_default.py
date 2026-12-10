"""Seeded true defect T02: one shared default list accumulates labels across calls.

SEEDED DEFECT - evaluation fixture. Do not repair this file.
"""

from __future__ import annotations


def add_label(label: str, labels: list[str] = []) -> list[str]:  # noqa: B006
    """Append ``label`` to the label list and return it."""
    labels.append(label)
    return labels
