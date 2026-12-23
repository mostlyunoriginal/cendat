"""The production engine over the recorded real replies.

The recordings under ``tests/unit/fixtures/recorded`` were captured live from
the Census data API and TIGERweb (see ``tests/unit/replay.py`` for their
form). :class:`RecordedService` answers a request with the recording made for
it, exactly: the same URL path and the same query parameters, the key left
out (``replay.request_id`` is the identity, as for the recorder). It answers
with the recorded status, the recorded headers (a redirect's ``Location``
and the service's key-error header), a content type for the body, and the
recorded body.

A request that has no recording is never answered: it is kept in
:attr:`RecordedService.unrecorded` (the URL without the key) and the service
raises :class:`UnrecordedRequestError` naming it. :class:`Replay` builds the
production engine (:func:`cendat.engine.create_engine`, a fabricated key)
on the test kit's fake transport over this service, and its
:meth:`Replay.check` fails a test that asked for anything unrecorded, with
every such request listed.

:data:`SHAPES` are real query shapes, each a selection made through the
helper's public calls; :func:`select` makes one on a helper,
:func:`plan_lines` and :func:`plan_document` describe a plan in a form a
person reads in a diff, and :func:`seed_probe` is what the hash-seed test
runs in a fresh interpreter.

Nothing here reaches a network, and no reply is ever made up.
"""

from __future__ import annotations

import dataclasses
import json
import threading
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import replay

from cendat.contracts.transport import request_url
from cendat.engine import Credential, create_engine
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService
from cendat.testing.fake_api import HttpResponse
from cendat.testing.transport import FakeTransport

#: The folder of the recorded replies.
RECORDED_DIR = replay.RECORDED_DIR


class UnrecordedRequestError(AssertionError):
    """A request the recordings cannot answer. An ``AssertionError``, so
    that it reads as a test failure wherever it surfaces."""


class MissingFromCatalog(LookupError):
    """A product the recorded catalog (``data.json``) does not list: its
    recording was trimmed before the product was needed."""


def without_key(url: str) -> str:
    """``url`` with its ``key`` parameter removed (the text otherwise as
    sent)."""
    parts = urlsplit(url)
    kept = [(n, v) for n, v in parse_qsl(parts.query, keep_blank_values=True) if n != "key"]
    query = "&".join(f"{n}={v}" for n, v in kept)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _content_type(body) -> str:
    if isinstance(body, str):
        return "text/html;charset=utf-8" if body.lstrip().startswith("<") else "text/plain;charset=utf-8"
    return "application/json;charset=utf-8"


def _response(record: dict) -> HttpResponse:
    body = record["body"]
    data = body.encode("utf-8") if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = tuple((record.get("headers") or {}).items())
    if data and not any(name.lower() == "content-type" for name, _ in headers):
        headers = (("Content-Type", _content_type(body)),) + headers
    return HttpResponse(record["status"], headers, data)


def load_recordings(folder=RECORDED_DIR) -> dict:
    """Every recording in ``folder``, by request identity (the key left
    out): ``{identity: record}``."""
    out = {}
    for path in sorted(folder.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        out[replay.request_id(record["url"], record["params"])] = record
    return out


class RecordedService(MetadataService):
    """The services as recorded: every request is answered from its
    recording, or refused (see the module docstring). Counts and keeps every
    request (:meth:`count`, :meth:`requests`, from the test kit's service).
    Safe from any thread."""

    def __init__(self, folder=RECORDED_DIR) -> None:
        super().__init__()
        self._recorded = load_recordings(folder)
        self._refused_lock = threading.Lock()
        #: Every request that had no recording, as its URL without the key,
        #: in the order asked (repeats kept).
        self.unrecorded: list = []

    def __call__(self, request) -> HttpResponse:
        url = request.url
        parts = urlsplit(url)
        with self._lock:
            self._requests.append((parts.path, without_key(url)))
        record = self._recorded.get(replay.request_id(url))
        if record is None:
            shown = without_key(url)
            with self._refused_lock:
                self.unrecorded.append(shown)
            raise UnrecordedRequestError(f"No recorded reply for GET {shown}")
        return _response(record)

    def urls(self) -> tuple:
        """Every request so far, as its URL without the key, in order."""
        return tuple(url for _, url in self.requests())


def unrecorded_message(urls) -> str:
    listed = "\n".join(f"  GET {u}" for u in dict.fromkeys(urls))
    return f"Requests with no recording (record them live to cover this):\n{listed}"


class Replay:
    """The production engine over the recorded replies, and what it asked.

    ``engine()`` makes an engine (:func:`create_engine` on a fake transport
    over :class:`RecordedService`, a virtual clock, the test kit's
    fabricated key unless ``credential`` is given); every engine made is
    closed by :meth:`close`. :meth:`check` raises when any request had no
    recording."""

    def __init__(self, folder=RECORDED_DIR) -> None:
        self.clock = VirtualClock()
        self.service = RecordedService(folder)
        self.transport = FakeTransport(self.service, clock=self.clock)
        self.engines: list = []

    def engine(self, credential=None):
        if credential is None:
            credential = Credential(TEST_KEY)
        engine = create_engine(credential, transport=self.transport, clock=self.clock)
        self.engines.append(engine)
        return engine

    @property
    def unrecorded(self) -> tuple:
        return tuple(dict.fromkeys(self.service.unrecorded))

    def check(self) -> None:
        if self.service.unrecorded:
            raise UnrecordedRequestError(unrecorded_message(self.service.unrecorded))

    def data_urls(self) -> tuple:
        """The data and lookup requests sent (not metadata), as URLs
        without the key, in order."""
        return tuple(s.url for s in self.transport.sends() if s.kind in ("data", "lookup"))

    def close(self) -> None:
        self.transport.lift_all()
        for engine in self.engines:
            engine.close(5)


def recorded(replayed: "Replay", url: str) -> bool:
    """Whether the recordings answer ``url`` (the key, if any, left out)."""
    return replay.request_id(url) in replayed.service._recorded


def planned_urls(plan) -> tuple:
    """The URL (without the key) of every request ``plan`` sends, in the
    plan's order."""
    return tuple(request_url(w.request) for w in plan.work if w.request is not None)


def missing_for(replayed: "Replay", plan) -> tuple:
    """The planned requests the recordings cannot answer, as URLs without
    the key."""
    return tuple(u for u in dict.fromkeys(planned_urls(plan)) if not recorded(replayed, u))


# --------------------------------------------------------------------------
# Real query shapes
# --------------------------------------------------------------------------

ACS5 = r"/acs/acs5\)$"
PUMS = r"/acs/acs1/pums\)$"
DHC = r"/dec/dhc\)$"
DE = {"state": "10"}
RI = {"state": "44"}
POP = "B01001_001E"

#: The variables of the monthly basic Current Population Survey used here:
#: sex, employment status, and the final person weight.
CPS_VARIABLES = ["PESEX", "PEMLR", "PWSSWGT"]

#: Real query shapes: the years, how the product is chosen (``pattern``: a
#: pattern that lists it; ``dataset``: a dataset path, taken in each of the
#: years), the level (a summary level), the variables or a group, and the
#: keyword arguments of ``plan`` and ``get_data``. Each name says what it
#: asks for.
SHAPES = {
    "states_of_the_nation": dict(years=2023, pattern=ACS5, geos="040", variables=[POP], run=dict(within="us")),
    "counties_of_the_nation": dict(years=2023, pattern=ACS5, geos="050", variables=[POP], run=dict(within="us")),
    "counties_of_one_state": dict(years=2023, pattern=ACS5, geos="050", variables=[POP], run=dict(within=DE)),
    "counties_of_two_states": dict(years=2023, pattern=ACS5, geos="050", variables=[POP],
                                   run=dict(within={"state": ["10", "44"]})),
    "listed_counties_of_one_state": dict(years=2023, pattern=ACS5, geos="050", variables=[POP],
                                         run=dict(within={"state": "10", "county": ["001", "003"]})),
    "tracts_of_one_state": dict(years=2023, pattern=ACS5, geos="140", variables=[POP], run=dict(within=DE)),
    "tracts_of_one_county": dict(years=2023, pattern=ACS5, geos="140", variables=[POP],
                                 run=dict(within={"state": "10", "county": "003"})),
    "block_groups_of_one_state": dict(years=2023, pattern=ACS5, geos="150", variables=[POP], run=dict(within=DE)),
    "places_of_one_state": dict(years=2023, pattern=ACS5, geos="160", variables=[POP], run=dict(within=RI)),
    "county_subdivisions_of_one_state": dict(years=2023, pattern=ACS5, geos="060", variables=[POP],
                                             run=dict(within=RI)),
    "counties_of_one_state_in_two_years": dict(years=[2022, 2023], pattern=ACS5, geos="050", variables=[POP],
                                               run=dict(within=DE)),
    "a_group_for_the_counties_of_one_state": dict(years=2023, pattern=ACS5, geos="050", group="B19013",
                                                  run=dict(within=DE)),
    "counties_of_one_state_with_names_and_identifiers": dict(
        years=2023, pattern=ACS5, geos="050", variables=[POP],
        run=dict(within=DE, include_names=True, include_geoids=True)),
    "counties_with_names_identifiers_and_attributes": dict(
        years=2023, pattern=ACS5, geos="050", variables=[POP],
        run=dict(within=DE, include_names=True, include_geoids=True, include_attributes=True)),
    "decennial_counties_of_the_nation": dict(years=2020, pattern=DHC, geos="050", variables=["H9_001N"],
                                             run=dict(within="us")),
    # The level is given by its summary level and the state alone is the
    # scope: the public use microdata areas are the level, not a clause.
    "pums_areas_of_one_state": dict(years=2022, pattern=PUMS, geos="795", variables=["AGEP", "SEX", "PWGTP"],
                                    run=dict(within=DE)),
    "cps_basic_monthly_of_one_state_in_two_years": dict(years=[2023, 2024], dataset="cps/basic/mar", geos="040",
                                                        variables=CPS_VARIABLES, run=dict(within=DE)),
    "counties_of_one_state_with_boundaries": dict(years=2023, pattern=ACS5, geos="050", variables=[POP],
                                                  run=dict(within=DE, include_geometry=True)),
    "tracts_of_a_state_and_of_a_county_in_another": dict(years=2023, pattern=ACS5, geos="140", variables=[POP],
                                                         run=dict(within=[DE, {"state": "44", "county": "007"}])),
    "tracts_of_a_state_with_boundaries": dict(years=2023, pattern=ACS5, geos="140", variables=[POP],
                                              run=dict(within=DE, include_geometry=True)),
    "block_groups_of_two_states_with_boundaries": dict(years=2023, pattern=ACS5, geos="150", variables=[POP],
                                                       run=dict(within=[DE, RI], include_geometry=True)),
}


def select(helper, shape: dict):
    """Make ``shape``'s selection on ``helper`` through its public calls:
    list the products and set them from the listing (or set a dataset path
    in each of the years), set the level, then the variables or the group.
    Returns the helper."""
    helper.set_years(shape["years"])
    if "dataset" in shape:
        listed = {r.ref.dataset for r in helper.list_products().records}
        if shape["dataset"] not in listed:
            raise MissingFromCatalog(
                f"The recorded catalog does not list {shape['dataset']!r}: record "
                "https://api.census.gov/data.json again, trimmed to keep it.")
        helper.set_products(shape["dataset"])
    else:
        products = helper.list_products(years=shape["years"], patterns=shape["pattern"])
        assert len(products.records) >= 1, f"no product matched {shape['pattern']!r}"
        helper.set_products(products)
    helper.set_geos(shape["geos"])
    if "group" in shape:
        helper.set_groups([shape["group"]])
    else:
        helper.set_variables(shape["variables"])
    return helper


def _codes(codes) -> str:
    return codes if isinstance(codes, str) else ",".join(codes)


def request_line(request) -> str:
    """One request on one line: endpoint, product, then ``get``, ``for``
    and ``in`` as the API reads them."""
    doc = request.to_json()
    product = doc["product"]
    parts = [doc["endpoint"], "-" if product is None else f"{product['dataset']}@{product['vintage']}"]
    if doc["group"] is not None:
        parts.append(f"group={doc['group']}")
    if doc["get"]:
        parts.append("get=" + ",".join(doc["get"]))
    if doc["for"] is not None:
        parts.append(f"for={doc['for'][0]}:{_codes(doc['for'][1])}")
    if doc["in"]:
        parts.append("in=" + " ".join(f"{n}:{_codes(c)}" for n, c in doc["in"]))
    return " ".join(parts)


def _sort_key(request) -> tuple:
    doc = request.to_json()
    product = doc["product"] or {}
    return (doc["endpoint"], product.get("dataset", ""), product.get("vintage", 0), ",".join(doc["get"]),
            json.dumps(doc["for"]), json.dumps(doc["in"]))


def plan_lines(plan) -> list:
    """The requests ``plan`` sends, one line each, in a stable order
    (endpoint, product, get, for, in)."""
    requests = sorted((w.request for w in plan.work if w.request is not None), key=_sort_key)
    return [request_line(r) for r in requests]


def plan_document(name: str, shape: dict, plan) -> dict:
    """What a snapshot holds for one shape: the selection, the requests
    (one line each), each target's columns, the codes of the plan's
    warnings, and ``plan.summary()``'s counts."""
    summary = dataclasses.asdict(plan.summary())
    return {
        "shape": name,
        "selection": {k: v for k, v in shape.items() if k not in ("pattern", "dataset")}
        | {"products": sorted({str(t.product) for t in plan.query.targets})},
        "requests": plan_lines(plan),
        "columns": [list(c) for c in plan.columns],
        "warnings": sorted(w.code for w in plan.warnings),
        "summary": json.loads(json.dumps(summary)),
    }


def _one(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def snapshot_text(document: dict) -> str:
    """``document`` as JSON text laid out for a diff: one request, one
    target's columns, one count per line."""
    lines = ["{", f' "shape": {_one(document["shape"])},', f' "selection": {_one(document["selection"])},']
    for key in ("requests", "columns"):
        items = [f"  {_one(item)}" for item in document[key]]
        lines.append(f' "{key}": [' + ("\n" + ",\n".join(items) + "\n ]," if items else "],"))
    lines.append(f' "warnings": {_one(document["warnings"])},')
    summary = document["summary"]
    lines.append(' "summary": {')
    lines.append(",\n".join(f"  {_one(k)}: {_one(summary[k])}" for k in sorted(summary)))
    lines.append(" }")
    lines.append("}")
    text = "\n".join(lines) + "\n"
    assert json.loads(text) == json.loads(_one(document)), "the snapshot layout lost something"
    return text


# --------------------------------------------------------------------------
# What the hash-seed test runs in a fresh interpreter
# --------------------------------------------------------------------------

#: The shapes the hash-seed probe plans, and the one it also fetches (its
#: replies are recorded).
SEED_PLANNED = ("counties_of_two_states", "counties_with_names_identifiers_and_attributes",
                "tracts_of_a_state_and_of_a_county_in_another")
SEED_FETCHED = "tracts_of_one_county"


def seed_probe() -> str:
    """The plans of :data:`SEED_PLANNED` and :data:`SEED_FETCHED`, and the
    columns and rows (in the result's order) of a run of the last, as
    JSON text: what must not depend on ``PYTHONHASHSEED``."""
    from cendat.helper import CenDatHelper

    replayed = Replay()
    out: dict = {}
    try:
        for name in SEED_PLANNED + (SEED_FETCHED,):
            shape = SHAPES[name]
            helper = CenDatHelper(key=TEST_KEY, engine=replayed.engine(), reporter=None)
            select(helper, shape)
            plan = helper.plan(**shape["run"])
            out[name] = {"requests": [request_line(w.request) for w in plan.work if w.request is not None],
                         "columns": [list(c) for c in plan.columns], "digest": plan.digest()}
            if name == SEED_FETCHED:
                result = helper.get_data(**shape["run"])
                out[name]["result_columns"] = list(result.column_names)
                out[name]["rows"] = [list(s.page(0, s.n_rows).rows) for s in result.sets]
            helper.close()
        replayed.check()
    finally:
        replayed.close()
    return json.dumps(out, sort_keys=True)
