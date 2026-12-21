"""What a pure planner needs beyond the resolved query.

A planner is a pure function of a :class:`~.coverage.ResolvedQuery` and a
:class:`PlanningInputs` value: no I/O, no clock, no randomness, no catalog,
no credential. The resolver fills :class:`PlanningInputs` from what it
knows (the credential's length, the product's qualifications, the
capability map), so everything that shapes requests is visible in one
value:

* ``policy``: the :class:`~.plan.PlanPolicy` (URL budget, column limit,
  page size);
* ``key_length``: the length of the key data requests will carry, never the
  key (0 when no key is loaded);
* per target (:class:`TargetInputs`): which batching shapes are qualified
  for its product and level (:data:`BATCHING_SHAPES`; with none, one request
  per code), whether its product is qualified for chunking its columns and
  which columns form the join key of a chunked request, and the geometry
  capability entry for its level and vintage (:class:`GeometryCapability`)
  or ``None`` when the capability map has none.

:func:`check_planning_inputs` refuses, when the plan is made, a policy that
cannot work for the query: a target with more columns than one request
carries whose product is not qualified for chunking
(``plan.too_many_columns``), a column limit so small that a chunk cannot
hold the join key and one more column, and a batching shape no request may
use (both ``settings.out_of_range``). These are
:class:`~.errors.PlanLimitError` with a message that says why; a request
that cannot fit the URL budget even with one code is refused by the planner
with ``plan.request_too_long``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence

from . import errors as E
from .ids import is_level_name
from .plan import PlanPolicy, is_safe_name
from .query import Group, Query
from .transport import MAX_KEY_LENGTH, MIN_KEY_LENGTH, is_key_length

#: Batching shapes: ``codes``, target codes under one explicit parent path
#: (``for=county:001,003&in=state:10``); ``inner_parent``, a wildcard target
#: under a list of its innermost parent, which no plan uses (one request
#: would serve several partitions).
BATCHING_SHAPES = ("codes", "inner_parent")
USABLE_SHAPES = ("codes",)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _names(value: Any, what: str, check: Any = is_safe_name) -> tuple:
    if isinstance(value, list):
        value = tuple(value)
    _require(isinstance(value, tuple) and all(check(v) for v in value), f"{what} holds names")
    _require(len(set(value)) == len(value), f"{what} names each once")
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class GeometryCapability:
    """One entry of the capability map: where the boundaries of a level of
    one boundary vintage are, and how they are asked for.

    ``service`` and ``layer`` name the TIGERweb layer; ``id_field`` its
    identifier field; ``id_prefix`` and ``id_parts`` how a data row's
    ``GEO_ID`` is built (the prefix, then the codes of those levels
    concatenated), or an empty prefix when the map gives no layout;
    ``order_by`` the field pages are ordered by, so offsets are stable;
    ``filters`` the ``(level name, field)`` pairs the layer can be filtered
    by; ``out_fields`` the fields a page returns (empty: every field)."""

    service: str
    layer: int
    id_field: str = "GEOID"
    id_prefix: str = ""
    id_parts: tuple = ()
    order_by: str = "GEOID"
    filters: tuple = ()
    out_fields: tuple = ()

    def __post_init__(self) -> None:
        _require(is_safe_name(self.service), "GeometryCapability.service is a plain name")
        _require(isinstance(self.layer, int) and not isinstance(self.layer, bool) and 0 <= self.layer <= 9999,
                 "GeometryCapability.layer is a whole number from 0 to 9999")
        _require(is_safe_name(self.id_field), "GeometryCapability.id_field is a plain name")
        _require(isinstance(self.id_prefix, str) and len(self.id_prefix) <= 20, "GeometryCapability.id_prefix is short text")
        object.__setattr__(self, "id_parts", _names(self.id_parts, "GeometryCapability.id_parts", is_level_name))
        _require(is_safe_name(self.order_by), "GeometryCapability.order_by is a plain name")
        filters = tuple(tuple(p) for p in (self.filters or ()))
        _require(all(len(p) == 2 and is_level_name(p[0]) and is_safe_name(p[1]) for p in filters),
                 "GeometryCapability.filters holds (level name, field) pairs")
        _require(len({p[0] for p in filters}) == len(filters), "GeometryCapability.filters names each level once")
        object.__setattr__(self, "filters", filters)
        object.__setattr__(self, "out_fields", _names(self.out_fields, "GeometryCapability.out_fields"))

    def field_for(self, level: str) -> Optional[str]:
        """The field that filters by ``level``, or None when the layer has
        none."""
        return dict(self.filters).get(level)


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetInputs:
    """What the planner may do for one target (see the module docstring)."""

    target: int
    batching: tuple = USABLE_SHAPES
    chunking: bool = False
    join_key: tuple = ()
    geometry: Optional[GeometryCapability] = None

    def __post_init__(self) -> None:
        _require(isinstance(self.target, int) and not isinstance(self.target, bool) and self.target >= 0, "TargetInputs.target is a target index")
        batching = tuple(self.batching) if isinstance(self.batching, list) else self.batching
        _require(isinstance(batching, tuple) and all(b in BATCHING_SHAPES for b in batching) and len(set(batching)) == len(batching),
                 f"TargetInputs.batching holds shapes among {BATCHING_SHAPES}")
        object.__setattr__(self, "batching", batching)
        _require(isinstance(self.chunking, bool), "TargetInputs.chunking is a bool")
        object.__setattr__(self, "join_key", _names(self.join_key, "TargetInputs.join_key", is_level_name))
        _require(not self.chunking or self.join_key, "a target qualified for chunking names its join key")
        _require(self.geometry is None or isinstance(self.geometry, GeometryCapability), "TargetInputs.geometry is a GeometryCapability or None")

    @property
    def batches_codes(self) -> bool:
        """Whether codes under one explicit parent path go in one request."""
        return "codes" in self.batching


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanningInputs:
    """Everything a pure planner needs beyond the resolved query."""

    policy: PlanPolicy = PlanPolicy()
    key_length: int = 0
    targets: tuple = ()
    capability_version: int = 0

    def __post_init__(self) -> None:
        _require(isinstance(self.policy, PlanPolicy), "PlanningInputs.policy is a PlanPolicy")
        _require(is_key_length(self.key_length),
                 f"PlanningInputs.key_length is 0 (no key) or a whole number from {MIN_KEY_LENGTH} to {MAX_KEY_LENGTH}")
        targets = tuple(self.targets) if isinstance(self.targets, list) else self.targets
        _require(isinstance(targets, tuple) and all(isinstance(t, TargetInputs) for t in targets), "PlanningInputs.targets holds TargetInputs")
        _require([t.target for t in targets] == list(range(len(targets))), "PlanningInputs.targets has one entry per target, in order")
        _require(isinstance(self.capability_version, int) and self.capability_version >= 0, "PlanningInputs.capability_version is a non-negative int")
        object.__setattr__(self, "targets", targets)

    @property
    def url_budget(self) -> int:
        return self.policy.url_budget

    @property
    def max_columns(self) -> int:
        return self.policy.max_columns

    def __getitem__(self, target: int) -> TargetInputs:
        return self.targets[target]


def _limit(code: str, message: str, path: tuple, field: Optional[str] = "settings", value: Any = None) -> E.Issue:
    return E.Issue(code=code, message=message, field=field, path=path, value=None if value is None else E.describe_value(value))


def check_planning_inputs(inputs: PlanningInputs, query: Query, columns: Sequence[Sequence[str]]) -> None:
    """Refuse, with every reason at once, a policy that cannot work for
    ``query`` whose targets ask for ``columns`` (see the module
    docstring). Raises :class:`~.errors.PlanLimitError`."""
    if len(inputs.targets) != len(query.targets) or len(columns) != len(query.targets):
        raise ValueError("planning inputs and columns have one entry per target")
    issues = []
    limit = inputs.max_columns
    for i, (target, entry) in enumerate(zip(query.targets, inputs.targets)):
        unusable = [b for b in entry.batching if b not in USABLE_SHAPES]
        if unusable:
            issues.append(_limit(E.SETTINGS_OUT_OF_RANGE,
                                 f"Target {i}: batching shape {E.quoted(unusable[0])} is not available; a request serves one partition.",
                                 ("plan", "batch_inner_parent"), value=unusable[0]))
        if isinstance(target.measures, Group):
            continue  # one group(NAME) item, whatever the group holds
        geography = set(target.level.hierarchy)
        get = [c for c in columns[i] if c not in geography]
        if len(get) <= limit:
            continue
        if not entry.chunking:
            issues.append(_limit(E.PLAN_TOO_MANY_COLUMNS,
                                 f"Target {i} asks for {len(get)} columns, more than one request carries ({limit:d}), and "
                                 f"{E.clipped(target.product)} is not qualified for asking in chunks.", ("targets", i), field="targets",
                                 value=len(get)))
            continue
        key = [c for c in entry.join_key if c not in geography]
        missing = [c for c in entry.join_key if c not in columns[i]]
        if missing:
            issues.append(_limit(E.SETTINGS_OUT_OF_RANGE, f"Target {i}: the join key column {E.quoted(missing[0])} is not among its columns.",
                                 ("plan", "max_columns"), value=missing[0]))
        elif limit - len(key) < 1:
            issues.append(_limit(E.SETTINGS_OUT_OF_RANGE,
                                 f"The column limit of {limit:d} is too small: each chunk of target {i} repeats its key columns "
                                 f"({', '.join(E.shown_text(k) for k in key)}), which leaves no room for any other column.", ("plan", "max_columns"), value=limit))
    if issues:
        raise E.PlanLimitError(tuple(issues))
