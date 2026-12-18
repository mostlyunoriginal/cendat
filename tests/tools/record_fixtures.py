"""Record live Census API and TIGERweb responses for the offline unit suite.

Run by hand from the repository root; the test suite never runs it::

    python tests/tools/record_fixtures.py              # record what is missing
    python tests/tools/record_fixtures.py --force      # re-record everything
    python tests/tools/record_fixtures.py --synthetic  # rewrite synthetic files

What it writes (see ``tests/unit/replay.py`` for the file format):

* ``tests/unit/fixtures/recorded/``: live responses. Metadata endpoints
  (``data.json``, ``geography.json``, ``groups.json``, ``variables.json``) and
  TIGERweb work without a key and are always recorded. Data and
  parent-discovery queries are refused without a key (the API answers 302 to
  ``missing_key.html``), so they are recorded only when ``CENSUS_API_KEY`` is
  set in the environment.
* ``tests/unit/fixtures/synthetic/``: hand-built stand-ins for those keyed
  queries, written by ``--synthetic``. Once a key is available, record the real
  responses and delete the synthetic files they replace.

Rules this script keeps:

* The API key is sent only on keyed requests, is never part of a stored URL or
  params dict, and every payload is checked for the key text before writing.
* Recording is cached: a request whose file already exists is not refetched
  (use ``--force`` to refetch). A full keyless recording makes about 20
  requests; with a key, about 30. Keyless clients get roughly 500 a day.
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

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
import replay  # noqa: E402  (tests/unit/replay.py)

API = "https://api.census.gov/data"
TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services"
TIMEOUT = 120
PAUSE = 0.5

ACS5_2022 = f"{API}/2022/acs/acs5"
ACS5_2023 = f"{API}/2023/acs/acs5"
PUMS_2022 = f"{API}/2022/acs/acs1/pums"
DHC_2020 = f"{API}/2020/dec/dhc"
PRODUCTS = [ACS5_2022, ACS5_2023, PUMS_2022, DHC_2020]

#: Reserved entries that every variables.json carries; always kept.
RESERVED_VARIABLES = {"for", "in", "ucgid", "GEO_ID", "NAME"}

#: Groups and variables kept per product when trimming.
KEEP_GROUPS = {
    ACS5_2022: {"B01001", "B19013"},
    ACS5_2023: {"B01001", "B19013"},
    PUMS_2022: set(),
    DHC_2020: {"H9"},
}
KEEP_VARIABLES = {
    PUMS_2022: {"AGEP", "SEX", "PWGTP", "ST", "PUMA", "PUMA20"},
}

#: Delaware counties as the API and TIGERweb know them (used by synthetic data).
DE_COUNTIES = [
    ("Kent County, Delaware", "001"),
    ("New Castle County, Delaware", "003"),
    ("Sussex County, Delaware", "005"),
]
RI_COUNTIES = [
    ("Bristol County, Rhode Island", "001"),
    ("Kent County, Rhode Island", "003"),
    ("Newport County, Rhode Island", "005"),
    ("Providence County, Rhode Island", "007"),
    ("Washington County, Rhode Island", "009"),
]
#: A handful of real New Castle County (10/003) tract codes.
DE_003_TRACTS = ["000200", "000300", "000400", "000500", "000601"]
#: Two real tract codes per Rhode Island county (the real lists are longer).
RI_TRACTS = {
    "001": ["030100", "030200"],
    "003": ["020101", "020102"],
    "005": ["040101", "040102"],
    "007": ["000101", "000102"],
    "009": ["041500", "050102"],
}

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


def _rows(header, rows):
    return [header] + [list(r) for r in rows]


def keyed_specs():
    """Data and parent-discovery queries the tests use: (url, params, body).

    ``body`` is the synthetic stand-in, in the shape the API returns (header
    row first, every value a string, geography columns last). With a key the
    recorder fetches the real response instead.
    """
    discover_de = _rows(["NAME", "state", "county"], [(n, "10", c) for n, c in DE_COUNTIES])
    discover_ri = _rows(["NAME", "state", "county"], [(n, "44", c) for n, c in RI_COUNTIES])
    de_county_pop = [("181851", "001"), ("575494", "003"), ("247527", "005")]
    # Tract discovery inside each Rhode Island county (block-group geometry case).
    ri_tract_discovery = [
        (
            ACS5_2023,
            {"get": "NAME", "for": "tract:*", "in": f"state:44 county:{county}"},
            _rows(
                ["NAME", "state", "county", "tract"],
                [
                    (f"Census Tract {int(t) / 100:g}; {name.replace(', ', '; ')}", "44", county, t)
                    for t in RI_TRACTS[county]
                ],
            ),
        )
        for name, county in RI_COUNTIES
    ]
    return ri_tract_discovery + [
        # Parent discovery: counties of Delaware and of Rhode Island.
        (ACS5_2023, {"get": "NAME", "for": "county:*", "in": "state:10"}, discover_de),
        (ACS5_2023, {"get": "NAME", "for": "county:*", "in": "state:44"}, discover_ri),
        # Population of Delaware counties, without and with GEO_ID.
        (
            ACS5_2023,
            {"get": "B01001_001E", "for": "county:*", "in": "state:10"},
            _rows(["B01001_001E", "state", "county"], [(p, "10", c) for p, c in de_county_pop]),
        ),
        (
            ACS5_2023,
            {"get": "GEO_ID,B01001_001E", "for": "county:*", "in": "state:10"},
            _rows(
                ["GEO_ID", "B01001_001E", "state", "county"],
                [(f"0500000US10{c}", p, "10", c) for p, c in de_county_pop],
            ),
        ),
        # Population of the tracts of New Castle County, Delaware.
        (
            ACS5_2023,
            {"get": "B01001_001E", "for": "tract:*", "in": "state:10 county:003"},
            _rows(
                ["B01001_001E", "state", "county", "tract"],
                [(str(1500 + 250 * i), "10", "003", t) for i, t in enumerate(DE_003_TRACTS)],
            ),
        ),
    ]


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------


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
            raise RuntimeError(f"Refusing to write {path.name}: it contains the API key.")
        path.write_text(text, encoding="utf-8")

    def fetch(self, url, params=None, *, with_key=False, allow_redirects=True):
        send = dict(params or {})
        if with_key:
            send["key"] = self.key
        self.live_requests += 1
        time.sleep(PAUSE)
        return requests.get(url, params=send, timeout=TIMEOUT, allow_redirects=allow_redirects)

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
        if response.history or (with_key and isinstance(body, str)):
            raise RuntimeError(
                f"{url} {params} did not return data (status {response.status_code}, "
                f"final URL host {requests.utils.urlparse(response.url).netloc}); "
                "check the key. Nothing written."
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
            response = self.fetch(url, params, allow_redirects=False)
            location = response.headers.get("Location")
            if response.status_code != 302 or not location:
                raise RuntimeError(f"Expected a 302 for a keyless data query, got {response.status_code}")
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


def write_synthetic():
    """(Re)write the hand-built fixtures under fixtures/synthetic/."""
    replay.SYNTHETIC_DIR.mkdir(parents=True, exist_ok=True)
    for url, params, body in keyed_specs():
        base, norm = replay.normalize(url, params)
        path = replay.SYNTHETIC_DIR / replay.fixture_filename(url, params)
        record = {
            "provenance": "synthetic",
            "note": "hand-built in the API's shape; replace by recording with CENSUS_API_KEY set",
            "url": base, "params": norm, "status": 200, "body": body,
        }
        path.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"synthetic {path.name}")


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="refetch cached recordings")
    parser.add_argument("--synthetic", action="store_true",
                        help="only rewrite the synthetic fixtures (no network)")
    args = parser.parse_args(argv)

    if args.synthetic:
        write_synthetic()
        return

    key, no_key_reason = census_key()
    rec = Recorder(force=args.force, key=key)
    for url, params, trim, note in keyless_specs():
        rec.record(url, params, trim, note)

    layers = rec.record(f"{TIGER}/TIGERweb/tigerWMS_ACS2023/MapServer?f=pjson")
    counties_layer = next(layer["id"] for layer in layers["layers"] if layer["name"] == "Counties")
    for url, params, trim, note in tiger_query_specs(counties_layer):
        rec.record(url, params, trim, note)

    rec.record_missing_key_redirect()

    if key:
        for url, params, _ in keyed_specs():
            rec.record(url, params, with_key=True)
    else:
        print(f"{no_key_reason}: data and discovery queries stay synthetic.")

    print(f"\nLive requests made: {rec.live_requests}")


if __name__ == "__main__":
    main()
