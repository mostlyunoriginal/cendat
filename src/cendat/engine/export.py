"""Records and CSV from a stored result or a combined view.

Internal to engines: front ends call ``Result.to_records``,
``Result.to_csv`` and the same methods of a view, whose rules are stated in
:mod:`cendat.contracts.convert`. Rows are read page by page through the
view, so the result's reading rules hold: a close before or between pages
raises ``RunStateError``, and storage is never read after it is released.
"""

from __future__ import annotations

import csv
import os
import secrets
from pathlib import Path
from typing import Any, Iterator, Optional

from cendat.contracts import ConversionError, Issue, OperationCancelled
from cendat.contracts.convert import ExportInfo, incomplete_error, record_key, spreadsheet_cell

#: Rows read at a time.
PAGE_ROWS = 10_000
_INCOMPLETE_STATES = ("partial", "unresolved")


def _flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConversionError(Issue(code="convert.failed", message=f"{name} is True or False.", value=repr(value)[:80]))
    return value


def _chosen(view: Any, context: bool) -> tuple:
    keep = [c for c in view.columns if context or c.role != "context"]
    return tuple(record_key(c.name, c.occurrence) for c in keep), tuple(c.index for c in keep)


def check_complete(owner: Any, view: Any, allow_incomplete: bool) -> None:
    """Refuse to export a view with unresolved data unless acknowledged."""
    if _flag(allow_incomplete, "allow_incomplete"):
        return
    lacking = [i for i, state in zip(view.set_indices, view.set_states) if state in _INCOMPLETE_STATES]
    if lacking:
        raise incomplete_error(owner, lacking)


def _rows(view: Any, indices: tuple, typed: bool, cancel: Any = None) -> Iterator[tuple]:
    if not indices:
        return
    for page in view.batches(PAGE_ROWS, columns=list(indices), typed=typed):
        if cancel is not None and cancel.cancelled:
            raise OperationCancelled(Issue(code="operation.cancelled", message="The export was cancelled."))
        yield from page.rows


def records(owner: Any, view: Any, *, typed: bool, context: bool, allow_incomplete: bool) -> Iterator[dict]:
    """An iterator of one dictionary per row of ``view``. Checks are made
    at once; rows are read as the iterator is consumed."""
    _flag(typed, "typed")
    _flag(context, "context")
    check_complete(owner, view, allow_incomplete)
    keys, indices = _chosen(view, context)
    return (dict(zip(keys, row)) for row in _rows(view, indices, typed))


def _failed(message: str, path: Any) -> ConversionError:
    return ConversionError(Issue(code="convert.failed", message=message, field="file", value=str(path)[-80:]))


def write_csv(owner: Any, view: Any, path: Any, *, typed: bool, context: bool, spreadsheet_safe: bool,
              allow_incomplete: bool, cancel: Optional[Any] = None) -> ExportInfo:
    """Write ``view`` to ``path`` as CSV (rules in
    :mod:`cendat.contracts.convert`): to a temporary file beside it, moved
    into place when complete."""
    for value, name in ((typed, "typed"), (context, "context"), (spreadsheet_safe, "spreadsheet_safe")):
        _flag(value, name)
    check_complete(owner, view, allow_incomplete)
    target = Path(os.fspath(path)).absolute()
    if not target.parent.is_dir():
        raise _failed("The folder to write the CSV file in does not exist.", target.parent)
    if os.path.isdir(target):
        raise _failed("The CSV path is a folder.", target)
    keys, indices = _chosen(view, context)
    tmp = target.parent / f".{target.name}.tmp-{secrets.token_hex(4)}"
    n = 0
    try:
        with open(tmp, "x", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\r\n")
            writer.writerow([spreadsheet_cell(k) for k in keys] if spreadsheet_safe else keys)
            for row in _rows(view, indices, typed, cancel):
                writer.writerow([spreadsheet_cell(c) for c in row] if spreadsheet_safe else row)
                n += 1
            f.flush()
            os.fsync(f.fileno())
        if cancel is not None and cancel.cancelled:
            raise OperationCancelled(Issue(code="operation.cancelled", message="The export was cancelled."))
        try:
            os.replace(tmp, target)
        except OSError as exc:
            raise _failed(f"The CSV file could not be put in place ({type(exc).__name__}); is it open in another program?",
                          target) from None
    except BaseException as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if isinstance(exc, OSError):
            raise _failed(f"The CSV file could not be written ({type(exc).__name__}).", target) from None
        raise
    return ExportInfo(path=str(target), rows=n, bytes=os.stat(target).st_size)

