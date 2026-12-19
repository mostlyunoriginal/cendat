"""Write CSV files atomically: a temporary file in the same folder, then a rename.

No Qt imports. A reader never sees a half-written file, and a failed write
leaves an existing file at the target untouched.
"""

from __future__ import annotations

import csv
import os
import stat
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path

SAMPLE_HEADER = ("state", "name", "population")
SAMPLE_ROWS = (
    ("01", "Alabama", 5108468),
    ("02", "Alaska", 733406),
    ("04", "Arizona", 7431344),
)


def write_csv_atomic(
    path: str | os.PathLike[str],
    rows: Iterable[Sequence[object]],
    header: Sequence[str] | None = None,
) -> Path:
    target = Path(path)
    folder = target.parent if str(target.parent) else Path(".")
    if target.exists() and target.is_dir():
        raise IsADirectoryError(f"{target} is a folder")
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=folder)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if header is not None:
                writer.writerow(header)
            writer.writerows(rows)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def write_sample(path: str | os.PathLike[str]) -> Path:
    return write_csv_atomic(path, SAMPLE_ROWS, SAMPLE_HEADER)
