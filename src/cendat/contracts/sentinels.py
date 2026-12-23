"""The Census Bureau's "no figure" codes: numbers the API puts in a numeric
cell where there is no estimate to give.

The American Community Survey's aggregate products (detailed, subject,
profile and comparison tables) write these negative numbers in place of an
estimate or a margin of error; each stands for an annotation symbol the
Bureau shows in its own tables. No other product has a table here, so
:func:`sentinels_for` gives an empty set for it, and a conversion that
replaces sentinels changes nothing there. Microdata (a dataset path that
contains ``pums``) has none: its numbers are codes of their own.

Standard library only.
"""

from __future__ import annotations

from typing import Any, NamedTuple, Optional


class Sentinel(NamedTuple):
    """One code: the number in the cell, the symbol the Bureau prints for
    it, and what it means."""

    value: int
    symbol: str
    meaning: str


#: The American Community Survey's codes, in the order the Bureau lists
#: them. This is the whole table.
SENTINELS = (
    Sentinel(-666666666, "-", "too few sample observations to compute the estimate "
             "(also a ratio of medians that cannot be computed)"),
    Sentinel(-999999999, "N", "cannot be shown: too few sample cases in the area"),
    Sentinel(-888888888, "(X)", "not applicable or not available"),
    Sentinel(-222222222, "**", "margin of error not computed: too few sample observations"),
    Sentinel(-333333333, "***", "margin of error not computed: the median is in the lowest or highest "
             "interval of an open-ended distribution"),
    Sentinel(-555555555, "*****", "the estimate is controlled; a margin of error is not appropriate"),
)

_ACS_VALUES = frozenset(s.value for s in SENTINELS)
_NONE: frozenset = frozenset()


def sentinels_for(product_path: str) -> frozenset:
    """The sentinel values of the product whose dataset path is
    ``product_path`` (``"acs/acs5"``, ``"acs/acs1/subject"``): the American
    Community Survey's codes for a path that starts with ``acs/`` and does
    not name microdata (``pums``), else an empty set. Letter case is
    ignored."""
    if not isinstance(product_path, str):
        raise TypeError("product_path is a dataset path, as text")
    path = product_path.strip().lower()
    if path.startswith("acs/") and "pums" not in path:
        return _ACS_VALUES
    return _NONE


def is_sentinel(value: Any, product_path: Optional[str] = None) -> bool:
    """Whether ``value`` (an int or a float, never a bool) equals one of the
    sentinel values: of the product ``product_path`` when it is given, of
    any product in the table when it is not. Anything else is False."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    values = _ACS_VALUES if product_path is None else sentinels_for(product_path)
    return value in values
