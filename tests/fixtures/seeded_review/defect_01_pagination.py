"""Seeded true defect T01: pagination drops the last item of every page.

SEEDED DEFECT - evaluation fixture. Do not repair this file.
"""

from __future__ import annotations

from collections.abc import Sequence

PAGE_SIZE = 3


def page(items: Sequence[str], number: int) -> list[str]:
    """Return one zero-based page of ``items``."""
    start = number * PAGE_SIZE
    end = start + PAGE_SIZE - 1
    return list(items[start:end])
