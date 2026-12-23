"""Changing the product of a draft that already holds choices. No Qt here.

:func:`change_needs` says what must be read of the new family first (its
levels, and its tables and variables, in the vintages that will be kept);
:func:`product_change` then gives the next draft and a :class:`Change`
naming what is kept and what would be lost. Nothing is picked in the place
of what is lost: a vintage, level, table or variable the new family lacks
is dropped, and the pane asks first when anything would be.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from .model import Draft


@dataclass(frozen=True)
class Change:
    old: Optional[str]
    new: str
    kept_vintages: tuple = ()
    lost_vintages: tuple = ()
    kept_levels: tuple = ()
    lost_levels: tuple = ()
    kept_tables: tuple = ()
    lost_tables: tuple = ()
    kept_variables: tuple = ()
    lost_variables: tuple = ()

    @property
    def loses(self) -> bool:
        return bool(self.lost_vintages or self.lost_levels or self.lost_tables or self.lost_variables)


def checked_vintages(draft: Draft, vintages: tuple) -> tuple:
    """The new family's vintages the change is checked in: those chosen
    that it has, or its newest when it has none of them."""
    kept = tuple(v for v in draft.vintages if v in vintages)
    if kept:
        return kept
    return (vintages[-1],) if vintages else ()


def change_needs(draft: Draft, dataset: str, vintages: tuple) -> tuple:
    """The reads :func:`product_change` needs (keys of
    :class:`~.reads.Reads`)."""
    out = []
    for v in checked_vintages(draft, vintages):
        if draft.levels:
            out.append(("levels", dataset, v))
        if draft.tables or draft.variables:
            out.append(("variables", dataset, v))
    return tuple(out)


def product_change(draft: Draft, dataset: str, vintages: tuple, get: Callable[[tuple], Any]) -> tuple:
    """``(next draft, Change)``, or ``(None, None)`` while a read it needs
    is not there (``get(key)`` is the reads' cache)."""
    check = checked_vintages(draft, vintages)
    levels: list = []
    indexes: list = []
    for v in check:
        if draft.levels:
            found = get(("levels", dataset, v))
            if found is None:
                return None, None
            levels.extend(found)
        if draft.tables or draft.variables:
            index = get(("variables", dataset, v))
            if index is None:
                return None, None
            indexes.append(index)
    kept_v = tuple(v for v in draft.vintages if v in vintages)
    lost_v = tuple(v for v in draft.vintages if v not in vintages)
    kept_l = tuple(lv for lv in draft.levels if any(lv.matches(r) for r in levels))
    lost_l = tuple(lv for lv in draft.levels if lv not in kept_l)
    names = set()
    tables = set()
    for index in indexes:
        names.update(index.names)
        tables.update(name for name, _ in index.tables)
    kept_t = tuple(t for t in draft.tables if t in tables)
    lost_t = tuple(t for t in draft.tables if t not in tables)
    kept_n = tuple(n for n in draft.variables if n in names)
    lost_n = tuple(n for n in draft.variables if n not in names)
    # The summary level shown is the new family's.
    shown = []
    for lv in kept_l:
        ref = next(r for r in levels if lv.matches(r))
        shown.append(replace(lv, sumlev=ref.sumlev))
    following = replace(draft, dataset=dataset, vintages=kept_v, levels=tuple(shown), tables=kept_t, variables=kept_n)
    change = Change(draft.dataset, dataset, kept_v, lost_v, kept_l, lost_l, kept_t, lost_t, kept_n, lost_n)
    return following, change
