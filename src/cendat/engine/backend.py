"""The two pieces of work on a table that another implementation could do
faster, each bounded and each whole in Python here. Internal to engines.

A :class:`Backend` has two operations and holds nothing between two calls:

* :meth:`Backend.batch`: the next batch of a table's rows, checked, from the
  bytes that are there. A batch is cut where the bytes say (at most
  :data:`~cendat.contracts.plan.REPLY_BATCH_ROWS` rows out of the
  :data:`BATCH_BYTES` after its first byte, or one row of up to
  :data:`MAX_ROW_BYTES`), never where they were cut on their way here;
* :meth:`Backend.column`: one column of a segment's blocks, encoded: a section,
  the bytes a sealed segment holds and a saved result is made of
  (:mod:`cendat.engine.blocks`).

**The key never crosses.** A batch says where a key could stand
(:attr:`Batch.suspects`): every unbroken run of the characters a key's forms are
made of (:class:`KeyForms`) that is long enough, in the bytes the batch came from
and, when those hold a backslash, in its cells. The caller judges them with the
key. Usually there are none. A batch that does not say (``suspects`` None) is
refused by its reader, so no backend leaves the search out unnoticed.

*Why the bytes are enough without a backslash*: a cell is then exactly the
bytes between its quotes, and no form of a key contains a quote, so a run is in
the bytes if and only if it is in a cell.

Everything else stays with the caller: the key, budgets, the permit and its
steps, cancelling, files, publication. A backend calls nothing but the ``step``
it is given, between short pieces of a column; what that raises ends the work.

:data:`PYTHON` is the one implementation; :attr:`Backend.name` says which made
a reader's batches and a segment's columns
(:attr:`cendat.engine.replies.RowReader.backend`,
:attr:`cendat.engine.store.Segment.encoded_by`)."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, NamedTuple, Optional, Protocol, Sequence, Union

from cendat.contracts.plan import REPLY_BATCH_ROWS

from .permit import step as permit_step

__all__ = ["BATCH_BYTES", "Backend", "Batch", "KeyForms", "MAX_ROW_BYTES", "NOT_ROWS", "PYTHON", "PythonBackend"]

#: The most bytes one row of a table (its header included) may take in the
#: body, from its ``[`` to its ``]``. A longer row is not parsed: the body
#: is not a table (``malformed_reply``). The widest rows the service writes
#: are a few kilobytes.
MAX_ROW_BYTES = 1024 * 1024
#: How many body bytes one batch of rows is cut from, at most (a row longer
#: than this is a batch of its own, up to :data:`MAX_ROW_BYTES`).
BATCH_BYTES = 64 * 1024

WS = rb"[ \t\n\r]*+"
#: A JSON string as bytes: what lies between its quotes is checked by the
#: JSON parser (escapes, control characters) and as UTF-8.
_STRING = rb'"[^"\\]*+(?:\\.[^"\\]*+)*+"'
_CELL = rb"(?:" + _STRING + rb"|null)"
#: One row: text and null cells only, so nothing nested, no number and no
#: other value is ever handed to the parser.
_ROW = rb"\[" + WS + rb"(?:" + _CELL + WS + rb"(?:," + WS + _CELL + WS + rb")*+)?\]"
ROW_RE = re.compile(_ROW)
ROWS_RE = re.compile(_ROW + rb"(?:" + WS + rb"," + WS + _ROW + rb"){0,%d}" % (REPLY_BATCH_ROWS - 1))
SURROGATE = re.compile("[\ud800-\udfff]")


class NotRows(Exception):
    """The bytes are not rows (raised and caught inside the engine)."""


def parse(body: Any, start: int, stop: int) -> tuple:
    """The rows of ``body[start:stop]`` (one or more rows and the commas
    between them, as the row patterns found them), parsed by the standard
    library: lists of text or None; and the text they were parsed from. Strict
    UTF-8, strict JSON (no control character in a string, every escape valid),
    and no text that is not Unicode (a lone surrogate). Raises
    :class:`NotRows`."""
    try:
        text = bytes(body[start:stop]).decode("utf-8")
        rows = json.loads("[" + text + "]")
    except ValueError:
        raise NotRows() from None
    if "\\u" in text:
        for row in rows:
            for cell in row:
                if cell is not None and SURROGATE.search(cell) is not None:
                    raise NotRows()
    return rows, text


class KeyForms(NamedTuple):
    """What every form of a held key has in common: ``shortest``, the least
    characters it has, and ``runs(text)``, the unbroken runs in a text at
    least that long that are made of the characters of its forms. It holds
    no key."""

    shortest: int
    runs: Callable[[str], list]


class Batch:
    """Some rows of a table, in order, each as long as its header.

    ``used``: the bytes it was cut from. ``n_rows``. ``suspects``: the texts in
    which a key could stand (see the module docstring); None when nobody
    looked."""

    __slots__ = ("used", "n_rows", "suspects", "_rows", "_columns")

    def __init__(self, used: int, rows: list, suspects: Optional[Sequence]) -> None:
        self.used, self.n_rows, self.suspects = used, len(rows), suspects
        self._rows = rows
        self._columns: Optional[list] = None

    def rows(self) -> list:
        """The rows, each a list of text or None."""
        return self._rows

    def cells(self, j: int) -> Sequence:
        """Column ``j`` of the reply."""
        if self._columns is None:
            self._columns = list(zip(*self._rows))
        return self._columns[j]

    def __len__(self) -> int:
        return self.n_rows


#: What :meth:`Backend.batch` gives for bytes that are not rows.
NOT_ROWS: Any = object()


class Backend(Protocol):
    """See the module docstring."""

    name: str

    def batch(self, data: Any, start: int, stop: int, width: int, keys: Optional[KeyForms],
              final: bool) -> Union[Batch, None, Any]:
        """The batch whose first byte is ``data[start]``, of what stands
        before ``stop``: a :class:`Batch`; None when it cannot be cut before
        more bytes are there (never when ``final``: nothing follows); or
        :data:`NOT_ROWS`. ``width``: how long each row must be. ``keys``: what to
        look for (None: nothing, and ``suspects`` is empty)."""
        ...  # pragma: no cover - a protocol

    def column(self, blocks: Sequence, j: int, n_rows: int, step: Callable[[], None]) -> bytes:
        """Column ``j`` of ``blocks`` as a section, in the smallest of the
        store's three layouts, by its rules
        (:func:`cendat.engine.store._encode_blocks`)."""
        ...  # pragma: no cover - a protocol


class PythonBackend:
    """Both operations with the standard library."""

    name = "python"

    def batch(self, data: Any, start: int, stop: int, width: int, keys: Optional[KeyForms], final: bool) -> Any:
        left = stop - start
        if left < BATCH_BYTES and not final:
            return None
        found = ROWS_RE.match(data, start, min(stop, start + BATCH_BYTES))
        if found is None:
            # One long row: whole here, or not yet, or longer than any may be.
            found = ROW_RE.match(data, start, min(stop, start + MAX_ROW_BYTES))
            if found is None:
                return None if left < MAX_ROW_BYTES and not final else NOT_ROWS
        try:
            rows, text = parse(data, start, found.end())
        except NotRows:
            return NOT_ROWS
        for row in rows:
            if len(row) != width:
                return NOT_ROWS
        suspects: list = []
        if keys is not None:
            suspects = keys.runs(text)
            if "\\" in text:
                # No key holds a NUL: cells joined by one are searched each for itself.
                suspects = suspects + keys.runs("\x00".join([cell for row in rows for cell in row if cell is not None]))
        return Batch(found.end() - start, rows, suspects)

    def column(self, blocks: Sequence, j: int, n_rows: int, step: Callable[[], None] = permit_step) -> bytes:
        from .blocks import encode_section
        from .store import _encode_blocks  # the store encodes through its backend

        # Text is written from the blocks it is in: never made whole twice.
        return encode_section(_encode_blocks(blocks, j, n_rows, step=step, as_blocks=True), n_rows)


#: The implementation in use.
PYTHON: Backend = PythonBackend()
