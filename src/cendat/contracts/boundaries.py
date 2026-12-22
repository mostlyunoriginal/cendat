"""Boundaries from the Census Bureau's boundary service (TIGERweb): what is
asked for, and what comes back.

**Two kinds.** ``cartographic`` shapes are the Bureau's own generalised
boundaries (the ``Generalized_…`` folders of the service), clipped to the
shore, neighbours sharing their borders exactly, at a scale: ``500k``,
``5m`` or ``20m`` (:data:`SCALES`). ``legal`` shapes are the legal
boundaries (the ``tigerWMS_…`` services), which run out into the water to
the legal line, at a step: ``full``, or simplified by the service to
``0.0001``, ``0.0005`` or ``0.002`` degrees (:data:`STEPS`). A request
names one kind and one scale or step.

**Where they come from** (:class:`BoundarySource`). The boundaries of a
product are those of its own vintage, never another's: the ACS years have
``tigerWMS_ACS{year}`` and ``Generalized_ACS{year}``; the 2020 census
``tigerWMS_Census2020`` and ``Generalized_TAB2020``; the 2010 census
``tigerWMS_Census2010`` and no cartographic shapes. Which of these exist is
read from the service and may differ from this table (measured on
2026-12-22: no ``tigerWMS_ACS2020``; no ``Generalized_…`` folder for ACS
2013, 2014, 2020 or 2026); what is absent is reported as not published.

**What comes back** (:class:`BoundarySet`): every identifier asked for ends
as exactly one of a :class:`BoundaryFeature` or a :class:`BoundaryMissing`
with its status and reason (:data:`MISSING_STATUSES`): ``water_only`` (a
cartographic layer has no shape for an area of water only, and the legal
layer of the same vintage says so), ``not_published`` (no layer of this
kind exists for the vintage, level or scale), or a failure: ``unresolved``
(absent with no evidence why), ``conflicting`` (two different shapes for
one identifier) or ``failed`` (a send failed, a budget was spent, a shape
was refused). The set records the layers its features were fetched from
(:class:`BoundaryBatch`): the kind, the scale or step actually used, the
folder, the service, the layer's name and the vintage. A set never mixes
kinds; when a cartographic set must mix scales (an area absent at a coarse
scale is fetched at the next finer one), each feature names its own.

Coordinates are EPSG:4326, longitude then latitude. Land and water area
are the legal figures (square metres), the same on both kinds.

These values are built by the library: one that breaks its own rules is a
programming error and raises ``ValueError``.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Any, Optional

from .errors import clipped
from .ids import ProductRef
from .plan import TIGER_STEPS
from .result import MAX_GEOJSON_CHARS, boundary_bounds, parse_boundary

#: The kinds of boundary.
KINDS = ("cartographic", "legal")
#: The scales of cartographic shapes, finest first: 1:500,000, 1:5,000,000
#: and 1:20,000,000.
SCALES = ("500k", "5m", "20m")
#: The steps of legal shapes: full, or simplified by the service to so many
#: degrees.
STEPS = ("full",) + TIGER_STEPS
#: How a scale is written in the name of a cartographic layer.
SCALE_SUFFIX = {"500k": "500K", "5m": "5M", "20m": "20M"}
#: The levels the service fetches, each with the name of its legal layer
#: (a cartographic layer's name is that name, a space and the scale's
#: suffix), the cartographic service that holds it, and the length of its
#: identifier (``GEOID``, digits). Measured on 2026-12-22 in the ACS 2019,
#: 2021, 2022, 2023 and the 2010 and 2020 census services.
LEVELS = {
    "state": ("States", "State_County", 2),
    "county": ("Counties", "State_County", 5),
    "county subdivision": ("County Subdivisions", "Places_CouSub_ConCity_SubMCD", 10),
    "tract": ("Census Tracts", "Tracts_Blocks", 11),
    "block group": ("Census Block Groups", "Tracts_Blocks", 12),
}
#: The families of boundary services, by the products they serve.
FAMILIES = ("acs", "census")
#: The census years that have boundary services.
CENSUS_YEARS = (2010, 2020)
#: The longest geometry one feature may hold, as compact GeoJSON text: the
#: limit of a feature of a result. Measured on 2026-12-22 at full
#: resolution, the largest single features were Texas (2,500,273
#: characters), Aroostook County, Maine (1,350,429) and a California tract
#: (462,437): the limit is more than six times the largest. A feature over
#: it is a failure of its own area (``failed``), never truncated.
MAX_FEATURE_CHARS = MAX_GEOJSON_CHARS
#: The most identifiers one request may ask for.
MAX_IDENTIFIERS = 2_000_000
#: What an identifier asked for may end as, when it has no feature.
MISSING_STATUSES = ("water_only", "not_published", "unresolved", "conflicting", "failed")
#: The missing statuses that are failures: a set holding one is not complete.
FAILURE_STATUSES = ("unresolved", "conflicting", "failed")
#: Why a layer was read: for the shapes, or for the evidence that a missing
#: shape is an area of water only.
BATCH_PURPOSES = ("shapes", "evidence")
#: The coordinate system of every shape.
CRS = "EPSG:4326"

_PREFIX_RE = re.compile(r"[0-9]{1,40}")
_STATE_RE = re.compile(r"[0-9]{2}")
_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _ids(value: Any, what: str) -> tuple:
    _require(not isinstance(value, (str, bytes)) and isinstance(value, (tuple, list, set, frozenset)),
             f"{what} is a sequence of identifiers")
    out = tuple(sorted(set(value)))
    _require(all(isinstance(v, str) for v in out), f"{what} holds text")
    _require(len(out) <= MAX_IDENTIFIERS, f"{what} holds at most {MAX_IDENTIFIERS:,} identifiers")
    return out


def layer_name(level: str, kind: str, scale: Optional[str] = None) -> str:
    """The name of the layer of ``level`` of ``kind`` (at ``scale``, for
    cartographic shapes), as the service names it."""
    _require(level in LEVELS, f"level is one of {tuple(LEVELS)}")
    _require(kind in KINDS, f"kind is one of {KINDS}")
    name = LEVELS[level][0]
    if kind == "legal":
        return name
    _require(scale in SCALES, f"scale is one of {SCALES}")
    return f"{name} {SCALE_SUFFIX[scale]}"


def finer_scales(scale: str) -> tuple:
    """The scales finer than ``scale``, the next finer first."""
    _require(scale in SCALES, f"scale is one of {SCALES}")
    return tuple(reversed(SCALES[:SCALES.index(scale)]))


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundarySource:
    """The boundary services of one vintage of one family (``acs`` or
    ``census``): the vintage of the data, never another."""

    family: str
    vintage: int

    def __post_init__(self) -> None:
        _require(self.family in FAMILIES, f"BoundarySource.family is one of {FAMILIES}")
        _require(_whole(self.vintage) and 1990 <= self.vintage <= 2199, "BoundarySource.vintage is a year")
        _require(self.family != "census" or self.vintage in CENSUS_YEARS,
                 f"a census's boundaries are those of {CENSUS_YEARS}")

    @classmethod
    def for_product(cls, product: ProductRef) -> Optional["BoundarySource"]:
        """The source of ``product``'s boundaries: its own vintage of the ACS
        services for an ``acs/…`` product, of the census services for a
        ``dec/…`` product of 2010 or 2020; None for any other product (no
        boundary service is known for it)."""
        _require(isinstance(product, ProductRef), "product is a ProductRef")
        head = product.dataset.split("/", 1)[0]
        if head == "acs":
            return cls(family="acs", vintage=product.vintage)
        if head == "dec" and product.vintage in CENSUS_YEARS:
            return cls(family="census", vintage=product.vintage)
        return None

    @property
    def legal_folder(self) -> str:
        return "TIGERweb"

    @property
    def legal_service(self) -> str:
        """The legal boundaries' service: ``tigerWMS_ACS2023``,
        ``tigerWMS_Census2020``."""
        return f"tigerWMS_ACS{self.vintage}" if self.family == "acs" else f"tigerWMS_Census{self.vintage}"

    @property
    def cartographic_folder(self) -> Optional[str]:
        """The folder of cartographic shapes (``Generalized_ACS2023``,
        ``Generalized_TAB2020``), or None when the family publishes none
        for the vintage (the 2010 census)."""
        if self.family == "acs":
            return f"Generalized_ACS{self.vintage}"
        return "Generalized_TAB2020" if self.vintage == 2020 else None

    def folder(self, kind: str) -> Optional[str]:
        _require(kind in KINDS, f"kind is one of {KINDS}")
        return self.legal_folder if kind == "legal" else self.cartographic_folder

    def service(self, kind: str, level: str) -> str:
        _require(kind in KINDS, f"kind is one of {KINDS}")
        _require(level in LEVELS, f"level is one of {tuple(LEVELS)}")
        return self.legal_service if kind == "legal" else LEVELS[level][1]


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundaryRequest:
    """What to fetch: the shapes of ``level`` from ``source``, of one
    ``kind`` at one ``scale`` (cartographic) or ``step`` (legal), for one
    of:

    * ``geoids``: a list of identifiers;
    * ``prefix``: every identifier that begins with it (a state's ``44``, a
      county's ``44007``), with ``expected``, the identifiers the caller's
      rows hold under it;
    * ``states``: every identifier in these states (two-digit codes), with
      ``expected`` likewise.

    The reply is reconciled against :attr:`asked` (``geoids``, or
    ``expected``): each of them ends as a feature or as missing, with a
    reason. An identifier is the level's ``GEOID``: digits, as long as the
    level's (:data:`LEVELS`). Duplicates are collapsed and the identifiers
    are kept sorted."""

    source: BoundarySource
    level: str
    kind: str
    scale: Optional[str] = None
    step: Optional[str] = None
    geoids: Optional[tuple] = None
    prefix: Optional[str] = None
    states: Optional[tuple] = None
    expected: Optional[tuple] = None

    def __post_init__(self) -> None:
        _require(isinstance(self.source, BoundarySource), "BoundaryRequest.source is a BoundarySource")
        _require(self.level in LEVELS, f"BoundaryRequest.level is one of {tuple(LEVELS)}")
        _require(self.kind in KINDS, f"BoundaryRequest.kind is one of {KINDS}")
        if self.kind == "cartographic":
            _require(self.scale in SCALES and self.step is None, f"a cartographic request has a scale, one of {SCALES}, and no step")
        else:
            _require(self.step in STEPS and self.scale is None, f"a legal request has a step, one of {STEPS}, and no scale")
        forms = [self.geoids is not None, self.prefix is not None, self.states is not None]
        _require(sum(forms) == 1, "a request names geoids, or a prefix, or states: exactly one of them")
        length = LEVELS[self.level][2]
        shape = re.compile(f"[0-9]{{{length}}}")

        def check(ids: tuple, what: str) -> None:
            _require(all(shape.fullmatch(i) is not None for i in ids), f"{what} are {length}-digit identifiers of the level")

        if self.geoids is not None:
            geoids = _ids(self.geoids, "BoundaryRequest.geoids")
            _require(len(geoids) > 0, "BoundaryRequest.geoids holds one or more identifiers")
            check(geoids, "BoundaryRequest.geoids")
            _require(self.expected is None, "a request by geoids is reconciled against them: it takes no 'expected'")
            object.__setattr__(self, "geoids", geoids)
            return
        _require(self.expected is not None, "a request by prefix or by states is reconciled against 'expected', the identifiers the rows hold")
        expected = _ids(self.expected, "BoundaryRequest.expected")
        check(expected, "BoundaryRequest.expected")
        if self.prefix is not None:
            _require(isinstance(self.prefix, str) and _PREFIX_RE.fullmatch(self.prefix) is not None and len(self.prefix) <= length,
                     f"BoundaryRequest.prefix is 1 to {length} digits")
            _require(all(i.startswith(self.prefix) for i in expected), "every identifier expected begins with the prefix")
        else:
            states = _ids(self.states, "BoundaryRequest.states")
            _require(len(states) > 0 and all(_STATE_RE.fullmatch(s) is not None for s in states),
                     "BoundaryRequest.states holds one or more two-digit codes")
            _require(all(i[:2] in states for i in expected), "every identifier expected is in one of the states")
            object.__setattr__(self, "states", states)
        object.__setattr__(self, "expected", expected)

    @property
    def asked(self) -> tuple:
        """The identifiers the reply is reconciled against, sorted."""
        return self.geoids if self.geoids is not None else self.expected

    @property
    def detail(self) -> str:
        """The scale or the step asked for."""
        return self.scale if self.kind == "cartographic" else self.step


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundaryLayer:
    """One layer of the service, as it was used: the kind, the vintage, the
    folder, the service, the layer's name, and the scale (cartographic) or
    step (legal) its shapes were fetched at (for a layer read for evidence
    only, legal attributes without shapes, ``step`` is None)."""

    kind: str
    vintage: int
    folder: str
    service: str
    layer: str
    scale: Optional[str] = None
    step: Optional[str] = None

    def __post_init__(self) -> None:
        _require(self.kind in KINDS, f"BoundaryLayer.kind is one of {KINDS}")
        _require(_whole(self.vintage), "BoundaryLayer.vintage is a year")
        for name in ("folder", "service"):
            value = getattr(self, name)
            _require(isinstance(value, str) and _NAME_RE.fullmatch(value) is not None, f"BoundaryLayer.{name} is a plain name")
        _require(isinstance(self.layer, str) and 0 < len(self.layer) <= 200 and self.layer.isprintable(),
                 "BoundaryLayer.layer is the layer's name")
        if self.kind == "cartographic":
            _require(self.scale in SCALES and self.step is None, "a cartographic layer has a scale and no step")
        else:
            _require(self.scale is None and (self.step is None or self.step in STEPS), "a legal layer has a step (or none) and no scale")


def _area(value: Any, what: str) -> None:
    _require(value is None or (_whole(value) and value >= 0), f"{what} is a whole number of square metres, or None")


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundaryFeature:
    """One shape: its identifier, its geometry as compact GeoJSON text
    (members ``type`` then ``coordinates``; EPSG:4326, longitude then
    latitude), its bounds (computed from the rings; a value given is
    replaced), its land and water area (the legal figures, square metres;
    None when the service did not give them), and the scale
    (cartographic) or step (legal) it was fetched at. The geometry follows
    the one rule for a boundary
    (:func:`cendat.contracts.result.boundary_rings`) and is at most
    :data:`MAX_FEATURE_CHARS` characters."""

    geoid: str
    geometry: str
    bounds: Optional[tuple] = None
    area_land: Optional[int] = None
    area_water: Optional[int] = None
    scale: Optional[str] = None
    step: Optional[str] = None

    def __post_init__(self) -> None:
        _require(isinstance(self.geoid, str) and re.fullmatch(r"[0-9]{1,40}", self.geoid) is not None,
                 "BoundaryFeature.geoid is an identifier of digits")
        _require(isinstance(self.geometry, str) and 0 < len(self.geometry) <= MAX_FEATURE_CHARS,
                 f"BoundaryFeature.geometry is text of at most {MAX_FEATURE_CHARS:,} characters")
        rings = parse_boundary(self.geometry)
        _require(not isinstance(rings, str), f"BoundaryFeature.geometry is a boundary: {clipped(rings)}")
        _area(self.area_land, "BoundaryFeature.area_land")
        _area(self.area_water, "BoundaryFeature.area_water")
        _require((self.scale is None) != (self.step is None), "a feature has a scale (cartographic) or a step (legal)")
        _require(self.scale is None or self.scale in SCALES, f"BoundaryFeature.scale is one of {SCALES}")
        _require(self.step is None or self.step in STEPS, f"BoundaryFeature.step is one of {STEPS}")
        object.__setattr__(self, "bounds", boundary_bounds(rings))

    @property
    def detail(self) -> str:
        """The scale or the step the shape was fetched at."""
        return self.scale if self.scale is not None else self.step


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundaryMissing:
    """An identifier asked for that has no feature: its status
    (:data:`MISSING_STATUSES`) and the reason, newly written text."""

    geoid: str
    status: str
    reason: str

    def __post_init__(self) -> None:
        _require(isinstance(self.geoid, str) and self.geoid != "", "BoundaryMissing.geoid is an identifier")
        _require(self.status in MISSING_STATUSES, f"BoundaryMissing.status is one of {MISSING_STATUSES}")
        _require(isinstance(self.reason, str) and self.reason != "", "BoundaryMissing.reason is text")

    @property
    def failed(self) -> bool:
        return self.status in FAILURE_STATUSES


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundaryBatch:
    """The work done on one layer for one request: the layer (with the
    scale or step actually used), why it was read (:data:`BATCH_PURPOSES`),
    and the sends made, the features received and the bytes of their
    replies."""

    layer: BoundaryLayer
    purpose: str = "shapes"
    sends: int = 0
    features: int = 0
    bytes: int = 0

    def __post_init__(self) -> None:
        _require(isinstance(self.layer, BoundaryLayer), "BoundaryBatch.layer is a BoundaryLayer")
        _require(self.purpose in BATCH_PURPOSES, f"BoundaryBatch.purpose is one of {BATCH_PURPOSES}")
        _require(self.purpose != "evidence" or (self.layer.kind == "legal" and self.layer.step is None),
                 "evidence is read from a legal layer, without shapes")
        for name in ("sends", "features", "bytes"):
            _require(_whole(getattr(self, name)) and getattr(self, name) >= 0, f"BoundaryBatch.{name} is a whole number")


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundarySet:
    """What one request came to (see the module docstring).

    * ``request``: the :class:`BoundaryRequest`;
    * ``batches``: the layers used, in the order they were used;
    * ``features``: by identifier, each once; ``missing`` likewise; together
      they are exactly the identifiers asked for (``request.asked``);
    * ``unasked``: features the service returned that were not asked for,
      dropped; ``duplicates``: identical copies of a feature, collapsed;
    * ``sends`` and ``bytes``: what the request cost, discovery included.

    Every feature was fetched at the kind asked for, at a scale or step one
    of the batches for shapes used: a legal set at the step asked; a
    cartographic set at the scale asked or, for an area absent there, a
    finer one."""

    request: BoundaryRequest
    batches: tuple = ()
    features: tuple = ()
    missing: tuple = ()
    unasked: int = 0
    duplicates: int = 0
    sends: int = 0
    bytes: int = 0
    crs: str = CRS

    def __post_init__(self) -> None:
        request = self.request
        _require(isinstance(request, BoundaryRequest), "BoundarySet.request is a BoundaryRequest")
        for name, kind in (("batches", BoundaryBatch), ("features", BoundaryFeature), ("missing", BoundaryMissing)):
            value = getattr(self, name)
            _require(isinstance(value, (tuple, list)) and all(isinstance(v, kind) for v in value),
                     "BoundarySet's batches, features and missing hold BoundaryBatch, BoundaryFeature and BoundaryMissing values")
            object.__setattr__(self, name, tuple(value))
        features = tuple(sorted(self.features, key=lambda f: f.geoid))
        missing = tuple(sorted(self.missing, key=lambda m: m.geoid))
        have = [f.geoid for f in features]
        lack = [m.geoid for m in missing]
        _require(len(set(have)) == len(have), "a set holds each feature once")
        _require(len(set(lack)) == len(lack), "a set lists each missing identifier once")
        _require(not (set(have) & set(lack)), "an identifier is a feature or missing, not both")
        _require(set(have) | set(lack) == set(request.asked) and len(have) + len(lack) == len(request.asked),
                 "every identifier asked for is a feature or missing, and nothing else is")
        vintage = request.source.vintage
        _require(all(b.layer.kind == request.kind or b.purpose == "evidence" for b in self.batches),
                 "a set never mixes kinds: every batch of shapes is of the kind asked for")
        _require(all(b.layer.vintage == vintage for b in self.batches), "every batch is of the request's vintage")
        used = {b.layer.scale if b.layer.kind == "cartographic" else b.layer.step
                for b in self.batches if b.purpose == "shapes"}
        if request.kind == "legal":
            _require(all(f.step == request.step and f.scale is None for f in features), "a legal set is at the step asked for")
        else:
            allowed = (request.scale,) + finer_scales(request.scale)
            _require(all(f.scale in allowed and f.step is None for f in features),
                     "a cartographic set is at the scale asked for, or finer for an area absent there")
        _require(all(f.detail in used for f in features), "every feature's scale or step is that of a batch of shapes")
        _require(all(_whole(getattr(self, name)) and getattr(self, name) >= 0 for name in ("unasked", "duplicates", "sends", "bytes")),
                 "BoundarySet's unasked, duplicates, sends and bytes are whole numbers")
        _require(self.crs == CRS, f"BoundarySet.crs is {CRS}")
        object.__setattr__(self, "features", features)
        object.__setattr__(self, "missing", missing)

    @property
    def kind(self) -> str:
        return self.request.kind

    @property
    def complete(self) -> bool:
        """Whether no identifier asked for ended as a failure
        (:data:`FAILURE_STATUSES`): every one is a feature, an area of
        water only, or not published."""
        return not any(m.failed for m in self.missing)

    @property
    def details(self) -> tuple:
        """The scales (cartographic) or steps (legal) the features were
        fetched at, each once, in the order of :data:`SCALES` or
        :data:`STEPS`."""
        found = {f.detail for f in self.features}
        order = SCALES if self.kind == "cartographic" else STEPS
        return tuple(d for d in order if d in found)

    def feature(self, geoid: str) -> Optional[BoundaryFeature]:
        """The feature of ``geoid``, or None."""
        features = self.features
        i = bisect.bisect_left(features, geoid, key=lambda f: f.geoid)
        return features[i] if i < len(features) and features[i].geoid == geoid else None

    def missing_with(self, status: str) -> tuple:
        """The identifiers missing with ``status``, sorted."""
        _require(status in MISSING_STATUSES, f"status is one of {MISSING_STATUSES}")
        return tuple(m.geoid for m in self.missing if m.status == status)


__all__ = [
    "BATCH_PURPOSES",
    "BoundaryBatch",
    "BoundaryFeature",
    "BoundaryLayer",
    "BoundaryMissing",
    "BoundaryRequest",
    "BoundarySet",
    "BoundarySource",
    "CRS",
    "FAILURE_STATUSES",
    "FAMILIES",
    "KINDS",
    "LEVELS",
    "MAX_FEATURE_CHARS",
    "MAX_IDENTIFIERS",
    "MISSING_STATUSES",
    "SCALES",
    "SCALE_SUFFIX",
    "STEPS",
    "finer_scales",
    "layer_name",
]
