"""A fake of the Census Bureau's boundary service (TIGERweb) that behaves as
the real one was measured to behave on 2026-12-22, for tests of
:class:`cendat.engine.boundaries.BoundaryService`. **Not a stable API.**

:class:`FakeTigerWeb` answers an HTTP request from its URL alone
(``fake(HttpRequest(url=...))`` gives an :class:`HttpResponse`), so it can
stand behind the real transport (``cendat.testing.http.http_transport(fake)``)
or behind :class:`TigerWebTransport`, a transport over it with no HTTP
library at all. Its folders, services and layers are given by a
description document (:meth:`FakeTigerWeb.from_descriptions`, the shape of
the recorded descriptions the tests hold) or built in code; features are
put on layers by name (:meth:`FakeTigerWeb.put`).

What it does, as measured:

=====================================  ==================================================
the root and its folders               ``/arcgis/rest/services`` lists the folders;
                                       ``/{folder}`` its services as ``folder/name``
a service's layers                     ``/{folder}/{service}/MapServer``: each layer with
                                       its id, name, parent and sub-layers; the numbers
                                       are the service's own and differ by vintage; every
                                       level has a copy inside a group named ``Labels``
                                       (whose copies have only ``OBJECTID`` and
                                       ``BASENAME``)
the filters that answer wrongly        on every service but ``tigerWMS_Census2020``, a
                                       list of two or more ``COUNTY`` codes answers the
                                       features of the first county of the list only;
                                       everywhere, any condition on ``TRACT`` answers no
                                       feature: HTTP 200, well formed, no sign
the reliable filters                   ``GEOID =``, ``IN``, ``LIKE 'p%'``; ``STATE =``,
                                       ``IN``; a single ``COUNTY =``; an ``OR`` of such
                                       terms in parentheses; ``1=1``
an unpadded code                       matches nothing: zero features, no error
paging                                 ``resultOffset``/``resultRecordCount``, at most
                                       ``max_records`` (100,000) a reply whatever is asked;
                                       ``exceededTransferLimit: true`` at the top and in
                                       ``properties`` while more remain, **absent** (not
                                       false) on the last page; ordered by ``OBJECTID``
                                       unless ``orderByFields`` names ``GEOID``
the size refusal                       a reply over ``refusal_bytes`` (33,643,456 was
                                       accepted when measured) is replaced by the
                                       188-byte HTML page "Request Rejected", HTTP 200
no compression                         no ``Content-Encoding``, whatever is accepted
simplification                         ``maxAllowableOffset``: a recorded simplification
                                       of the layer at that step when one was put
                                       (:meth:`FakeTigerWeb.put` with ``step``), else each
                                       ring thinned and its coordinates rounded (5
                                       decimals at 0.0001, 4 at 0.0005 and 0.002)
errors                                 HTTP 200 with ``{"error": {...}}`` for a bad
                                       ``where``, an unknown field, an unknown service or
                                       folder; an unknown layer with ``f=geojson`` is
                                       HTTP 404 with an HTML page
a URL of 32,768 characters or more     the connection is closed with no reply
                                       (:class:`TigerWebTransport` only)
=====================================  ==================================================

Water-only areas are absent from cartographic layers and island areas from
the 20M layers because the features put there lack them
(:func:`cartographic_of` builds such a layer from legal features).

:meth:`FakeTigerWeb.withhold` drops features from the next replies that
would hold them (a short answer, no sign), and :meth:`FakeTigerWeb.vary`
gives a feature a second, different shape in the next reply that holds it.
"""

from __future__ import annotations

import json
import math
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlsplit

from cendat.contracts.transport import UNTHROTTLED, cancelled_in_flight_reply, cancelled_reply, divisible, request_url
from cendat.engine.replies import decode_reply

from .fake_api import HttpRequest, HttpResponse

__all__ = [
    "FakeLayer",
    "FakeService",
    "FakeTigerWeb",
    "MAX_RECORDS",
    "REFUSAL_BYTES",
    "REJECTED_PAGE",
    "TigerWebSent",
    "TigerWebTransport",
    "URL_LIMIT",
    "cartographic_of",
    "square",
]

#: The largest reply the service was seen to send (bytes); one above it is
#: refused.
REFUSAL_BYTES = 33_643_456
#: A GET URL this long or longer gets no reply: the connection is closed.
URL_LIMIT = 32_768
#: The most features one reply holds, whatever is asked for.
MAX_RECORDS = 100_000
#: The page sent in place of a reply too large: HTTP 200, 188 bytes.
REJECTED_PAGE = (b"<html><head><title>Request Rejected</title></head><body>The requested URL was rejected. Please consult "
                 b"with your administrator.<br><br>Your support ID is: 4031867211239847601</body></html>")
#: The HTML page of an unknown layer asked for with ``f=geojson``.
NOT_FOUND_PAGE = (b"<html lang=\"en\"><head><title>Error: Layer not found</title></head><body><h2>Error: Layer not found"
                  b"</h2><div>Error: Layer not found<br/>Code: 404<br/></div></body></html>")
#: The fields of every data layer (besides those its features hold).
FIELDS = ("OBJECTID", "GEOID", "STATE", "NAME", "BASENAME", "AREALAND", "AREAWATER", "MTFCC", "OID", "CENTLAT", "CENTLON")
#: The digits a coordinate keeps once the service simplifies by a step.
ROUNDING = {"0.0001": 5, "0.0005": 4, "0.002": 4}

_ROOT = "/arcgis/rest/services"
_JSON = (("Content-Type", "application/json;charset=UTF-8"),)
_GEOJSON = (("Content-Type", "application/geo+json;charset=UTF-8"),)
_HTML = (("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-cache"), ("Connection", "close"))


def _error(code: int, message: str) -> HttpResponse:
    body = json.dumps({"error": {"code": code, "message": message, "details": []}}).encode()
    return HttpResponse(status=200, headers=_JSON, body=body)


def _bad_where() -> HttpResponse:
    return _error(400, "Unable to complete operation.")


def _bad_field() -> HttpResponse:
    return _error(400, "Failed to execute query.")


# --------------------------------------------------------------------------
# Layers, services and their features
# --------------------------------------------------------------------------


def square(geoid: str, x: float, y: float, size: float = 0.01, **properties: Any) -> dict:
    """A feature whose shape is a square of ``size`` degrees with its
    south-west corner at ``(x, y)``, outer ring counter-clockwise, with
    ``GEOID`` and the ``properties`` given."""
    ring = [[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]]
    return {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {"GEOID": geoid, **properties}}


def cartographic_of(features: list, *, absent: Any = ()) -> list:
    """The features of a cartographic layer made from legal ones: copies,
    without the areas of water only (``AREALAND`` 0 and ``AREAWATER``
    above 0), which cartographic layers do not have, and without the
    identifiers in ``absent`` (the island areas a 20M layer lacks)."""
    out = []
    absent = set(absent)
    for f in features:
        p = f["properties"]
        if p.get("AREALAND") == 0 and (p.get("AREAWATER") or 0) > 0:
            continue
        if p.get("GEOID") in absent:
            continue
        out.append(json.loads(json.dumps(f)))
    return out


@dataclass
class FakeLayer:
    """One layer of a service: its number, name, parent (-1 at the top) and
    sub-layers (a group has them). A data layer holds features
    (``features``: GeoJSON features, each with ``properties`` holding
    ``OBJECTID``), and recorded simplifications by step (``steps``). A copy
    in a ``Labels`` group names its data layer (``copy_of``) and shows
    only ``OBJECTID`` and ``BASENAME``."""

    id: int
    name: str
    parent: int = -1
    sub_layers: Optional[list] = None
    features: list = field(default_factory=list)
    steps: dict = field(default_factory=dict)
    copy_of: Optional[int] = None

    @property
    def group(self) -> bool:
        return bool(self.sub_layers)


@dataclass
class FakeService:
    """One map service: its layers in the order its description lists
    them, and whether a list of counties is answered right (the measured
    exception, ``tigerWMS_Census2020``)."""

    folder: str
    name: str
    layers: list = field(default_factory=list)
    county_lists_reliable: bool = False

    def layer(self, number: int) -> Optional[FakeLayer]:
        for layer in self.layers:
            if layer.id == number:
                return layer
        return None

    def in_labels(self, layer: FakeLayer) -> bool:
        seen = set()
        parent = layer.parent
        while parent != -1 and parent not in seen:
            seen.add(parent)
            above = self.layer(parent)
            if above is None:
                return False
            if above.name == "Labels":
                return True
            parent = above.parent
        return False

    def data_layer(self, name: str) -> FakeLayer:
        """The data layer named ``name`` (outside the ``Labels`` group)."""
        for layer in self.layers:
            if layer.name == name and not layer.group and not self.in_labels(layer):
                return layer
        raise KeyError(f"{self.folder}/{self.name} has no data layer {name!r}")


# --------------------------------------------------------------------------
# The filter
# --------------------------------------------------------------------------

_TERM_EQ = re.compile(r"^(\w+)\s*=\s*'([^']*)'$")
_TERM_IN = re.compile(r"^(\w+)\s+IN\s*\((.*)\)$", re.IGNORECASE | re.DOTALL)
_TERM_LIKE = re.compile(r"^(\w+)\s+LIKE\s+'([^'%]*)%'$", re.IGNORECASE)
_VALUE = re.compile(r"\s*'([^']*)'\s*")
_AND = re.compile(r"\s+AND\s+", re.IGNORECASE)
_OR = re.compile(r"\s+OR\s+", re.IGNORECASE)


class _Bad(Exception):
    def __init__(self, response: HttpResponse) -> None:
        super().__init__("bad request")
        self.response = response


def _values(text: str) -> list:
    out = []
    for part in text.split(","):
        m = _VALUE.fullmatch(part)
        if m is None:
            raise _Bad(_bad_where())
        out.append(m.group(1))
    if not out:
        raise _Bad(_bad_where())
    return out


def _term(text: str, fields: set, reliable_counties: bool) -> Callable[[dict], bool]:
    """One term of a filter as a test of a feature's properties, answering
    wrongly where the service was measured to."""
    text = text.strip()
    if text.startswith("(") and text.endswith(")"):
        terms = [_term(t, fields, reliable_counties) for t in _OR.split(text[1:-1])]
        return lambda p: any(t(p) for t in terms)
    m = _TERM_EQ.match(text)
    if m is not None:
        name, value = m.group(1), m.group(2)
        values = [value]
        op = "eq"
    else:
        m = _TERM_IN.match(text)
        if m is not None:
            name, values, op = m.group(1), _values(m.group(2)), "in"
        else:
            m = _TERM_LIKE.match(text)
            if m is None:
                raise _Bad(_bad_where())
            name, values, op = m.group(1), [m.group(2)], "like"
    if name not in fields:
        raise _Bad(_bad_field())
    if name == "TRACT":
        return lambda p: False  # any condition on TRACT: no feature, no sign
    if name == "COUNTY" and op == "in" and len(values) > 1 and not reliable_counties:
        values = values[:1]  # a list of counties: the first county's features only
    if op == "like":
        prefix = values[0]
        return lambda p: isinstance(p.get(name), str) and p[name].startswith(prefix)
    wanted = set(values)
    return lambda p: p.get(name) in wanted


def _filter(where: str, fields: set, reliable_counties: bool) -> Callable[[dict], bool]:
    where = where.strip()
    if where == "1=1":
        return lambda p: True
    terms = [_term(t, fields, reliable_counties) for t in _AND.split(where)]
    return lambda p: all(t(p) for t in terms)


# --------------------------------------------------------------------------
# Simplification
# --------------------------------------------------------------------------


def _thin(ring: list, tolerance: float, digits: int) -> list:
    """A ring thinned (a vertex kept when it is at least ``tolerance`` from
    the last one kept) and rounded; a ring that would keep fewer than four
    positions keeps its first, two others and its last."""
    kept = [ring[0]]
    for point in ring[1:-1]:
        if math.dist(point[:2], kept[-1][:2]) >= tolerance:
            kept.append(point)
    kept.append(ring[-1])
    if len(kept) < 4:
        middle = ring[1:-1]
        step = max(1, len(middle) // 3)
        kept = [ring[0]] + middle[::step][:2] + [ring[-1]]
    return [[round(c, digits) for c in point[:2]] for point in kept]


def _simplified(geometry: dict, step: str) -> dict:
    tolerance = float(step)
    digits = ROUNDING.get(step, max(0, -int(math.floor(math.log10(tolerance))) if tolerance < 1 else 0))
    if geometry["type"] == "Polygon":
        return {"type": "Polygon", "coordinates": [_thin(r, tolerance, digits) for r in geometry["coordinates"]]}
    return {"type": "MultiPolygon",
            "coordinates": [[_thin(r, tolerance, digits) for r in polygon] for polygon in geometry["coordinates"]]}


# --------------------------------------------------------------------------
# The service
# --------------------------------------------------------------------------


class FakeTigerWeb:
    """The fake boundary service (see the module docstring).

    ``refusal_bytes``: a reply longer than this is refused;
    ``max_records``: the most features in one reply; ``url_limit``: the
    shortest URL that gets no reply; ``flag_places``: where
    ``exceededTransferLimit`` is written on a page with more to come
    (``"top"``, ``"properties"``, or both, as measured). Every request it
    answers is in :attr:`requests` (its URL), and every one it refused as
    too large in :attr:`refused`."""

    def __init__(self, *, refusal_bytes: int = REFUSAL_BYTES, max_records: int = MAX_RECORDS, url_limit: int = URL_LIMIT,
                 flag_places: tuple = ("top", "properties")) -> None:
        self.refusal_bytes = refusal_bytes
        self.max_records = max_records
        self.url_limit = url_limit
        self.flag_places = tuple(flag_places)
        self.folders: dict = {}
        self.extra_folders: list = []
        self.requests: list = []
        self.refused: list = []
        self._withheld: dict = {}
        self._varied: dict = {}
        self._lock = threading.Lock()

    # -- building it ---------------------------------------------------------

    @classmethod
    def from_descriptions(cls, document: dict, **options: Any) -> "FakeTigerWeb":
        """A fake whose folders, services and layers are those of
        ``document``: ``{"root": [folder, ...], "folders": {folder: [service,
        ...]}, "services": {"folder/service": [[id, name, parent,
        sub_layers], ...]}}``. A service listed in a folder without a
        description has no layers. Data layers start without features; a
        layer inside a ``Labels`` group is a copy of the data layer of the
        same name."""
        fake = cls(**options)
        listed = set()
        for folder, services in document["folders"].items():
            for service in services:
                listed.add((folder, service))
                fake.service(folder, service)
        for name, layers in document["services"].items():
            folder, service = name.split("/", 1)
            svc = fake.service(folder, service)
            svc.layers = [FakeLayer(id=lid, name=lname, parent=parent, sub_layers=subs) for lid, lname, parent, subs in layers]
            for layer in svc.layers:
                if not layer.group and svc.in_labels(layer):
                    try:
                        layer.copy_of = svc.data_layer(layer.name).id
                    except KeyError:
                        layer.copy_of = None
        fake.extra_folders = [f for f in document.get("root", ()) if f not in fake.folders]
        return fake

    def service(self, folder: str, name: str) -> FakeService:
        """The service ``name`` of ``folder``, made empty when absent."""
        services = self.folders.setdefault(folder, {})
        if name not in services:
            services[name] = FakeService(folder=folder, name=name,
                                         county_lists_reliable=name == "tigerWMS_Census2020")
        return services[name]

    def add_layers(self, folder: str, service: str, names: Any, *, labels: bool = True, start: int = 0) -> FakeService:
        """Give ``service`` a data layer for each of ``names``, numbered
        from ``start`` after a ``Labels`` group holding a copy of each
        (when ``labels``); returns the service."""
        svc = self.service(folder, service)
        number = start
        if labels:
            group = FakeLayer(id=number, name="Labels", parent=-1, sub_layers=[])
            svc.layers.append(group)
            number += 1
            for name in names:
                group.sub_layers.append(number)
                svc.layers.append(FakeLayer(id=number, name=name, parent=group.id))
                number += 1
        for name in names:
            svc.layers.append(FakeLayer(id=number, name=name))
            number += 1
        if labels:
            for layer in svc.layers:
                if layer.parent == group.id and layer.name in names:
                    layer.copy_of = svc.data_layer(layer.name).id
        return svc

    def put(self, folder: str, service: str, layer: str, features: list, *, step: Optional[str] = None) -> FakeLayer:
        """Put ``features`` (GeoJSON features) on the data layer named
        ``layer``: its features, or with ``step`` its recorded
        simplification at that step (matched to its features by
        ``OBJECTID``, else by ``GEOID``). Features without ``OBJECTID`` are
        numbered."""
        target = self.service(folder, service).data_layer(layer)
        features = [json.loads(json.dumps(f)) for f in features]
        if step is None:
            next_id = max((f["properties"].get("OBJECTID", 0) for f in target.features), default=0) + 1
            for f in features:
                if "OBJECTID" not in f["properties"]:
                    f["properties"]["OBJECTID"] = next_id
                    next_id += 1
            target.features = sorted(target.features + features, key=lambda f: f["properties"]["OBJECTID"])
        else:
            target.steps[step] = features
        return target

    def withhold(self, geoids: Any, *, times: int = 1) -> None:
        """Leave ``geoids`` out of the next ``times`` replies that would hold
        them, with no sign."""
        with self._lock:
            for g in geoids:
                self._withheld[g] = times

    def vary(self, geoid: str, *, times: int = 1) -> None:
        """In the next ``times`` replies that hold ``geoid``, give it twice:
        its shape, and a different one."""
        with self._lock:
            self._varied[geoid] = times

    # -- answering ---------------------------------------------------------------

    def __call__(self, request: HttpRequest) -> HttpResponse:
        with self._lock:
            self.requests.append(request.url)
        if request.method != "GET":
            return HttpResponse(status=405, headers=_HTML, body=b"<html><body>Method not allowed</body></html>")
        return self.answer(request.url)

    def answer(self, url: str) -> HttpResponse:
        """The response to a GET of ``url``."""
        parts = urlsplit(url)
        params = dict(parse_qsl(parts.query, keep_blank_values=True))
        path = parts.path.rstrip("/")
        if path == _ROOT:
            return self._json({"currentVersion": 11.5, "folders": sorted(list(self.folders) + self.extra_folders), "services": []},
                              params)
        if not path.startswith(_ROOT + "/"):
            return HttpResponse(status=404, headers=_HTML, body=b"<html><body>Not found</body></html>")
        segments = path[len(_ROOT) + 1:].split("/")
        folder = segments[0]
        if folder not in self.folders:
            return _error(404, "Folder not found")
        if len(segments) == 1:
            services = [{"name": f"{folder}/{name}", "type": "MapServer"} for name in sorted(self.folders[folder])]
            return self._json({"currentVersion": 11.5, "folders": [], "services": services}, params)
        if len(segments) < 3 or segments[2] != "MapServer" or segments[1] not in self.folders[folder]:
            return _error(404, "Service not found")
        svc = self.folders[folder][segments[1]]
        if len(segments) == 3:
            return self._json(self._description(svc), params)
        try:
            number = int(segments[3])
        except ValueError:
            return _error(400, "Invalid URL")
        layer = svc.layer(number)
        if layer is None or layer.group:
            if params.get("f") == "geojson":
                return HttpResponse(status=404, headers=_HTML, body=NOT_FOUND_PAGE)
            return _error(404, "Layer not found")
        if len(segments) == 4:
            return self._json({"id": layer.id, "name": layer.name, "type": "Feature Layer",
                               "fields": [{"name": n} for n in sorted(self._fields(svc, layer))]}, params)
        if len(segments) == 5 and segments[4] == "query":
            try:
                return self._query(svc, layer, params, url)
            except _Bad as bad:
                return bad.response
        return _error(400, "Invalid URL")

    def _json(self, document: dict, params: dict) -> HttpResponse:
        indent = 2 if params.get("f") == "pjson" else None
        return HttpResponse(status=200, headers=_JSON, body=json.dumps(document, indent=indent).encode())

    @staticmethod
    def _description(svc: FakeService) -> dict:
        layers = [{"id": layer.id, "name": layer.name, "parentLayerId": layer.parent,
                   "defaultVisibility": False, "subLayerIds": layer.sub_layers or None,
                   "type": "Group Layer" if layer.group else "Feature Layer",
                   "geometryType": None if layer.group else "esriGeometryPolygon"} for layer in svc.layers]
        return {"currentVersion": 11.5, "serviceDescription": "", "mapName": svc.name, "layers": layers, "tables": [],
                "maxRecordCount": 100000, "supportedQueryFormats": "JSON, geoJSON, PBF"}

    def _source(self, svc: FakeService, layer: FakeLayer) -> FakeLayer:
        return svc.layer(layer.copy_of) if layer.copy_of is not None else layer

    def _fields(self, svc: FakeService, layer: FakeLayer) -> set:
        if layer.copy_of is not None or svc.in_labels(layer):
            return {"OBJECTID", "BASENAME"}
        names = set(FIELDS)
        for f in layer.features[:1]:
            names |= set(f["properties"])
        return names

    def _query(self, svc: FakeService, layer: FakeLayer, params: dict, url: str) -> HttpResponse:
        fields = self._fields(svc, layer)
        source = self._source(svc, layer) or layer
        label_copy = layer.copy_of is not None
        out_fields = params.get("outFields", "*")
        wanted = None if out_fields == "*" else [f for f in out_fields.split(",") if f]
        if wanted is not None and not set(wanted) <= fields:
            raise _Bad(_bad_field())
        test = _filter(params.get("where", "1=1"), fields, svc.county_lists_reliable)
        step = params.get("maxAllowableOffset")
        features = source.features
        if step is not None:
            try:
                tolerance = float(step)
            except ValueError:
                raise _Bad(_bad_where()) from None
            if not (math.isfinite(tolerance) and tolerance > 0):
                raise _Bad(_bad_where())
        matched = [f for f in features if test(f["properties"])]
        order = params.get("orderByFields", "OBJECTID").split(" ")[0]
        if order not in fields:
            raise _Bad(_bad_field())
        matched.sort(key=lambda f: (f["properties"].get(order) is None, f["properties"].get(order)))
        if params.get("returnCountOnly") == "true":
            return HttpResponse(status=200, headers=_JSON, body=json.dumps({"count": len(matched)}).encode())
        try:
            offset = int(params.get("resultOffset", "0"))
            count = int(params.get("resultRecordCount", str(self.max_records)))
        except ValueError:
            raise _Bad(_bad_where()) from None
        if count <= 0:
            raise _Bad(_error(400, "resultRecordCount has to be positive."))
        count = min(count, self.max_records)
        page = matched[offset:offset + count]
        more = offset + count < len(matched)
        geometry = params.get("returnGeometry", "true") != "false"
        recorded = {}
        if geometry and step is not None and step in source.steps:
            recorded = {self._key(f): f for f in source.steps[step]}
        features_out = []
        for f in page:
            features_out.extend(self._shown(f, wanted, label_copy, geometry, step, recorded))
        body: dict = {"type": "FeatureCollection", "features": features_out}
        if more and "top" in self.flag_places:
            body["exceededTransferLimit"] = True
        if more and "properties" in self.flag_places:
            body["properties"] = {"exceededTransferLimit": True}
        data = json.dumps(body, separators=(",", ":")).encode()
        if len(data) > self.refusal_bytes:
            with self._lock:
                self.refused.append(url)
            return HttpResponse(status=200, headers=_HTML, body=REJECTED_PAGE)
        return HttpResponse(status=200, headers=_GEOJSON, body=data)

    @staticmethod
    def _key(feature: dict) -> Any:
        p = feature["properties"]
        return ("OBJECTID", p["OBJECTID"]) if "OBJECTID" in p else ("GEOID", p.get("GEOID"))

    def _shown(self, f: dict, wanted: Optional[list], label_copy: bool, geometry: bool, step: Optional[str],
               recorded: dict) -> list:
        props = f["properties"]
        geoid = props.get("GEOID")
        with self._lock:
            if self._withheld.get(geoid, 0) > 0:
                self._withheld[geoid] -= 1
                return []
            varied = self._varied.get(geoid, 0) > 0
            if varied:
                self._varied[geoid] -= 1
        if label_copy:
            props = {k: v for k, v in props.items() if k in ("OBJECTID", "BASENAME")}
        names = list(props) if wanted is None else wanted
        out = {"type": "Feature"}
        if "OBJECTID" in names:
            out["id"] = props.get("OBJECTID")
        shape = None
        if geometry:
            shape = f["geometry"]
            if step is not None:
                record = recorded.get(self._key(f)) or recorded.get(("GEOID", geoid))
                shape = record["geometry"] if record is not None else _simplified(shape, step)
        out["geometry"] = shape
        out["properties"] = {n: props.get(n) for n in names}
        if not varied:
            return [out]
        other = json.loads(json.dumps(out))
        if other["geometry"] is not None:
            first = other["geometry"]["coordinates"][0] if other["geometry"]["type"] == "Polygon" else \
                other["geometry"]["coordinates"][0][0]
            for point in first:
                point[0] += 0.5
        return [out, other]


# --------------------------------------------------------------------------
# A transport over it
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TigerWebSent:
    """One send that reached :class:`TigerWebTransport`: the request, its
    URL and its trace."""

    request: Any
    url: str
    trace: Any


class TigerWebTransport:
    """A :class:`~cendat.contracts.transport.Transport` over a
    :class:`FakeTigerWeb`: each send's URL is built by
    :func:`~cendat.contracts.transport.request_url`, answered by the fake
    and decoded by :func:`~cendat.engine.replies.decode_reply`, as the real
    transport decodes it. A URL of the fake's ``url_limit`` or more gets no
    reply (a closed connection); a body over the send's
    ``max_reply_bytes`` is ``reply_too_large``.

    For tests: :attr:`sent` lists every send that reached it, and
    :attr:`replies` every ``(url, reply)`` it returned after asking;
    ``on_send(request, url)`` may answer in place of the fake (an
    :class:`HttpResponse`, or ``"connection"`` for no reply; None lets the
    fake answer); :attr:`gate`, when set to an unset ``threading.Event``,
    holds each send (after :attr:`entered` is set) until it is set or the
    send is cancelled."""

    def __init__(self, fake: FakeTigerWeb) -> None:
        self.fake = fake
        self.sent: list = []
        self.replies: list = []
        self.on_send: Optional[Callable[[Any, str], Any]] = None
        self.gate: Optional[threading.Event] = None
        self.entered = threading.Event()
        self.closed = False
        self._lock = threading.Lock()

    def send(self, request: Any, context: Any) -> Any:
        if context.cancelled:
            return cancelled_reply()
        url = request_url(request)
        with self._lock:
            self.sent.append(TigerWebSent(request=request, url=url, trace=context.trace))
        self.entered.set()
        gate = self.gate
        if gate is not None:
            while not gate.wait(0.01):
                if context.cancelled:
                    return cancelled_in_flight_reply()  # it was sent: only its answer is not waited for
        reply = self._answer(request, url, context)
        with self._lock:
            self.replies.append((url, reply))
        return reply

    def _answer(self, request: Any, url: str, context: Any) -> Any:
        answer = self.on_send(request, url) if self.on_send is not None else None
        if answer == "connection" or (answer is None and len(url) >= self.fake.url_limit):
            return decode_reply(error="connection")
        response = answer if answer is not None else self.fake(HttpRequest(url=url))
        if len(response.body) > context.max_reply_bytes:
            return decode_reply(error="too_large", body=b"")
        return decode_reply(status=response.status, headers=response.headers, body=response.body, expects="document",
                            credentials=context.credentials, url_bytes=len(url), divisible=divisible(request))

    def throttle(self, host: str) -> Any:
        return UNTHROTTLED

    def on_throttle(self, callback: Any) -> Callable[[], None]:
        return lambda: None

    def close(self) -> None:
        self.closed = True

    def urls(self) -> list:
        """The URLs sent, in order."""
        with self._lock:
            return [s.url for s in self.sent]
