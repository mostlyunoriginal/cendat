"""Make the golden archives the archive tests read.

Two small results of the reference engine, saved with fixed run
identifiers, times and creation time, so that the files are the same byte
for byte each time they are made; a change to the archive format shows up
as a difference in these files:

* ``complete_geometry``: counties of two states with their boundaries, the
  identifier column fetched for the boundaries only;
* ``incomplete``: counties of two states with more columns than one request
  carries; one state's second chunk fails for good, so its chunks cannot be
  joined: the partition is unresolved and the chunk that arrived is kept as
  a fragment.

Run it from the repository's root to regenerate them::

    .venv/bin/python tests/unit/engine/fixtures/archives/make_golden_archives.py

The tests import :func:`scenario`, :func:`expected` and the names below, so
the cases are written once.
"""

from __future__ import annotations

import itertools
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from cendat.engine import Credential
from cendat.engine.archive import save_result
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY, Fatal, ReferenceEngine, Scenario, county_case, wide_case

HERE = Path(__file__).resolve().parent
NAMES = ("complete_geometry", "incomplete")
CREATED_AT = datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
EPOCH = datetime(2027, 1, 1, tzinfo=timezone.utc)
GEOMETRY_STATES = {"10": ["001", "003", "005"], "44": ["001", "003"]}
WIDE_STATES = {"10": ["001", "003"], "44": ["001"]}


def cases(*, fault: bool = True) -> dict:
    """The cases, by archive name; ``fault`` scripts the failing chunk."""
    geometry = county_case(GEOMETRY_STATES, geometry=True, geoids=False, name="complete_geometry")
    wide = wide_case(60, WIDE_STATES, name="incomplete")
    if fault:
        wide.on("data", Fatal(), where={"state": "44"}, chunk=2)
    return {"complete_geometry": geometry, "incomplete": wide}


def scenario(*, fault: bool = True) -> Scenario:
    return Scenario(*cases(fault=fault).values())


def run_ids(prefix: str):
    counter = itertools.count(1)
    return lambda: f"r-{prefix}{next(counter):08x}"


def engine(*, fault: bool = True, prefix: str = "00000000") -> ReferenceEngine:
    """A reference engine over the golden cases, with a virtual clock from a
    fixed time and fixed run identifiers."""
    return ReferenceEngine(scenario(fault=fault), Credential(TEST_KEY), clock=VirtualClock(epoch=EPOCH), run_ids=run_ids(prefix))


def make(folder: Path = HERE) -> list:
    """Write both archives into ``folder``; returns their paths."""
    out = []
    e = engine()
    try:
        for name, case in cases().items():
            # the engine's own case, with its scripted fault
            own = e.scenario.case_for(case.query)
            result = e.start(own.query).result(timeout=30)
            target = folder / name
            if target.exists():
                shutil.rmtree(target)
            save_result(result, target, created_at=CREATED_AT)
            result.close()
            out.append(target)
    finally:
        e.close()
    return out


if __name__ == "__main__":
    for path in make(Path(sys.argv[1]) if len(sys.argv) > 1 else HERE):
        print(path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path)
