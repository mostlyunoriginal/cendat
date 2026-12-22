"""Intents, partitions, work, requests and replies, and the plan.

An :class:`Intent` says what was asked for one target. A :class:`Partition` is
one parent path and the target codes wanted under it; the partitions of a
target are its ledger. A :class:`Work` item is something to do for one or more
partitions. A :class:`Plan` holds all of it, in execution order, and is what a
preview shows.

:class:`Request` and :class:`Reply` are what crosses the transport. A request
names an endpoint kind and carries validated parts; it has no place for a
URL, a host, a path fragment or a parameter called ``key``. The exact URL a
request stands for, and its length with a key, are defined once in
:mod:`cendat.contracts.transport`.

**Endpoint safety, not product policy.** A :class:`Request` (and its
:class:`TigerQuery`) refuses only what could never be safe to send: an
endpoint kind outside the approved list, a level, column, group, service,
field or ordering name that is not a plain name or is ``key`` in any case,
and parts that do not belong to the endpoint. What a given product or level
permits (which batching shapes, how many columns, whether columns may be
chunked, which boundary layer) is the planner's policy, carried in
:class:`~cendat.contracts.planning.PlanningInputs`.

These values are built by the library, so a value that breaks its own rules
is a programming error and raises ``ValueError``; :class:`Request` raises
:class:`~.errors.TransportPolicyError`; :class:`PlanPolicy` raises
:class:`~.errors.QueryError` (it is a setting a caller chooses).
"""

from __future__ import annotations

import math
import re
from dataclasses import FrozenInstanceError, dataclass
from typing import Any, Iterator, Optional

from . import errors as E
from ._json import (
    BAD,
    Reader,
    check_schema,
    code_to_json,
    codes_to_json,
    digest_of,
    freeze_json,
    load_document,
)
from .ids import (
    ALL,
    FRAGMENT_ID_RE,
    INTENT_ID_RE,
    PARTITION_ID_RE,
    WORK_ID_RE,
    LevelRef,
    ProductRef,
    code_sort_key,
    intent_id,
    is_code,
    is_level_name,
    is_name,
)
from .patterns import extent_is_empty, is_prefix_pattern
from .query import (
    Query,
    applicable_clauses,
    read_issue,
    read_level,
    read_product,
    read_query,
)

PLAN_SCHEMA = 1
#: The most a URL budget may be: the live service accepted a URL of 7,498
#: bytes and refused one of 7,830 (measured 2026-12-21; HTTP 520 or 400 with
#: an HTML page), so a budget leaves room below that.
MAX_URL_BUDGET = 7000
#: How many times a send is made again by default (``RunSettings.retries``).
DEFAULT_RETRIES = 3
#: The largest plan document ``Plan.from_json`` reads.
MAX_PLAN_JSON_BYTES = 64 * 1024 * 1024
#: Migrations of older plan documents: ``{version: function(document) -> document}``.
PLAN_MIGRATIONS: dict = {}

PARTITION_STATES = ("resolved", "empty", "unresolved")
WORK_KINDS = ("lookup", "data", "confirm", "join", "geometry_count", "geometry_page", "geometry_join")
EXPANSION_KINDS = ("confirm", "subdivide", "pages", "refetch")
ENDPOINTS = (
    "catalog",
    "geography",
    "groups",
    "variables",
    "group",
    "data",
    "tiger_services",
    "tiger_layers",
    "tiger_count",
    "tiger_query",
    "tiger_root",
    "tiger_folder",
)
#: What one send came to, as an engine must branch on it, in the order the
#: transport decides it (see :func:`cendat.contracts.transport.classify`):
#: a table (a header and any number of rows, none included), a metadata or
#: boundary document, no content (HTTP 204, the only ``empty``), the
#: API refusing the key, a request too long for the service (eligible for
#: subdivision), a failure that trying again may cure (with any wait the
#: service asked for), and a final failure.
REPLY_OUTCOMES = ("table", "document", "empty", "key_refused", "too_long", "retryable", "final")
#: The outcomes that carry a :class:`FailureInfo`.
FAILED_OUTCOMES = ("key_refused", "too_long", "retryable", "final")

_REQUEST_ENDPOINT = {
    "lookup": ("data",),
    "data": ("data",),
    "confirm": ("data",),
    "geometry_count": ("tiger_count",),
    "geometry_page": ("tiger_query",),
}
# Characters that would let a level name act as URL or parameter syntax.
_UNSAFE_NAME_RE = re.compile(r"[&=?#%:\\]")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _nonneg_int(value: Any, what: str) -> None:
    _require(_is_int(value) and value >= 0, f"{what} is a non-negative int")


def _tuple(value: Any, what: str) -> tuple:
    if isinstance(value, list):
        value = tuple(value)
    _require(isinstance(value, tuple), f"{what} is a tuple")
    return value


def _ids(value: Any, pattern: "re.Pattern", what: str) -> tuple:
    value = _tuple(value, what)
    _require(all(isinstance(v, str) and pattern.fullmatch(v) for v in value), f"{what} holds identifiers")
    return value


def _path(value: Any, what: str, innermost: bool = True) -> tuple:
    """A parent path: (level name, code or ALL) pairs; wildcards innermost
    unless ``innermost`` is false."""
    value = tuple(tuple(p) for p in _tuple(value, what))
    _require(
        all(len(p) == 2 and is_level_name(p[0]) and (p[1] is ALL or is_code(p[1])) for p in value),
        f"{what} holds (level name, code or ALL) pairs",
    )
    names = [p[0] for p in value]
    _require(len(set(names)) == len(names), f"{what} names each level once")
    seen_all = False
    for _, code in value:
        if code is ALL:
            seen_all = True
        else:
            _require(not seen_all or not innermost, f"{what}: a wildcard is always innermost")
    return value


def _codes(value: Any, what: str, nullable: bool = False) -> Any:
    if value is None and nullable:
        return None
    if value is ALL:
        return ALL
    value = _tuple(value, what)
    _require(len(value) > 0, f"{what} is ALL or one or more codes")
    _require(all(is_code(c) for c in value), f"{what} holds codes")
    return tuple(sorted(set(value)))


def _asserted(value: Any, path: tuple, codes: Any, what: str) -> tuple:
    value = tuple(tuple(a) for a in _tuple(value, what))
    width = len(path) + 1
    for entry in value:
        _require(len(entry) == width, f"{what}: each entry is the full path and code")
        _require(all(c is ALL or is_code(c) for c in entry), f"{what} holds codes or ALL")
        for (_, own), named in zip(path, entry):
            _require(own is ALL or own == named, f"{what}: an asserted path lies inside the partition's path")
        _require(codes is ALL or entry[-1] in codes, f"{what}: an asserted code lies inside the partition's codes")
    return tuple(sorted(set(value), key=lambda entry: tuple(code_sort_key(c) for c in entry)))


def _excluding(value: Any, path: tuple, codes: Any, what: str) -> tuple:
    """Patterns carved out of a partition: each one value per path position
    and one for the target, inside the partition's own pattern; together
    they leave some place of every code it names."""
    value = tuple(tuple(a) for a in _tuple(value, what))
    width = len(path) + 1
    for entry in value:
        _require(len(entry) == width, f"{what}: each entry is one value per path position and one for the target")
        _require(all(c is ALL or is_code(c) for c in entry), f"{what} holds codes or ALL")
        for (_, own), named in zip(path, entry):
            _require(own is ALL or own == named, f"{what}: an excluded pattern lies inside the partition's path")
        _require(
            codes is ALL or (entry[-1] is not ALL and entry[-1] in codes),
            f"{what}: an excluded pattern lies inside the partition's codes",
        )
    value = tuple(sorted(set(value), key=lambda entry: tuple(code_sort_key(c) for c in entry)))
    if value:
        values = tuple(c for _, c in path)
        bases = [values + (ALL,)] if codes is ALL else [values + (c,) for c in codes]
        _require(
            not any(extent_is_empty([b], value) for b in bases),
            f"{what}: the exclusions leave nothing of the partition, or nothing of one of its codes",
        )
    return value


def path_to_json(path: tuple) -> list:
    return [[name, code_to_json(code)] for name, code in path]


# --------------------------------------------------------------------------
# Intent and Partition
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Intent:
    """What was asked for one target: the clauses that apply, and whether
    boundaries are owed. Built from the query alone."""

    id: str
    target: int
    clauses: tuple
    geometry: bool = False

    def __post_init__(self) -> None:
        _require(isinstance(self.id, str) and INTENT_ID_RE.fullmatch(self.id) is not None, "Intent.id is an intent id")
        _nonneg_int(self.target, "Intent.target")
        clauses = _tuple(self.clauses, "Intent.clauses")
        _require(len(clauses) > 0 and all(_is_int(c) and c >= 0 for c in clauses), "Intent.clauses holds clause indices")
        _require(isinstance(self.geometry, bool), "Intent.geometry is a bool")
        object.__setattr__(self, "clauses", clauses)

    def to_json(self) -> dict:
        return {"id": self.id, "target": self.target, "clauses": list(self.clauses), "geometry": self.geometry}


def intents_for(query: Query) -> tuple:
    """One intent per target, from the query alone. Raises
    :class:`~.errors.ScopeError` when the scope does not fit the targets."""
    applies = applicable_clauses(query.scope, query.levels)
    return tuple(
        Intent(id=intent_id(i + 1), target=i, clauses=clauses, geometry=query.options.geometry)
        for i, clauses in enumerate(applies)
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Partition:
    """One parent path and the target codes wanted under it.

    Each parent position holds exactly one code or ``ALL``. ``codes`` is
    ``ALL`` or explicit codes at the target level, stored sorted without
    duplicates. A partition that can be requested as it is (``resolved``)
    has its wildcards innermost, and explicit codes only under an explicit
    path; a branch still waiting for a lookup (``unresolved``, or ``empty``
    once a lookup found nothing) may keep explicit codes below a wildcard,
    so that what the query asked of it is not lost.

    ``asserted`` lists the full paths and codes that a clause named and that
    this broader partition absorbed, also sorted. ``excluding`` lists the
    patterns carved out of it (one value per path position and one for the
    target): its **extent** is its own pattern less those. Both are sorted.

    ``split_from`` is set on partitions made at run time by splitting. The
    children of a split partition together cover exactly its extent, by one
    of three rules (see :func:`cendat.contracts.split_problems`): an explicit
    split divides its codes; a carve-out makes children for patterns inside
    it and a remainder that excludes them; a refinement lists, on a recorded
    lookup's authority, one child per code found at its first wildcard
    position (``found_by`` names that lookup).
    """

    id: str
    target: int
    clauses: tuple
    path: tuple
    codes: Any
    asserted: tuple = ()
    split_from: Optional[str] = None
    state: str = "resolved"
    reason: Optional[E.Issue] = None
    #: On a child of a refinement: the lookup work whose reply listed it.
    found_by: Optional[str] = None
    excluding: tuple = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.id, str) and PARTITION_ID_RE.fullmatch(self.id) is not None, "Partition.id is a partition id")
        _nonneg_int(self.target, "Partition.target")
        clauses = _tuple(self.clauses, "Partition.clauses")
        _require(len(clauses) > 0 and all(_is_int(c) and c >= 0 for c in clauses), "Partition.clauses holds clause indices")
        requestable = self.state == "resolved"
        path = _path(self.path, "Partition.path", innermost=requestable)
        codes = _codes(self.codes, "Partition.codes")
        _require(
            codes is ALL or not requestable or all(c is not ALL for _, c in path),
            "Partition: explicit target codes need an explicit parent path",
        )
        asserted = _asserted(self.asserted, path, codes, "Partition.asserted")
        excluding = _excluding(self.excluding, path, codes, "Partition.excluding")
        _require(
            self.split_from is None or (isinstance(self.split_from, str) and PARTITION_ID_RE.fullmatch(self.split_from) is not None),
            "Partition.split_from is a partition id or None",
        )
        _require(
            self.found_by is None or (isinstance(self.found_by, str) and WORK_ID_RE.fullmatch(self.found_by) is not None),
            "Partition.found_by is a work id or None",
        )
        _require(self.found_by is None or self.split_from is not None, "only a split child is found by a lookup")
        _require(self.state in PARTITION_STATES, f"Partition.state is one of {PARTITION_STATES}")
        _require(self.reason is None or isinstance(self.reason, E.Issue), "Partition.reason is an Issue or None")
        _require(self.state != "unresolved" or self.reason is not None, "an unresolved partition has a reason")
        _require(self.state != "resolved" or self.reason is None, "a resolved partition has no reason")
        object.__setattr__(self, "clauses", clauses)
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "codes", codes)
        object.__setattr__(self, "asserted", asserted)
        object.__setattr__(self, "excluding", excluding)

    def sort_key(self) -> tuple:
        """Target, then path (codes in text order, wildcard last)."""
        return (self.target, tuple((name, code_sort_key(code)) for name, code in self.path))

    @property
    def names(self) -> tuple:
        """The names of the path's levels."""
        return tuple(name for name, _ in self.path)

    def bases(self) -> tuple:
        """The partition's own patterns: its path's values and one target
        code each (or ``ALL``)."""
        values = tuple(code for _, code in self.path)
        if self.codes is ALL:
            return (values + (ALL,),)
        return tuple(values + (code,) for code in self.codes)

    @property
    def requestable(self) -> bool:
        """Whether the partition's shape can be asked for as it is: wildcards
        innermost, explicit codes only under an explicit path."""
        return all(is_prefix_pattern(b) for b in self.bases())

    def to_json(self) -> dict:
        out = {
            "id": self.id,
            "target": self.target,
            "clauses": list(self.clauses),
            "path": path_to_json(self.path),
            "codes": codes_to_json(self.codes),
            "asserted": [[code_to_json(c) for c in a] for a in self.asserted],
            "split_from": self.split_from,
            "state": self.state,
            "reason": None if self.reason is None else self.reason.to_json(),
        }
        if self.found_by is not None:  # written only when set, so other digests are unchanged
            out["found_by"] = self.found_by
        if self.excluding:  # written only when set, so other digests are unchanged
            out["excluding"] = [[code_to_json(c) for c in e] for e in self.excluding]
        return out


# --------------------------------------------------------------------------
# Requests and replies
# --------------------------------------------------------------------------


def _policy_error(message: str) -> E.TransportPolicyError:
    return E.TransportPolicyError(E.Issue(code=E.TRANSPORT_POLICY, message=message))


def is_safe_name(value: Any) -> bool:
    """A plain name (letters, digits, underscore) that is not ``key`` in any
    case: what every free-text name of a request may be."""
    return is_name(value) and value.lower() != "key"


def _safe_level_name(value: Any) -> bool:
    return (
        is_level_name(value)
        and not _UNSAFE_NAME_RE.search(value)
        and "//" not in value
        and value.strip().lower() != "key"
    )


def _predicate(value: Any, what: str) -> tuple:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise _policy_error(f"{what} is (level name, codes or ALL).")
    name, codes = value
    if not _safe_level_name(name):
        raise _policy_error(f"{what} names a level that is not a plain level name.")
    if codes is not ALL:
        if not isinstance(codes, (tuple, list)) or not codes or not all(is_code(c) for c in codes):
            raise _policy_error(f"{what} holds ALL or one or more codes.")
        codes = tuple(codes)
    return (name, codes)


#: The fields and operators a boundary filter (:class:`TigerWhere`) can be
#: written with: the shapes the boundary service answered right every time
#: it was measured. A list or a prefix of ``GEOID``; one ``STATE`` or a
#: list of them. Nothing else can be written: a list of ``COUNTY`` codes,
#: and any condition on ``TRACT`` (a list or a single code), were answered
#: with a wrong subset of the features, with HTTP 200 and no sign.
WHERE_SHAPES = (("GEOID", "in"), ("GEOID", "like"), ("STATE", "eq"), ("STATE", "in"))
#: The steps the boundary service may be asked to simplify shapes by
#: (``maxAllowableOffset``, in degrees, as text so that it is written as
#: given).
TIGER_STEPS = ("0.0001", "0.0005", "0.002")
#: The most values one boundary filter holds (the URL's length bounds it
#: long before this).
MAX_WHERE_VALUES = 100_000
_GEOID_TEXT_RE = re.compile(r"[0-9A-Za-z]{1,40}")
_STATE_TEXT_RE = re.compile(r"[0-9]{2}")


@dataclass(frozen=True, slots=True, kw_only=True)
class TigerWhere:
    """The filter of a boundary query, in one of :data:`WHERE_SHAPES`:
    ``GEOID IN ('a','b')``, ``GEOID LIKE 'prefix%'``, ``STATE='44'`` or
    ``STATE IN ('08','44')``.

    ``values`` are validated text: an identifier is ASCII letters and
    digits only (so a prefix can hold no wildcard of ``LIKE``), and a state
    is exactly two digits (an unpadded code matched nothing and said
    nothing when measured). ``like`` and ``eq`` take exactly one value;
    ``in`` one or more, each once. Nothing a caller gives is ever written
    into the filter except these values, between quotes."""

    field: str
    op: str
    values: tuple

    def __post_init__(self) -> None:
        if (self.field, self.op) not in WHERE_SHAPES:
            raise _policy_error("A boundary filter is GEOID IN, GEOID LIKE a prefix, STATE = or STATE IN; no other field.")
        values = self.values
        if isinstance(values, str) or not isinstance(values, (tuple, list)) or not values:
            raise _policy_error("A boundary filter holds one or more values.")
        values = tuple(values)
        pattern = _GEOID_TEXT_RE if self.field == "GEOID" else _STATE_TEXT_RE
        if not all(isinstance(v, str) and pattern.fullmatch(v) is not None for v in values):
            raise _policy_error("A boundary filter's values are identifiers of letters and digits, or two-digit states.")
        if self.op in ("like", "eq") and len(values) != 1:
            raise _policy_error("A boundary filter by prefix or by one state holds exactly one value.")
        if len(values) > MAX_WHERE_VALUES or len(set(values)) != len(values):
            raise _policy_error(f"A boundary filter holds each value once, at most {MAX_WHERE_VALUES:,} of them.")
        object.__setattr__(self, "values", values)

    def text(self) -> str:
        """The ``where`` clause, as it is sent."""
        if self.op == "like":
            return f"{self.field} LIKE '{self.values[0]}%'"
        if self.op == "eq":
            return f"{self.field}='{self.values[0]}'"
        quoted = ",".join("'" + v + "'" for v in self.values)
        return f"{self.field} IN ({quoted})"

    def to_json(self) -> dict:
        return {"field": self.field, "op": self.op, "values": list(self.values)}


@dataclass(frozen=True, slots=True, kw_only=True)
class TigerQuery:
    """The parts of a TIGERweb request: service, layer, filter terms, the
    fields to return, the ordering field and the page.

    ``filters`` are ``(field, codes)`` pairs, built only from validated
    codes. Every name (service, filter field, returned field, ordering
    field) is a plain name and never ``key``. ``out_fields`` is written to
    JSON only when set.

    **A query of the boundary service** names its ``folder`` (``TIGERweb``,
    or a ``Generalized_…`` folder of cartographic shapes; a plain name). It
    is the only form that may carry the parts below, and it cannot carry
    ``filters``: its filter is ``where``, a :class:`TigerWhere`, so a list
    of counties or a condition on tracts cannot be written for it.

    * ``where``: the filter (None: every feature);
    * ``step``: the service's simplification, one of :data:`TIGER_STEPS`
      (``maxAllowableOffset`` in degrees), or None for full shapes;
    * ``return_geometry``: False asks for attributes only.

    A query without a folder is written exactly as before (the folder
    ``TIGERweb``, ``filters`` as ``IN`` lists, the server time limit); the
    new parts are written to JSON only when set, so its digest is the same.
    """

    service: Optional[str] = None
    layer: Optional[int] = None
    filters: tuple = ()
    order_by: Optional[str] = None
    offset: int = 0
    page_size: Optional[int] = None
    out_fields: tuple = ()
    folder: Optional[str] = None
    where: Optional[TigerWhere] = None
    step: Optional[str] = None
    return_geometry: bool = True

    def __post_init__(self) -> None:
        if self.folder is not None and not is_safe_name(self.folder):
            raise _policy_error("A TIGERweb folder is named by letters, digits and underscores only, and is not 'key'.")
        if self.folder is None and (self.where is not None or self.step is not None or self.return_geometry is not True):
            raise _policy_error("A filter by GEOID or STATE, a step and attributes alone belong to a query that names its folder.")
        if self.where is not None and not isinstance(self.where, TigerWhere):
            raise _policy_error("A boundary query's filter is a TigerWhere.")
        if self.folder is not None and self.filters:
            raise _policy_error("A boundary query that names its folder filters by its TigerWhere only.")
        if self.step is not None and self.step not in TIGER_STEPS:
            raise _policy_error(f"A boundary step is one of {', '.join(TIGER_STEPS)} degrees.")
        if not isinstance(self.return_geometry, bool):
            raise _policy_error("A boundary query's return_geometry is True or False.")
        if self.service is not None and not is_safe_name(self.service):
            raise _policy_error("A TIGERweb service is named by letters, digits and underscores only, and is not 'key'.")
        if self.layer is not None and not (_is_int(self.layer) and 0 <= self.layer <= 9999):
            raise _policy_error("A TIGERweb layer is a whole number from 0 to 9999.")
        filters = self.filters
        if not isinstance(filters, (tuple, list)):
            raise _policy_error("TIGERweb filters are (field, codes) pairs.")
        out = []
        for pair in filters:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2 or not is_safe_name(pair[0]):
                raise _policy_error("A TIGERweb filter is (field name, codes); the field is a plain name, not 'key'.")
            codes = pair[1]
            if not isinstance(codes, (tuple, list)) or not codes or not all(is_code(c) for c in codes):
                raise _policy_error("A TIGERweb filter holds one or more codes.")
            out.append((pair[0], tuple(codes)))
        if len({f for f, _ in out}) != len(out):
            raise _policy_error("A TIGERweb query filters each field once.")
        if self.order_by is not None and not is_safe_name(self.order_by):
            raise _policy_error("A TIGERweb ordering field is a plain name, not 'key'.")
        fields = self.out_fields
        if isinstance(fields, str) or not isinstance(fields, (tuple, list)) or not all(is_safe_name(f) for f in fields):
            raise _policy_error("TIGERweb fields to return are plain names, none of them 'key'.")
        if len(set(fields)) != len(fields):
            raise _policy_error("A TIGERweb query names each field to return once.")
        if not (_is_int(self.offset) and self.offset >= 0):
            raise _policy_error("A TIGERweb offset is a non-negative whole number.")
        if self.page_size is not None and not (_is_int(self.page_size) and self.page_size > 0):
            raise _policy_error("A TIGERweb page size is a positive whole number.")
        object.__setattr__(self, "filters", tuple(out))
        object.__setattr__(self, "out_fields", tuple(fields))

    def to_json(self) -> dict:
        out = {
            "service": self.service,
            "layer": self.layer,
            "filters": [[f, list(c)] for f, c in self.filters],
            "order_by": self.order_by,
            "offset": self.offset,
            "page_size": self.page_size,
        }
        if self.out_fields:  # written only when set, so other digests are unchanged
            out["out_fields"] = list(self.out_fields)
        if self.folder is not None:  # the boundary service's parts, likewise
            out["folder"] = self.folder
            out["where"] = None if self.where is None else self.where.to_json()
            out["step"] = self.step
            out["return_geometry"] = self.return_geometry
        return out


@dataclass(frozen=True, slots=True, kw_only=True)
class Request:
    """One request, as an endpoint kind and validated parts.

    The transport builds the URL from a fixed template per endpoint. Nothing
    here can name a URL, a host, a path fragment or a parameter called
    ``key``; anything that tries raises
    :class:`~.errors.TransportPolicyError`.
    """

    endpoint: str
    product: Optional[ProductRef] = None
    group: Optional[str] = None
    get: tuple = ()
    for_: Optional[tuple] = None
    in_: tuple = ()
    tiger: Optional[TigerQuery] = None

    def __post_init__(self) -> None:
        if self.endpoint not in ENDPOINTS:
            raise _policy_error("A request names one of the approved endpoint kinds.")
        tiger_kind = self.endpoint.startswith("tiger_")
        if self.product is not None and not isinstance(self.product, ProductRef):
            raise _policy_error("A request's product is a ProductRef.")
        if (self.product is None) != (self.endpoint == "catalog" or tiger_kind):
            raise _policy_error(f"A {E.quoted(self.endpoint)} request {'needs' if self.product is None else 'takes no'} product.")
        if self.group is not None and not is_safe_name(self.group):
            raise _policy_error("A request's group is a plain name, not 'key'.")
        if self.endpoint == "group" and self.group is None:
            raise _policy_error("A 'group' request names its group.")
        if self.group is not None and self.endpoint not in ("group", "data"):
            raise _policy_error(f"A {E.quoted(self.endpoint)} request takes no group.")
        get = self.get
        if isinstance(get, str) or not isinstance(get, (tuple, list)):
            raise _policy_error("A request's 'get' is a sequence of names.")
        if not all(is_safe_name(g) for g in get):
            raise _policy_error("A request's 'get' holds plain names only, none of them 'key'.")
        if len(set(get)) != len(get):
            raise _policy_error("A request's 'get' names each column once.")
        for_ = None if self.for_ is None else _predicate(self.for_, "A request's 'for'")
        in_ = self.in_
        if not isinstance(in_, (tuple, list)):
            raise _policy_error("A request's 'in' is a sequence of (level name, codes) pairs.")
        in_ = tuple(_predicate(p, "A request's 'in'") for p in in_)
        if len({n for n, _ in in_}) != len(in_) or (for_ is not None and for_[0] in {n for n, _ in in_}):
            raise _policy_error("A request names each level once.")
        if self.endpoint == "data":
            if for_ is None:
                raise _policy_error("A 'data' request names its level in 'for'.")
            if not get and self.group is None:
                raise _policy_error("A 'data' request asks for columns or a group.")
        elif get or for_ is not None or in_:
            raise _policy_error(f"A {E.quoted(self.endpoint)} request takes no 'get', 'for' or 'in'.")
        if self.tiger is not None and not isinstance(self.tiger, TigerQuery):
            raise _policy_error("A request's TIGERweb part is a TigerQuery.")
        if tiger_kind != (self.tiger is not None) and self.endpoint not in ("tiger_services", "tiger_root"):
            raise _policy_error(f"A {E.quoted(self.endpoint)} request {'needs' if tiger_kind else 'takes no'} TIGERweb part.")
        if self.endpoint in ("tiger_services", "tiger_root") and self.tiger is not None:
            raise _policy_error(f"A {E.quoted(self.endpoint)} request takes no TIGERweb part.")
        if self.endpoint == "tiger_folder" and (self.tiger.folder is None or self.tiger.service is not None
                                                or self.tiger.layer is not None):
            raise _policy_error("A 'tiger_folder' request names its folder and nothing else.")
        if self.endpoint in ("tiger_layers", "tiger_count", "tiger_query") and self.tiger.service is None:
            raise _policy_error(f"A {E.quoted(self.endpoint)} request names its service.")
        if self.endpoint in ("tiger_count", "tiger_query") and self.tiger.layer is None:
            raise _policy_error(f"A {E.quoted(self.endpoint)} request names its layer.")
        object.__setattr__(self, "get", tuple(get))
        object.__setattr__(self, "for_", for_)
        object.__setattr__(self, "in_", in_)

    @property
    def keyed(self) -> bool:
        """Whether the transport attaches the key: data requests only."""
        return self.endpoint == "data"

    def to_json(self) -> dict:
        return {
            "endpoint": self.endpoint,
            "product": None if self.product is None else self.product.to_json(),
            "group": self.group,
            "get": list(self.get),
            "for": None if self.for_ is None else [self.for_[0], codes_to_json(self.for_[1])],
            "in": [[n, codes_to_json(c)] for n, c in self.in_],
            "tiger": None if self.tiger is None else self.tiger.to_json(),
        }


#: How many rows :meth:`ReplyTable.batches` gives at a time, at most.
REPLY_BATCH_ROWS = 256


class ReplyTable:
    """The table a data reply holds: a header and rows of text or ``None``.
    An immutable value, in one of two forms that read the same:

    * **rows**: ``ReplyTable(header=…, rows=…)`` holds a tuple of rows, each
      checked here (scripted and injected transports, tests, small tables);
    * **body**: :meth:`from_body` holds the reply's body, already checked by
      the decoder that made it (:func:`cendat.engine.replies.decode_reply`),
      its header and its number of rows; its rows are parsed from the body
      again each time they are read. Holding one costs its body (the bytes
      the transport read) and nothing for its rows.

    Read the rows by :meth:`batches`, tuples of at most
    :data:`REPLY_BATCH_ROWS` rows, as often as wanted: a reader builds one
    batch at a time. :attr:`rows` gives every row as one tuple, for code
    that wants them all; on a table backed by its body it builds every row
    as Python objects, which costs several times the body (5 to 7 times for
    an ordinary table, more for one of tiny cells), and keeps nothing.
    :attr:`n_rows` is the number of rows, known without reading them.

    Equality, hashing and ``repr`` are by header and rows, whatever the
    form (``repr`` builds every row).

    Not to be confused with a tabulation
    (:class:`~cendat.contracts.convert.Tabulation`), which is what
    ``Result.tabulate`` computes."""

    __slots__ = ("header", "_rows", "_body", "_n_rows", "_read")

    def __init__(self, *, header: Any, rows: Any) -> None:
        header = _table_header(header)
        rows = tuple(tuple(r) for r in _tuple(rows, "ReplyTable.rows"))
        for row in rows:
            _require(len(row) == len(header), "every row of a table is as long as its header")
            _require(all(c is None or isinstance(c, str) for c in row), "a table cell is text or None")
        _set_table(self, header, rows, None, len(rows), None)

    @classmethod
    def from_body(cls, *, header: Any, n_rows: int, body: Any, read: Any) -> "ReplyTable":
        """A table backed by its reply's body: ``body`` (``bytes``, or a
        read-only ``memoryview``) whose rows ``read(body)`` gives, an
        iterator of tuples of rows (each a tuple of text or ``None``, as long
        as ``header``), ``n_rows`` of them in all, the same each time. The
        caller has checked the body whole before this; nothing of it is
        checked here but the types."""
        header = _table_header(header)
        _nonneg_int(n_rows, "ReplyTable.n_rows")
        _require(isinstance(body, bytes) or (isinstance(body, memoryview) and body.readonly),
                 "a table's body is bytes or a read-only view")
        _require(callable(read), "a table backed by its body has a reader")
        table = object.__new__(cls)
        _set_table(table, header, None, body, n_rows, read)
        return table

    @property
    def rows(self) -> tuple:
        """Every row, as one tuple (see the class docstring for its cost)."""
        if self._rows is not None:
            return self._rows
        return tuple(row for batch in self._read(self._body) for row in batch)

    @property
    def n_rows(self) -> int:
        """How many rows the table holds."""
        return self._n_rows

    @property
    def body_backed(self) -> bool:
        """Whether the table is backed by its reply's body."""
        return self._body is not None

    @property
    def body_bytes(self) -> int:
        """The bytes of the body a table backed by its body holds (0 for a
        table of rows)."""
        return 0 if self._body is None else len(self._body)

    def batches(self) -> Iterator[tuple]:
        """The rows, in order, as tuples of at most :data:`REPLY_BATCH_ROWS`
        rows; a new iterator each call."""
        if self._rows is None:
            return iter(self._read(self._body))
        rows = self._rows
        return (rows[i:i + REPLY_BATCH_ROWS] for i in range(0, len(rows), REPLY_BATCH_ROWS))

    def _each(self) -> Iterator[tuple]:
        for batch in self.batches():
            yield from batch

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, ReplyTable):
            return NotImplemented
        if self is other:
            return True
        if self.header != other.header or self._n_rows != other._n_rows:
            return False
        if self._rows is not None and other._rows is not None:
            return self._rows == other._rows
        if self._body is not None and other._body is not None and self._read is other._read and self._body == other._body:
            return True
        return all(a == b for a, b in zip(self._each(), other._each()))

    def __hash__(self) -> int:
        return hash((self.header, self._n_rows))

    def __repr__(self) -> str:
        return f"ReplyTable(header={self.header!r}, rows={self.rows!r})"

    def __setattr__(self, name: str, value: Any) -> None:
        raise FrozenInstanceError(f"cannot assign to field {name!r}")

    def __delattr__(self, name: str) -> None:
        raise FrozenInstanceError(f"cannot delete field {name!r}")

    def __reduce__(self) -> tuple:
        if self._rows is not None:
            return (_table_of_rows, (self.header, self._rows))
        return (_table_of_body, (self.header, self._n_rows, bytes(self._body), self._read))


def _table_header(header: Any) -> tuple:
    header = _tuple(header, "ReplyTable.header")
    _require(len(header) > 0 and all(isinstance(h, str) for h in header), "ReplyTable.header holds column names")
    return header


def _set_table(table: ReplyTable, header: tuple, rows: Optional[tuple], body: Any, n_rows: int, read: Any) -> None:
    for name, value in (("header", header), ("_rows", rows), ("_body", body), ("_n_rows", n_rows), ("_read", read)):
        object.__setattr__(table, name, value)


def _table_of_rows(header: tuple, rows: tuple) -> ReplyTable:
    return ReplyTable(header=header, rows=rows)


def _table_of_body(header: tuple, n_rows: int, body: bytes, read: Any) -> ReplyTable:
    return ReplyTable.from_body(header=header, n_rows=n_rows, body=body, read=read)


@dataclass(frozen=True, slots=True, kw_only=True)
class FailureInfo:
    """Why a send failed: a failure kind, newly written text, and whether
    trying again can help."""

    kind: str
    reason: str
    retryable: bool = False

    def __post_init__(self) -> None:
        _require(self.kind in E.FAILURE_KINDS, "FailureInfo.kind is a known failure kind")
        _require(isinstance(self.reason, str), "FailureInfo.reason is text")
        _require(isinstance(self.retryable, bool), "FailureInfo.retryable is a bool")


@dataclass(frozen=True, slots=True, kw_only=True)
class Reply:
    """What one send returned, an immutable value.

    ``outcome`` is one of :data:`REPLY_OUTCOMES`. A ``table`` reply holds
    its :class:`ReplyTable`, which may have a header and no rows (an HTTP
    200 table without data: its header is checked before anything settles
    as empty); an ``empty`` reply is HTTP 204 only, and holds nothing. A
    ``table`` or ``document`` reply with a status has status 200. A
    ``document`` reply holds its parsed JSON, made
    immutable (mappings become read-only, lists tuples); every failed
    outcome its :class:`FailureInfo`, whose ``retryable`` agrees with the
    outcome (true exactly for ``retryable``). ``key_refused`` is always kind
    ``invalid_key``. ``retry_after`` (seconds the service asked to wait) is
    set only on a ``retryable`` reply. ``bytes`` counts the reply body after
    decompression; ``seconds`` the time from sending to the last byte.
    """

    outcome: str
    status: Optional[int] = None
    table: Optional[ReplyTable] = None
    document: Any = None
    failure: Optional[FailureInfo] = None
    bytes: int = 0
    seconds: float = 0.0
    retry_after: Optional[float] = None

    def __post_init__(self) -> None:
        _require(self.outcome in REPLY_OUTCOMES, f"Reply.outcome is one of {REPLY_OUTCOMES}")
        _require(self.status is None or _is_int(self.status), "Reply.status is an int or None")
        _require((self.table is not None) == (self.outcome == "table"), "a reply has a table exactly when its outcome is 'table'")
        _require(self.table is None or isinstance(self.table, ReplyTable), "Reply.table is a ReplyTable")
        _require((self.document is not None) == (self.outcome == "document"), "a reply has a document exactly when its outcome is 'document'")
        _require(self.outcome != "empty" or self.status == 204,
                 "an 'empty' reply is HTTP 204; an HTTP 200 table with a header and no rows is a 'table' reply")
        _require(self.outcome not in ("table", "document") or self.status in (None, 200), "a 'table' or 'document' reply is HTTP 200")
        failed = self.outcome in FAILED_OUTCOMES
        _require((self.failure is not None) == failed, "a reply has a failure exactly when its outcome is a failure")
        _require(self.failure is None or isinstance(self.failure, FailureInfo), "Reply.failure is a FailureInfo")
        if self.failure is not None:
            _require(self.failure.retryable == (self.outcome == "retryable"), "a failure is retryable exactly when the outcome is 'retryable'")
            _require((self.failure.kind == "invalid_key") == (self.outcome == "key_refused"), "the API refusing the key is kind 'invalid_key', and only that")
        _nonneg_int(self.bytes, "Reply.bytes")
        _require(_finite_nonneg(self.seconds), "Reply.seconds is a finite, non-negative number")
        _require(self.retry_after is None or _finite_nonneg(self.retry_after), "Reply.retry_after is None or a finite, non-negative number")
        _require(self.retry_after is None or self.outcome == "retryable", "only a retryable reply asks for a wait")
        if self.document is not None:
            object.__setattr__(self, "document", freeze_json(self.document))

    @property
    def failed(self) -> bool:
        """Whether the send failed (any outcome that carries a failure)."""
        return self.outcome in FAILED_OUTCOMES

    @property
    def rows_empty(self) -> bool:
        """Whether the reply holds no data: HTTP 204, or a table with a
        header and no rows (whose header must still be checked)."""
        return self.outcome == "empty" or (self.outcome == "table" and self.table.n_rows == 0)


def _finite_nonneg(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


# --------------------------------------------------------------------------
# Work
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Expansion:
    """A kind of work the executor may add at run time for a planned item,
    with the item's allowance: the most work items (joins included) it may
    admit for everything descended from that item, counted as admitted, not
    as asked for. An item naming several kinds has one allowance shared by
    all of them (the largest limit it names)."""

    kind: str
    limit: int

    def __post_init__(self) -> None:
        _require(self.kind in EXPANSION_KINDS, f"Expansion.kind is one of {EXPANSION_KINDS}")
        _nonneg_int(self.limit, "Expansion.limit")

    def to_json(self) -> dict:
        return {"kind": self.kind, "limit": self.limit}


@dataclass(frozen=True, slots=True, kw_only=True)
class Expectation:
    """What a reply to a work item must hold: its columns, its level, the
    parent path and codes asked, and the codes asserted under a wildcard."""

    columns: tuple = ()
    level: Optional[LevelRef] = None
    path: tuple = ()
    codes: Any = None
    asserted: tuple = ()

    def __post_init__(self) -> None:
        columns = _tuple(self.columns, "Expectation.columns")
        _require(all(isinstance(c, str) and c for c in columns), "Expectation.columns holds names")
        _require(self.level is None or isinstance(self.level, LevelRef), "Expectation.level is a LevelRef or None")
        path = _path(self.path, "Expectation.path")
        codes = _codes(self.codes, "Expectation.codes", nullable=True)
        asserted = _asserted(self.asserted, path, ALL if codes is None else codes, "Expectation.asserted")
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "codes", codes)
        object.__setattr__(self, "asserted", asserted)

    def to_json(self) -> dict:
        return {
            "columns": list(self.columns),
            "level": None if self.level is None else self.level.to_json(),
            "path": path_to_json(self.path),
            "codes": None if self.codes is None else codes_to_json(self.codes),
            "asserted": [[code_to_json(c) for c in a] for a in self.asserted],
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class Work:
    """Something to do for one or more partitions.

    ``join`` and ``geometry_join`` combine other work and send nothing; every
    other kind carries its :class:`Request`.
    """

    id: str
    kind: str
    partitions: tuple
    parent: Optional[str] = None
    depends_on: tuple = ()
    request: Optional[Request] = None
    expects: Expectation = Expectation()
    may_expand: tuple = ()
    #: Kept for reading older documents: fragments are for inspection only,
    #: and a join that names any is not evidence of its leaf's data
    #: (:func:`~.ledger_rules.join_problems`). Engines leave it empty.
    fragments: tuple = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.id, str) and WORK_ID_RE.fullmatch(self.id) is not None, "Work.id is a work id")
        fragments = _ids(self.fragments, FRAGMENT_ID_RE, "Work.fragments")
        _require(len(set(fragments)) == len(fragments), "Work.fragments names each fragment once")
        _require(not fragments or self.kind == "join", "only a join combines kept fragments")
        object.__setattr__(self, "fragments", fragments)
        _require(self.kind in WORK_KINDS, f"Work.kind is one of {WORK_KINDS}")
        partitions = _ids(self.partitions, PARTITION_ID_RE, "Work.partitions")
        _require(len(partitions) > 0, "Work serves at least one partition")
        _require(self.parent is None or (isinstance(self.parent, str) and WORK_ID_RE.fullmatch(self.parent) is not None), "Work.parent is a work id or None")
        depends_on = _ids(self.depends_on, WORK_ID_RE, "Work.depends_on")
        _require(self.id not in depends_on and self.id != self.parent, "Work cannot depend on or expand from itself")
        if self.kind in ("join", "geometry_join"):
            _require(self.request is None, f"{E.shown_text(self.kind)} work sends nothing")
            _require(len(depends_on) > 0, f"{E.shown_text(self.kind)} work depends on the work it combines")
        else:
            _require(isinstance(self.request, Request), f"{E.shown_text(self.kind)} work carries a Request")
            _require(self.request.endpoint in _REQUEST_ENDPOINT[self.kind], f"{E.shown_text(self.kind)} work sends a {_REQUEST_ENDPOINT[self.kind][0]!r} request")
        _require(isinstance(self.expects, Expectation), "Work.expects is an Expectation")
        may_expand = _tuple(self.may_expand, "Work.may_expand")
        _require(all(isinstance(x, Expansion) for x in may_expand), "Work.may_expand holds Expansion")
        _require(len({x.kind for x in may_expand}) == len(may_expand), "Work.may_expand names each kind once")
        object.__setattr__(self, "partitions", partitions)
        object.__setattr__(self, "depends_on", depends_on)
        object.__setattr__(self, "may_expand", may_expand)

    def to_json(self) -> dict:
        out = {
            "id": self.id,
            "kind": self.kind,
            "partitions": list(self.partitions),
            "parent": self.parent,
            "depends_on": list(self.depends_on),
            "request": None if self.request is None else self.request.to_json(),
            "expects": self.expects.to_json(),
            "may_expand": [x.to_json() for x in self.may_expand],
        }
        if self.fragments:  # written only when set, so other digests are unchanged
            out["fragments"] = list(self.fragments)
        return out


# --------------------------------------------------------------------------
# Policy, estimates, plan
# --------------------------------------------------------------------------


def _setting(problems: E.Problems, name: str, value: Any, low: int, high: int) -> None:
    if not _is_int(value) or not low <= value <= high:
        problems.add(E.SETTINGS_OUT_OF_RANGE, f"{name} is a whole number from {low:,} to {high:,}.", path=(name,), value=value)


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanPolicy:
    """The planner's rules: URL budget, column limit and geometry page size.

    Target codes under one path are batched up to the URL budget (at most
    :data:`MAX_URL_BUDGET` bytes, 7,000; 4,000 by default), and never more
    than 1,000 to a request whatever the budget.
    ``batch_inner_parent`` stays empty: batching a wildcard level under a
    list of parent codes would make one request serve several partitions,
    so it is not available, and a non-empty value is refused."""

    version: int = 1
    url_budget: int = 4000
    max_columns: int = 50
    batch_inner_parent: tuple = ()
    page_size: int = 1000

    def __post_init__(self) -> None:
        problems = E.Problems("settings")
        _setting(problems, "version", self.version, 1, 1_000_000)
        _setting(problems, "url_budget", self.url_budget, 256, MAX_URL_BUDGET)
        _setting(problems, "max_columns", self.max_columns, 1, 50)
        _setting(problems, "page_size", self.page_size, 1, 100_000)
        pairs = self.batch_inner_parent
        if not isinstance(pairs, (tuple, list)) or not all(
            isinstance(p, (tuple, list)) and len(p) == 2 and all(is_level_name(x) for x in p) for p in pairs
        ):
            problems.add(E.SETTINGS_OUT_OF_RANGE, "batch_inner_parent holds (parent, level) name pairs.", path=("batch_inner_parent",), value=pairs)
        elif pairs:
            problems.add(
                E.SETTINGS_OUT_OF_RANGE,
                "Batching a wildcard level under a list of parent codes is not available: such a request would serve "
                "several partitions, and each request serves one. Leave batch_inner_parent empty.",
                path=("batch_inner_parent",),
                value=pairs,
            )
        problems.raise_if_any()
        object.__setattr__(self, "batch_inner_parent", tuple(dict.fromkeys(tuple(p) for p in pairs)))

    def to_json(self) -> dict:
        return {
            "version": self.version,
            "url_budget": self.url_budget,
            "max_columns": self.max_columns,
            "batch_inner_parent": [list(p) for p in self.batch_inner_parent],
            "page_size": self.page_size,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanEstimates:
    """Requests known exactly (one first send for every planned item that
    sends: what a run makes when nothing is resent and nothing is added),
    requests including what may be added at run time (the exact ones plus
    every planned item's allowance of expansion, counted in work items, so a
    bound on first sends), and estimated features and bytes where known."""

    requests_exact: int = 0
    requests_estimated: int = 0
    features: Optional[int] = None
    bytes: Optional[int] = None

    def __post_init__(self) -> None:
        _nonneg_int(self.requests_exact, "PlanEstimates.requests_exact")
        _nonneg_int(self.requests_estimated, "PlanEstimates.requests_estimated")
        _require(self.requests_estimated >= self.requests_exact, "estimated requests include the exact ones")
        _require(self.features is None or (_is_int(self.features) and self.features >= 0), "PlanEstimates.features is None or a non-negative int")
        _require(self.bytes is None or (_is_int(self.bytes) and self.bytes >= 0), "PlanEstimates.bytes is None or a non-negative int")

    def to_json(self) -> dict:
        return {
            "requests_exact": self.requests_exact,
            "requests_estimated": self.requests_estimated,
            "features": self.features,
            "bytes": self.bytes,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanSummary:
    """The counts a front end shows for a plan: what was already sent to
    resolve it (``resolve_sends``: metadata and lookups, resends included;
    ``lookups_sent`` the lookups among them), the work planned by kind
    (``work_by_kind``, joins included; ``requests_by_kind`` only what sends),
    and ``sends_ceiling``, the most sends a run of it can still make with the
    ``retries`` the summary was made for (every planned send and everything
    expansion may add, each with its resends). A run enforces that ceiling,
    so it holds."""

    requests_by_kind: tuple
    requests_exact: int
    requests_estimated: int
    data_requests: int
    lookups_sent: int
    unplanned_partitions: int
    warnings: int
    work_by_kind: tuple = ()
    resolve_sends: int = 0
    sends_ceiling: int = 0
    retries: int = DEFAULT_RETRIES


@dataclass(frozen=True, slots=True, kw_only=True)
class Plan:
    """The preview, and exactly what a run executes.

    ``lookups_sent`` and ``resolve_sends`` are history (how many lookups,
    and how many sends of every kind, resolving made), not plan: they are
    kept for the summary and left out of :meth:`digest`, so two previews of
    one query have one digest.
    """

    schema: int = PLAN_SCHEMA
    query: Query
    query_digest: str
    catalog_generation: int
    policy: PlanPolicy = PlanPolicy()
    capability_version: int = 0
    intents: tuple
    columns: tuple
    partitions: tuple
    work: tuple
    warnings: tuple = ()
    estimates: PlanEstimates = PlanEstimates()
    lookups_sent: int = 0
    resolve_sends: int = 0

    def __post_init__(self) -> None:
        _require(self.schema == PLAN_SCHEMA, f"Plan.schema is {PLAN_SCHEMA}")
        _require(isinstance(self.query, Query), "Plan.query is a Query")
        _require(self.query_digest == self.query.digest(), "Plan.query_digest is the query's digest")
        _nonneg_int(self.catalog_generation, "Plan.catalog_generation")
        _require(isinstance(self.policy, PlanPolicy), "Plan.policy is a PlanPolicy")
        _nonneg_int(self.capability_version, "Plan.capability_version")
        n_targets = len(self.query.targets)
        n_clauses = len(self.query.scope)

        intents = _tuple(self.intents, "Plan.intents")
        _require(all(isinstance(i, Intent) for i in intents), "Plan.intents holds Intent")
        _require(sorted(i.target for i in intents) == list(range(n_targets)), "Plan has one intent per target")
        _require(len({i.id for i in intents}) == len(intents), "Plan intent ids are unique")
        _require(all(c < n_clauses for i in intents for c in i.clauses), "an intent names clauses of the query")

        columns = tuple(_tuple(c, "Plan.columns entry") for c in _tuple(self.columns, "Plan.columns"))
        _require(len(columns) == n_targets, "Plan.columns has one entry per target")
        _require(all(isinstance(n, str) for c in columns for n in c), "Plan.columns holds names")

        partitions = _tuple(self.partitions, "Plan.partitions")
        _require(all(isinstance(p, Partition) for p in partitions), "Plan.partitions holds Partition")
        pids = [p.id for p in partitions]
        _require(len(set(pids)) == len(pids), "Plan partition ids are unique")
        _require(all(p.target < n_targets for p in partitions), "a partition names a target of the query")
        _require(all(c < n_clauses for p in partitions for c in p.clauses), "a partition names clauses of the query")
        known_p = set(pids)
        _require(all(p.split_from is None or p.split_from in known_p for p in partitions), "a split partition names a partition of the plan")

        work = _tuple(self.work, "Plan.work")
        _require(all(isinstance(w, Work) for w in work), "Plan.work holds Work")
        wids = [w.id for w in work]
        _require(len(set(wids)) == len(wids), "Plan work ids are unique")
        known_w = set(wids)
        for w in work:
            _require(all(p in known_p for p in w.partitions), f"work {w.id} serves partitions of the plan")
            _require(all(d in known_w for d in w.depends_on), f"work {w.id} depends on work of the plan")
            _require(w.parent is None or w.parent in known_w, f"work {w.id} expands work of the plan")
        order = {wid: i for i, wid in enumerate(wids)}
        _require(all(order[d] < order[w.id] for w in work for d in w.depends_on), "work comes after the work it depends on")

        warnings = _tuple(self.warnings, "Plan.warnings")
        _require(all(isinstance(x, E.Issue) for x in warnings), "Plan.warnings holds Issue")
        _require(isinstance(self.estimates, PlanEstimates), "Plan.estimates is a PlanEstimates")
        _nonneg_int(self.lookups_sent, "Plan.lookups_sent")
        _nonneg_int(self.resolve_sends, "Plan.resolve_sends")
        object.__setattr__(self, "intents", intents)
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "partitions", partitions)
        object.__setattr__(self, "work", work)
        object.__setattr__(self, "warnings", warnings)

    def sends_ceiling(self, retries: int = DEFAULT_RETRIES) -> int:
        """The most sends a run of this plan can make with ``retries``
        resends of each: every planned send and everything expansion may add
        (``estimates.requests_estimated``), each made at most ``1 + retries``
        times. Sends made to resolve the plan are not included."""
        _nonneg_int(retries, "retries")
        return self.estimates.requests_estimated * (1 + retries)

    def summary(self, retries: int = DEFAULT_RETRIES) -> PlanSummary:
        """The counts of :class:`PlanSummary`, the ceiling on sends for a run
        with ``retries`` resends of each send."""
        counts: dict = {}
        kinds: dict = {}
        for w in self.work:
            kinds[w.kind] = kinds.get(w.kind, 0) + 1
            if w.request is not None:
                counts[w.kind] = counts.get(w.kind, 0) + 1
        return PlanSummary(
            requests_by_kind=tuple(sorted(counts.items())),
            requests_exact=self.estimates.requests_exact,
            requests_estimated=self.estimates.requests_estimated,
            data_requests=counts.get("data", 0),
            lookups_sent=self.lookups_sent,
            unplanned_partitions=sum(1 for p in self.partitions if p.state == "unresolved"),
            warnings=len(self.warnings),
            work_by_kind=tuple(sorted(kinds.items())),
            resolve_sends=self.resolve_sends,
            sends_ceiling=self.sends_ceiling(retries),
            retries=retries,
        )

    def to_json(self) -> dict:
        document = self._planned_json()
        document["lookups_sent"] = self.lookups_sent
        document["resolve_sends"] = self.resolve_sends
        return document

    def _planned_json(self) -> dict:
        return {
            "schema": self.schema,
            "query": self.query.to_json(),
            "query_digest": self.query_digest,
            "catalog_generation": self.catalog_generation,
            "policy": self.policy.to_json(),
            "capability_version": self.capability_version,
            "intents": [i.to_json() for i in self.intents],
            "columns": [list(c) for c in self.columns],
            "partitions": [p.to_json() for p in self.partitions],
            "work": [w.to_json() for w in self.work],
            "warnings": [x.to_json() for x in self.warnings],
            "estimates": self.estimates.to_json(),
        }

    def digest(self) -> str:
        """The hash of the canonical JSON, without lookup history."""
        return digest_of(self._planned_json())

    @classmethod
    def from_json(cls, data: Any) -> "Plan":
        """Read an untrusted plan document, for display and comparison only."""
        document = load_document(data, limit_bytes=MAX_PLAN_JSON_BYTES, what="plan")
        document = check_schema(document, current=PLAN_SCHEMA, migrations=PLAN_MIGRATIONS, what="plan")
        r = Reader()
        return r.finish(_read_plan(r, document))


# --------------------------------------------------------------------------
# Reading plans
# --------------------------------------------------------------------------


def _read_path(r: Reader, value: Any, path: tuple) -> Any:
    def pair(v: Any, p: tuple) -> Any:
        if not isinstance(v, list) or len(v) != 2:
            return r.fail(p, "A path entry is [level name, code or '*'].")
        name = r.text(v[0], p + (0,))
        code = r.code_or_all(v[1], p + (1,))
        return BAD if BAD in (name, code) else (name, code)

    return r.array(value, path, pair)


def _read_asserted(r: Reader, value: Any, path: tuple) -> Any:
    return r.array(value, path, lambda v, p: r.array(v, p, r.code_or_all))


def _read_intent(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("id", "target", "clauses", "geometry"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Intent,
        id=r.text(o["id"], path + ("id",)),
        target=r.integer(o["target"], path + ("target",)),
        clauses=r.array(o["clauses"], path + ("clauses",), r.integer),
        geometry=r.boolean(o["geometry"], path + ("geometry",)),
    )


def _read_partition(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("id", "target", "clauses", "path", "codes", "asserted", "split_from", "state", "reason"), ("found_by", "excluding"))
    if o is BAD:
        return BAD
    reason = o["reason"]
    return r.build(
        path,
        Partition,
        id=r.text(o["id"], path + ("id",)),
        target=r.integer(o["target"], path + ("target",)),
        clauses=r.array(o["clauses"], path + ("clauses",), r.integer),
        path=_read_path(r, o["path"], path + ("path",)),
        codes=r.codes_or_all(o["codes"], path + ("codes",)),
        asserted=_read_asserted(r, o["asserted"], path + ("asserted",)),
        split_from=r.text(o["split_from"], path + ("split_from",), nullable=True),
        state=r.text(o["state"], path + ("state",)),
        reason=None if reason is None else read_issue(r, reason, path + ("reason",)),
        found_by=r.text(o.get("found_by"), path + ("found_by",), nullable=True),
        excluding=_read_asserted(r, o.get("excluding", []), path + ("excluding",)),
    )


def _read_predicate(r: Reader, value: Any, path: tuple) -> Any:
    if not isinstance(value, list) or len(value) != 2:
        return r.fail(path, "A request predicate is [level name, codes or '*'].")
    name = r.text(value[0], path + (0,))
    codes = r.codes_or_all(value[1], path + (1,))
    return BAD if BAD in (name, codes) else (name, codes)


def _read_where(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("field", "op", "values"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        TigerWhere,
        field=r.text(o["field"], path + ("field",)),
        op=r.text(o["op"], path + ("op",)),
        values=r.array(o["values"], path + ("values",), r.text),
    )


def _read_tiger(r: Reader, value: Any, path: tuple) -> Any:
    # The boundary service's parts are known fields only beside a folder:
    # a query without one has exactly the fields it always had.
    boundary = ("folder", "where", "step", "return_geometry") if isinstance(value, dict) and "folder" in value else ()
    o = r.obj(value, path, ("service", "layer", "filters", "order_by", "offset", "page_size"), ("out_fields",) + boundary)
    if o is BAD:
        return BAD
    where = o.get("where")
    extra = {}
    if "folder" in o:
        extra = dict(
            folder=r.text(o["folder"], path + ("folder",), nullable=True),
            where=None if where is None else _read_where(r, where, path + ("where",)),
            step=r.text(o.get("step"), path + ("step",), nullable=True),
            return_geometry=r.boolean(o.get("return_geometry", True), path + ("return_geometry",)),
        )

    def filt(v: Any, p: tuple) -> Any:
        if not isinstance(v, list) or len(v) != 2:
            return r.fail(p, "A TIGERweb filter is [field, codes].")
        field = r.text(v[0], p + (0,))
        codes = r.array(v[1], p + (1,), r.text)
        return BAD if BAD in (field, codes) else (field, codes)

    return r.build(
        path,
        TigerQuery,
        service=r.text(o["service"], path + ("service",), nullable=True),
        layer=r.integer(o["layer"], path + ("layer",), nullable=True),
        filters=r.array(o["filters"], path + ("filters",), filt),
        order_by=r.text(o["order_by"], path + ("order_by",), nullable=True),
        offset=r.integer(o["offset"], path + ("offset",)),
        page_size=r.integer(o["page_size"], path + ("page_size",), nullable=True),
        out_fields=r.array(o.get("out_fields", []), path + ("out_fields",), r.text),
        **extra,
    )


def _read_request(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("endpoint", "product", "group", "get", "for", "in", "tiger"))
    if o is BAD:
        return BAD
    product = o["product"]
    for_ = o["for"]
    tiger = o["tiger"]
    return r.build(
        path,
        Request,
        endpoint=r.text(o["endpoint"], path + ("endpoint",)),
        product=None if product is None else read_product(r, product, path + ("product",)),
        group=r.text(o["group"], path + ("group",), nullable=True),
        get=r.array(o["get"], path + ("get",), r.text),
        for_=None if for_ is None else _read_predicate(r, for_, path + ("for",)),
        in_=r.array(o["in"], path + ("in",), lambda v, p: _read_predicate(r, v, p)),
        tiger=None if tiger is None else _read_tiger(r, tiger, path + ("tiger",)),
    )


def _read_expectation(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("columns", "level", "path", "codes", "asserted"))
    if o is BAD:
        return BAD
    level = o["level"]
    codes = o["codes"]
    return r.build(
        path,
        Expectation,
        columns=r.array(o["columns"], path + ("columns",), r.text),
        level=None if level is None else read_level(r, level, path + ("level",)),
        path=_read_path(r, o["path"], path + ("path",)),
        codes=None if codes is None else r.codes_or_all(codes, path + ("codes",)),
        asserted=_read_asserted(r, o["asserted"], path + ("asserted",)),
    )


def _read_expansion(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("kind", "limit"))
    if o is BAD:
        return BAD
    return r.build(path, Expansion, kind=r.text(o["kind"], path + ("kind",)), limit=r.integer(o["limit"], path + ("limit",)))


def _read_work(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("id", "kind", "partitions", "parent", "depends_on", "request", "expects", "may_expand"), ("fragments",))
    if o is BAD:
        return BAD
    request = o["request"]
    return r.build(
        path,
        Work,
        id=r.text(o["id"], path + ("id",)),
        kind=r.text(o["kind"], path + ("kind",)),
        partitions=r.array(o["partitions"], path + ("partitions",), r.text),
        parent=r.text(o["parent"], path + ("parent",), nullable=True),
        depends_on=r.array(o["depends_on"], path + ("depends_on",), r.text),
        request=None if request is None else _read_request(r, request, path + ("request",)),
        expects=_read_expectation(r, o["expects"], path + ("expects",)),
        may_expand=r.array(o["may_expand"], path + ("may_expand",), lambda v, p: _read_expansion(r, v, p)),
        fragments=r.array(o.get("fragments", []), path + ("fragments",), r.text),
    )


def _read_policy(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("version", "url_budget", "max_columns", "batch_inner_parent", "page_size"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        PlanPolicy,
        version=r.integer(o["version"], path + ("version",)),
        url_budget=r.integer(o["url_budget"], path + ("url_budget",)),
        max_columns=r.integer(o["max_columns"], path + ("max_columns",)),
        batch_inner_parent=r.array(o["batch_inner_parent"], path + ("batch_inner_parent",), lambda v, p: r.array(v, p, r.text)),
        page_size=r.integer(o["page_size"], path + ("page_size",)),
    )


def read_policy(r: Reader, value: Any, path: tuple) -> Any:
    """Read a :class:`PlanPolicy` from parsed, untrusted JSON with a
    :class:`~._json.Reader`."""
    return _read_policy(r, value, path)


def _read_estimates(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("requests_exact", "requests_estimated", "features", "bytes"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        PlanEstimates,
        requests_exact=r.integer(o["requests_exact"], path + ("requests_exact",)),
        requests_estimated=r.integer(o["requests_estimated"], path + ("requests_estimated",)),
        features=r.integer(o["features"], path + ("features",), nullable=True),
        bytes=r.integer(o["bytes"], path + ("bytes",), nullable=True),
    )


def _read_plan(r: Reader, value: Any) -> Any:
    o = r.obj(
        value,
        (),
        (
            "schema", "query", "query_digest", "catalog_generation", "policy", "capability_version", "intents",
            "columns", "partitions", "work", "warnings", "estimates", "lookups_sent", "resolve_sends",
        ),
    )  # fmt: skip
    if o is BAD:
        return BAD
    return r.build(
        (),
        Plan,
        schema=r.integer(o["schema"], ("schema",)),
        query=read_query(r, o["query"], ("query",)),
        query_digest=r.text(o["query_digest"], ("query_digest",)),
        catalog_generation=r.integer(o["catalog_generation"], ("catalog_generation",)),
        policy=_read_policy(r, o["policy"], ("policy",)),
        capability_version=r.integer(o["capability_version"], ("capability_version",)),
        intents=r.array(o["intents"], ("intents",), lambda v, p: _read_intent(r, v, p)),
        columns=r.array(o["columns"], ("columns",), lambda v, p: r.array(v, p, r.text)),
        partitions=r.array(o["partitions"], ("partitions",), lambda v, p: _read_partition(r, v, p)),
        work=r.array(o["work"], ("work",), lambda v, p: _read_work(r, v, p)),
        warnings=r.array(o["warnings"], ("warnings",), lambda v, p: read_issue(r, v, p)),
        estimates=_read_estimates(r, o["estimates"], ("estimates",)),
        lookups_sent=r.integer(o["lookups_sent"], ("lookups_sent",)),
        resolve_sends=r.integer(o["resolve_sends"], ("resolve_sends",)),
    )

