"""The chainable helper of cendat 1.0: :class:`CenDatHelper`, on the engine.

List, then set, then get::

    h = CenDatHelper(years=2023, key=my_key)
    products = h.list_products(patterns="5-year")
    h.set_products(products[:1])
    h.set_geos("050")                    # counties, by summary level
    h.set_variables(["B01001_001E"])
    result = h.get_data(within={"state": "10"})

**What it holds.** A :class:`~cendat.contracts.Selection` (the years, the
products, and per product its levels, groups and variables), a key, and an
engine. It remembers nothing it has listed: a setter is given what to set
(a listing, a slice of one, records, references or names), never "the last
listing". The read-only views (:attr:`~CenDatHelper.products`,
:attr:`~CenDatHelper.geos`, :attr:`~CenDatHelper.groups`,
:attr:`~CenDatHelper.variables`) read the selected records from the
engine's catalog.

**Setters** resolve what they are given against the catalog at once (which
may read metadata), then either replace that part of the selection and
return the helper, or raise and change nothing. A setter that raised is
remembered by its kind (years, products, levels, groups, variables):
:meth:`~CenDatHelper.query`, :meth:`~CenDatHelper.plan`,
:meth:`~CenDatHelper.start` and :meth:`~CenDatHelper.get_data` then raise
``SelectionError`` (``selection.edit_failed``) naming the failed call,
until a setter of that kind succeeds or
:meth:`~CenDatHelper.dismiss_failed_edit` is called. So the next notebook
cell cannot fetch the earlier selection as though the edit had been made.

**Running.** ``get_data`` is one run of the engine, blocking: it always
returns a :class:`~cendat.contracts.Result` or raises. ``strict`` says what
an incomplete result does: ``"all"`` (the default) raises
``IncompleteResultError`` for anything missing, data or boundaries, with the
result on the exception; ``"data"`` only for missing data; ``"none"`` never.
An error in the request itself always raises, and a key the service refused
is one: ``CredentialError``, with the result on the exception. ``start``
returns the run's handle at once; ``plan`` returns the preview.

**The engine.** With ``engine=None`` the helper makes one
(:func:`cendat.engine.create_engine`) the first time it needs it, and owns
it. :meth:`~CenDatHelper.clone` makes a helper with the same selection that
shares that engine (one limit on requests in flight, one key), for another
thread. An owned engine is closed when the last helper sharing it is closed
(:meth:`~CenDatHelper.close`, or leaving a ``with`` block), which cancels
what is still running, or when the last helper is collected and every run
it started has ended. An engine passed in is the caller's and is never
closed by the helper. A result stays readable after its helper and engine
are gone.

A helper is for one thread at a time; give each thread its own
:meth:`~CenDatHelper.clone`. It cannot be pickled or deep-copied: it holds
an engine and a key. Save the query instead (``h.query().save(path)``).
"""

from __future__ import annotations

import logging
import threading
import weakref
from typing import Any, Iterable, Optional

from cendat.contracts import (
    NATION,
    CendatError,
    CredentialError,
    GroupRecord,
    Issue,
    LevelRecord,
    LevelRef,
    Listing,
    MetadataUnavailableError,
    Options,
    Plan,
    ProductRecord,
    ProductRef,
    Query,
    QueryError,
    Result,
    RunFinished,
    RunSettings,
    RunStateError,
    SelectionError,
    VariableRecord,
    applicable_clauses,
    scope_from_within,
    selection_from_query,
)
from cendat.contracts import Selection
from cendat.contracts import errors as E
from cendat.contracts.catalog import bounded_items, check_logic
from cendat.contracts.query import MAX_NAMES
from cendat.engine import Credential, Engine, Run, create_engine

from .describe import GroupDescription
from .report import DEFAULT, ConsoleReporter

__all__ = ["CenDatHelper", "STRICT_MODES"]

logger = logging.getLogger("cendat.helper")

#: The values of ``get_data``'s ``strict``.
STRICT_MODES = ("all", "data", "none")
#: The kinds of edit a failed setter is remembered by, with the setter's name
#: and the field its issues belong to.
EDIT_KINDS = {
    "years": ("set_years", "years"),
    "products": ("set_products", "products"),
    "geos": ("set_geos", "levels"),
    "groups": ("set_groups", "groups"),
    "variables": ("set_variables", "variables"),
}
#: How long ``get_data`` waits, after the run has ended, for the reporter to
#: be given the run's last event (the engine delivers it promptly; this only
#: bounds a delivery thread that is stuck in someone else's code).
REPORT_WAIT = 10.0
#: How long closing an owned engine waits for its activities to end.
CLOSE_TIMEOUT = 5.0


def _issue(code: str, message: str, **kw: Any) -> Issue:
    return Issue(code=code, message=message, **kw)


def _closed_error() -> RunStateError:
    return RunStateError(_issue(E.RUN_BAD_STATE, "This helper is closed: make a new CenDatHelper, or use one that is "
                                "still open (a clone made before closing)."))


# --------------------------------------------------------------------------
# The engine, shared between a helper and its clones
# --------------------------------------------------------------------------


def _on_engine_thread(engine: Engine) -> bool:
    """Whether the calling thread is one of ``engine``'s own (a run, an
    event delivery, a send, its timer): an engine is never closed from
    there. An engine whose answer raises is treated as though it were, so
    the close is made from a thread of the helper's own, which is safe from
    anywhere."""
    try:
        return bool(engine.owns_thread())
    except Exception:  # noqa: BLE001 - closing elsewhere is safe whatever the answer
        return True


class _Shared:
    """The engine of a helper and its clones, how many of them are still
    open, and the runs they started that are still going. Made once per
    family of helpers; never refers to a helper, so a helper can be
    collected while its runs go on.

    An owned engine is closed when no helper is left and no run started
    with :meth:`CenDatHelper.start` is still going; or at once, cancelling
    those runs, when the last helper is closed explicitly. Each such run is
    watched by a thread that waits on the run itself (not on its events,
    which may be dropped), so its end is always noticed."""

    def __init__(self, engine: Optional[Engine], credential: Optional[Credential]) -> None:
        self._lock = threading.Lock()
        self._engine = engine
        self.owned = engine is None
        #: The key the helpers were given (for an engine not yet made, the
        #: key it is made with), or None.
        self._credential = credential
        self._users = 0
        self._runs = 0
        self._ended = False
        #: The threads that watch the runs started with ``start()`` (those
        #: that ended are dropped when the next is added).
        self.watchers: list = []
        #: The thread that closed the engine, when it was closed from one of
        #: the engine's own threads.
        self.closer: Optional[threading.Thread] = None
        #: What the engine's ``close()`` reported still running, once closed.
        self.left: tuple = ()

    def engine(self) -> Engine:
        """The engine, made now when it is owned and not yet made."""
        with self._lock:
            if self._ended:
                raise _closed_error()
            if self._engine is None:
                self._engine = create_engine(self._credential)
            return self._engine

    def set_key(self, credential: Optional[Credential]) -> None:
        with self._lock:
            if self._ended:
                raise _closed_error()
            engine = self._engine
            self._credential = credential
        if engine is not None:
            engine.set_credential(credential)

    def holds_key(self, text: str) -> bool:
        """Whether ``text`` holds a key this family of helpers or its engine
        holds."""
        credential = self._credential
        if credential is not None and credential.occurs_in(text):
            return True
        engine = self._engine
        return engine is not None and bool(engine.holds_key(text))

    def join(self) -> None:
        with self._lock:
            if self._ended:
                raise _closed_error()
            self._users += 1

    def watch(self, run: Run) -> None:
        """Keep the engine open until ``run`` has ended, even when every
        helper has gone."""
        with self._lock:
            self._runs += 1
        thread = threading.Thread(target=self._watch, args=(run,), name=f"cendat.helper.watch-{run.id}", daemon=True)
        with self._lock:
            self.watchers = [t for t in self.watchers if t.is_alive()] + [thread]
        try:
            thread.start()
        except BaseException:
            self._run_ended()
            raise

    def _watch(self, run: Run) -> None:
        try:
            run.wait()
        finally:
            self._run_ended()

    def _run_ended(self) -> None:
        with self._lock:
            self._runs -= 1
        self._settle()

    def leave(self, *, explicit: bool = False, timeout: float = CLOSE_TIMEOUT) -> tuple:
        """One helper is done. When it was the last and the engine is owned,
        close the engine: at once when the helper was closed explicitly
        (which cancels the runs still going), else once its runs have
        ended. Returns what ``close()`` reported still running (empty when
        it closed everything, or did not close)."""
        with self._lock:
            self._users -= 1
        return self._settle(force=explicit, timeout=timeout)

    def _settle(self, *, force: bool = False, timeout: float = CLOSE_TIMEOUT) -> tuple:
        with self._lock:
            if self._users > 0 or not self.owned or self._ended or (self._runs > 0 and not force):
                return ()
            self._ended = True
            engine, self._engine = self._engine, None
            self._credential = None
        if engine is None:
            return ()
        if _on_engine_thread(engine):
            thread = threading.Thread(target=self._close, args=(engine, timeout), name="cendat-helper-close", daemon=True)
            self.closer = thread
            thread.start()
            return ()
        return self._close(engine, timeout)

    def _close(self, engine: Engine, timeout: float = CLOSE_TIMEOUT) -> tuple:
        try:
            self.left = tuple(engine.close(timeout))
        except Exception as exc:  # noqa: BLE001 - a finalizer never raises
            logger.warning("cendat: closing the helper's engine failed (%s)", type(exc).__name__)
            self.left = ("engine.close",)
        return self.left


def _leave(shared: _Shared) -> tuple:
    return shared.leave()


# --------------------------------------------------------------------------
# What a run reports
# --------------------------------------------------------------------------


class _Relay:
    """The ``on_event`` of a blocking ``get_data``: hands each event to the
    reporter, holding back those that arrive before the opening line has
    been written, so that the reporter's account is in order. A reporter
    that raises is logged once and the run goes on."""

    def __init__(self, reporter: Any, verbose: bool) -> None:
        self._reporter = reporter
        self._verbose = verbose
        self._lock = threading.Lock()
        self._held: Optional[list] = []
        self._complained = False
        #: Set once the run's last event has been given to the reporter.
        self.finished = threading.Event()

    def _call(self, method: str, *args: Any, **kwargs: Any) -> None:
        try:
            getattr(self._reporter, method)(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - a reporter never breaks a run
            if not self._complained:
                self._complained = True
                logger.warning("cendat: the reporter raised %s; its later errors in this run are not logged",
                               type(exc).__name__)

    def __call__(self, event: Any) -> None:
        with self._lock:
            if self._held is not None:
                self._held.append(event)
                return
            self._deliver(event)

    def _deliver(self, event: Any) -> None:
        self._call("event", event, verbose=self._verbose)
        if isinstance(event, RunFinished):
            self.finished.set()

    def begin(self, query: Query) -> None:
        """Write the opening line, then what arrived meanwhile."""
        with self._lock:
            self._call("begin", query)
            held, self._held = self._held, None
            for event in held or ():
                self._deliver(event)


# --------------------------------------------------------------------------
# The helper
# --------------------------------------------------------------------------


def _bad(message: str, *, field: Optional[str] = None, value: Any = None, code: str = E.QUERY_BAD_VALUE) -> QueryError:
    return QueryError(_issue(code, message, field=field, path=(field,) if field else (),
                             value=None if value is None else E.describe_value(value)))


def _selection_error(code: str, message: str, *, field: str, product: Optional[ProductRef] = None,
                     level: Optional[LevelRef] = None, value: Optional[str] = None) -> Issue:
    return _issue(code, message, field=field, path=(field,), product=product, level=level,
                  value=None if value is None else E.describe_value(value))


def _listing_required(kind: str, example: str) -> SelectionError:
    call, field = EDIT_KINDS[kind]
    return SelectionError(_issue(
        E.LISTING_REQUIRED,
        f"{call}() needs what to set: pass a listing, records or names, for example "
        f"{kind} = h.list_{kind}(...) then h.{call}({kind}), or h.{call}({example}).",
        field=field, path=(field,),
    ))


class CenDatHelper:
    """Discover Census products and their geographies, groups and variables,
    select what to fetch, and fetch it (see the module docstring).

    ``years``: an int or an iterable of ints, which filter
    :meth:`list_products` and expand a dataset path given to
    :meth:`set_products`. ``key``: the Census API key (text), or None to
    load one later with :meth:`load_key`. ``engine``: an engine to use
    (never closed by the helper), or None for one the helper makes when
    first needed and owns. ``reporter``: what reports ``get_data`` as it
    runs: :data:`~cendat.report.DEFAULT` (lines on ``sys.stdout``), another
    :class:`~cendat.report.Reporter`, or None for silence.

    Every setter and :meth:`load_key`, :meth:`clear_key` and
    :meth:`dismiss_failed_edit` return the helper, so calls chain.
    """

    def __init__(self, years: Any = None, key: Optional[str] = None, *, engine: Optional[Engine] = None,
                 reporter: Any = DEFAULT) -> None:
        if engine is not None and not isinstance(engine, Engine):
            raise TypeError("engine is a cendat.engine.Engine or None")
        if reporter is DEFAULT:
            reporter = ConsoleReporter()
        elif reporter is not None and not (callable(getattr(reporter, "begin", None)) and callable(getattr(reporter, "event", None))):
            raise TypeError("reporter is a cendat.report.Reporter, DEFAULT or None")
        credential = _credential(key) if key is not None else None
        selection = Selection()
        if years is not None:
            selection = selection.with_years(_years(years))
        self._init(_Shared(engine, credential), selection, reporter, {})
        if engine is not None and credential is not None:
            engine.set_credential(credential)

    def _init(self, shared: _Shared, selection: Selection, reporter: Any, failed: dict) -> None:
        shared.join()
        self._shared = shared
        self._selection = selection
        self._reporter = reporter
        self._failed = dict(failed)
        self._closed = False
        self._finalizer = weakref.finalize(self, _leave, shared)

    # -- copies -----------------------------------------------------------------

    def clone(self) -> "CenDatHelper":
        """A helper with the same selection and its own record of failed
        edits (a copy of this one's), that shares this helper's engine and
        key: the requests of both count against one limit on requests in
        flight. Give each thread its own clone."""
        self._check_open()
        other = object.__new__(type(self))
        other._init(self._shared, self._selection, self._reporter, self._failed)
        return other

    @classmethod
    def from_query(cls, query: Query, key: Optional[str] = None, *, engine: Optional[Engine] = None,
                   reporter: Any = DEFAULT) -> "CenDatHelper":
        """A helper whose selection is the one ``query`` was made from, with
        its scope and options: ``get_data()`` with no ``within`` runs the
        query again. A query that a selection cannot express (different
        variables for two levels of one product, groups and variables side
        by side) raises ``SelectionError`` (``selection.not_editable``); run
        such a query with ``engine.start(query)``."""
        selection = selection_from_query(query)
        helper = cls(key=key, engine=engine, reporter=reporter)
        helper._selection = selection
        return helper

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("A CenDatHelper cannot be pickled or copied: it holds an engine and a key. Use clone() for another "
                        "helper, or save the query (h.query().save(path)) to keep the selection.")

    def __reduce__(self) -> Any:
        return self.__reduce_ex__(2)

    def __deepcopy__(self, memo: Any) -> Any:
        return self.__reduce_ex__(2)

    def __copy__(self) -> Any:
        return self.__reduce_ex__(2)

    def __getstate__(self) -> Any:
        return self.__reduce_ex__(2)

    def __repr__(self) -> str:
        s = self._selection
        state = "closed" if self._closed else ("key loaded" if self._shared._credential is not None else "no key loaded here")
        return (f"CenDatHelper(years={list(s.years)}, products={len(s.products)}, geos={len(s.levels)}, "
                f"groups={len(s.groups)}, variables={len(s.variables)}, {state})")

    # -- lifetime ---------------------------------------------------------------

    def close(self, timeout: float = CLOSE_TIMEOUT) -> tuple:
        """Close this helper. When it is the last open helper sharing an
        engine the helper made, that engine is closed too, at once: runs
        still going (those started with :meth:`start` included) are
        cancelled, and the engine's threads end. A helper that is collected
        without being closed waits instead for its runs to end before the
        engine is closed. An engine passed in is never closed. Safe to
        repeat. ``timeout`` bounds the wait for the engine's activities to
        end (a request already on the wire is not interrupted). Returns what
        the engine reported still running when it was closed here (empty
        when everything ended, or when the engine stays open)."""
        if self._closed:
            return ()
        self._closed = True
        if self._finalizer.detach() is None:  # already collected at exit
            return ()
        return self._shared.leave(explicit=True, timeout=timeout)

    @property
    def closed(self) -> bool:
        return self._closed

    def __enter__(self) -> "CenDatHelper":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _check_open(self) -> None:
        if self._closed:
            raise _closed_error()

    @property
    def engine(self) -> Engine:
        """The engine this helper runs on: made now if the helper owns it and
        has not needed it yet. Shared with every clone."""
        self._check_open()
        return self._shared.engine()

    @property
    def _catalog(self) -> Any:
        return self.engine.catalog

    # -- the key ------------------------------------------------------------------

    def load_key(self, key: str) -> "CenDatHelper":
        """Use ``key`` (a Census API key: 32 to 128 letters and digits) from
        now on. It is set on the engine this helper shares with its clones,
        so every helper sharing the engine uses it, and runs already started
        keep the key they started with. An empty or malformed key raises
        ``CredentialError`` and changes nothing."""
        self._check_open()
        if key is None:
            raise CredentialError(_issue(E.CREDENTIAL_INVALID, "load_key() needs a key; to remove the key use clear_key().",
                                         field="key"))
        self._shared.set_key(_credential(key))
        return self

    def clear_key(self) -> "CenDatHelper":
        """Remove the key from the engine this helper shares with its clones,
        so no later run of any of them sends one (runs already started keep
        theirs)."""
        self._check_open()
        self._shared.set_key(None)
        return self

    # -- read-only views ------------------------------------------------------------

    @property
    def selection(self) -> Selection:
        """What is selected, as a :class:`~cendat.contracts.Selection`."""
        return self._selection

    @property
    def years(self) -> tuple:
        """The years, sorted: they filter :meth:`list_products` and expand a
        dataset path given to :meth:`set_products`."""
        return tuple(sorted(self._selection.years))

    @property
    def products(self) -> tuple:
        """The selected products, as records from the catalog."""
        records = {r.ref: r for r in self._catalog.products()}
        return tuple(self._known(records, ref, ref, "products") for ref in self._selection.products)

    @property
    def geos(self) -> tuple:
        """The selected levels, as records from the catalog, by product."""
        out = []
        for product in self._selection.products:
            records = {r.level: r for r in self._catalog.levels(product)}
            out.extend(self._known(records, level, product, "levels") for p, level in self._selection.levels if p == product)
        return tuple(out)

    @property
    def groups(self) -> tuple:
        """The selected groups, as records from the catalog, by product."""
        out = []
        for product in self._selection.products:
            records = {r.name: r for r in self._catalog.groups(product)}
            out.extend(self._known(records, name, product, "groups") for p, name in self._selection.groups if p == product)
        return tuple(out)

    @property
    def variables(self) -> tuple:
        """The selected variables, as records from the catalog, by product:
        one record per variable."""
        out = []
        for product in self._selection.products:
            records = {r.name: r for r in self._catalog.variables(product)}
            out.extend(self._known(records, name, product, "variables") for p, name in self._selection.variables if p == product)
        return tuple(out)

    @staticmethod
    def _known(records: dict, key: Any, product: ProductRef, field: str) -> Any:
        try:
            return records[key]
        except KeyError:
            code = {"products": E.SELECTION_UNKNOWN_PRODUCT, "levels": E.SELECTION_UNKNOWN_LEVEL,
                    "groups": E.SELECTION_UNKNOWN_GROUP, "variables": E.SELECTION_UNKNOWN_VARIABLE}[field]
            shown = key if isinstance(key, str) else getattr(key, "name", str(key))
            raise SelectionError(_selection_error(code, f"The catalog no longer lists {E.quoted(shown)} of "
                                                  f"{E.clipped(product)}.", field=field, product=product, value=shown)) from None

    # -- listings ---------------------------------------------------------------------

    def list_products(self, years: Any = None, patterns: Any = None, *, logic: Any = "all", match_in: str = "title") -> Listing:
        """The products of the catalog, as a :class:`~cendat.contracts.Listing`.

        ``years`` (an int or ints; the helper's years when None, every year
        when it has none) keeps the products of those vintages.
        ``patterns`` (a regular expression or several, case ignored) keeps
        those whose ``match_in`` (``"title"``: the display title, or
        ``"desc"``) matches all of them (``logic="all"``) or any
        (``"any"``)."""
        self._check_open()
        if years is None and self._selection.years:
            years = self._selection.years
        return self._catalog.search("products", patterns=patterns, logic=check_logic(logic), match_in=match_in, years=years)

    def list_geos(self, patterns: Any = None, *, logic: Any = "all") -> Listing:
        """The geography levels of the selected products, matched on the
        level's name. ``.names`` gives the summary levels (a level without
        one shows its name)."""
        self._check_open()
        return self._catalog.search("levels", products=self._products_needed("listing levels"), patterns=patterns,
                                    logic=check_logic(logic))

    def list_groups(self, patterns: Any = None, *, logic: Any = "all", match_in: str = "description") -> Listing:
        """The groups of the selected products, matched on ``match_in``
        (``"description"`` or ``"name"``)."""
        self._check_open()
        return self._catalog.search("groups", products=self._products_needed("listing groups"), patterns=patterns,
                                    logic=check_logic(logic), match_in=match_in)

    def list_variables(self, patterns: Any = None, *, logic: Any = "all", match_in: str = "label", groups: Any = None) -> Listing:
        """The variables of the selected products, matched on ``match_in``
        (``"label"``, ``"name"`` or ``"concept"``). ``groups`` (a name or
        names) keeps the variables of those groups; when None, the selected
        groups are the filter, if any are selected."""
        self._check_open()
        if groups is None and self._selection.groups:
            groups = tuple(dict.fromkeys(name for _, name in self._selection.groups))
        return self._catalog.search("variables", products=self._products_needed("listing variables"), patterns=patterns,
                                    logic=check_logic(logic), match_in=match_in, groups=groups)

    def codes(self, level: Any, pattern: Optional[str] = None, *, within: Any = None, product: Any = None) -> Listing:
        """The codes of one level of one product: ``product`` (a reference, a
        record, ``"dataset@vintage"``), or the only selected product.
        ``level`` is a level record, a :class:`~cendat.contracts.LevelRef`,
        a summary level, or a level's name. ``within`` maps parent levels to
        codes (``{"state": "10"}``); ``pattern`` filters on the place's
        name. Reading codes sends a data request, so it needs the key."""
        self._check_open()
        ref = self._one_product(product)
        catalog = self._catalog
        if isinstance(level, LevelRecord):
            if level.product != ref:
                raise SelectionError(_selection_error(E.SELECTION_PRODUCT_NOT_SELECTED,
                                                      f"This level record belongs to {E.clipped(level.product)}, not to "
                                                      f"{E.clipped(ref)}.", field="levels", product=level.product,
                                                      value=level.level.name))
            level = level.level
        if not isinstance(level, LevelRef):
            if not isinstance(level, str):
                raise _bad("level is a level record, a LevelRef, a summary level or a level's name.", field="levels",
                           value=level)
            self._refuse_key(level, "levels")
            records = catalog.levels(ref)
            found = [r for r in records if r.level.sumlev == level] or [r for r in records if r.level.name == level]
            if not found:
                raise SelectionError(_selection_error(E.SELECTION_UNKNOWN_LEVEL,
                                                      f"{E.clipped(ref)} has no level with the summary level or name "
                                                      f"{E.quoted(level)}.", field="levels", product=ref, value=level))
            if len(found) > 1:
                raise _ambiguous(ref, level, found)
            level = found[0].level
        return catalog.codes(ref, level, within=within, pattern=pattern)

    def describe_groups(self, groups: Any = None) -> GroupDescription:
        """The variables of ``groups`` (a name or names; the selected groups
        when None) in each selected product that has them, with each
        variable's place in its label's hierarchy. Prints as the indented
        hierarchy."""
        self._check_open()
        products = self._products_needed("describing groups")
        if groups is None:
            names = list(dict.fromkeys(name for _, name in self._selection.groups))
            if not names:
                raise SelectionError(_issue(E.SELECTION_NO_MEASURES, "No group is given or selected: pass group names, or "
                                            "select groups with set_groups().", field="groups", path=("groups",)))
        else:
            names = list(dict.fromkeys(self._names(groups, "groups")))
        wanted = set(names)
        catalog = self._catalog
        product_records = {r.ref: r for r in catalog.products()}
        group_records, variable_records, problems = [], [], []
        for ref in products:
            try:
                found = [g for g in catalog.groups(ref) if g.name in wanted]
                if found:
                    variable_records.extend(v for v in catalog.variables(ref) if wanted & set(v.groups))
            except MetadataUnavailableError as exc:
                problems.extend(exc.issues)
                continue
            group_records.extend(found)
        if problems:
            raise MetadataUnavailableError(tuple(problems))
        missing = [n for n in names if not any(g.name == n for g in group_records)]
        if missing:
            raise SelectionError(tuple(
                _selection_error(E.SELECTION_UNKNOWN_GROUP, f"No selected product has the group {E.quoted(n)}.",
                                 field="groups", value=n) for n in missing))
        return GroupDescription.from_records((product_records[p] for p in products if p in product_records), group_records,
                                             variable_records)

    def _products_needed(self, what: str) -> tuple:
        products = self._selection.products
        if not products:
            raise SelectionError(_issue(E.SELECTION_NO_PRODUCTS, f"No product is selected: select products with "
                                        f"set_products() before {what}.", field="products", path=("products",)))
        return products

    def _one_product(self, product: Any) -> ProductRef:
        if product is None:
            selected = self._selection.products
            if len(selected) == 1:
                return selected[0]
            if not selected:
                raise SelectionError(_issue(E.SELECTION_NO_PRODUCTS, "No product is selected: select one with "
                                            "set_products(), or name one with product=...", field="products",
                                            path=("products",)))
            raise SelectionError(_issue(E.SELECTION_PRODUCT_REQUIRED,
                                        f"{len(selected)} products are selected: name the one to read with "
                                        "product=... (a product record, a ProductRef or 'dataset@vintage').",
                                        field="products", path=("products",)))
        if isinstance(product, ProductRecord):
            return product.ref
        if isinstance(product, ProductRef):
            return product
        if isinstance(product, str):
            self._refuse_key(product, "products")
            if "@" in product:
                return ProductRef.parse(product)
            matches = [r.ref for r in self._catalog.products() if r.display == product]
            if len(matches) == 1:
                return matches[0]
        raise _bad("product is a product record, a ProductRef, 'dataset@vintage' or a display title.", field="products",
                   value=product)

    # -- setters --------------------------------------------------------------------------

    def dismiss_failed_edit(self) -> "CenDatHelper":
        """Forget every failed setter, so that the selection as it stands can
        be fetched."""
        self._failed.clear()
        return self

    def _edit(self, kind: str, make: Any) -> "CenDatHelper":
        """Replace the selection with ``make()``, or remember that the edit
        of ``kind`` failed and raise, the selection unchanged."""
        self._check_open()
        try:
            selection = make()
        except Exception as exc:
            self._failed[kind] = exc
            raise
        self._selection = selection
        self._failed.pop(kind, None)
        return self

    def set_years(self, years: Any) -> "CenDatHelper":
        """Set the years (an int or an iterable of ints). They only filter
        :meth:`list_products` and expand dataset paths given to
        :meth:`set_products`; a malformed value raises ``QueryError``."""
        return self._edit("years", lambda: self._selection.with_years(_years(years)))

    def set_products(self, products: Any = None, *, where_available: bool = False) -> "CenDatHelper":
        """Select products: a listing of products (or a slice of one),
        product records, :class:`~cendat.contracts.ProductRef` values, or
        names: ``"acs/acs5@2023"``, a display title in full
        (``"... (2023/acs/acs5)"``), or a dataset path such as
        ``"acs/acs5"``, which means that dataset in each of the helper's
        years. A dataset missing from some of those years raises
        ``SelectionError`` naming them, unless ``where_available=True``,
        which takes it wherever it exists; one that exists in none raises
        either way.

        The levels, groups and variables of products still selected are
        kept; those of products no longer selected are dropped."""
        return self._edit("products", lambda: self._resolve_products(products, where_available))

    def set_geos(self, values: Any = None, by: str = "sumlev", *, where_available: bool = False) -> "CenDatHelper":
        """Select geography levels: a listing of levels (or a slice),
        level records, :class:`~cendat.contracts.LevelRef` values, or text:
        a summary level (``by="sumlev"``) or a level's name
        (``by="desc"``), looked up in every selected product. Text that
        matches several levels of one product (a name used under different
        parents) raises ``SelectionError`` (``selection.ambiguous_level``)
        listing them; select one by its record or reference. Text missing
        from some selected product raises unless ``where_available=True``."""
        return self._edit("geos", lambda: self._resolve_levels(values, by, where_available))

    def set_groups(self, names: Any = None, *, where_available: bool = False) -> "CenDatHelper":
        """Select groups (a listing, records, or names, case sensitive, looked
        up in every selected product). Whole groups become the request: the
        selected variables are cleared. A name missing from some selected
        product raises unless ``where_available=True``."""
        return self._edit("groups", lambda: self._resolve_named("groups", names, where_available))

    def set_variables(self, names: Any = None, *, where_available: bool = False) -> "CenDatHelper":
        """Select variables (a listing, records, or names, case sensitive,
        looked up in every selected product). The selected groups stay, as a
        filter for :meth:`list_variables`. A name missing from some selected
        product raises unless ``where_available=True``."""
        return self._edit("variables", lambda: self._resolve_named("variables", names, where_available))

    # -- resolving what a setter is given ---------------------------------------------------

    def _refuse_key(self, text: str, field: str) -> None:
        if self._shared.holds_key(text):
            raise QueryError(_issue(E.QUERY_CONTAINS_KEY, "This value holds the API key; it is never sent or shown.",
                                    field=field, path=(field,)))

    def _items(self, given: Any, kind: str, field: str, singles: tuple) -> list:
        """What a setter was given, as a list of items: the records of a
        listing of ``kind``, one item, or the items of an iterable (read
        once, bounded)."""
        if isinstance(given, Listing):
            if given.kind != kind:
                raise _bad(f"This setter takes a listing of {kind}, not of {given.kind}.", field=field, value=given.kind)
            items = list(given.records)
        elif isinstance(given, singles):
            items = [given]
        elif isinstance(given, (bytes, bytearray)) or not isinstance(given, Iterable):
            raise _bad(f"Expected a listing of {kind}, records, references or names.", field=field, value=given)
        else:
            items = bounded_items(given, MAX_NAMES, code=E.QUERY_TOO_LARGE, field=field, path=(field,),
                                  message=f"A setter takes at most {MAX_NAMES:,} items.")
        if not items:
            raise SelectionError(_issue(E.SELECTION_EMPTY, f"Nothing was given to select: the {kind} given are empty.",
                                        field=field, path=(field,)))
        for item in items:
            if isinstance(item, str):
                self._refuse_key(item, field)
        return items

    def _names(self, given: Any, field: str) -> list:
        items = [g.name if isinstance(g, GroupRecord) else g for g in self._items(given, field, field, (str, GroupRecord))]
        for item in items:
            if not isinstance(item, str):
                raise _bad("Expected names (text).", field=field, value=item)
        return items

    def _resolve_products(self, given: Any, where_available: bool) -> Selection:
        if given is None:
            raise _listing_required("products", "'acs/acs5@2023'")
        items = self._items(given, "products", "products", (str, ProductRef, ProductRecord))
        catalog_records = self._catalog.products()
        known = {r.ref for r in catalog_records}
        by_display = {r.display: r.ref for r in catalog_records}
        by_dataset: dict = {}
        for r in catalog_records:
            by_dataset.setdefault(r.ref.dataset, set()).add(r.ref.vintage)
        years = self.years
        refs: list = []
        problems = E.Problems("products")
        for i, item in enumerate(items):
            if isinstance(item, ProductRecord):
                item = item.ref
            if isinstance(item, ProductRef):
                if item in known:
                    refs.append(item)
                else:
                    problems.add(E.SELECTION_UNKNOWN_PRODUCT, f"The catalog does not list {E.clipped(item)}.",
                                 path=("products", i), value=str(item))
                continue
            if not isinstance(item, str):
                problems.add(E.QUERY_BAD_PRODUCT, "A product is a listing, a record, a ProductRef or a name.",
                             path=("products", i), value=item)
                continue
            if "@" in item:
                ref = ProductRef.parse(item)
                if ref in known:
                    refs.append(ref)
                else:
                    problems.add(E.SELECTION_UNKNOWN_PRODUCT, f"The catalog does not list {E.quoted(item)}.",
                                 path=("products", i), value=item)
            elif item in by_display:
                refs.append(by_display[item])
            elif item in by_dataset:
                if not years:
                    problems.add(E.SELECTION_UNKNOWN_PRODUCT,
                                 f"{E.quoted(item)} is a dataset path: name its vintage (as in 'acs/acs5@2023') or set "
                                 "the helper's years first.", path=("products", i), value=item)
                    continue
                have = [y for y in years if y in by_dataset[item]]
                lacking = [y for y in years if y not in by_dataset[item]]
                if not have:
                    problems.add(E.SELECTION_UNKNOWN_PRODUCT,
                                 f"{E.quoted(item)} exists in none of the years {', '.join(map(str, years))}.",
                                 path=("products", i), value=item)
                    continue
                if lacking and not where_available:
                    problems.add(E.SELECTION_MISSING_IN_PRODUCT,
                                 f"{E.quoted(item)} does not exist in {', '.join(map(str, lacking))}; pass "
                                 "where_available=True to take it in the years that have it.",
                                 path=("products", i), value=item)
                    continue
                refs.extend(ProductRef(dataset=item, vintage=y) for y in have)
            else:
                problems.add(E.SELECTION_UNKNOWN_PRODUCT,
                             f"No product is called {E.quoted(item)}: give 'dataset@vintage', a display title in full, "
                             "or a dataset path.", path=("products", i), value=item)
        problems.raise_if_any(SelectionError if all(i.code.startswith("selection.") for i in problems.issues) else QueryError)
        return self._selection.with_products(tuple(dict.fromkeys(refs)))

    def _per_product(self, read: str) -> tuple:
        """Each selected product's records of one kind, read from the
        catalog: ``(product, records)`` pairs. Metadata that cannot be read
        for any of them raises ``MetadataUnavailableError`` with every such
        product, never a verdict on names it could not check."""
        products = self._products_needed(f"selecting {read}")
        catalog = self._catalog
        out, problems = [], []
        for ref in products:
            try:
                out.append((ref, getattr(catalog, read)(ref)))
            except MetadataUnavailableError as exc:
                problems.extend(exc.issues)
        if problems:
            raise MetadataUnavailableError(tuple(problems))
        return tuple(out)

    def _resolve_levels(self, given: Any, by: str, where_available: bool) -> Selection:
        if by not in ("sumlev", "desc"):
            raise _bad("by is 'sumlev' (the summary level) or 'desc' (the level's name).", field="levels", value=by)
        if given is None:
            raise _listing_required("geos", "'050'")
        items = self._items(given, "levels", "levels", (str, LevelRef, LevelRecord))
        per_product = self._per_product("levels")
        selected = {p for p, _ in per_product}
        pairs: list = []
        problems = E.Problems("levels")
        for i, item in enumerate(items):
            if isinstance(item, LevelRecord):
                if item.product not in selected:
                    problems.add(E.SELECTION_PRODUCT_NOT_SELECTED,
                                 f"Level {E.quoted(item.level.name)} belongs to {E.clipped(item.product)}, which is not a "
                                 "selected product.", path=("levels", i), product=item.product, level=item.level,
                                 value=item.level.name)
                    continue
                records = dict(per_product)[item.product]
                if any(r.level == item.level for r in records):
                    pairs.append((item.product, item.level))
                else:
                    problems.add(E.SELECTION_UNKNOWN_LEVEL, f"{E.clipped(item.product)} has no level "
                                 f"{E.quoted(item.level.name)} with these parents.", path=("levels", i),
                                 product=item.product, level=item.level, value=item.level.name)
                continue
            if isinstance(item, LevelRef):
                def match(r: LevelRecord, item: LevelRef = item) -> bool:
                    return r.level == item
                shown = item.name
            elif isinstance(item, str):
                def match(r: LevelRecord, item: str = item) -> bool:
                    return (r.level.sumlev if by == "sumlev" else r.level.name) == item
                shown = item
            else:
                problems.add(E.QUERY_BAD_LEVEL, "A level is a listing, a record, a LevelRef or text.", path=("levels", i),
                             value=item)
                continue
            found_in, lacking, ambiguous = [], [], False
            for ref, records in per_product:
                found = [r for r in records if match(r)]
                if len(found) > 1:
                    ambiguous = True
                    problems.extend(_ambiguous(ref, shown, found, path=("levels", i)).issues)
                elif found:
                    found_in.append((ref, found[0].level))
                else:
                    lacking.append(ref)
            if ambiguous:
                continue
            if not found_in:
                what = "summary level" if by == "sumlev" and isinstance(item, str) else "level"
                problems.add(E.SELECTION_UNKNOWN_LEVEL, f"No selected product has the {what} {E.quoted(shown)}.",
                             path=("levels", i), value=shown)
                continue
            if lacking and not where_available:
                for ref in lacking:
                    problems.add(E.SELECTION_MISSING_IN_PRODUCT,
                                 f"{E.clipped(ref)} has no level {E.quoted(shown)}; pass where_available=True to select it "
                                 "only where it exists.", path=("levels", i), product=ref, value=shown)
                continue
            pairs.extend(found_in)
        problems.raise_if_any(SelectionError if all(i.code.startswith("selection.") for i in problems.issues) else QueryError)
        return self._selection.with_levels(tuple(dict.fromkeys(pairs)))

    def _resolve_named(self, kind: str, given: Any, where_available: bool) -> Selection:
        if given is None:
            raise _listing_required(kind, "['B01001']" if kind == "groups" else "['B01001_001E']")
        record_type = GroupRecord if kind == "groups" else VariableRecord
        unknown = E.SELECTION_UNKNOWN_GROUP if kind == "groups" else E.SELECTION_UNKNOWN_VARIABLE
        noun = "group" if kind == "groups" else "variable"
        items = self._items(given, kind, kind, (str, record_type))
        per_product = self._per_product(kind)
        names_of = {ref: {r.name for r in records} for ref, records in per_product}
        pairs: list = []
        problems = E.Problems(kind)
        for i, item in enumerate(items):
            if isinstance(item, record_type):
                if item.product not in names_of:
                    problems.add(E.SELECTION_PRODUCT_NOT_SELECTED,
                                 f"{noun.capitalize()} {E.quoted(item.name)} belongs to {E.clipped(item.product)}, which is "
                                 "not a selected product.", path=(kind, i), product=item.product, value=item.name)
                elif item.name not in names_of[item.product]:
                    problems.add(unknown, f"{E.clipped(item.product)} has no {noun} {E.quoted(item.name)}.",
                                 path=(kind, i), product=item.product, value=item.name)
                else:
                    pairs.append((item.product, item.name))
                continue
            if not isinstance(item, str):
                problems.add(E.QUERY_BAD_NAME, f"A {noun} is a listing, a record or a name.", path=(kind, i), value=item)
                continue
            have = [ref for ref, names in names_of.items() if item in names]
            lacking = [ref for ref, names in names_of.items() if item not in names]
            if not have:
                problems.add(unknown, f"No selected product has the {noun} {E.quoted(item)} (names are case sensitive).",
                             path=(kind, i), value=item)
            elif lacking and not where_available:
                for ref in lacking:
                    problems.add(E.SELECTION_MISSING_IN_PRODUCT,
                                 f"{E.clipped(ref)} has no {noun} {E.quoted(item)}; pass where_available=True to select it "
                                 "only where it exists.", path=(kind, i), product=ref, value=item)
            else:
                pairs.extend((ref, item) for ref in have)
        problems.raise_if_any(SelectionError if all(i.code.startswith("selection.") for i in problems.issues) else QueryError)
        # Pairs in product order, each product's names in the order given.
        order = {ref: k for k, ref in enumerate(self._selection.products)}
        pairs = sorted(dict.fromkeys(pairs), key=lambda pair: order[pair[0]])
        if kind == "groups":
            return self._selection.with_groups(tuple(pairs))
        return self._selection.with_variables(tuple(pairs))

    # -- the query and running it ------------------------------------------------------------

    def _check_edits(self) -> None:
        if not self._failed:
            return
        issues = []
        for kind, exc in self._failed.items():
            call, field = EDIT_KINDS[kind]
            why = str(exc) if isinstance(exc, CendatError) else type(exc).__name__
            issues.append(_issue(E.SELECTION_EDIT_FAILED,
                                 f"The last {call}() failed ({E.clipped(why)}), so the selection is not what was asked "
                                 f"for: call {call}() again successfully, or dismiss_failed_edit() to use the selection "
                                 "as it stands.", field=field, path=(field,), value=call))
        raise SelectionError(tuple(issues))

    def query(self, within: Any = None, *, include_names: Optional[bool] = None, include_geoids: Optional[bool] = None,
              include_attributes: Optional[bool] = None, include_geometry: Optional[bool] = None) -> Query:
        """The :class:`~cendat.contracts.Query` the selection describes.

        ``within`` is ``"us"``, a mapping of level names to codes (``{"state":
        "10"}``, ``{"county": ["001", "003"]}``, ``"*"`` for every code), a
        :class:`~cendat.contracts.Clause`, or a list of those; None means
        the selection's own scope (a helper made by :meth:`from_query`), else
        ``"us"``. A clause applies only to the selected levels whose
        hierarchy holds every key it names, and a selected level that no
        clause reaches is an error (``ScopeError``). The ``include_``
        switches add names, identifiers, attribute columns and boundaries.
        An ``include_`` switch left as None takes the selection's own option: off,
        unless the helper was made by :meth:`from_query` from a query that has it on."""
        self._check_edits()
        s = self._selection
        if within is None:
            scope = s.scope if s.scope is not None else NATION
        else:
            scope = scope_from_within(within)
        own = s.options
        options = Options(
            names=own.names if include_names is None else include_names,
            geoids=own.geoids if include_geoids is None else include_geoids,
            attributes=own.attributes if include_attributes is None else include_attributes,
            geometry=own.geometry if include_geometry is None else include_geometry,
        )
        query = s.compile(scope=scope, options=options)
        applicable_clauses(query.scope, query.levels)
        return query

    @staticmethod
    def _settings(max_workers: Any, retries: Any, timeout: Any) -> RunSettings:
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
            return RunSettings(max_workers=max_workers, retries=retries, timeout=timeout)  # refused there
        return RunSettings(max_workers=max_workers, retries=retries, timeout=timeout,
                           deadline=max(RunSettings().deadline, float(timeout)))

    def plan(self, within: Any = None, *, include_names: Optional[bool] = None, include_geoids: Optional[bool] = None,
             include_attributes: Optional[bool] = None, include_geometry: Optional[bool] = None, max_workers: int = 25,
             retries: int = 3, timeout: float = 30.0) -> Plan:
        """The preview: resolve the query and return the
        :class:`~cendat.contracts.Plan` a run would execute
        (``plan(...).summary().data_requests`` is how many data requests).
        A plan needs a key on the engine the helper makes, whether or not
        it sends lookups (listing a parent's codes): without one it raises
        ``CredentialError``. Prints nothing. An ``include_`` switch left as None takes the selection's own option: off,
        unless the helper was made by :meth:`from_query` from a query that has it on."""
        query = self.query(within, include_names=include_names, include_geoids=include_geoids,
                           include_attributes=include_attributes, include_geometry=include_geometry)
        settings = self._settings(max_workers, retries, timeout)
        return self.engine.plan(query, settings=settings)

    def start(self, within: Any = None, *, include_names: Optional[bool] = None, include_geoids: Optional[bool] = None,
              include_attributes: Optional[bool] = None, include_geometry: Optional[bool] = None, max_workers: int = 25,
              retries: int = 3, timeout: float = 30.0, on_event: Any = None) -> Run:
        """Start a run of the query and return its handle
        (:class:`~cendat.engine.Run`) at once. ``on_event`` receives the
        run's events on the engine's delivery thread; the reporter is not
        used. The run outlives the helper: an engine the helper made stays
        open until the run has ended, even when the helper is dropped at
        once (``run = CenDatHelper(...)....start()``). Closing the last
        helper explicitly cancels it. An ``include_`` switch left as None takes the selection's own option: off,
        unless the helper was made by :meth:`from_query` from a query that has it on."""
        query = self.query(within, include_names=include_names, include_geoids=include_geoids,
                           include_attributes=include_attributes, include_geometry=include_geometry)
        settings = self._settings(max_workers, retries, timeout)
        run = self.engine.start(query, settings=settings, on_event=on_event)
        self._shared.watch(run)
        return run

    def get_data(self, within: Any = None, *, include_names: Optional[bool] = None, include_geoids: Optional[bool] = None,
                 include_attributes: Optional[bool] = None, include_geometry: Optional[bool] = None, max_workers: int = 25,
                 retries: int = 3, timeout: float = 30.0, strict: str = "all", verbose: bool = False) -> Result:
        """Fetch the data: one run of the query, blocking. Returns the
        :class:`~cendat.contracts.Result`, or raises.

        ``strict="all"`` (the default) raises ``IncompleteResultError`` when
        anything requested is missing, data or boundaries; the result is on
        the exception as ``.result``. ``"data"`` raises only when data is
        missing (rows without boundaries are returned), ``"none"`` never
        raises for what is missing. An error in the request itself (a name
        that does not exist, a scope that does not fit, no key) always
        raises.

        **A key that does not work is an error in the request**, whatever
        ``strict`` is: when the service refused the key (or, with none
        held by the engine, demanded one) for any request of the run,
        ``get_data`` raises ``CredentialError`` (``credential.invalid`` for
        a refused key, ``credential.missing`` when the engine held none),
        saying how much of the request was not fetched and what to do (load
        a key the API accepts with :meth:`load_key`). The result is not
        lost: it is on the exception as ``.result``, holding whatever
        arrived before the refusal, and can be read, saved, or retried once
        a working key is loaded. ``start`` is unchanged: its run never raises for what its
        result holds, and a refused key is in the result's failures.

        ``max_workers`` is the most requests of this run in flight at once,
        ``retries`` how many times a failed request is sent again
        (``retries=0`` sends each once), ``timeout`` the seconds a request
        may go without a byte. The reporter reports the run; ``verbose``
        adds a line per request. ``Ctrl-C`` cancels the run, waits for it to
        end, and raises ``KeyboardInterrupt``; to keep a partial result on
        interrupt, use :meth:`start`. An ``include_`` switch left as None takes the selection's own option: off,
        unless the helper was made by :meth:`from_query` from a query that has it on."""
        if strict not in STRICT_MODES:
            raise _bad("strict is 'all', 'data' or 'none'.", field="options", value=strict)
        if not isinstance(verbose, bool):
            raise _bad("verbose is True or False.", field="options", value=verbose)
        query = self.query(within, include_names=include_names, include_geoids=include_geoids,
                           include_attributes=include_attributes, include_geometry=include_geometry)
        settings = self._settings(max_workers, retries, timeout)
        engine = self.engine
        relay = _Relay(self._reporter, verbose) if self._reporter is not None else None
        keyed = engine.has_credential  # read just before the start: a key set in between is an accepted window
        run = engine.start(query, settings=settings, on_event=relay)
        logger.info("cendat: run %s started: %d target(s)", run.id, len(query.targets))
        if relay is not None:
            relay.begin(query)
        try:
            result = run.result()
        except KeyboardInterrupt:
            run.cancel()
            run.wait()
            raise
        finally:
            if relay is not None and run.state.terminal:
                relay.finished.wait(REPORT_WAIT)
            logger.info("cendat: run %s ended %s", run.id, run.state.name)
        refused = _key_refused(result, keyed)
        if refused is not None:
            raise refused
        if strict == "all":
            return result.raise_for_incomplete(geometry=True)
        if strict == "data":
            return result.raise_for_incomplete(geometry=False)
        return result


# --------------------------------------------------------------------------
# Values given to the helper
# --------------------------------------------------------------------------


def _credential(key: Any) -> Credential:
    if isinstance(key, Credential):
        return key
    if not isinstance(key, str) or not key:
        raise CredentialError(_issue(E.CREDENTIAL_INVALID, "An API key is text of letters and digits; an empty key is "
                                     "not one. To remove the key use clear_key().", field="key"))
    return Credential(key)


#: The failure kind of a request whose key the service refused, or for
#: which it demanded one (its answer is the same refusal either way).
_KEY_REFUSED = "invalid_key"


def _key_refused(result: Result, keyed: bool) -> Optional[CredentialError]:
    """The ``CredentialError`` ``get_data`` raises when ``result`` holds a
    failure that the service's refusal of the key made (its ``kind``, or
    its ``cause`` for work that failed or was not attempted because of it),
    with ``result`` on it as ``.result``; else None. ``keyed`` says whether
    the engine held a key when the run started: a refused key
    (``credential.invalid``) or a key the service demanded
    (``credential.missing``). The message never holds the key."""
    if not any(f.kind == _KEY_REFUSED or f.cause == _KEY_REFUSED for f in result.failures):
        return None
    how_much = _not_fetched(result.coverage.summary())
    remedy = "Load a key the API accepts with load_key(...) and run again; what did arrive is on this error's .result."
    if keyed:
        issue = _issue(E.CREDENTIAL_INVALID, f"The Census API refused the API key: {how_much}. " + remedy, field="key")
    else:
        issue = _issue(E.CREDENTIAL_MISSING, f"The Census API requires an API key and none is loaded: {how_much}. "
                       + remedy, field="key")
    error = CredentialError(issue)
    error.result = result
    return error


def _not_fetched(summary: Any) -> str:
    """How much of a request was not fetched, from its coverage summary."""
    parts = summary.answered + summary.empty + summary.unresolved
    if parts == 0:
        text = "nothing was fetched"
    elif summary.unresolved == parts:
        text = f"nothing was fetched ({_count(parts, 'part')} of the request)"
    else:
        text = (f"{summary.unresolved:,} of the {_count(parts, 'part')} of the request "
                f"{'was' if summary.unresolved == 1 else 'were'} not fetched ({_count(summary.rows, 'row')} arrived)")
    if summary.discoveries_owed:
        text += f", and {_count(summary.discoveries_owed, 'listing')} of places it needs could not be read"
    return text


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}" + ("" if n == 1 else "s")


def _years(years: Any) -> tuple:
    """``years`` (an int, or an iterable of ints read once) as a sorted
    tuple without repeats; anything else is ``QueryError``."""
    if isinstance(years, bool):
        raise _bad("years is a year or a list of years (whole numbers).", field="years", value=years)
    if isinstance(years, int):
        values = [years]
    elif isinstance(years, (str, bytes, bytearray)) or not isinstance(years, Iterable):
        raise _bad("years is a year or a list of years (whole numbers).", field="years", value=years)
    else:
        values = bounded_items(years, 10_000, field="years", path=("years",), message="years holds at most 10,000 years.")
    for i, y in enumerate(values):
        if not isinstance(y, int) or isinstance(y, bool):
            raise QueryError(_issue(E.QUERY_BAD_VALUE, "years holds whole numbers.", field="years", path=("years", i),
                                    value=E.describe_value(y)))
    return tuple(sorted(set(values)))


def _ambiguous(ref: ProductRef, shown: str, found: list, *, path: tuple = ("levels",)) -> SelectionError:
    listed = "; ".join(
        f"{r.level.name} ({r.level.sumlev or 'no summary level'}) under {' > '.join(r.level.requires) or 'the nation'}"
        for r in found
    )
    return SelectionError(_issue(
        E.SELECTION_AMBIGUOUS_LEVEL,
        f"{E.quoted(shown)} matches {len(found)} levels of {E.clipped(ref)}: {E.clipped(listed)}. Select one by its "
        "record (from list_geos()) or its LevelRef.",
        field="levels", path=path, product=ref, value=shown,
    ))
