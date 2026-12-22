"""Worlds of the fake boundary service for the tests: the recorded folders,
services and layers, the recorded Rhode Island tracts, and small synthetic
levels."""

from __future__ import annotations

import functools
import gzip
import json
from pathlib import Path

from cendat.contracts import BoundaryRequest, BoundarySource
from cendat.engine.boundaries import BoundaryService
from cendat.engine.clock import VirtualClock
from cendat.testing.tigerweb_kit import FakeTigerWeb, TigerWebTransport, cartographic_of, square

FIXTURES = Path(__file__).parent / "fixtures" / "tigerweb"
ACS2023 = BoundarySource(family="acs", vintage=2023)
ACS2021 = BoundarySource(family="acs", vintage=2021)


@functools.lru_cache(maxsize=None)
def _text(name: str) -> str:
    path = FIXTURES / name
    if name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return f.read()
    return path.read_text(encoding="utf-8")


def descriptions() -> dict:
    """The recorded root, folders and service descriptions."""
    return json.loads(_text("descriptions.json"))


def ri_cartographic() -> list:
    """Rhode Island's tracts, cartographic 1:500,000, ACS 2023, as recorded
    (247 features: the 3 tracts of water only are absent)."""
    return json.loads(_text("tracts_44_cb500k.geojson.gz"))["features"]


def ri_legal() -> list:
    """Rhode Island's tracts, legal, simplified by the service at 0.0005
    degrees, ACS 2023, as recorded (250 features)."""
    return json.loads(_text("tracts_44_g0005.geojson.gz"))["features"]


def ri_geoids() -> list:
    return sorted(f["properties"]["GEOID"] for f in ri_legal())


def measured(**options) -> FakeTigerWeb:
    """The fake with the recorded descriptions and Rhode Island's tracts:
    cartographic 500K, and legal (the 0.0005-degree recording stands for
    the layer's shapes and is its recorded simplification at that step)."""
    fake = FakeTigerWeb.from_descriptions(descriptions(), **options)
    fake.put("Generalized_ACS2023", "Tracts_Blocks", "Census Tracts 500K", ri_cartographic())
    fake.put("TIGERweb", "tigerWMS_ACS2023", "Census Tracts", ri_legal())
    fake.put("TIGERweb", "tigerWMS_ACS2023", "Census Tracts", ri_legal(), step="0.0005")
    return fake


#: Synthetic counties: two of Rhode Island, Guam and one of the Virgin
#: Islands (absent from the 20M layer), and an area of water only.
COUNTIES = {"44001": (10_000_000, 1_000), "44003": (20_000_000, 0), "66010": (500_000_000, 900_000_000),
            "78010": (200_000_000, 50_000), "44099": (0, 7_000_000)}
ISLANDS = ("66010", "78010")


def counties_world(**options) -> FakeTigerWeb:
    """The recorded descriptions with synthetic counties on the ACS 2023
    legal layer and on the cartographic 500K, 5M and 20M layers (the
    islands absent at 20M, the area of water only absent from all three)."""
    fake = FakeTigerWeb.from_descriptions(descriptions(), **options)
    legal = [square(g, -71.5 + i, 41.0, 0.5, STATE=g[:2], AREALAND=land, AREAWATER=water)
             for i, (g, (land, water)) in enumerate(sorted(COUNTIES.items()))]
    fake.put("TIGERweb", "tigerWMS_ACS2023", "Counties", legal)
    fake.put("Generalized_ACS2023", "State_County", "Counties 500K", cartographic_of(legal))
    fake.put("Generalized_ACS2023", "State_County", "Counties 5M", cartographic_of(legal))
    fake.put("Generalized_ACS2023", "State_County", "Counties 20M", cartographic_of(legal, absent=ISLANDS))
    return fake


def service(fake: FakeTigerWeb, **options) -> tuple:
    """``(service, transport, clock)`` over ``fake``."""
    transport = TigerWebTransport(fake)
    clock = options.pop("clock", None) or VirtualClock()
    return BoundaryService(transport, clock=clock, **options), transport, clock


def ri_by_state(kind: str = "cartographic", **detail) -> BoundaryRequest:
    if not detail:
        detail = {"scale": "500k"} if kind == "cartographic" else {"step": "0.0005"}
    return BoundaryRequest(source=ACS2023, level="tract", kind=kind, states=("44",), expected=ri_geoids(), **detail)


def query_urls(transport: TigerWebTransport) -> list:
    return [u for u in transport.urls() if "/query?" in u]


def geometry_of(feature: dict) -> dict:
    return {"type": feature["geometry"]["type"], "coordinates": feature["geometry"]["coordinates"]}
