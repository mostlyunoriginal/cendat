"""The reference lists of places in ``tests/data``, and the checks the live
coverage test (``tests/integration/test_live_coverage.py``) makes with them.

The lists name every county, county subdivision, census tract, block group,
place, and place within each county, as of the 2020 Census. Each is a text
table whose first line names its columns: the counties, tracts and block
groups are separated by commas, the others by ``|``. A place's identifier is
its codes written one after another, outermost first (a county is
``STATEFP`` and ``COUNTYFP``, ``"01001"``), as text: leading zeros are kept.
They are read with the standard library's :mod:`csv`, one row at a time.

:data:`CASES` are the live test's cases: for each, the levels asked of the
2020 Decennial DHC, the scope, and which reference rows the answer must name
(:attr:`Case.expected`). :func:`check_run` runs one case on a helper and
checks it; :func:`place_difference` is how two sets of identifiers are
compared.

Nothing here imports cendat or reaches a network: the live test and the unit
tests hand in the helper.
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence

#: The folder of the reference lists. The source distribution does not ship
#: it: :func:`absent_lists` says which lists a tree lacks.
DATA_DIR = Path(__file__).resolve().parents[1] / "data"

#: The variable every case asks for: the total of households by size.
VARIABLE = "H9_001N"

#: The island areas (American Samoa, Guam, the Northern Mariana Islands,
#: the U.S. Minor Outlying Islands, the U.S. Virgin Islands). The 2020 DHC
#: covers the states, the District of Columbia and Puerto Rico; the island
#: areas are published in products of their own. The county subdivision and
#: place lists name their places, so the cases at those levels leave them
#: out.
ISLAND_AREAS = frozenset({"60", "66", "69", "74", "78"})

#: How many identifiers a difference shows on each side.
SHOWN = 10


@dataclass(frozen=True)
class ReferenceList:
    """One reference list: its file in :data:`DATA_DIR`, its separator, and
    the columns whose codes, written one after another, are a place's
    identifier."""

    file: str
    delimiter: str
    parts: tuple


LISTS = {
    "counties": ReferenceList("counties.txt", ",", ("STATEFP", "COUNTYFP")),
    "county_subs": ReferenceList("county_subs.txt", "|", ("STATEFP", "COUNTYFP", "COUSUBFP")),
    "tracts": ReferenceList("tracts.txt", ",", ("STATEFP", "COUNTYFP", "TRACTCE")),
    "block_groups": ReferenceList("block_groups.txt", ",", ("STATEFP", "COUNTYFP", "TRACTCE", "BLKGRPCE")),
    "places": ReferenceList("places.txt", "|", ("STATEFP", "PLACEFP")),
    "places_by_county": ReferenceList("places_by_county.txt", "|", ("STATEFP", "COUNTYFP", "PLACEFP")),
}


def list_path(name: str) -> Path:
    return DATA_DIR / LISTS[name].file


def absent_lists() -> tuple:
    """The names of the lists this tree does not have (all of them in the
    source distribution, which ships ``tests/unit`` but not ``tests/data``)."""
    return tuple(name for name in LISTS if not list_path(name).is_file())


def read_rows(name: str, path: Optional[Path] = None) -> Iterator[dict]:
    """The rows of list ``name`` (from ``path`` when given), one mapping of
    column to text per row. Lines may end in LF or CRLF: the file is opened
    with ``newline=""``, as :mod:`csv` asks, and the reader takes either."""
    spec = LISTS[name]
    path = list_path(name) if path is None else Path(path)
    with open(path, encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=spec.delimiter)
        missing = [c for c in spec.parts if c not in (reader.fieldnames or ())]
        if missing:
            raise ValueError(f"{path.name} has no column {', '.join(missing)}; its columns are {reader.fieldnames}")
        yield from reader


def identifiers(name: str, *, keep_states: Optional[Iterable[str]] = None, drop_states: Iterable[str] = (),
                path: Optional[Path] = None) -> list:
    """The identifiers of list ``name``, in file order (repeats kept), of
    the rows whose ``STATEFP`` is in ``keep_states`` (every state when None)
    and not in ``drop_states``."""
    parts = LISTS[name].parts
    keep = None if keep_states is None else frozenset(keep_states)
    drop = frozenset(drop_states)
    out = []
    for row in read_rows(name, path):
        state = row["STATEFP"]
        if (keep is None or state in keep) and state not in drop:
            out.append("".join(row[p] for p in parts))
    return out


# --------------------------------------------------------------------------
# The cases
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Expected:
    """Which rows of a reference list a level's answer must name."""

    sumlev: str
    list: str
    keep_states: Optional[frozenset] = None
    drop_states: frozenset = frozenset()

    def identifiers(self, path: Optional[Path] = None) -> list:
        return identifiers(self.list, keep_states=self.keep_states, drop_states=self.drop_states, path=path)


@dataclass(frozen=True)
class Case:
    """One live case: the summary levels asked in one ``get_data``, its
    ``within``, the ``include_`` switches, the frame it converts to, the
    run's settings, and what each level's answer must name."""

    name: str
    levels: tuple
    within: Any
    expected: tuple
    options: dict = field(default_factory=dict)
    frame: str = "polars"
    timeout: float = 60.0
    retries: int = 5
    max_workers: int = 25

    def settings(self) -> dict:
        return {"timeout": self.timeout, "retries": self.retries, "max_workers": self.max_workers}


NAMES_IDS_ATTRS = {"include_names": True, "include_geoids": True, "include_attributes": True}
DELAWARE = frozenset({"10"})
COLORADO = frozenset({"08"})

CASES = (
    # Every county, Puerto Rico's municipios included. Connecticut is named
    # by its eight historical counties, which the 2020 DHC uses (its
    # planning regions replaced them in later products), so no state is
    # left out.
    Case("counties", ("050",), "us", (Expected("050", "counties"),), options=NAMES_IDS_ATTRS),
    # Every county subdivision of the states, the District and Puerto Rico;
    # the island areas are not in the 2020 DHC.
    Case("county_subdivisions", ("060",), "us", (Expected("060", "county_subs", drop_states=ISLAND_AREAS),),
         options=NAMES_IDS_ATTRS),
    # Every tract; the list holds no island area.
    Case("tracts", ("140",), "us", (Expected("140", "tracts"),), options=NAMES_IDS_ATTRS, frame="pandas"),
    # Every block group (about 240,000 rows); the list holds no island area.
    Case("block_groups", ("150",), "us", (Expected("150", "block_groups"),),
         options={"include_names": True, "include_attributes": True}, timeout=180.0, retries=6),
    # Every place of the states, the District and Puerto Rico; the island
    # areas are not in the 2020 DHC.
    Case("places", ("160",), "us", (Expected("160", "places", drop_states=ISLAND_AREAS),), options=NAMES_IDS_ATTRS),
    # Each place, or the part of it, in each county of Colorado.
    Case("places_by_county_in_colorado", ("159",), {"state": "08"},
         (Expected("159", "places_by_county", keep_states=COLORADO),), timeout=90.0),
    # Two levels in one run: the counties and the tracts of Delaware.
    Case("counties_and_tracts_of_delaware", ("050", "140"), {"state": "10"},
         (Expected("050", "counties", keep_states=DELAWARE), Expected("140", "tracts", keep_states=DELAWARE)),
         options=NAMES_IDS_ATTRS),
)


# --------------------------------------------------------------------------
# Comparing places
# --------------------------------------------------------------------------


def _shown(values: Iterable[str], n: int) -> str:
    values = sorted(values)
    text = ", ".join(values[:SHOWN])
    return text + (f", ... ({n - SHOWN} more)" if n > SHOWN else "")


def place_difference(got: Sequence[str], expected: Iterable[str], what: str) -> Optional[str]:
    """None when ``got`` names exactly the places of ``expected``, each once;
    else a message giving the counts and at most :data:`SHOWN` identifiers
    of each kind of difference (missing, unexpected, repeated)."""
    counts = Counter(got)
    want = set(expected)
    missing = want - counts.keys()
    extra = counts.keys() - want
    repeated = [g for g, n in counts.items() if n > 1]
    if not (missing or extra or repeated):
        return None
    lines = [f"{what}: {len(got)} identifiers returned ({len(counts)} distinct), {len(want)} expected."]
    if missing:
        lines.append(f"  missing ({len(missing)}): {_shown(missing, len(missing))}")
    if extra:
        lines.append(f"  not in the reference list ({len(extra)}): {_shown(extra, len(extra))}")
    if repeated:
        lines.append(f"  returned more than once ({len(repeated)}): {_shown(repeated, len(repeated))}")
    return "\n".join(lines)


def identifiers_of(result_set: Any) -> list:
    """The identifier of each row of one result set: the codes of its level
    and of the level's parents, outermost first, written one after another
    (the reference lists' form). Read from the set's geography columns,
    which the API names after the levels."""
    level = result_set.target.level
    order = (*level.requires, level.name)
    geography = {c.name: c.index for c in result_set.columns if c.role == "geography"}
    lacking = [name for name in order if name not in geography]
    if lacking:
        raise AssertionError(f"The {level.sumlev} set has no geography column {lacking}; it has {sorted(geography)}.")
    columns = [result_set.column(geography[name], 0, result_set.n_rows) for name in order]
    return ["".join(codes) for codes in zip(*columns)]


# --------------------------------------------------------------------------
# Running a case
# --------------------------------------------------------------------------

#: The work kinds that send a request to the data endpoint: the planned
#: requests, and a confirmation a run may add.
DATA_KINDS = ("data", "confirm")


def _request_key(request: Any) -> str:
    return json.dumps(request.to_json(), sort_keys=True)


def planned_data_requests(plan: Any) -> Counter:
    """The plan's data requests, each as its JSON text (no key: the
    transport adds it)."""
    return Counter(_request_key(w.request) for w in plan.work if w.kind == "data" and w.request is not None)


def sent_data_requests(result: Any) -> tuple:
    """What the run sent to the data endpoint, read from the result's own
    record of its work (``result.coverage.work``): the requests sent, each as
    its JSON text, and how many sends that took (each request once, and
    every resend)."""
    sent: Counter = Counter()
    sends = 0
    for record in result.coverage.work:
        if record.work.kind in DATA_KINDS and record.work.request is not None and record.attempts:
            if record.run not in (None, result.run_id):
                continue
            sent[_request_key(record.work.request)] += 1
            sends += len(record.attempts)
    return sent, sends


def describe_error(exc: BaseException) -> str:
    """What a failed run says, without a URL or a request's parameters:
    the error's type, its issue codes, and for an incomplete result the
    failures by stage, kind and status."""
    codes = Counter(getattr(issue, "code", "?") for issue in getattr(exc, "issues", ()))
    text = f"{type(exc).__name__}; issue codes {dict(sorted(codes.items()))}"
    result = getattr(exc, "result", None)
    if result is not None:
        kinds = Counter((f.stage, f.kind, f.status) for f in result.failures)
        text += f"; {len(result.failures)} failures by (stage, kind, status): {dict(sorted(kinds.items(), key=str))}"
    return text


def _call(case: Case, what: str, call: Any) -> Any:
    """``call()``; a cendat error (whose text may hold a request's URL)
    becomes an ``AssertionError`` that says only :func:`describe_error`."""
    try:
        return call()
    except Exception as exc:
        if hasattr(exc, "issues"):
            raise AssertionError(f"{case.name}: {what} raised {describe_error(exc)}") from None
        raise


def _whole_number_column(result: Any, frame: str) -> tuple:
    """The rows of the stacked frame and whether :data:`VARIABLE` is a
    whole-number column in it."""
    if frame == "pandas":
        import pandas

        df = result.to_pandas(concat=True)
        return len(df), bool(pandas.api.types.is_integer_dtype(df[VARIABLE].dtype))
    df = result.to_polars(concat=True)
    return df.height, bool(df.schema[VARIABLE].is_integer())


def check_run(helper: Any, case: Case, *, options: Optional[dict] = None,
              reference: Optional[dict] = None) -> dict:
    """Run ``case`` on ``helper`` (whose product and variable are set) and
    check it; raise ``AssertionError`` naming the first check that fails.
    ``options`` replaces the case's ``include_`` switches, and
    ``reference`` (``{sumlev: identifiers}``) its expected places. Returns
    the counts the checks read.

    1. The result is complete: ``get_data`` with ``strict="all"`` did not
       raise and ``result.failures`` is empty.
    2. Each level's set names exactly the places of its reference rows,
       each once.
    3. The plan made before the run says how many data requests it sends,
       and the run sent exactly those requests (read from the result's
       record of its work), no more and no fewer.
    4. The stacked frame has a row per identifier, and the variable is a
       whole-number column in it.
    """
    options = case.options if options is None else options
    settings = case.settings()
    _call(case, "set_geos", lambda: helper.set_geos(list(case.levels)))
    plan = _call(case, "plan", lambda: helper.plan(case.within, **options, **settings))
    planned = planned_data_requests(plan)
    planned_total = plan.summary(case.retries).data_requests
    if sum(planned.values()) != planned_total:
        raise AssertionError(f"{case.name}: the plan holds {sum(planned.values())} data requests, its summary says "
                             f"{planned_total}.")
    result = _call(case, "get_data", lambda: helper.get_data(case.within, strict="all", **options, **settings))

    # 1. Complete.
    if result.failures:
        kinds = Counter((f.stage, f.kind, f.status) for f in result.failures)
        raise AssertionError(f"{case.name}: {len(result.failures)} failures: {dict(kinds)}")
    if not result.complete:
        raise AssertionError(f"{case.name}: the result is not complete: {result.coverage.summary()}")

    # 2. The places.
    by_level = {s.target.level.sumlev: s for s in result.sets}
    if sorted(by_level) != sorted(case.levels) or len(result.sets) != len(case.levels):
        raise AssertionError(f"{case.name}: the result's sets are for {sorted(by_level)}, not {sorted(case.levels)}.")
    rows = 0
    places = {}
    for expected in case.expected:
        want = reference[expected.sumlev] if reference is not None else expected.identifiers()
        got = identifiers_of(by_level[expected.sumlev])
        message = place_difference(got, want, f"{case.name}, level {expected.sumlev}")
        if message:
            raise AssertionError(message)
        rows += len(got)
        places[expected.sumlev] = len(got)

    # 3. The plan was honest.
    sent, sends = sent_data_requests(result)
    if sent != planned:
        raise AssertionError(
            f"{case.name}: the plan named {planned_total} data requests and the run sent {sum(sent.values())} "
            f"({len(planned - sent)} planned and not sent, {len(sent - planned)} sent and not planned).")

    # 4. The table converts.
    n_frame, whole = _whole_number_column(result, case.frame)
    if n_frame != rows:
        raise AssertionError(f"{case.name}: the {case.frame} frame has {n_frame} rows for {rows} identifiers.")
    if not whole:
        raise AssertionError(f"{case.name}: {VARIABLE} is not a whole-number column in the {case.frame} frame.")
    return {"places": places, "data_requests": planned_total, "sent": sum(sent.values()),
            "resends": sends - sum(sent.values()), "frame_rows": n_frame}
