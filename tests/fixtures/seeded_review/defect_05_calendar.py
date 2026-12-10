"""Seeded true defect T05: February is reported as 28 days even in leap years.

SEEDED DEFECT - evaluation fixture. Do not repair this file.
"""

from __future__ import annotations

_DAYS_IN_MONTH = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def days_in_month(year: int, month: int) -> int:
    """Return the number of days in ``month`` of ``year``."""
    del year
    return _DAYS_IN_MONTH[month - 1]
