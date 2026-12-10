"""Seeded true defect T04: recursive walk has no visited set, so cycles never end.

SEEDED DEFECT - evaluation fixture. Do not repair this file.
"""

from __future__ import annotations

from typing import Any


def total_weight(node: dict[str, Any]) -> int:
    """Sum ``weight`` over ``node`` and its descendants."""
    total = int(node["weight"])
    for child in node.get("children", ()):
        total += total_weight(child)
    return total
