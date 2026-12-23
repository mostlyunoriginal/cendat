"""The engine's metadata from the real catalog: :class:`CatalogMetadata`.

:class:`CatalogMetadata` is a :class:`~cendat.engine.metadata.MetadataSource`
over a :class:`~cendat.engine.catalog.MetadataCatalog` (or anything with
its reading methods and ``snapshot()``). For each query it reads, from one
generation of the catalog, what the engine plans and runs with, and checks
every name of the query against it first:

* the product must be listed (``selection.unknown_product``);
* the level must be one of the product's, by name, summary level and
  parents (``selection.unknown_level``);
* a group must be one of the product's (``selection.unknown_group``: the
  service has no document for it);
* a variable must be one the product can return as a column: an entry of
  its variable list that is not predicate-only, or a column an entry names
  as one of its attributes (the service lists an estimate's margins and
  annotations only there). A name that is not there, and a name that can
  only select places (``for``, ``in``, ``ucgid``), are
  ``selection.unknown_variable``, each with its own message. A variable
  named as one of the target's geography levels is that level's column and
  is not looked up;
* the names option needs ``NAME``, the identifiers option ``GEO_ID``, and
  the boundaries option ``GEO_ID`` (boundaries are joined to rows by it):
  each that the product does not offer is ``options.unsupported``. The
  names and identifiers options add columns to a target of variables only
  (a group's columns are its members), so only such targets are refused
  for them; the boundaries option is refused for any target.

Every problem of the query is found before anything is refused, and all of
them are raised together as one ``SelectionError``; each issue has the code
above, the field it belongs to (``products``, ``levels``, ``groups``,
``variables``, ``options``) and a ``path`` into the query's JSON form
(``("targets", 0, "measures", "names", 2)``, ``("options", "names")``), so
that a front end can mark each field. A query carries no marking that lets
a name be missing from some of its products: every name of a target is a
name of that target's product, and one that is not is an error.

A failure to read the metadata is not a problem of the query: it passes
through as the catalog raised it (``MetadataUnavailableError``,
``OperationCancelled``, ``QueryError`` for a query that holds the key), and
since the catalog remembers no transient failure, the next call reads
again.
"""

from __future__ import annotations

from typing import Any, Optional

from cendat.contracts import ALL, CendatError, Column, Group, Issue, Query, SelectionError, Variables, intents_for
from cendat.contracts.catalog import check_cancel
from cendat.contracts.errors import (
    OPTIONS_UNSUPPORTED,
    SELECTION_UNKNOWN_GROUP,
    SELECTION_UNKNOWN_LEVEL,
    SELECTION_UNKNOWN_PRODUCT,
    SELECTION_UNKNOWN_VARIABLE,
    Problems,
    clipped,
)
from cendat.contracts.query import planned_columns

from .catalog import NAME_COLUMNS
from .metadata import IDENTIFIERS, QueryFacts, TargetFacts

__all__ = ["CatalogMetadata"]

#: The role of a column that is neither geography nor a measure, by name.
_ROLES = {"NAME": "name", "GEO_ID": "geoid"}


class CatalogMetadata:
    """The engine's metadata source over ``catalog`` (see the module
    docstring).

    * :meth:`facts`: the :class:`~cendat.engine.metadata.QueryFacts` of a
      query, every one read from a single generation of the catalog (one
      ``catalog.snapshot()`` a call, recorded as ``QueryFacts.generation``),
      or one ``SelectionError`` with every problem of the query.
    * :attr:`products`: the catalog's product records (reading the product
      list on first use).
    * :attr:`reads_metadata`: True (the engine sends no metadata request of
      its own).
    * :attr:`requires_key` and :attr:`capability_version`: the values given
      here. No metadata document states either: whether data requests need
      a key is the constructor's choice, and the version of the boundary
      capability map is that of whoever supplies the boundary service.

    For each target the facts hold:

    * ``columns``: in exactly the order
      :func:`~cendat.contracts.query.planned_columns` gives. A target of a
      group: the group's own document's members with their declared types,
      labels and concepts, ``NAME``, ``GEO_ID`` and the attribute columns
      among them, each ``attribute_of`` None: the group's document says
      which columns a group has, not which is an attribute of which (its
      entries carry no ``attributes``), and the product's full variable
      list, where that link is, is not read to fill it. A target of variables: each name's label,
      concept, group (when the variable list names exactly one: ``GEO_ID``
      belongs to every group of a product, and some variables to two),
      declared type and value labels from the product's variable list. An attribute
      column (an estimate's margin or annotation, asked for by the
      attributes option, or by name) is never an entry of the variable list
      in the service's documents, so its declared type, label and concept
      come from the own document of the group its estimate belongs to (one
      small document per distinct group), and are None when no document
      declares the column; its ``attribute_of`` is the estimate's name.
      ``NAME`` and ``GEO_ID`` have their roles and the geography columns
      theirs; ``GEO_ID`` fetched only for boundaries is marked as
      ``planned_columns`` marks it. A measure's ``effective_type`` is its
      declared type (``string`` when none is declared), every other
      column's ``string``: the engine derives the effective type again from
      the cells when they arrive.
    * ``level``: the catalog's record of the target's level, with the
      parents the service lets stay a wildcard.
    * ``identifiers``: what the catalog says the product offers.
    * ``unlistable_levels``: the parents of the level the catalog cannot
      list (the product has no level of that name whose own parents are the
      ones above it), whether or not the level lets them stay a wildcard.
    * ``listing_columns``: for each parent of the level that can be listed
      and that a clause of the query leaves open, the column the catalog
      lists its codes by (:meth:`~cendat.engine.catalog.MetadataCatalog.listing_column`:
      ``NAME`` where the product has it; else ``GEO_TTL``, ``GEONAME``,
      ``GEO_ID``, a microdata product's geography variable, or a variable
      it has). Reading it costs what the catalog's listing reads to choose
      the column (the product's groups and its first group's document, or
      its variable list), once per generation.
    * ``chunking``: True for an aggregate product, False for microdata.
    * ``microdata``: whether the product's record says it is microdata.
    * ``layout`` and ``capability``: None. No metadata document states how
      a level's ``GEO_ID`` is laid out (only the summary level it begins
      with, which the engine reads from the level itself), and boundary
      layers are found by name by a boundary service that is not part of
      the catalog. Neither is invented here.

    ``cancel``, when given, is looked at between the catalog's reads and is
    passed to every one of them; a cancel ends the call with
    ``OperationCancelled``, and the catalog's shared fetches go on for
    their other callers and for its memory, as the catalog's own rules say.
    """

    def __init__(self, catalog: Any, *, requires_key: bool = True, capability_version: int = 1) -> None:
        if not callable(getattr(catalog, "snapshot", None)):
            raise TypeError("catalog is a MetadataCatalog: it gives snapshots of one generation")
        if not isinstance(requires_key, bool):
            raise TypeError("requires_key is True or False")
        if not isinstance(capability_version, int) or isinstance(capability_version, bool) or capability_version < 0:
            raise TypeError("capability_version is a whole number of 0 or more")
        self._catalog = catalog
        self._requires_key = requires_key
        self._capability_version = capability_version

    def __repr__(self) -> str:
        return f"CatalogMetadata({self._catalog!r})"

    @property
    def catalog(self) -> Any:
        """The catalog the facts are read from."""
        return self._catalog

    @property
    def requires_key(self) -> bool:
        return self._requires_key

    @property
    def reads_metadata(self) -> bool:
        """True: the catalog reads the service's metadata documents through
        the transport, so the engine sends no metadata request of its own,
        and a failure to read them reaches a run from :meth:`facts` as the
        catalog raised it."""
        return True

    @property
    def capability_version(self) -> int:
        return self._capability_version

    @property
    def products(self) -> tuple:
        """The catalog's product records, by dataset then vintage."""
        return self._catalog.products()

    # -- the facts of a query ----------------------------------------------------

    def facts(self, query: Query, *, cancel: Any = None) -> QueryFacts:
        """The facts of ``query`` (see the class docstring), or one
        ``SelectionError`` holding every problem the catalog finds in it."""
        if not isinstance(query, Query):
            raise TypeError("facts() reads the facts of a Query")
        check_cancel(cancel)
        reading = _Reading(self._catalog.snapshot(), cancel)
        reading.check(query)
        return QueryFacts(query=query, targets=tuple(reading.target_facts(query, t) for t in range(len(query.targets))),
                          generation=reading.snapshot.generation)


def _left_open(query: Query, t: int) -> frozenset:
    """The parents of target ``t``'s level that some clause applying to it
    leaves open (names no codes of, or ``*``): the only parents a run of
    the query can list. Every parent when the scope does not fit (the
    engine refuses the query later, with the reason)."""
    target = query.targets[t]
    parents = frozenset(target.level.requires)
    try:
        clauses = intents_for(query)[t].clauses
    except CendatError:
        return parents
    return frozenset(name for name in parents
                     if any(query.scope[i].where_map.get(name, ALL) is ALL for i in clauses) or not clauses)


class _Reading:
    """One call of :meth:`CatalogMetadata.facts`: the snapshot it reads, the
    cancel token, and what it has read, each document once."""

    def __init__(self, snapshot: Any, cancel: Any) -> None:
        self.snapshot = snapshot
        self.cancel = cancel
        self.records: dict = {}
        self.levels: dict = {}
        self.variables: dict = {}
        self.attributes: dict = {}
        self.schemas: dict = {}
        self.identifiers: dict = {}
        self.level_records: dict = {}

    # -- reading, each document once ---------------------------------------------------

    def _read(self, call: Any, *args: Any) -> Any:
        check_cancel(self.cancel)
        value = call(*args, cancel=self.cancel)
        check_cancel(self.cancel)
        return value

    def product_list(self) -> dict:
        if not self.records:
            self.records = {r.ref: r for r in self._read(self.snapshot.products)}
        return self.records

    def levels_of(self, product: Any) -> tuple:
        if product not in self.levels:
            self.levels[product] = self._read(self.snapshot.levels, product)
        return self.levels[product]

    def variables_of(self, product: Any) -> dict:
        """The product's variable list by name, and (in :attr:`attributes`)
        every name an entry gives as an attribute column."""
        if product not in self.variables:
            records = self._read(self.snapshot.variables, product)
            self.variables[product] = {r.name: r for r in records}
            owners: dict = {}
            for r in records:  # by name: the first variable that names it
                for a in r.attributes:
                    owners.setdefault(a, r.name)
            self.attributes[product] = owners
        return self.variables[product]

    def schema(self, product: Any, group: str) -> Any:
        """The group's own document, or None when the product has no such
        group (the service's answer, ``selection.unknown_group``)."""
        key = (product, group)
        if key not in self.schemas:
            try:
                self.schemas[key] = self._read(self.snapshot.group_schema, product, group)
            except SelectionError as exc:
                if any(i.code != SELECTION_UNKNOWN_GROUP for i in exc.issues):
                    raise
                self.schemas[key] = None
        return self.schemas[key]

    def identifiers_of(self, product: Any, level: Any) -> tuple:
        if product not in self.identifiers:
            self.identifiers[product] = self._read(self.snapshot.identifiers, product, level)
        return self.identifiers[product]

    # -- every problem of the query, at once ----------------------------------------------

    def check(self, query: Query) -> None:
        """Read what the query needs and raise one ``SelectionError`` with
        every problem found; return when there is none."""
        problems = Problems()
        self.product_list()
        targets = query.targets
        known = []
        levelled: dict = {}
        for t, target in enumerate(targets):
            product = target.product
            # The catalog's own lookup: it refuses a product or a level
            # that holds a key it holds before anything is read.
            try:
                record = self._read(self.snapshot.level_record, product, target.level)
            except SelectionError as exc:
                codes = {i.code for i in exc.issues}
                if codes == {SELECTION_UNKNOWN_PRODUCT}:
                    problems.add(SELECTION_UNKNOWN_PRODUCT, "This product is not in the catalog.", field="products",
                                 path=("targets", t, "product"), value=str(product))
                    continue
                if codes != {SELECTION_UNKNOWN_LEVEL}:
                    raise
                problems.add(SELECTION_UNKNOWN_LEVEL,
                             f"{clipped(product)} has no level with this name, summary level and parents.",
                             field="levels", path=("targets", t, "level"), product=product, level=target.level,
                             value=target.level.name)
                known.append(t)
                continue
            known.append(t)
            self.level_records[t] = record
            levelled.setdefault(product, record.level)
        for t in known:
            target = targets[t]
            if isinstance(target.measures, Group):
                self._check_group(target, t, problems)
            else:
                self._check_variables(target, t, problems)
        self._check_options(query, known, levelled, problems)
        problems.raise_if_any(SelectionError)

    def _check_group(self, target: Any, t: int, problems: Problems) -> None:
        if self.schema(target.product, target.measures.name) is None:
            problems.add(SELECTION_UNKNOWN_GROUP, f"{clipped(target.product)} has no group of this name.", field="groups",
                         path=("targets", t, "measures", "name"), product=target.product, value=target.measures.name)

    def _check_variables(self, target: Any, t: int, problems: Problems) -> None:
        product = target.product
        entries = self.variables_of(product)
        attributes = self.attributes[product]
        geography = set(target.level.hierarchy)
        for j, name in enumerate(target.measures.names):
            if name in geography or name in attributes:
                continue
            record = entries.get(name)
            if record is None:
                problems.add(SELECTION_UNKNOWN_VARIABLE, f"{clipped(product)} has no variable of this name.",
                             field="variables", path=("targets", t, "measures", "names", j), product=product, value=name)
            elif record.predicate_only:
                problems.add(SELECTION_UNKNOWN_VARIABLE,
                             f"In {clipped(product)} this name only selects places (it is a predicate, such as for, in "
                             f"or ucgid); it cannot be asked for as a column.",
                             field="variables", path=("targets", t, "measures", "names", j), product=product, value=name)

    def _check_options(self, query: Query, known: list, levelled: dict, problems: Problems) -> None:
        options = query.options
        if not (options.names or options.geoids or options.geometry):
            return
        targets = query.targets
        for product in dict.fromkeys(targets[t].product for t in known):
            level = levelled.get(product)
            if level is None:
                # No target names a level the product has: ask about any of
                # its levels (the answer does not depend on the level).
                own = self.levels_of(product)
                if not own:
                    continue  # no level at all: the level problems say so
                level = own[0].level
            offered = self.identifiers_of(product, level)
            of_variables = any(targets[t].product == product and isinstance(targets[t].measures, Variables) for t in known)
            if options.names and of_variables and "NAME" not in offered:
                named = self._name_column(product)
                problems.add(OPTIONS_UNSUPPORTED,
                             f"{clipped(product)} has no NAME column, so the names option cannot be met for it."
                             + (f" Its places are named in its {clipped(named)} column: ask for {clipped(named)} as a "
                                f"variable." if named else ""),
                             field="options", path=("options", "names"), product=product, value="names")
            if options.geoids and of_variables and "GEO_ID" not in offered:
                problems.add(OPTIONS_UNSUPPORTED,
                             f"{clipped(product)} has no GEO_ID column, so the identifiers option cannot be met for it.",
                             field="options", path=("options", "geoids"), product=product, value="geoids")
            if options.geometry and "GEO_ID" not in offered:
                problems.add(OPTIONS_UNSUPPORTED,
                             f"Boundaries are joined to rows by GEO_ID, which {clipped(product)} does not have, so the "
                             f"boundaries option cannot be met for it.",
                             field="options", path=("options", "geometry"), product=product, value="geometry")

    def _name_column(self, product: Any) -> Optional[str]:
        """The column other than ``NAME`` that names the product's places
        (the first of ``GEO_TTL`` and ``GEONAME`` its variable list offers),
        or None."""
        entries = self.variables.get(product)
        if entries is None:
            return None
        attributes = self.attributes[product]
        for column in NAME_COLUMNS[1:]:
            if (column in entries and not entries[column].predicate_only) or column in attributes:
                return column
        return None

    # -- the facts of one target ----------------------------------------------------------

    def target_facts(self, query: Query, t: int) -> TargetFacts:
        target = query.targets[t]
        product = target.product
        record = self.level_records[t]
        level = record.level
        open_ = _left_open(query, t)
        unlistable = set()
        listing: list = []
        for name in level.requires:
            parent = self._read(self.snapshot.parent_level, product, level, name)
            if parent is None:
                unlistable.add(name)
            elif name in open_:
                # Only a parent some clause leaves open can be listed by a
                # run; the column is read for those alone.
                listing.append((name, self._read(self.snapshot.listing_column, product, parent)))
        return TargetFacts(
            listing_columns=tuple(listing),
            columns=self._columns(query, t),
            level=record,
            layout=None,
            capability=None,
            identifiers=tuple(x for x in IDENTIFIERS if x in self.identifiers_of(product, level)),
            unlistable_levels=frozenset(unlistable),
            chunking=self.records[product].kind != "microdata",
            microdata=self.records[product].kind == "microdata",
        )

    def _columns(self, query: Query, t: int) -> tuple:
        target = query.targets[t]
        product = target.product
        geography = set(target.level.hierarchy)
        if isinstance(target.measures, Group):
            schema = self.schema(product, target.measures.name)
            described = {m.name: m for m in schema.members}
            planned = planned_columns(query, t, members=schema.names)
            owners: dict = {}
        else:
            described = self.variables_of(product)
            names = target.measures.names
            # An estimate's attribute columns, in the order the query asks
            # for estimates; each names the first estimate that lists it.
            owners = {}
            for name in names:
                entry = described.get(name)
                for a in entry.attributes if entry is not None else ():
                    owners.setdefault(a, name)
            planned = planned_columns(query, t, attributes=tuple(owners) if query.options.attributes else ())
        out = []
        for index, (name, added_for) in enumerate(planned):
            if name in geography:
                out.append(Column(index=index, name=name, role="geography"))
                continue
            role = _ROLES.get(name, "measure")
            entry = described.get(name)
            attribute_of = None
            if role == "measure" and not isinstance(target.measures, Group):
                attribute_of = owners.get(name) or (entry.attribute_of if entry is not None else None)
                if attribute_of is None and entry is None:
                    attribute_of = self.attributes[product].get(name)
                if entry is None and attribute_of is not None:
                    entry = self._attribute_entry(product, attribute_of, name)
            declared = entry.declared_type if entry is not None else None
            out.append(Column(
                index=index,
                name=name,
                role=role,
                label=entry.label if entry is not None else None,
                concept=entry.concept if entry is not None else None,
                group=entry.groups[0] if entry is not None and len(entry.groups) == 1 else None,
                declared_type=declared,
                effective_type=(declared or "string") if role == "measure" else "string",
                attribute_of=attribute_of,
                value_labels=entry.value_labels if entry is not None else (),
                added_for=added_for,
            ))
        return tuple(out)

    def _attribute_entry(self, product: Any, estimate: str, name: str) -> Optional[Any]:
        """The record of the attribute column ``name`` of ``estimate``: the
        member of that name in the own document of a group the estimate
        belongs to (each document read once a call), or None when no such
        document declares it."""
        entry = self.variables[product].get(estimate)
        for group in entry.groups if entry is not None else ():
            schema = self.schema(product, group)
            if schema is None:
                continue
            for member in schema.members:
                if member.name == name:
                    return member
        return None
