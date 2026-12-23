"""Record live Census API and TIGERweb responses for the offline unit suite.

Run by hand from the repository root; the test suite never runs it::

    python tests/tools/record_fixtures.py          # record what is missing
    python tests/tools/record_fixtures.py --force  # re-record everything
    python tests/tools/record_fixtures.py --dry-run          # list, send nothing
    python tests/tools/record_fixtures.py --plan-shape NAME  # one shape's plan

Keyed queries need ``CENSUS_API_KEY``; pass it without displaying it, e.g.
``uv run --env-file .env python tests/tools/record_fixtures.py``.

What it writes (see ``tests/unit/replay.py`` for the file format):

* ``tests/unit/fixtures/recorded/``: live responses. Metadata endpoints
  (``data.json``, ``geography.json``, ``groups.json``, ``variables.json``, and
  the own documents of the groups in ``GROUP_DOCUMENTS``) and
  TIGERweb work without a key and are always recorded. Data and
  parent-discovery queries are refused without a key (the API answers 302 to
  ``missing_key.html``), so they are recorded only when ``CENSUS_API_KEY`` is
  set in the environment. Every fixture is a real response.

Which data requests are recorded: a few fixed ones (``keyed_specs``), and
every data request the 1.0 engine plans for the real query shapes of the
unit tests (``tests/unit/helper/recorded.py``). Those are taken from the
engine's own planned requests, planned offline over the recordings already
present (a fabricated key; nothing is sent while planning), so each is
recorded exactly as 1.0 asks for it. The metadata is recorded first, so a
shape whose metadata is recorded in the same run is planned in that run.
A shape still missing metadata, or a planned request that is not a data
request, is listed, never fetched.

``--dry-run`` sends nothing and needs no key: it lists every request the
tool would fetch (URL without the key) and the file it would write, and
the shapes it cannot plan yet. ``--plan-shape NAME`` prints the requests
1.0 plans for one shape, the same way.

Rules this script keeps:

* The API key is sent only on keyed requests, is never part of a stored URL or
  params dict, and every payload is checked for the key text before writing.
* Redirects are never followed. Any 3xx answer is a failed request, reported
  with its target's scheme, host and path only (no query string). The one
  expected redirect, the keyless missing-key probe, is recorded as the 302
  itself.
* No error the recorder raises or prints carries the key: a transport failure
  is reported by exception type and the request's URL without its query
  string, and the original exception (whose message holds the keyed URL) is
  not chained.
* Recording is cached: a request whose file already exists is not refetched
  (use ``--force`` to refetch). The one exception is ``data.json``: when the
  cached copy lacks a product of ``PRODUCTS`` it is fetched again (and
  trimmed as before), since the trim decides which products the tests see. A full keyless recording makes about 22
  requests; the keyed queries add 10. Keyless clients get roughly 500 a day.
* Requests are sequential with a timeout and a short pause between them.
* Large payloads are trimmed to the products, groups and variables the tests
  need, keeping every kept entry byte-for-byte; TIGERweb polygons are
  simplified to keep the fixtures small.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

UNIT_DIR = Path(__file__).resolve().parents[1] / "unit"
SRC_DIR = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(UNIT_DIR))
import replay  # noqa: E402  (tests/unit/replay.py)

API = "https://api.census.gov/data"
TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services"
TIMEOUT = 120
PAUSE = 0.5

ACS5_2022 = f"{API}/2022/acs/acs5"
ACS5_2023 = f"{API}/2023/acs/acs5"
PUMS_2022 = f"{API}/2022/acs/acs1/pums"
DHC_2020 = f"{API}/2020/dec/dhc"
#: One monthly basic Current Population Survey product in two years.
CPS_MAR_2023 = f"{API}/2023/cps/basic/mar"
CPS_MAR_2024 = f"{API}/2024/cps/basic/mar"
PRODUCTS = [ACS5_2022, ACS5_2023, PUMS_2022, DHC_2020, CPS_MAR_2023, CPS_MAR_2024]

#: Reserved entries that every variables.json carries; always kept.
RESERVED_VARIABLES = {"for", "in", "ucgid", "GEO_ID", "NAME"}

#: Groups and variables kept per product when trimming.
KEEP_GROUPS = {
    ACS5_2022: {"B01001", "B19013"},
    ACS5_2023: {"B01001", "B19013"},
    PUMS_2022: set(),
    DHC_2020: {"H9"},
    CPS_MAR_2023: set(),
    CPS_MAR_2024: set(),
}
#: Sex, employment status and the final person weight of the CPS.
CPS_VARIABLES = {"PESEX", "PEMLR", "PWSSWGT"}
KEEP_VARIABLES = {
    PUMS_2022: {"AGEP", "SEX", "PWGTP", "ST", "PUMA", "PUMA20"},
    CPS_MAR_2023: CPS_VARIABLES,
    CPS_MAR_2024: CPS_VARIABLES,
}
#: Groups whose own documents (``groups/{NAME}.json``) are recorded: the
#: exact columns a ``group(NAME)`` request returns, with their types.
GROUP_DOCUMENTS = [(ACS5_2023, "B01001"), (DHC_2020, "P1"), (ACS5_2022, "B01001"), (ACS5_2023, "B19013"),
                   (DHC_2020, "H9")]

# --------------------------------------------------------------------------
# Trimming
# --------------------------------------------------------------------------


def trim_data_json(body):
    """Keep only the dataset entries of PRODUCTS, untouched."""
    kept = [
        d
        for d in body["dataset"]
        if any(dist.get("accessURL") in PRODUCTS for dist in d.get("distribution", []))
    ]
    return {**{k: v for k, v in body.items() if k != "dataset"}, "dataset": kept}


def trim_groups(product):
    def trim(body):
        keep = KEEP_GROUPS[product]
        return {"groups": [g for g in body["groups"] if g.get("name") in keep]}

    return trim


def trim_variables(product):
    def trim(body):
        groups = KEEP_GROUPS[product]
        names = KEEP_VARIABLES.get(product, set()) | RESERVED_VARIABLES
        kept = {
            name: entry
            for name, entry in body["variables"].items()
            if name in names or entry.get("group") in groups
        }
        return {"variables": kept}

    return trim


def trim_group_document(group):
    """Keep the group's own members and the reserved entries, untouched.

    A group's document lists only its own members (``NAME`` and ``GEO_ID``
    among them), so nothing is dropped when it was read as served; the rule
    is the one ``trim_variables`` follows, applied to one group."""

    def trim(body):
        kept = {
            name: entry
            for name, entry in body["variables"].items()
            if name in RESERVED_VARIABLES or entry.get("group") == group
        }
        return {"variables": kept}

    return trim


def _thin_ring(ring, step):
    """Keep every ``step``-th vertex of a ring, plus its closing vertex."""
    if len(ring) <= 8:
        return [[round(x, 5), round(y, 5)] for x, y in ring]
    thinned = ring[::step]
    if thinned[-1] != ring[-1]:
        thinned.append(ring[-1])
    return [[round(x, 5), round(y, 5)] for x, y in thinned]


def simplify_geojson(body):
    """Thin polygon vertices so a few counties fit in a small fixture.

    The FeatureCollection structure and properties are kept as returned.
    """
    for feature in body.get("features", []):
        geom = feature.get("geometry") or {}
        if geom.get("type") == "Polygon":
            geom["coordinates"] = [_thin_ring(r, 50) for r in geom["coordinates"]]
        elif geom.get("type") == "MultiPolygon":
            geom["coordinates"] = [
                [_thin_ring(r, 50) for r in poly] for poly in geom["coordinates"]
            ]
    return body


def trim_html(body):
    """Keep the start of an HTML page, enough to recognise it."""
    return body[:300]


# --------------------------------------------------------------------------
# What to record
# --------------------------------------------------------------------------


def keyless_specs():
    """Requests that work without a key: (url, params, trim, note)."""
    specs = [(f"{API}.json", None, trim_data_json, "trimmed to the test products")]
    for product in PRODUCTS:
        specs.append((f"{product}/geography.json", None, None, None))
        specs.append(
            (f"{product}/groups.json", None, trim_groups(product), "trimmed")
        )
        specs.append(
            (f"{product}/variables.json", None, trim_variables(product), "trimmed")
        )
    for product, group in GROUP_DOCUMENTS:
        specs.append(
            (f"{product}/groups/{group}.json", None, trim_group_document(group),
             "the group's own members and the reserved entries, each kept byte for byte")
        )
    specs.append((f"{TIGER}/TIGERweb?f=pjson", None, None, None))
    for server in ("tigerWMS_ACS2023", "tigerWMS_Census2020"):
        specs.append((f"{TIGER}/TIGERweb/{server}/MapServer?f=pjson", None, None, None))
    return specs


def tiger_query_specs(counties_layer_id):
    """The count and feature queries cendat sends for Delaware counties
    (ACS 2023, ``within={"state": "10"}``, default timeout 30)."""
    url = f"{TIGER}/TIGERweb/tigerWMS_ACS2023/MapServer/{counties_layer_id}/query"
    common = {
        "where": "STATE IN ('10')",
        "outFields": "GEOID,NAME",
        "outSR": "4326",
        "f": "geojson",
        "timeout": "30",
    }
    count = {**common, "returnGeometry": "false", "returnCountOnly": "true"}
    features = {
        **common,
        "returnGeometry": "true",
        "returnCountOnly": "false",
        "resultOffset": "0",
        "resultRecordCount": "1000",
    }
    return [
        (url, count, None, None),
        (url, features, simplify_geojson, "polygons thinned to every 50th vertex"),
    ]


#: The data query used to capture the missing-key redirect (F18).
MISSING_KEY_PROBE = (ACS5_2023, {"get": "B01001_001E", "for": "state:44"})


#: Rhode Island county FIPS codes; tract discovery runs once per county
#: (the block-group geometry case discovers tracts county by county).
RI_COUNTY_CODES = ["001", "003", "005", "007", "009"]


def keyed_specs():
    """Data and parent-discovery queries the tests use: (url, params).

    The API refuses these without a key, so they are recorded only when
    ``CENSUS_API_KEY`` is set. Responses are stored whole: the largest (every
    tract of Providence County with its name) is a few tens of kilobytes.
    """
    ri_tract_discovery = [
        (ACS5_2023, {"get": "NAME", "for": "tract:*", "in": f"state:44 county:{county}"})
        for county in RI_COUNTY_CODES
    ]
    return ri_tract_discovery + [
        # Parent discovery: counties of Delaware and of Rhode Island.
        (ACS5_2023, {"get": "NAME", "for": "county:*", "in": "state:10"}),
        (ACS5_2023, {"get": "NAME", "for": "county:*", "in": "state:44"}),
        # Population of Delaware counties, without and with GEO_ID.
        (ACS5_2023, {"get": "B01001_001E", "for": "county:*", "in": "state:10"}),
        (ACS5_2023, {"get": "GEO_ID,B01001_001E", "for": "county:*", "in": "state:10"}),
        # Population of the tracts of New Castle County, Delaware.
        (ACS5_2023, {"get": "B01001_001E", "for": "tract:*", "in": "state:10 county:003"}),
    ]


def plan_shapes(names=None, folder=None):
    """Plan the real query shapes of the unit tests with the 1.0 engine,
    offline, over the recordings in ``folder`` (``replay.RECORDED_DIR`` when
    None). Nothing is sent: the engine's transport answers from the
    recordings, with a fabricated key.

    Returns ``(planned, blocked)``: ``planned`` maps each shape's name to the
    URLs (without the key) of the requests its plan sends; ``blocked`` maps
    a shape that cannot be planned yet to why (the metadata requests it
    lacks, or the product the recorded catalog does not list)."""
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    from cendat.helper import CenDatHelper
    from cendat.testing import TEST_KEY
    from helper.recorded import SHAPES, MissingFromCatalog, Replay, planned_urls, select

    folder = replay.RECORDED_DIR if folder is None else folder
    planned, blocked = {}, {}
    for name in names or SHAPES:
        if name not in SHAPES:
            raise RecorderError(f"No shape is called {name!r}; the shapes are: {', '.join(SHAPES)}")
        replayed = Replay(folder)
        try:
            helper = CenDatHelper(key=TEST_KEY, engine=replayed.engine(), reporter=None)
            select(helper, SHAPES[name])
            planned[name] = planned_urls(helper.plan(**SHAPES[name]["run"]))
        except MissingFromCatalog as missing:
            blocked[name] = str(missing)
        except Exception:
            if not replayed.unrecorded:
                raise
            blocked[name] = "needs " + ", ".join(replayed.unrecorded)
        finally:
            replayed.close()
    return planned, blocked


def planned_specs(folder=None):
    """The data requests 1.0 plans for the shapes that can be planned now:
    ``(specs, blocked)``, each spec ``(url, params)`` with ``params`` as the
    engine wrote them (``get`` in its order, ``for`` and ``in`` as written),
    each request once. A planned request that is not a data request of the
    data API is refused: only data requests are recorded this way."""
    planned, blocked = plan_shapes(folder=folder)
    specs, seen = [], set()
    for name in sorted(planned):
        for full in planned[name]:
            base, params = replay.normalize(full)
            if not base.startswith(f"{API}/") or not params.get("for") or "key" in params:
                raise RecorderError(f"Shape {name!r} plans {_without_query(full)}, which is not a data request.")
            identity = replay.request_id(base, params)
            if identity not in seen:
                seen.add(identity)
                specs.append((base, params))
    return specs, blocked


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------


class RecorderError(RuntimeError):
    """A request or write the recorder refuses; its message never holds the key."""


def _without_query(url, key=None):
    """Return ``scheme://host[:port]/path`` of ``url``: no userinfo, query or
    fragment, and ``key`` (if given) replaced, so the result is safe to show."""
    try:
        parts = urlsplit(str(url))
        host = parts.hostname or ""
        if parts.port is not None:
            host = f"{host}:{parts.port}"
        shown = f"{parts.scheme}://{host}{parts.path}" if parts.scheme else parts.path
    except ValueError:
        shown = "<unparseable URL>"
    if key:
        shown = shown.replace(key, "[REDACTED]")
    return shown


class Recorder:
    def __init__(self, force, key):
        self.force = force
        self.key = key
        self.live_requests = 0
        replay.RECORDED_DIR.mkdir(parents=True, exist_ok=True)

    def _path(self, url, params):
        return replay.RECORDED_DIR / replay.fixture_filename(url, params)

    def _write(self, path, record):
        text = json.dumps(record, indent=1, sort_keys=True) + "\n"
        if self.key and self.key in text:
            raise RecorderError(f"Refusing to write {path.name}: it contains the API key.")
        path.write_text(text, encoding="utf-8")

    def fetch(self, url, params=None, *, with_key=False, expect_redirect=False):
        """Send one GET without following redirects; return the response.

        A 3xx answer raises ``RecorderError`` unless ``expect_redirect`` (only
        the keyless missing-key probe sets it). A transport failure raises
        ``RecorderError`` naming the exception type and the URL without its
        query string; the original exception is not chained, because its
        message carries the full, keyed URL.
        """
        send = dict(params or {})
        if with_key:
            send["key"] = self.key
        self.live_requests += 1
        time.sleep(PAUSE)
        shown = _without_query(url, self.key)
        failure = None
        try:
            response = requests.get(url, params=send, timeout=TIMEOUT, allow_redirects=False)
        except Exception as exc:  # noqa: BLE001  (any transport failure; never chained)
            failure = type(exc).__name__
        if failure is not None:
            # Raised outside the except block, so there is no __context__ either.
            raise RecorderError(f"GET {shown} failed ({failure}). Nothing written.")
        if 300 <= response.status_code < 400 and not expect_redirect:
            location = response.headers.get("Location")
            target = _without_query(location, self.key) if location else "no Location header"
            raise RecorderError(
                f"GET {shown} answered {response.status_code}, a redirect to {target}; "
                "redirects are not followed. Check the key. Nothing written."
            )
        return response

    def record(self, url, params=None, trim=None, note=None, *, with_key=False):
        """Fetch one request (unless cached) and store it; return the body."""
        path = self._path(url, params)
        if path.exists() and not self.force:
            print(f"cached    {path.name}")
            return json.loads(path.read_text(encoding="utf-8"))["body"]
        response = self.fetch(url, params, with_key=with_key)
        try:
            body = response.json()
        except ValueError:
            body = response.text
        if with_key and isinstance(body, str):
            raise RecorderError(
                f"{_without_query(url, self.key)} {params} did not return data "
                f"(status {response.status_code}); check the key. Nothing written."
            )
        if trim is not None:
            body = trim(body)
        base, norm = replay.normalize(url, params)
        record = {"provenance": "recorded", "url": base, "params": norm,
                  "status": response.status_code, "body": body}
        if note:
            record["note"] = note
        self._write(path, record)
        print(f"recorded  {path.name} ({path.stat().st_size:,} bytes)")
        return body

    def record_missing_key_redirect(self):
        """Capture the keyless 302 hop and the page it points to (F18)."""
        url, params = MISSING_KEY_PROBE
        path = self._path(url, params)
        if path.exists() and not self.force:
            print(f"cached    {path.name}")
            location = json.loads(path.read_text())["headers"]["Location"]
        else:
            response = self.fetch(url, params, expect_redirect=True)
            location = response.headers.get("Location")
            if response.status_code != 302 or not location:
                raise RecorderError(
                    f"Expected a 302 for a keyless data query, got {response.status_code}"
                )
            headers = {"Location": location}
            if "x-datawebapi-keyerror" in response.headers:
                headers["x-datawebapi-keyerror"] = response.headers["x-datawebapi-keyerror"]
            base, norm = replay.normalize(url, params)
            self._write(path, {
                "provenance": "recorded", "url": base, "params": norm,
                "status": response.status_code, "headers": headers,
                "body": trim_html(response.text),
                "note": "keyless data query; the API redirects to missing_key.html (F18)",
            })
            print(f"recorded  {path.name}")
        self.record(location, None, trim_html, "trimmed to the first 300 characters")


def census_key():
    """Return ``(key, None)``, or ``(None, reason)`` when there is no usable key.

    A missing or empty ``CENSUS_API_KEY`` is no key, and so is the placeholder
    shipped in ``.env`` (any value starting with ``REPLACE``, any case). The
    value itself is never included in the reason.
    """
    key = (os.environ.get("CENSUS_API_KEY") or "").strip()
    if not key:
        return None, "CENSUS_API_KEY not set"
    if key.upper().startswith("REPLACE"):
        return None, "CENSUS_API_KEY holds the placeholder value, not a real key"
    return key, None


def catalog_is_stale(folder=None):
    """Whether the recorded ``data.json`` lacks a product of ``PRODUCTS``."""
    folder = replay.RECORDED_DIR if folder is None else folder
    path = folder / replay.fixture_filename(f"{API}.json")
    if not path.exists():
        return False
    body = json.loads(path.read_text(encoding="utf-8"))["body"]
    listed = {dist.get("accessURL") for d in body.get("dataset", []) for dist in d.get("distribution", [])}
    return not set(PRODUCTS) <= listed


def _shown_with_query(url, params=None):
    """The request as text, without any key: base URL and its parameters."""
    base, norm = replay.normalize(url, params)
    return base + ("?" + "&".join(f"{k}={v}" for k, v in norm.items()) if norm else "")


def dry_run(out=print):
    """List what a recording run would fetch, sending nothing: each request
    without the key, the file it would write, and whether that file exists
    already. Data requests are listed whether or not a key is set."""
    stale = catalog_is_stale()
    lines = []

    def line(url, params, keyed):
        path = replay.RECORDED_DIR / replay.fixture_filename(url, params)
        state = "cached" if path.exists() else "fetch "
        if stale and url == f"{API}.json":
            state = "fetch "  # refetched: it lacks a product of PRODUCTS
        lines.append((state, "keyed  " if keyed else "keyless", _shown_with_query(url, params), path.name))

    for url, params, _trim, _note in keyless_specs():
        line(url, params, False)
    lines.append(("info  ", "keyless", "TIGERweb county count and features: the layer id is read from the "
                  "recorded MapServer document", ""))
    line(*MISSING_KEY_PROBE, False)
    for url, params in keyed_specs():
        line(url, params, True)
    specs, blocked = planned_specs()
    for url, params in specs:
        line(url, params, True)
    shown_before = set()
    for state, kind, shown, name in lines:
        if name and name in shown_before:
            continue  # a planned request that is also a fixed one
        shown_before.add(name)
        out(f"{state} {kind} {shown}" + (f"  ->  {name}" if name else ""))
    for name, why in sorted(blocked.items()):
        out(f"later  shape {name}: {why}; its data requests are planned once that is recorded")
    fetches = len({name for state, _, _, name in lines if state == "fetch "})
    out(f"\n{fetches} request(s) would be sent; {len(blocked)} shape(s) wait for metadata.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="refetch cached recordings")
    parser.add_argument("--dry-run", action="store_true", help="list what would be fetched; send nothing")
    parser.add_argument("--plan-shape", metavar="NAME", action="append",
                        help="print the requests 1.0 plans for a shape (repeatable); send nothing")
    args = parser.parse_args(argv)

    if args.plan_shape:
        planned, blocked = plan_shapes(args.plan_shape)
        for name in args.plan_shape:
            if name in planned:
                for url in planned[name]:
                    print(f"{name}: {_shown_with_query(url)}")
            else:
                print(f"{name}: cannot be planned yet: {blocked[name]}")
        return
    if args.dry_run:
        dry_run()
        return

    key, no_key_reason = census_key()
    rec = Recorder(force=args.force, key=key)
    stale = catalog_is_stale()
    for url, params, trim, note in keyless_specs():
        if stale and url == f"{API}.json" and not args.force:
            rec.force = True
            try:
                rec.record(url, params, trim, note)
            finally:
                rec.force = False
            continue
        rec.record(url, params, trim, note)

    layers = rec.record(f"{TIGER}/TIGERweb/tigerWMS_ACS2023/MapServer?f=pjson")
    counties_layer = next(layer["id"] for layer in layers["layers"] if layer["name"] == "Counties")
    for url, params, trim, note in tiger_query_specs(counties_layer):
        rec.record(url, params, trim, note)

    rec.record_missing_key_redirect()

    if key:
        for url, params in keyed_specs():
            rec.record(url, params, with_key=True)
        # Planned from the recordings as they are now, the metadata above
        # included.
        specs, blocked = planned_specs()
        for url, params in specs:
            rec.record(url, params, with_key=True)
        for name, why in sorted(blocked.items()):
            print(f"not planned: shape {name} ({why})")
    else:
        print(f"{no_key_reason}: data and discovery queries not recorded.")

    print(f"\nLive requests made: {rec.live_requests}")


if __name__ == "__main__":
    main()
