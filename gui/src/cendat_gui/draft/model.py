"""The draft: what the query pane holds, valid or not. No Qt here.

A :class:`Draft` is immutable. Its edit operations are pure: each returns a
new draft (or the same one when nothing changes). It holds:

* ``dataset``: the product family's path (``"acs/acs5"``), or None;
* ``vintages``: years, ascending;
* ``levels``: :class:`LevelChoice` values, each identified by its name and
  the names of its parents (what a request is made of); the summary level is
  carried for display only, because the same level can lack one in an older
  vintage. In a real product several levels share a name under different
  parents, so a level is never identified by its name alone;
* ``scope``: a :class:`Scope`: not chosen, the whole nation, a list of
  states (each with every county or some counties), or ``other``: clauses
  the pane cannot draw (from a file), kept exactly, shown as text,
  replaceable and never edited;
* ``tables`` (whole groups) and ``variables`` (single variables), by name;
* ``options``: names of places and geography identifiers (on by default),
  margins of error and annotations and boundaries (off by default).

Its JSON form (:meth:`Draft.to_json`, :func:`read_draft`) carries a schema
number and is read back as a file from a stranger: the contracts' loader
first (size and nesting depth checked before the parser runs), then every
field's type and bound.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Optional

from cendat.contracts import Clause, LevelRef, QueryError, QueryFileError
from cendat.contracts._json import Reader, load_document
from cendat.contracts.ids import DATASET_SEGMENT_RE, MAX_DATASET_SEGMENTS, MAX_VINTAGE, MIN_VINTAGE, is_level_name, is_name
from cendat.contracts.query import MAX_CLAUSES, read_clause

DRAFT_SCHEMA = 1
DRAFT_KIND = "cendat-draft"
#: Bounds on what a draft holds (a draft read from a file is checked
#: against them).
MAX_VINTAGES = 100
MAX_LEVELS = 100
MAX_STATES = 100
MAX_COUNTIES = 1000
MAX_TABLES = 2000
MAX_VARIABLES = 50_000
MAX_JSON_BYTES = 5_000_000
MAX_PARENTS = 20

STATE_CODE = re.compile(r"[0-9]{2}")
COUNTY_CODE = re.compile(r"[0-9]{3}")

UNSET = "unset"
NATION = "nation"
STATES = "states"
OTHER = "other"
SCOPE_KINDS = (UNSET, NATION, STATES, OTHER)


class DraftError(ValueError):
    """A draft that cannot be made: what is wrong, in words."""


def is_dataset(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.split("/")
    return 1 <= len(parts) <= MAX_DATASET_SEGMENTS and all(DATASET_SEGMENT_RE.fullmatch(p) for p in parts)


def _vintage_ok(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and MIN_VINTAGE <= value <= MAX_VINTAGE


# --------------------------------------------------------------------------
# Levels
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LevelChoice:
    """A chosen geography level: its name and its parents identify it;
    ``sumlev`` is for display only (it is not compared)."""

    name: str
    requires: tuple = ()
    sumlev: Optional[str] = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not is_level_name(self.name):
            raise DraftError("A level's name is 1 to 200 printable characters.")
        requires = tuple(self.requires) if isinstance(self.requires, (list, tuple)) else None
        if requires is None or len(requires) > MAX_PARENTS or not all(is_level_name(r) for r in requires):
            raise DraftError("A level's parents are level names.")
        if len(set(requires)) != len(requires) or self.name in requires:
            raise DraftError("A level names each parent once, and never itself.")
        if self.sumlev is not None and not (isinstance(self.sumlev, str) and re.fullmatch(r"[0-9A-Za-z]{1,20}", self.sumlev)):
            raise DraftError("A summary level is 1 to 20 letters or digits.")
        object.__setattr__(self, "requires", requires)

    @property
    def key(self) -> tuple:
        return (self.name, self.requires)

    @property
    def hierarchy(self) -> tuple:
        return self.requires + (self.name,)

    @classmethod
    def of(cls, ref: LevelRef) -> "LevelChoice":
        return cls(ref.name, tuple(ref.requires), ref.sumlev)

    def matches(self, ref: Any) -> bool:
        """Whether a level of the catalog is this level (name and parents)."""
        return ref.name == self.name and tuple(ref.requires) == self.requires

    def to_json(self) -> dict:
        return {"name": self.name, "requires": list(self.requires), "sumlev": self.sumlev}


# --------------------------------------------------------------------------
# The scope
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StateChoice:
    """A state of the scope: every county (``counties`` None) or some."""

    state: str
    counties: Optional[tuple] = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, str) or not STATE_CODE.fullmatch(self.state):
            raise DraftError("A state is a two-digit code.")
        if self.counties is not None:
            if not isinstance(self.counties, (list, tuple)) or len(self.counties) > MAX_COUNTIES:
                raise DraftError(f"A state lists at most {MAX_COUNTIES} counties.")
            for c in self.counties:
                if not isinstance(c, str) or not COUNTY_CODE.fullmatch(c):
                    raise DraftError("A county is a three-digit code within its state.")
            object.__setattr__(self, "counties", tuple(sorted(set(self.counties))))

    def to_json(self) -> dict:
        return {"state": self.state, "counties": None if self.counties is None else list(self.counties)}


@dataclass(frozen=True, slots=True)
class Scope:
    """Where: ``kind`` is one of :data:`SCOPE_KINDS`; ``states`` for
    ``states``, ``clauses`` for ``other``."""

    kind: str = UNSET
    states: tuple = ()
    clauses: tuple = ()

    def __post_init__(self) -> None:
        if self.kind not in SCOPE_KINDS:
            raise DraftError("A scope is unset, the nation, a list of states, or other clauses.")
        states = tuple(self.states)
        clauses = tuple(self.clauses)
        if self.kind == STATES:
            if not states or len(states) > MAX_STATES or not all(isinstance(s, StateChoice) for s in states):
                raise DraftError(f"A list of states holds 1 to {MAX_STATES} states.")
            if len({s.state for s in states}) != len(states):
                raise DraftError("A list of states names each state once.")
        elif states:
            raise DraftError("Only a list of states holds states.")
        if self.kind == OTHER:
            if not clauses or len(clauses) > MAX_CLAUSES or not all(isinstance(c, Clause) for c in clauses):
                raise DraftError("Other clauses are 1 or more Clause values.")
        elif clauses:
            raise DraftError("Only other clauses hold clauses.")
        object.__setattr__(self, "states", states)
        object.__setattr__(self, "clauses", clauses)

    def state(self, code: str) -> Optional[StateChoice]:
        return next((s for s in self.states if s.state == code), None)

    def to_json(self) -> dict:
        return {"kind": self.kind, "states": [s.to_json() for s in self.states],
                "clauses": [c.to_json() for c in self.clauses]}


UNSET_SCOPE = Scope()
NATION_SCOPE = Scope(NATION)


# --------------------------------------------------------------------------
# Options
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DraftOptions:
    names: bool = True
    geoids: bool = True
    attributes: bool = False
    geometry: bool = False

    def __post_init__(self) -> None:
        for name in ("names", "geoids", "attributes", "geometry"):
            if not isinstance(getattr(self, name), bool):
                raise DraftError(f"The option {name} is true or false.")

    def to_json(self) -> dict:
        return {"names": self.names, "geoids": self.geoids, "attributes": self.attributes, "geometry": self.geometry}


# --------------------------------------------------------------------------
# The draft
# --------------------------------------------------------------------------


def _names(values: Iterable, limit: int, what: str) -> tuple:
    out = tuple(dict.fromkeys(values))
    if len(out) > limit:
        raise DraftError(f"A draft holds at most {limit:,} {what}.")
    for v in out:
        if not is_name(v):
            raise DraftError(f"A name of the {what} is 1 to 64 letters, digits and underscores.")
    return out


@dataclass(frozen=True, slots=True)
class Draft:
    """See the module docstring."""

    dataset: Optional[str] = None
    vintages: tuple = ()
    levels: tuple = ()
    scope: Scope = UNSET_SCOPE
    tables: tuple = ()
    variables: tuple = ()
    options: DraftOptions = DraftOptions()

    def __post_init__(self) -> None:
        if self.dataset is not None and not is_dataset(self.dataset):
            raise DraftError("A product is a dataset path such as acs/acs5.")
        vintages = tuple(sorted(set(self.vintages)))
        if len(vintages) > MAX_VINTAGES or not all(_vintage_ok(v) for v in vintages):
            raise DraftError(f"A draft holds at most {MAX_VINTAGES} vintages, each a year.")
        levels = tuple(self.levels)
        if len(levels) > MAX_LEVELS or not all(isinstance(lv, LevelChoice) for lv in levels):
            raise DraftError(f"A draft holds at most {MAX_LEVELS} levels.")
        seen: dict = {}
        for lv in levels:
            seen.setdefault(lv.key, lv)
        if not isinstance(self.scope, Scope):
            raise DraftError("A draft's scope is a Scope.")
        if not isinstance(self.options, DraftOptions):
            raise DraftError("A draft's options are DraftOptions.")
        object.__setattr__(self, "vintages", vintages)
        object.__setattr__(self, "levels", tuple(seen.values()))
        object.__setattr__(self, "tables", _names(self.tables, MAX_TABLES, "tables"))
        object.__setattr__(self, "variables", _names(self.variables, MAX_VARIABLES, "variables"))

    # -- reading ---------------------------------------------------------------

    @property
    def empty(self) -> bool:
        """Nothing is chosen yet (whatever the options: a new query can
        begin with an option the settings turn on)."""
        return self == Draft(options=self.options)

    @property
    def request(self) -> Optional[str]:
        """``groups`` (only tables), ``variables`` (variables, or both), or
        None (neither)."""
        if self.variables:
            return "variables"
        if self.tables:
            return "groups"
        return None

    def level(self, key: tuple) -> Optional[LevelChoice]:
        return next((lv for lv in self.levels if lv.key == key), None)

    # -- edits (each returns a new draft) ---------------------------------------------

    def with_dataset(self, dataset: Optional[str]) -> "Draft":
        return replace(self, dataset=dataset)

    def with_vintages(self, years: Iterable) -> "Draft":
        return replace(self, vintages=tuple(years))

    def add_vintages(self, years: Iterable) -> "Draft":
        return replace(self, vintages=self.vintages + tuple(years))

    def remove_vintage(self, year: int) -> "Draft":
        return replace(self, vintages=tuple(v for v in self.vintages if v != year))

    def toggle_vintage(self, year: int) -> "Draft":
        return self.remove_vintage(year) if year in self.vintages else self.add_vintages((year,))

    def add_level(self, level: LevelChoice) -> "Draft":
        return replace(self, levels=self.levels + (level,))

    def remove_level(self, key: tuple) -> "Draft":
        return replace(self, levels=tuple(lv for lv in self.levels if lv.key != key))

    def with_levels(self, levels: Iterable) -> "Draft":
        return replace(self, levels=tuple(levels))

    def with_scope(self, scope: Scope) -> "Draft":
        return replace(self, scope=scope)

    def set_nation(self) -> "Draft":
        return replace(self, scope=NATION_SCOPE)

    def clear_scope(self) -> "Draft":
        return replace(self, scope=UNSET_SCOPE)

    def _states(self) -> list:
        return list(self.scope.states) if self.scope.kind == STATES else []

    def add_state(self, state: str) -> "Draft":
        states = self._states()
        if any(s.state == state for s in states):
            return self
        states.append(StateChoice(state))
        return replace(self, scope=Scope(STATES, tuple(states)))

    def remove_state(self, state: str) -> "Draft":
        states = [s for s in self._states() if s.state != state]
        return replace(self, scope=Scope(STATES, tuple(states)) if states else UNSET_SCOPE)

    def add_county(self, state: str, county: str) -> "Draft":
        """A county of ``state``: the state is added when it is not there;
        a state with every county is narrowed to the counties picked."""
        states = self._states()
        entry = next((s for s in states if s.state == state), None)
        if entry is None:
            states.append(StateChoice(state, (county,)))
        else:
            counties = (entry.counties or ()) + (county,)
            states[states.index(entry)] = StateChoice(state, counties)
        return replace(self, scope=Scope(STATES, tuple(states)))

    def set_counties(self, state: str, counties: Optional[Iterable]) -> "Draft":
        """``state`` with every county (None) or exactly ``counties``."""
        states = self._states()
        entry = next((s for s in states if s.state == state), None)
        made = StateChoice(state, None if counties is None else tuple(counties))
        if entry is None:
            states.append(made)
        else:
            states[states.index(entry)] = made
        return replace(self, scope=Scope(STATES, tuple(states)))

    def remove_county(self, state: str, county: str) -> "Draft":
        """Take one county out of a state's list; the state goes with its
        last county (it would otherwise mean every county)."""
        states = self._states()
        entry = next((s for s in states if s.state == state), None)
        if entry is None or entry.counties is None or county not in entry.counties:
            return self
        left = tuple(c for c in entry.counties if c != county)
        if not left:
            return self.remove_state(state)
        states[states.index(entry)] = StateChoice(state, left)
        return replace(self, scope=Scope(STATES, tuple(states)))

    def add_table(self, name: str) -> "Draft":
        return replace(self, tables=self.tables + (name,))

    def remove_table(self, name: str) -> "Draft":
        return replace(self, tables=tuple(t for t in self.tables if t != name))

    def add_variable(self, name: str) -> "Draft":
        return replace(self, variables=self.variables + (name,))

    def remove_variable(self, name: str) -> "Draft":
        return replace(self, variables=tuple(v for v in self.variables if v != name))

    def with_options(self, **changes: bool) -> "Draft":
        return replace(self, options=replace(self.options, **changes))

    # -- JSON ------------------------------------------------------------------------

    def to_json(self) -> dict:
        return {
            "schema": DRAFT_SCHEMA,
            "kind": DRAFT_KIND,
            "dataset": self.dataset,
            "vintages": list(self.vintages),
            "levels": [lv.to_json() for lv in self.levels],
            "scope": self.scope.to_json(),
            "tables": list(self.tables),
            "variables": list(self.variables),
            "options": self.options.to_json(),
        }

    @classmethod
    def from_json(cls, data: Any) -> "Draft":
        """Read a draft document (JSON text, bytes or a mapping) from a
        stranger. :class:`DraftError` says what is wrong."""
        try:
            document = load_document(data, limit_bytes=MAX_JSON_BYTES, what="draft")
        except (QueryError, QueryFileError) as exc:
            raise DraftError(exc.issues[0].message if exc.issues else "The draft cannot be read.") from None
        return _read(document)


# --------------------------------------------------------------------------
# Reading the JSON form
# --------------------------------------------------------------------------

_FIELDS = ("schema", "kind", "dataset", "vintages", "levels", "scope", "tables", "variables", "options")


def _obj(value: Any, keys: tuple, what: str) -> dict:
    if not isinstance(value, dict):
        raise DraftError(f"The draft's {what} is an object.")
    extra = set(value) - set(keys)
    missing = set(keys) - set(value)
    if extra or missing:
        raise DraftError(f"The draft's {what} has the fields {', '.join(keys)}.")
    return value


def _list(value: Any, limit: int, what: str) -> list:
    if not isinstance(value, list):
        raise DraftError(f"The draft's {what} is a list.")
    if len(value) > limit:
        raise DraftError(f"The draft holds at most {limit:,} {what}.")
    return value


def _bool(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise DraftError(f"The draft's option {what} is true or false.")
    return value


def _read(document: dict) -> Draft:
    _obj(document, _FIELDS, "document")
    schema = document["schema"]
    if not isinstance(schema, int) or isinstance(schema, bool):
        raise DraftError("The draft's schema is a whole number.")
    if schema > DRAFT_SCHEMA:
        raise DraftError("The draft was written by a newer version of the app.")
    if schema != DRAFT_SCHEMA or document["kind"] != DRAFT_KIND:
        raise DraftError("This is not a draft of the query pane.")
    dataset = document["dataset"]
    if dataset is not None and not is_dataset(dataset):
        raise DraftError("The draft's product is not a dataset path.")
    vintages = _list(document["vintages"], MAX_VINTAGES, "vintages")
    if not all(_vintage_ok(v) for v in vintages):
        raise DraftError("The draft's vintages are years.")
    levels = []
    for item in _list(document["levels"], MAX_LEVELS, "levels"):
        o = _obj(item, ("name", "requires", "sumlev"), "level")
        requires = _list(o["requires"], MAX_PARENTS, "parents of a level")
        if not all(isinstance(r, str) for r in requires) or not isinstance(o["name"], str):
            raise DraftError("A level's name and parents are text.")
        levels.append(LevelChoice(o["name"], tuple(requires), o["sumlev"]))
    scope = _read_scope(document["scope"])
    tables = _list(document["tables"], MAX_TABLES, "tables")
    variables = _list(document["variables"], MAX_VARIABLES, "variables")
    for name in tables + variables:
        if not is_name(name):
            raise DraftError("A table or variable name is 1 to 64 letters, digits and underscores.")
    o = _obj(document["options"], ("names", "geoids", "attributes", "geometry"), "options")
    options = DraftOptions(**{k: _bool(o[k], k) for k in ("names", "geoids", "attributes", "geometry")})
    return Draft(dataset=dataset, vintages=tuple(vintages), levels=tuple(levels), scope=scope, tables=tuple(tables),
                 variables=tuple(variables), options=options)


def _read_scope(value: Any) -> Scope:
    o = _obj(value, ("kind", "states", "clauses"), "scope")
    kind = o["kind"]
    if kind not in SCOPE_KINDS:
        raise DraftError("The draft's scope is unset, nation, states or other.")
    states = []
    for item in _list(o["states"], MAX_STATES, "states"):
        s = _obj(item, ("state", "counties"), "state")
        counties = s["counties"]
        if counties is not None:
            counties = tuple(_list(counties, MAX_COUNTIES, "counties of a state"))
        states.append(StateChoice(s["state"], counties))
    clauses = []
    raw = _list(o["clauses"], MAX_CLAUSES, "clauses")
    if raw:
        reader = Reader()
        try:
            clauses = [reader.finish(read_clause(reader, c, ("scope", "clauses", i))) for i, c in enumerate(raw)]
        except (QueryError, QueryFileError):
            raise DraftError("The draft's clauses cannot be read.") from None
    return Scope(kind, tuple(states), tuple(clauses))


def read_draft(document: Any) -> tuple:
    """``(draft, notice)``: the draft a tab's selection document holds, or
    an empty draft and a notice saying why it could not be read. Never
    raises for what the document holds."""
    if document is None:
        return Draft(), None
    try:
        return Draft.from_json(document), None
    except DraftError as exc:
        return Draft(), f"The query being built in this tab could not be read back ({exc}); the pane starts empty."
    except (TypeError, ValueError, RecursionError):
        return Draft(), "The query being built in this tab could not be read back; the pane starts empty."
