"""The rows of a table that Qt sees at a time. No Qt here.

Qt counts the height of a table in pixels, in a signed 32-bit number: with
rows 26 pixels high it overflows above 82,595,524 rows, and the end of the
table can no longer be reached. :func:`safe_rows` is that limit for a row
height. A table of more rows is shown through a :class:`RowWindow`: a slice
of the whole display index, at most :data:`WINDOW_ROWS` long, that is all Qt
is told about. The index itself, and so the total, a sort's order and what an
export writes, stay whole.

A window starts at a multiple of its size, so the window a row is in does not
depend on how it was reached. A display row of the window (a *local* row,
from 0) is row ``start + local`` of the whole index; the offset is added
here, in :meth:`RowWindow.source` and :meth:`RowWindow.sources`, and nowhere
else.

:func:`parse_row` reads the row number a user types.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

#: The largest length Qt can hold (a signed 32-bit number of pixels).
MAX_PIXELS = 2**31 - 1
#: Rows in a window. Changing windows costs Qt the same whatever the size;
#: this is small enough that the scroll bar still finds a place (about a
#: thousand rows a pixel) and large enough that a table just above the limit
#: is under a hundred windows.
WINDOW_ROWS = 1_000_000


def safe_rows(row_height: int) -> int:
    """How many rows of ``row_height`` pixels Qt can count. The rows are all
    of one height and the header adds nothing around them (a grid line is
    inside its row)."""
    return MAX_PIXELS // max(1, row_height)


class RowWindow:
    """``size`` rows (or as many as are left) of the display index ``full``
    from its row ``start``. Never changes; reads no more than the index
    does."""

    __slots__ = ("full", "start", "n_rows")

    def __init__(self, full: Any, start: int, size: int) -> None:
        if not 0 <= start <= full.n_rows:
            raise ValueError("the window starts outside the table")
        self.full = full
        self.start = start
        self.n_rows = max(0, min(size, full.n_rows - start))

    @classmethod
    def around(cls, full: Any, row: int, limit: int, size: int = WINDOW_ROWS) -> "RowWindow":
        """The window that holds ``row``: the whole index when it has at most
        ``limit`` rows, else the one of ``size`` rows (never more than
        ``limit``) the row falls in."""
        total = full.n_rows
        if total <= limit:
            return cls(full, 0, total)
        size = max(1, min(size, limit))
        row = max(0, min(row, total - 1))
        return cls(full, row // size * size, size)

    def __len__(self) -> int:
        return self.n_rows

    @property
    def stop(self) -> int:
        return self.start + self.n_rows

    @property
    def total(self) -> int:
        return self.full.n_rows

    @property
    def whole(self) -> bool:
        """Whether the window is the whole index."""
        return self.n_rows == self.total

    def holds(self, row: int) -> bool:
        """Whether row ``row`` of the whole index is in the window."""
        return self.start <= row < self.stop

    def source(self, row: int) -> int:
        """The view row of local row ``row``."""
        if not 0 <= row < self.n_rows:
            raise IndexError(row)
        return self.full.source(self.start + row)

    def sources(self, start: int, stop: int) -> Sequence[int]:
        """The view rows of local rows ``start`` to ``stop`` (clipped): one
        range where the whole index gives one."""
        start, stop = max(0, start), min(self.n_rows, stop)
        if stop <= start:
            return ()
        return self.full.sources(self.start + start, self.start + stop)


#: Digits, with or without a comma between thousands.
_NUMBER = re.compile(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+")


def parse_row(text: str, total: int) -> tuple:
    """The row a user typed, as ``(row counted from 0, None)``, or ``(None,
    what is wrong)``. Rows are numbered from 1 to ``total``."""
    text = text.strip()
    ask = f"Type a number from 1 to {total:,}."
    if not text:
        return None, ask
    if not _NUMBER.fullmatch(text):
        return None, f"That is not a row number. {ask}"
    digits = text.replace(",", "").lstrip("0")
    if not digits:
        return None, f"Rows are numbered from 1. {ask}"
    # Compared by length first: a number of thousands of digits is not converted.
    if len(digits) > len(str(total)) or int(digits) > total:
        return None, f"The table has only {total:,} rows. {ask}"
    return int(digits) - 1, None


def describe_window(window: Any) -> Optional[str]:
    """Which rows are shown and of how many; None for the whole table."""
    if window.whole:
        return None
    return f"Rows {window.start + 1:,} to {window.stop:,} of {window.total:,}"
