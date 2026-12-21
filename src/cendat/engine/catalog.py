"""The catalog that reads the Census metadata: :class:`MetadataCatalog`.

It implements :class:`cendat.contracts.catalog.Catalog` over a
:class:`~cendat.contracts.transport.Transport`, with the errors, order,
generations and cancellation that protocol's module states, and the
searching and listing of :mod:`cendat.contracts.catalog` (it has no second
version of either).

**What is read, and when.** Each endpoint is read on first use, at most once
per generation:

=================================  ===============================  ==========
What                               Endpoint                         Key sent
=================================  ===============================  ==========
the product list                   ``data.json``                    no
a product's levels                 ``…/geography.json``             no
a product's groups                 ``…/groups.json``                no
a product's full variable list     ``…/variables.json``             no
one group's members                ``…/groups/{NAME}.json``         no
the codes of one level             a data request (see ``codes``)   yes
=================================  ===============================  ==========

Every method but :meth:`MetadataCatalog.products` reads the product list
first (a product the catalog does not list is ``selection.unknown_product``).
:meth:`~MetadataCatalog.group_schema` reads the group's own document and
nothing else of the product, so a workflow that selects whole groups never
downloads the full variable list. ``search`` reads only what its kind needs.

**Records** are built from the documents as the live service writes them,
and each is keyed by the product it was asked for, never by a position in a
list: a failed or malformed document of one product never changes the
records of another. A document that does not have the expected shape (a
missing or mistyped field, the wrong type at the top, two entries where one
identity must be unique, more entries than the caps below) is
``MetadataUnavailableError`` with the reason, never a half-built record;
fields the catalog does not read are ignored. The caps on what one document
may build: :data:`MAX_CATALOG_ENTRIES` entries of ``data.json``,
:data:`MAX_LEVELS` levels, :data:`MAX_GROUPS` groups,
:data:`MAX_VARIABLES` variables (and group members), :data:`MAX_VALUE_LABELS`
value labels of one variable, :data:`MAX_CODES` codes in one listing. A
document's size is capped already by the transport (the run settings'
``budgets.reply_bytes``).

**One fetch per endpoint per generation, shared.** Concurrent callers for one
endpoint share one fetch. The fetch is an activity of its own on the
supervisor's register (kind :data:`FETCH_KIND`, named ``cendat-fetch-…``),
carried by a thread of its own, never by a caller's thread: a caller waits
for its outcome, and a caller that cancels stops waiting while the fetch goes
on for the others and for the cache. When every caller has gone the fetch
still completes and its answer is kept. ``close()`` of the supervisor
reports the fetch by name and cancels its token: the fetch makes no further
send and no further wait, and ends when the send on the wire returns. A
catalog made without a supervisor keeps a register of its own (the same
:class:`~cendat.engine.supervisor.Supervisor`), which
:meth:`MetadataCatalog.close` closes.

**What is remembered** (per generation): every definite answer, an empty one
included: a product with no levels (``geography.json`` without ``fips``), no
groups (``groups.json`` answering an empty list), a group the product does
not have (HTTP 404 on the group's own document: the only endpoint where a
404 is an answer), a level with no codes under the parents asked for (HTTP
204, or a table without rows). A document the parser refuses is reported at
once, after one send, not retryable and not remembered: valid JSON of the
wrong shape is the same on the next send. A failure that may pass (no reply,
a timeout, HTTP 429 or 5xx, a metadata endpoint answering with no content or
a table, a listing of codes the lookup check refuses) is retried inside the
fetch, ``1 + retries`` sends in all (``RunSettings.retries``),
waiting as ``Retry-After`` says up to
:data:`~cendat.contracts.transport.MAX_RETRY_WAIT`, else ``2 ** (n - 1)``
seconds times a jitter between one half and one, on the injected clock; once
the sends are spent, those waiting get ``MetadataUnavailableError`` marked
retryable and nothing is remembered, so the next caller fetches again. A
failure that will not pass (the certificate, a redirect, an error from the
service, HTTP 404 on ``geography.json``, ``groups.json`` or ``variables.json``
of a listed product) is ``MetadataUnavailableError`` not retryable, and a refused key on
:meth:`~MetadataCatalog.codes` is ``CredentialError`` (``credential.invalid``);
neither is remembered either, so a corrected environment works without a
refresh.

**Generations.** :attr:`~MetadataCatalog.generation` starts at 1;
:meth:`~MetadataCatalog.refresh` starts the next. Every value handed out is
immutable and stays valid. A fetch keeps the generation it began in: one
that ends after a refresh fills only its own generation's memory, never the
new one. :meth:`~MetadataCatalog.snapshot` gives a reader pinned to one
generation (a run keeps reading the generation it started with while later
calls read the new one); an old generation's memory is kept while a
snapshot of it is alive.

**Before running.** :meth:`~MetadataCatalog.identifiers` says which
identifier columns (``NAME``, ``GEO_ID``) a product offers at a level, read
from metadata already in memory where it can be.
"""

from __future__ import annotations

import dataclasses
import random
import threading
import time
import weakref
from collections.abc import Mapping
from typing import Any, Callable, Optional

from cendat.contracts import (
    ALL,
    CendatError,
    CodeRecord,
    CredentialError,
    GroupRecord,
    GroupSchema,
    Issue,
    LevelRecord,
    LevelRef,
    Listing,
    MetadataUnavailableError,
    ProductRecord,
    ProductRef,
    QueryError,
    Request,
    RunSettings,
    RunStateError,
    ScopeError,
    SelectionError,
    VariableRecord,
)
from cendat.contracts.catalog import (
    CANCEL_EVERY,
    SearchDeadline,
    cancelled_error,
    check_cancel,
    check_logic,
    check_match_in,
    check_search_filters,
    compile_patterns,
    listing_filters,
    normalize_groups,
    normalize_within,
    normalize_years,
    pattern_search,
    search_records,
    unique_codes,
    within_admits,
)
from cendat.contracts.errors import clipped, describe_value
from cendat.contracts.ids import SUMLEV_RE
from cendat.contracts.records import DECLARED_TYPES
from cendat.contracts.transport import MAX_RETRY_WAIT, SendContext, SendTrace

from .checks import ReplyProblem, check_lookup
from .clock import Clock
from .credential import CancelToken
from .supervisor import Handoff, Supervisor

__all__ = [
    "CatalogSnapshot",
    "FETCH_KIND",
    "IDENTIFIER_COLUMNS",
    "MAX_CATALOG_ENTRIES",
    "MAX_CODES",
    "MAX_CODES_IN_REQUEST",
    "MAX_CODE_LIST_BYTES",
    "MAX_CODE_REQUESTS",
    "MAX_GROUPS",
    "MAX_LEVELS",
    "MAX_LISTING_BYTES",
    "MAX_VALUE_LABELS",
    "MAX_VARIABLES",
    "MICRODATA_GEOGRAPHY",
    "MetadataCatalog",
    "NAME_COLUMNS",
    "parse_catalog",
    "parse_group_schema",
    "parse_groups",
    "parse_levels",
    "parse_variables",
]

#: The kind of a shared fetch on the supervisor's register; it is named
#: ``cendat-fetch-…``.
FETCH_KIND = "fetch"
#: The most entries of ``data.json`` read (1,808 when measured).
MAX_CATALOG_ENTRIES = 50_000
#: The most levels of one product (164 the most measured).
MAX_LEVELS = 10_000
#: The most groups of one product (about 1,200 in the largest).
MAX_GROUPS = 50_000
#: The most variables of one product, and members of one group (28,299 in
#: the 5-year ACS detailed tables).
MAX_VARIABLES = 250_000
#: The most value labels of one variable.
MAX_VALUE_LABELS = 100_000
#: The most codes one listing holds.
MAX_CODES = 2_000_000
#: The most data requests one :meth:`MetadataCatalog.codes` call sends
#: (each a shared fetch), parents listed to name them included.
MAX_CODE_REQUESTS = 1_000
#: The identifier columns a product may offer, in the order they are told.
IDENTIFIER_COLUMNS = ("NAME", "GEO_ID")
#: The columns that name an aggregate product's places, in the order they
#: are preferred: ``NAME``; when measured, ``GEO_TTL`` in old ``cbp``,
#: ``nonemp`` and ``ewks``, and ``GEONAME`` in ``pep`` 2015 to 2018, where
#: ``NAME`` is refused.
NAME_COLUMNS = ("NAME", "GEO_TTL", "GEONAME")
#: The variables that hold a microdata product's codes of a level, in the
#: order they are tried; their value labels name the codes. When measured,
#: of the 941 microdata products with a state level: ``GESTFIPS`` in 596
#: (labelled, keys not padded), ``STATE`` in 94 (labelled in 84), ``ST`` in
#: 63 (labelled in 8), ``HG_FIPS`` in 60 (labelled), none of them in 128;
#: ``REGION`` and ``DIVISION`` labelled in the 80 with those levels. A
#: public use microdata area has none: the labels of ``PUMA`` name nothing.
MICRODATA_GEOGRAPHY = {"state": ("STATE", "ST", "GESTFIPS", "HG_FIPS"), "region": ("REGION",), "division": ("DIVISION",)}
#: The most bytes one reply listing codes may hold (or the run settings'
#: ``budgets.reply_bytes``, when smaller). A microdata listing returns one
#: value of every record in scope: when measured, the state of Delaware in
#: the 2023 1-year PUMS was 5,033 rows and 65 KB; the nation would be about
#: 3.4 million rows and 44 MB.
MAX_LISTING_BYTES = 64 * 1024 * 1024
#: The most codes one listing request names in a list. When measured, the
#: service answered a list of 1,000 codes in full and cut a list of 1,001
#: to its first 999 without a sign (HTTP 200).
MAX_CODES_IN_REQUEST = 500
#: The most bytes of codes, commas counted, one listing request names in a
#: list. When measured, a URL of 7,498 bytes was accepted and one of 7,830
#: refused (HTTP 520 or 400 with an HTML page).
MAX_CODE_LIST_BYTES = 3000
#: The most parent paths one call of :meth:`MetadataCatalog.codes` builds
#: at one level, remembered listings included.
_MAX_PATHS = 100_000
#: How often a waiting caller looks at its cancel token, in seconds.
_POLL = 0.02
#: The trace of every send the catalog makes.
_TRACE_RUN = "catalog"
_NONE = "N/A"


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


def _unavailable(message: str, *, product: Optional[ProductRef] = None, retryable: bool = False,
                 status: Optional[int] = None) -> MetadataUnavailableError:
    return MetadataUnavailableError(Issue(code="metadata.unavailable", message=message, product=product, retryable=retryable,
                                          status=status))


def _of(product: Optional[ProductRef]) -> str:
    """`` of acs/acs5@2023`` for a product, nothing for none."""
    if product is None:
        return ""
    return f" of {clipped(product)}"


def _malformed(what: str, reason: str, product: Optional[ProductRef] = None) -> MetadataUnavailableError:
    """A document without the expected shape: not retryable (valid JSON of
    the wrong shape is the same on the next send)."""
    return _unavailable(f"The {clipped(what)}{_of(product)} is not in the expected form: {clipped(reason)}.", product=product)


def _unknown_product(product: ProductRef) -> SelectionError:
    # The product is the rejected value: shown shortened, not as the issue's product.
    return SelectionError(Issue(code="selection.unknown_product", message="This product is not in the catalog.",
                                field="products", value=describe_value(str(product))))


def _bad_value(message: str, field: str, value: Any) -> QueryError:
    return QueryError(Issue(code="query.bad_value", message=message, field=field, value=describe_value(value)))


def _fresh(error: CendatError) -> CendatError:
    """A new error like ``error`` (each waiter raises its own, so their
    tracebacks never mix). Every error of the library is made from its
    issues; what else it carries (``partial``) is copied."""
    out = type(error)(error.issues)
    out.__dict__.update(error.__dict__)
    return out


class _Retry(Exception):
    """A reply that may be right the next time; ``reason`` says why not."""

    def __init__(self, reason: str, wait: Optional[float] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.wait = wait


#: A definite answer: the product has no group of this name.
_NO_SUCH_GROUP = object()


# --------------------------------------------------------------------------
# Parsing documents into records (pure; each raises MetadataUnavailableError
# for a document without the expected shape)
# --------------------------------------------------------------------------


def _sequence(value: Any) -> bool:
    return isinstance(value, (list, tuple))


def _capped(items: Any, cap: int, what: str, product: Optional[ProductRef]) -> None:
    if len(items) > cap:
        raise _malformed(what, f"it holds more than {cap:,} entries", product)


def _text_or_none(entry: Mapping, field: str, what: str, product: Optional[ProductRef]) -> Optional[str]:
    value = entry.get(field)
    if value is not None and not isinstance(value, str):
        raise _malformed(what, f"a {clipped(field)} is not text", product)
    return value


def _names(value: Any, field: str, what: str, product: Optional[ProductRef]) -> tuple:
    """A list of names (text), or nothing for a missing or null field."""
    if value is None:
        return ()
    if not _sequence(value) or not all(isinstance(v, str) for v in value):
        raise _malformed(what, f"a {clipped(field)} is not a list of names", product)
    return tuple(value)


def _flag(value: Any, field: str) -> bool:
    if value is None or value is False:
        return False
    if value is True:
        return True
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise _malformed("product list", f"a {clipped(field)} flag is neither true nor false")


def parse_catalog(document: Any) -> tuple:
    """The listed products of a ``data.json`` document, as
    :class:`~cendat.contracts.ProductRecord` sorted by dataset then vintage.

    Listed are the entries that have a vintage (``c_vintage``) and are
    flagged aggregate or microdata (``c_isAggregate``, ``c_isMicrodata``);
    the others (time series, which have no vintage) are passed over without
    being read further. A listed entry needs its dataset (``c_dataset``, a
    list of path segments or one path) and its ``title``; ``description`` is
    read when present. Identity is the dataset and the vintage, never the
    access URL, whose scheme does not matter. Two entries of one product
    are refused."""
    if not isinstance(document, Mapping):
        raise _malformed("product list", "it is not a JSON object")
    entries = document.get("dataset")
    if not _sequence(entries):
        raise _malformed("product list", "it has no list of datasets")
    _capped(entries, MAX_CATALOG_ENTRIES, "product list", None)
    found: dict = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise _malformed("product list", "an entry is not a JSON object")
        vintage = entry.get("c_vintage")
        if vintage is None:
            continue
        micro = _flag(entry.get("c_isMicrodata"), "c_isMicrodata")
        aggregate = _flag(entry.get("c_isAggregate"), "c_isAggregate")
        if not (micro or aggregate):
            continue
        if isinstance(vintage, str) and vintage.isascii() and vintage.isdigit() and len(vintage) <= 4:
            vintage = int(vintage)
        if not isinstance(vintage, int) or isinstance(vintage, bool):
            raise _malformed("product list", "a vintage is not a year")
        dataset = entry.get("c_dataset")
        if _sequence(dataset) and dataset and all(isinstance(s, str) for s in dataset):
            dataset = "/".join(dataset)
        if not isinstance(dataset, str):
            raise _malformed("product list", "a dataset is not a path")
        title = entry.get("title")
        description = entry.get("description")
        if not isinstance(title, str):
            raise _malformed("product list", "a title is not text")
        if description is not None and not isinstance(description, str):
            raise _malformed("product list", "a description is not text")
        try:
            ref = ProductRef(dataset=dataset, vintage=vintage)
            record = ProductRecord.make(ref=ref, title=title, description=description or "",
                                        kind="microdata" if micro else "aggregate")
        except (CendatError, ValueError):
            raise _malformed("product list", "an entry does not name a product the library can read") from None
        if ref in found:
            raise _malformed("product list", "it lists one product twice")
        found[ref] = record
    return tuple(found[ref] for ref in sorted(found))


def parse_levels(product: ProductRef, document: Any) -> tuple:
    """The geography levels of ``product`` from its ``geography.json``, in
    the document's order. A level is identified by its ``name``, its
    summary level (``geoLevelDisplay``) and its ordered parents
    (``requires``): two levels may share a name, never all three. A
    ``geoLevelDisplay`` that is absent, or is not a summary level as
    :class:`~cendat.contracts.LevelRef` defines one, is read as no summary
    level: 385 levels have none, and when measured ten products (old
    ``cbp``, ``ewks`` and ``nonemp``) wrote one level's as ``"08,09"`` or
    ``"(008,009)"``. ``wildcard`` is a list of parents, or ``false`` for none;
    ``optionalWithWCFor`` and ``referenceDate`` are read when present. A
    document without ``fips`` has no levels."""
    what = "geography metadata"
    if not isinstance(document, Mapping):
        raise _malformed(what, "it is not a JSON object", product)
    entries = document.get("fips")
    if entries is None:
        return ()
    if not _sequence(entries):
        raise _malformed(what, "its levels are not a list", product)
    _capped(entries, MAX_LEVELS, what, product)
    out = []
    seen: set = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise _malformed(what, "a level is not a JSON object", product)
        name = entry.get("name")
        if not isinstance(name, str):
            raise _malformed(what, "a level has no name", product)
        sumlev = entry.get("geoLevelDisplay")
        if not (isinstance(sumlev, str) and SUMLEV_RE.fullmatch(sumlev)):
            sumlev = None  # such as "08,09" or "(008,009)": no summary level
        requires = _names(entry.get("requires"), "requires", what, product)
        wildcard = entry.get("wildcard")
        wildcard = () if wildcard is False else _names(wildcard, "wildcard", what, product)
        optional = _text_or_none(entry, "optionalWithWCFor", what, product)
        reference = _text_or_none(entry, "referenceDate", what, product)
        try:
            level = LevelRef(name=name, sumlev=sumlev, requires=requires)
            record = LevelRecord(product=product, level=level, wildcard=wildcard, optional_with_wildcard_for=optional,
                                 reference_date=reference)
        except (CendatError, ValueError):
            raise _malformed(what, "a level breaks the rules of a level (its name, summary level, parents or wildcards)",
                             product) from None
        if level in seen:
            raise _malformed(what, "it lists one level twice", product)
        seen.add(level)
        out.append(record)
    return tuple(out)


def parse_groups(product: ProductRef, document: Any) -> tuple:
    """The groups of ``product`` from its ``groups.json``, sorted by name:
    each with its ``name`` and ``description``, and its universe (written
    ``universe `` with a trailing space by the service; ``universe`` is read
    too). An empty list is a product with no groups."""
    what = "group list"
    if not isinstance(document, Mapping):
        raise _malformed(what, "it is not a JSON object", product)
    entries = document.get("groups")
    if not _sequence(entries):
        raise _malformed(what, "it has no list of groups", product)
    _capped(entries, MAX_GROUPS, what, product)
    found: dict = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise _malformed(what, "a group is not a JSON object", product)
        name = entry.get("name")
        description = entry.get("description")
        universe = entry.get("universe ", entry.get("universe"))
        if not isinstance(name, str) or not isinstance(description, str):
            raise _malformed(what, "a group has no name or no description", product)
        if universe is not None and not isinstance(universe, str):
            raise _malformed(what, "a universe is not text", product)
        try:
            record = GroupRecord(product=product, name=name, description=description, universe=universe)
        except ValueError:
            raise _malformed(what, "a group's name is not a plain name", product) from None
        if name in found:
            raise _malformed(what, "it lists one group twice", product)
        found[name] = record
    return tuple(found[n] for n in sorted(found))


def _split_names(value: Any, field: str, what: str, product: ProductRef) -> tuple:
    """A comma-separated list of names (``N/A`` or empty: none)."""
    if value is None:
        return ()
    if not isinstance(value, str):
        raise _malformed(what, f"a variable's {clipped(field)} is not text", product)
    if value.strip() in ("", _NONE):
        return ()
    return tuple(dict.fromkeys(n.strip() for n in value.split(",") if n.strip()))


def _value_labels(values: Any, what: str, product: ProductRef) -> tuple:
    """``(labels, range)`` of a variable's ``values``: ``item`` maps codes
    to labels; ``range`` is a list of ``min`` and ``max`` (the first
    range's ``min`` and the last one's ``max`` are kept)."""
    if values is None:
        return (), None
    if not isinstance(values, Mapping):
        raise _malformed(what, "a variable's values are not a JSON object", product)
    items = values.get("item")
    labels: tuple = ()
    if items is not None:
        if not isinstance(items, Mapping):
            raise _malformed(what, "a variable's value labels are not a JSON object", product)
        _capped(items, MAX_VALUE_LABELS, what, product)
        if not all(isinstance(v, str) for v in items.values()):
            raise _malformed(what, "a value label is not text", product)
        labels = tuple(items.items())
    ranges = values.get("range")
    value_range = None
    if ranges is not None:
        if not _sequence(ranges) or not all(isinstance(r, Mapping) for r in ranges):
            raise _malformed(what, "a variable's ranges are not a list", product)
        if ranges:
            low, high = ranges[0].get("min"), ranges[-1].get("max")
            bound = (str, int, float)
            if not all(isinstance(b, bound) and not isinstance(b, bool) for b in (low, high)):
                raise _malformed(what, "a range has no minimum or no maximum", product)
            value_range = (str(low), str(high))
    return labels, value_range


def _variable(product: ProductRef, name: Any, details: Any, what: str, *, group: Optional[str]) -> VariableRecord:
    """One variable. ``group`` None: an entry of the full list (its groups,
    attribute columns and ``predicateOnly`` are read); a name: a member of
    that group's own document (which links no attributes, and marks every
    member ``predicateOnly``)."""
    if not isinstance(details, Mapping):
        raise _malformed(what, "a variable is not a JSON object", product)
    label = details.get("label")
    if not isinstance(label, str):
        raise _malformed(what, "a variable has no label", product)
    concept = _text_or_none(details, "concept", what, product)
    declared = details.get("predicateType")
    if declared is not None and not isinstance(declared, str):
        raise _malformed(what, "a variable's type is not text", product)
    weight = _text_or_none(details, "suggested-weight", what, product)
    is_weight = details.get("is-weight", False)
    only = details.get("predicateOnly", False)
    if not isinstance(is_weight, bool) or not isinstance(only, bool):
        raise _malformed(what, "a variable's flag is neither true nor false", product)
    labels, value_range = _value_labels(details.get("values"), what, product)
    if group is None:
        groups = _split_names(details.get("group"), "group", what, product)
        attributes = _split_names(details.get("attributes"), "attributes", what, product)
    else:
        groups, attributes, only = (group,), (), False
    try:
        return VariableRecord(product=product, name=name, label=label, concept=concept, groups=groups,
                              declared_type=declared if declared in DECLARED_TYPES else None, attributes=attributes,
                              predicate_only=only, value_labels=labels, value_range=value_range,
                              suggested_weight=weight, is_weight=is_weight)
    except ValueError:
        raise _malformed(what, "a variable breaks the rules of a variable (its name, groups or labels)", product) from None


def _variables_of(document: Any, what: str, product: ProductRef) -> Mapping:
    if not isinstance(document, Mapping):
        raise _malformed(what, "it is not a JSON object", product)
    variables = document.get("variables")
    if not isinstance(variables, Mapping):
        raise _malformed(what, "it has no table of variables", product)
    _capped(variables, MAX_VARIABLES, what, product)
    return variables


def parse_variables(product: ProductRef, document: Any) -> tuple:
    """The variables of ``product`` from its full ``variables.json``,
    sorted by name, the predicate-only names (``for``, ``in``, ``ucgid``)
    included and marked. A variable's ``group`` names one group or several
    (comma-separated; ``N/A`` for none); ``attributes`` names its attribute
    columns, and a listed variable named there gets ``attribute_of`` (the
    first variable by name that names it); ``predicateType`` is kept when it
    is ``int``, ``float`` or ``string``; ``values`` gives value labels and a
    range; ``suggested-weight`` and ``is-weight`` are read."""
    what = "variable list"
    variables = _variables_of(document, what, product)
    records = {name: _variable(product, name, details, what, group=None) for name, details in variables.items()}
    owner: dict = {}
    for name in sorted(records):
        for attribute in records[name].attributes:
            if attribute in records and attribute != name:
                owner.setdefault(attribute, name)
    out = []
    for name in sorted(records):
        record = records[name]
        if name in owner:
            record = dataclasses.replace(record, attribute_of=owner[name])
        out.append(record)
    return tuple(out)


def parse_group_schema(product: ProductRef, group: str, document: Any) -> Optional[GroupSchema]:
    """The schema of ``group(NAME)`` from the group's own document: its
    members by name, each a variable of that group with its label and type.
    None when the document lists no member (the product has no such
    group)."""
    what = "group's metadata"
    variables = _variables_of(document, what, product)
    if not variables:
        return None
    members = tuple(_variable(product, name, details, what, group=group) for name, details in variables.items())
    try:
        return GroupSchema(product=product, group=group, members=members)
    except ValueError:
        raise _malformed(what, "its members break the rules of a group", product) from None


# --------------------------------------------------------------------------
# Generations and shared fetches
# --------------------------------------------------------------------------


class _Generation:
    """What one generation remembers (``values``, by endpoint key) and the
    fetches in flight for it (``fetching``)."""

    __slots__ = ("number", "values", "fetching", "__weakref__")

    def __init__(self, number: int) -> None:
        self.number = number
        self.values: dict = {}
        self.fetching: dict = {}


class _Fetch:
    """One shared fetch: its outcome once ``done`` is set, the token
    ``close()`` cancels it by, and how many callers wait for it."""

    __slots__ = ("key", "name", "generation", "done", "value", "error", "token", "waiters", "activity")

    def __init__(self, key: tuple, name: str, generation: _Generation) -> None:
        self.key = key
        self.name = name
        self.generation = generation
        self.done = threading.Event()
        self.value: Any = None
        self.error: Optional[CendatError] = None
        self.token = CancelToken()
        self.waiters = 0
        self.activity: Any = None


def _label(key: tuple) -> str:
    """The readable part of a fetch's name."""
    kind = key[0]
    if kind == "catalog":
        return "products"
    parts = [kind, str(key[1])]
    if kind == "group":
        parts.append(key[2])
    elif kind == "codes":
        level, path = key[2], key[3]
        parts.append(level.name.replace(" ", "_"))
        parts += [f"{n.replace(' ', '_')}:{'*' if c is ALL else ','.join(c)}" for n, c in path]
    return "-".join(parts)


class _Reader:
    """The reading methods, over one generation (:meth:`_generation`)."""

    _owner: "MetadataCatalog"

    def _generation(self) -> _Generation:  # pragma: no cover - each reader says which
        raise NotImplementedError

    @property
    def generation(self) -> int:
        return self._generation().number

    # -- the protocol ----------------------------------------------------------

    def products(self, *, cancel: Any = None) -> tuple:
        return self._owner._products(self._generation(), cancel)[0]

    def levels(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        return self._owner._levels(self._generation(), product, cancel)

    def groups(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        return self._owner._groups(self._generation(), product, cancel)

    def variables(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        return self._owner._variables(self._generation(), product, cancel)

    def group_schema(self, product: ProductRef, group: str, *, cancel: Any = None) -> GroupSchema:
        return self._owner._group_schema(self._generation(), product, group, cancel)

    def codes(self, product: ProductRef, level: Any, *, within: Any = None, pattern: Optional[str] = None,
              cancel: Any = None) -> Listing:
        """The codes of ``level`` (see the protocol). Each request asks for
        one column, chosen from the metadata:

        * an aggregate product: the first of :data:`NAME_COLUMNS` it offers
          (the names), else ``GEO_ID``, else its first variable by name
          that is not predicate-only (no names). What it offers is read as
          :meth:`identifiers` reads it: a first listing of a product with
          groups whose first group's document lists ``NAME`` costs, besides
          the product list and the levels, two metadata requests
          (``groups.json`` and that group's document); otherwise three
          (``variables.json`` too; a product without groups: two,
          ``groups.json`` and ``variables.json``);
        * a microdata product: ``NAME`` if offered, else the first of the
          level's :data:`MICRODATA_GEOGRAPHY` variables it has (names from
          its value labels), else its first variable by name that is not
          predicate-only (no names); one metadata request,
          ``variables.json``. Its rows are records, not places: a listing
          returns one value of every record in scope (the state of Delaware
          in the 2023 1-year PUMS: 5,033 rows, 65 KB; the nation: about 3.4
          million rows, 44 MB), and a reply over :data:`MAX_LISTING_BYTES`
          is ``query.too_large``: name more of the parents.

        Then one data request per parent path (parents that must be named
        and are not are listed first), all of them, parents included,
        within one budget of :data:`MAX_CODE_REQUESTS`; a remembered listing
        costs nothing and needs no key."""
        return self._owner._codes(self._generation(), product, level, within, pattern, cancel)

    def search(self, kind: str, *, products: Any = None, patterns: Any = None, logic: Any = "all", match_in: Optional[str] = None,
               years: Any = None, groups: Any = None, cancel: Any = None) -> Listing:
        return self._owner._search(self._generation(), kind, products, patterns, logic, match_in, years, groups, cancel)

    def identifiers(self, product: ProductRef, level: Any, *, cancel: Any = None) -> tuple:
        """The identifier columns (:data:`IDENTIFIER_COLUMNS`: ``NAME``,
        ``GEO_ID``) ``product`` offers, in that order. A column is offered
        when the full variable list has it as an entry or names it as an
        attribute of an entry, or the product's first group's own document
        lists it. The answer never depends on what is already in memory.

        Its cost, besides the product list and the product's levels (read
        first, as for every call; the level is checked and does not change
        the answer), each document read once a generation:

        * an aggregate product with groups whose first group's document lists
          both: two small requests (``groups.json``, that document);
        * an aggregate product with groups whose first group's document does
          not: three (``variables.json`` too, up to about 15 MB);
        * an aggregate product without groups: two (``groups.json``,
          ``variables.json``);
        * a microdata product: one (``variables.json``)."""
        return self._owner._identifiers(self._generation(), product, level, cancel)


class CatalogSnapshot(_Reader):
    """A reader pinned to one generation of a :class:`MetadataCatalog`
    (:meth:`MetadataCatalog.snapshot`): every call reads that generation,
    whatever refreshes come later, and a fetch it starts fills that
    generation's memory. It holds the generation's memory while it is
    alive. :meth:`refresh` starts a new generation of the catalog and
    returns its number; the snapshot goes on reading its own."""

    def __init__(self, owner: "MetadataCatalog", generation: _Generation) -> None:
        self._owner = owner
        self._held = generation

    def _generation(self) -> _Generation:
        return self._held

    def refresh(self) -> int:
        return self._owner.refresh()

    def __repr__(self) -> str:
        return f"CatalogSnapshot(generation={self._held.number})"


class MetadataCatalog(_Reader):
    """The Census metadata, read through ``transport`` (see the module
    docstring).

    * ``settings``: the :class:`~cendat.contracts.RunSettings` whose
      ``retries``, ``timeout``, ``deadline`` and ``budgets.reply_bytes``
      every send of the catalog follows (the defaults when None).
    * ``supervisor``: the engine's register, where each shared fetch is an
      activity; None makes a register of the catalog's own.
    * ``clock``: the clock retries wait on and a search's time budget is
      measured on (:class:`~cendat.engine.clock.Clock` when None).
    * ``credential``: the key :meth:`codes` sends, a
      :class:`~cendat.engine.Credential` or a function of no arguments
      returning one (or None), read at each call; metadata requests never
      carry it.
    * ``held``: every key a reply is searched for
      (:attr:`~cendat.contracts.transport.SendContext.held`): a tuple of
      credentials or a function returning one.
    * ``rng``: the random numbers the backoff's jitter is drawn from.
    """

    def __init__(self, transport: Any, *, settings: Optional[RunSettings] = None, supervisor: Optional[Supervisor] = None,
                 clock: Any = None, credential: Any = None, held: Any = (), rng: Optional[random.Random] = None) -> None:
        if settings is not None and not isinstance(settings, RunSettings):
            raise TypeError("settings is a RunSettings")
        self._owner = self
        self._transport = transport
        self._settings = settings or RunSettings()
        self._own_register = supervisor is None
        self._supervisor = Supervisor(1) if supervisor is None else supervisor
        self._clock = clock if clock is not None else Clock()
        self._credential = credential
        self._held = held
        self._rng = rng if rng is not None else random.Random()
        self._lock = threading.Lock()
        self._current = _Generation(1)
        self._generations: Any = weakref.WeakValueDictionary({1: self._current})

    def __repr__(self) -> str:
        return f"MetadataCatalog(generation={self.generation})"

    def _generation(self) -> _Generation:
        return self._current

    @property
    def supervisor(self) -> Supervisor:
        """The register the catalog's fetches are activities on."""
        return self._supervisor

    # -- generations -------------------------------------------------------------

    def refresh(self) -> int:
        """Start a new generation and return its number: later calls read
        everything again; values handed out stay valid, and a fetch in
        flight fills only the generation it began in."""
        with self._lock:
            number = self._current.number + 1
            self._current = _Generation(number)
            self._generations[number] = self._current
            return number

    def snapshot(self, generation: Optional[int] = None) -> CatalogSnapshot:
        """A reader pinned to ``generation`` (the current one when None),
        for a run that must keep reading the generation it started with.
        A generation no snapshot holds any more, and that is not the
        current one, is ``MetadataUnavailableError`` (not retryable)."""
        with self._lock:
            if generation is None:
                held = self._current
            else:
                if not isinstance(generation, int) or isinstance(generation, bool):
                    raise QueryError(Issue(code="query.bad_value", message="A generation is a whole number.",
                                           path=("generation",), value=describe_value(generation)))
                held = self._generations.get(generation)
        if held is None:
            raise _unavailable("That generation of the catalog is no longer held; read the current one.")
        return CatalogSnapshot(self, held)

    def pending(self) -> tuple:
        """The fetches in flight, of every generation still held, as
        ``(name, waiters)`` pairs: what is being read now, and how many
        callers wait for each."""
        with self._lock:
            generations = list(self._generations.values())
            return tuple((f.name, f.waiters) for g in generations for f in g.fetching.values())

    def close(self, timeout: float = 5.0) -> tuple:
        """Close the catalog's own register (a catalog made without a
        supervisor): no new fetch is admitted, every fetch in flight is
        cancelled, and the names of those still running after ``timeout``
        seconds are returned. With an engine's supervisor this does nothing
        and returns ``()``: the engine's ``close()`` does it."""
        if not self._own_register:
            return ()
        end = time.monotonic() + max(0.0, float(timeout))
        for token in self._supervisor.begin_close():
            token.cancel()
        return self._supervisor.wait_empty(lambda: end - time.monotonic())

    # -- one shared fetch ----------------------------------------------------------

    def _shared(self, generation: _Generation, key: tuple, work: Callable[[Any], Any], cancel: Any) -> Any:
        """The value of ``key`` in ``generation``: remembered, else from the
        fetch in flight for it, else from a new fetch carried by a thread
        of its own. ``work(token)`` reads it (on that thread) and returns a
        definite answer, or raises."""
        check_cancel(cancel)
        with self._lock:
            if key in generation.values:
                return generation.values[key]
            fetch = generation.fetching.get(key)
            new = fetch is None
            if new:
                fetch = _Fetch(key, f"cendat-fetch-{_label(key)}-g{generation.number}", generation)
                generation.fetching[key] = fetch
            fetch.waiters += 1
        try:
            if new:
                self._start(fetch, work)
            return self._wait(fetch, cancel)
        finally:
            with self._lock:
                fetch.waiters -= 1

    def _start(self, fetch: _Fetch, work: Callable[[Any], Any]) -> None:
        """Register ``fetch`` and hand it to a thread of its own
        (:class:`~cendat.engine.supervisor.Handoff`). Whatever fails or
        interrupts before the thread has taken it over, the fetch ends for
        its waiters (``metadata.unavailable``, retryable), leaves the
        fetches in flight and the register, and the next caller starts a new
        one; an interruption is then raised to this caller. Once the thread
        has taken it over, the thread ends it."""
        handoff = Handoff()
        try:
            thread = threading.Thread(target=self._carry, args=(fetch, work, handoff), name=fetch.name, daemon=True)
        except BaseException as exc:  # noqa: BLE001 - its waiters get the library's error
            self._settle(fetch, None, _unavailable("The metadata could not be read: no thread could be made.",
                                                   retryable=True))
            if not isinstance(exc, Exception):
                raise
            return
        try:
            (fetch.activity,) = self._supervisor.admit((FETCH_KIND, fetch.name, fetch.token, thread))
        except RunStateError as exc:
            self._settle(fetch, None, exc)
            return
        try:
            thread.start()
        except BaseException as exc:  # noqa: BLE001 - its waiters get the library's error
            if handoff.take_back():
                try:
                    self._settle(fetch, None, _unavailable("The metadata could not be read: no thread could be started.",
                                                           retryable=True))
                finally:
                    fetch.activity.end()
            if not isinstance(exc, Exception):
                raise

    def _carry(self, fetch: _Fetch, work: Callable[[Any], Any], handoff: Optional[Handoff] = None) -> None:
        """The fetch's own thread: read, keep a definite answer, wake the
        waiters, then end the activity (its last act). It does nothing when
        its starter took the fetch back first."""
        if handoff is not None and not handoff.take():
            return
        activity = fetch.activity
        activity.running()
        value, error = None, None
        try:
            value = work(fetch.token)
        except CendatError as exc:
            error = exc
        except BaseException:  # noqa: BLE001 - a defect is still an answer for the waiters
            error = _unavailable("The metadata could not be read: an internal error stopped the fetch.")
        finally:
            self._settle(fetch, value, error)
            activity.end()

    def _settle(self, fetch: _Fetch, value: Any, error: Optional[CendatError]) -> None:
        generation = fetch.generation
        with self._lock:
            if generation.fetching.get(fetch.key) is fetch:
                del generation.fetching[fetch.key]
            if error is None:
                generation.values[fetch.key] = value
            fetch.value, fetch.error = value, error
            fetch.done.set()

    @staticmethod
    def _wait(fetch: _Fetch, cancel: Any) -> Any:
        while not fetch.done.wait(_POLL):
            if cancel is not None and cancel.cancelled:
                raise cancelled_error("The catalog call was cancelled; the metadata is still being read for others.")
        if fetch.error is not None:
            raise _fresh(fetch.error)
        return fetch.value

    # -- sending -------------------------------------------------------------------

    def _context(self, token: Any, attempt: int, kind: str, credential: Any = None,
                 max_bytes: Optional[int] = None) -> SendContext:
        settings = self._settings
        return SendContext(credential=credential, timeout=settings.timeout, deadline=settings.deadline,
                           max_reply_bytes=settings.budgets.reply_bytes if max_bytes is None else max_bytes,
                           cancel=token, held=self._held,
                           trace=SendTrace(run=_TRACE_RUN, attempt=attempt, kind=kind))

    def _backoff(self, attempt: int) -> float:
        return min(MAX_RETRY_WAIT, float(2 ** (attempt - 1))) * (0.5 + 0.5 * self._rng.random())

    def _attempts(self, request: Request, token: Any, interpret: Callable[[Any], Any], *, what: str,
                  product: Optional[ProductRef], kind: str = "metadata", credential: Any = None,
                  max_bytes: Optional[int] = None) -> Any:
        """Send ``request`` until ``interpret(reply)`` gives an answer:
        ``1 + retries`` sends at most. A retryable reply, or one
        ``interpret`` finds may be right the next time (:class:`_Retry`), is
        sent again after a wait; once the sends are spent it is
        ``MetadataUnavailableError``, retryable. ``interpret`` raises for a
        failure that will not pass."""
        budget = 1 + self._settings.retries
        for attempt in range(1, budget + 1):
            if token.cancelled:
                raise cancelled_error("The metadata fetch was cancelled.")
            reply = self._transport.send(request, self._context(token, attempt, kind, credential, max_bytes))
            if reply.outcome == "retryable":
                reason, wait = reply.failure.kind, reply.retry_after
            else:
                try:
                    return interpret(reply)
                except _Retry as again:
                    reason, wait = again.reason, again.wait
            if attempt == budget:
                raise _unavailable(f"The {clipped(what)}{_of(product)} could not be read after {budget:d} attempts: "
                                   f"{clipped(reason)}.",
                                   product=product, retryable=True, status=reply.status)
            delay = min(MAX_RETRY_WAIT, wait) if wait is not None else self._backoff(attempt)
            if self._clock.sleep(delay, token):
                raise cancelled_error("The metadata fetch was cancelled.")
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _final(reply: Any, what: str, product: Optional[ProductRef]) -> MetadataUnavailableError:
        """A failure that will not pass, as the library's error."""
        kind = reply.failure.kind if reply.failure is not None else reply.outcome
        return _unavailable(f"The {clipped(what)}{_of(product)} could not be read: {clipped(kind)}.", product=product,
                            status=reply.status)

    def _document(self, request: Request, token: Any, parse: Callable[[Any], Any], *, what: str,
                  product: Optional[ProductRef], absent: Any = None) -> Any:
        """A metadata document, parsed. A document the parser refuses is
        reported at once (one send; not retryable: the next send gives the
        same document). HTTP 404 is ``absent()`` when given (a definite
        "there is none", used for a group's own document only), else a
        failure that will not pass."""

        def interpret(reply: Any) -> Any:
            if reply.outcome == "document":
                return parse(reply.document)
            if reply.outcome == "empty" or reply.outcome == "table":
                raise _Retry("the reply is not a document")
            if reply.status == 404 and absent is not None:
                return absent()
            raise self._final(reply, what, product)

        return self._attempts(request, token, interpret, what=what, product=product)

    # -- what each endpoint gives ---------------------------------------------------

    def _products(self, generation: _Generation, cancel: Any) -> tuple:
        """``(records, by product)`` of the product list."""

        def work(token: Any) -> tuple:
            records = self._document(Request(endpoint="catalog"), token, parse_catalog, what="product list", product=None)
            return records, {r.ref: r for r in records}

        return self._shared(generation, ("catalog",), work, cancel)

    def _record(self, generation: _Generation, product: Any, cancel: Any) -> ProductRecord:
        """The product's record; ``selection.unknown_product`` when it is not
        listed."""
        if not isinstance(product, ProductRef):
            raise _bad_value("A product is a ProductRef.", "products", product)
        record = self._products(generation, cancel)[1].get(product)
        if record is None:
            raise _unknown_product(product)
        return record

    def _levels(self, generation: _Generation, product: Any, cancel: Any) -> tuple:
        self._record(generation, product, cancel)

        def work(token: Any) -> tuple:
            return self._document(Request(endpoint="geography", product=product), token,
                                  lambda d: parse_levels(product, d), what="geography metadata", product=product)

        return self._shared(generation, ("geography", product), work, cancel)

    def _groups(self, generation: _Generation, product: Any, cancel: Any) -> tuple:
        self._record(generation, product, cancel)

        def work(token: Any) -> tuple:
            return self._document(Request(endpoint="groups", product=product), token, lambda d: parse_groups(product, d),
                                  what="group list", product=product)

        return self._shared(generation, ("groups", product), work, cancel)

    def _variables(self, generation: _Generation, product: Any, cancel: Any) -> tuple:
        self._record(generation, product, cancel)

        def work(token: Any) -> tuple:
            return self._document(Request(endpoint="variables", product=product), token,
                                  lambda d: parse_variables(product, d), what="variable list", product=product)

        return self._shared(generation, ("variables", product), work, cancel)

    def _group_schema(self, generation: _Generation, product: Any, group: Any, cancel: Any) -> GroupSchema:
        if not isinstance(group, str):
            raise _bad_value("A group is named by text.", "groups", group)
        self._record(generation, product, cancel)

        def unknown() -> SelectionError:
            return SelectionError(Issue(code="selection.unknown_group", message="The product has no group of this name.",
                                        field="groups", product=product, value=describe_value(group)))

        try:
            request = Request(endpoint="group", product=product, group=group)
        except CendatError:
            raise unknown() from None  # not a name a group can have: nothing to read

        def work(token: Any) -> Any:
            found = self._document(request, token, lambda d: parse_group_schema(product, group, d),
                                   what="group's metadata", product=product, absent=lambda: _NO_SUCH_GROUP)
            return _NO_SUCH_GROUP if found is None else found

        schema = self._shared(generation, ("group", product, group), work, cancel)
        if schema is _NO_SUCH_GROUP:
            raise unknown()
        return schema

    def _level_record(self, generation: _Generation, product: Any, level: Any, cancel: Any) -> LevelRecord:
        self._record(generation, product, cancel)
        if not isinstance(level, LevelRef):
            raise _bad_value("A level is a LevelRef.", "levels", level)
        record = next((r for r in self._levels(generation, product, cancel) if r.level == level), None)
        if record is None:
            raise SelectionError(Issue(code="selection.unknown_level", message="The product has no such level.",
                                       field="levels", product=product, value=describe_value(level.name)))
        return record

    # -- codes -----------------------------------------------------------------------

    def _offered(self, generation: _Generation, record: ProductRecord, cancel: Any,
                 enough: Callable[[frozenset], bool]) -> frozenset:
        """The columns ``record``'s product offers, from its metadata: the
        members of its first group's own document (an aggregate product with
        groups), and, unless those are ``enough``, every entry of its full
        variable list and every name an entry gives as an attribute (when
        measured, ``NAME`` was only an attribute of ``GEO_ID`` in 525
        aggregate products). What is read is fixed by the product and by
        ``enough``, never by what happens to be in memory, so the answer is
        always the same."""
        seen: set = set()
        if record.kind == "aggregate":
            groups = self._groups(generation, record.ref, cancel)
            if groups:
                try:
                    seen.update(self._group_schema(generation, record.ref, groups[0].name, cancel).names)
                except SelectionError:
                    pass
                if enough(frozenset(seen)):
                    return frozenset(seen)
        for v in self._variables(generation, record.ref, cancel):
            seen.add(v.name)
            seen.update(v.attributes)
        return frozenset(seen)

    def _any_variable(self, generation: _Generation, product: ProductRef, cancel: Any) -> str:
        usable = sorted(v.name for v in self._variables(generation, product, cancel) if not v.predicate_only)
        if not usable:
            raise _unavailable("The codes of this product cannot be listed: it has no variable to ask for.", product=product)
        return usable[0]

    def _naming(self, generation: _Generation, record: ProductRecord, level: LevelRef, cancel: Any) -> tuple:
        """``(column, from_column, namer, microdata)``: the column a listing
        of codes asks for; whether that column holds the codes' names; else a
        function from a code to its name (value labels), or None; and
        whether the product's rows are observations (many rows may share a
        place).

        An aggregate product is asked for the first of
        :data:`NAME_COLUMNS` it offers, else ``GEO_ID`` (names None), else
        its first variable by name that is not predicate-only (names
        None). A microdata product is asked for ``NAME`` if it offers it,
        else for the first of the level's :data:`MICRODATA_GEOGRAPHY`
        variables it has, whose value labels name the codes, else for its
        first variable by name that is not predicate-only (names None)."""
        product = record.ref
        if record.kind != "microdata":
            offered = self._offered(generation, record, cancel, lambda names: NAME_COLUMNS[0] in names)
            for column in NAME_COLUMNS:
                if column in offered:
                    return column, True, None, False
            if "GEO_ID" in offered:
                return "GEO_ID", False, None, False
            return self._any_variable(generation, product, cancel), False, None, False
        variables = {v.name: v for v in self._variables(generation, product, cancel)}
        if "NAME" in variables or any("NAME" in v.attributes for v in variables.values()):
            return "NAME", True, None, True
        for column in MICRODATA_GEOGRAPHY.get(level.name, ()):
            if column in variables:
                return column, False, _label_namer(variables[column].value_labels), True
        return self._any_variable(generation, product, cancel), False, None, True

    def _paths(self, generation: _Generation, record: LevelRecord, constraint: tuple, cancel: Any, budget: "_Budget") -> list:
        """The parent predicates (``in``) of the requests that list the
        level's codes under ``constraint``: given codes as given (a list of
        several kept as lists only at the last parent, each list of at most
        :data:`MAX_CODES_IN_REQUEST` codes and :data:`MAX_CODE_LIST_BYTES`
        bytes; split into single codes otherwise), a
        trailing run of open parents the level lets stay a wildcard written
        ``*``, and every other open parent listed first, under the parents
        above it, so that it can be named (those listings spend the same
        ``budget``)."""
        level = record.level
        requires = level.requires
        given = dict(constraint)
        tail = len(requires)
        while tail > 0 and given.get(requires[tail - 1], ALL) is ALL and requires[tail - 1] in record.wildcard:
            tail -= 1
        paths: list = [()]
        for i, parent in enumerate(requires[:tail]):
            codes = given.get(parent, ALL)
            if codes is not ALL:
                codes = tuple(sorted(set(codes)))
                if i == tail - 1 and tail == len(requires):
                    paths = [p + ((parent, chunk),) for p in paths for chunk in _code_chunks(codes)]
                else:
                    paths = [p + ((parent, (c,)),) for p in paths for c in codes]
            else:
                above = self._parent_level(generation, record, i, cancel)
                grown = []
                for p in paths:
                    listing = self._codes(generation, record.product, above, {n: c[0] for n, c in p}, None, cancel, budget)
                    grown += [p + ((parent, (r.code,)),) for r in listing]
                    budget.check_paths(len(grown))
                paths = grown
            budget.check_paths(len(paths))
        return [p + tuple((n, ALL) for n in requires[tail:]) for p in paths]

    def _parent_level(self, generation: _Generation, record: LevelRecord, index: int, cancel: Any) -> LevelRef:
        """The level of the ``index``-th parent of ``record``'s level: the
        product's level of that name whose own parents are the ones above
        it. ``scope.parent_not_listable`` when the product has none."""
        level = record.level
        name, above = level.requires[index], level.requires[:index]
        for r in self._levels(generation, record.product, cancel):
            if r.level.name == name and r.level.requires == above:
                return r.level
        raise ScopeError(Issue(code="scope.parent_not_listable", field="within", product=record.product, level=level,
                               message="A parent of this level must be named in within: the product cannot list its codes.",
                               value=describe_value(name)))

    def _credential_now(self) -> Any:
        credential = self._credential() if callable(self._credential) else self._credential
        if credential is None:
            raise CredentialError(Issue(code="credential.missing", field="key",
                                        message="Listing codes sends a data request, which needs an API key; none is set."))
        return credential

    def _codes(self, generation: _Generation, product: Any, level: Any, within: Any, pattern: Any, cancel: Any,
               budget: Optional["_Budget"] = None) -> Listing:
        check_cancel(cancel)
        budget = budget if budget is not None else _Budget()
        record = self._level_record(generation, product, level, cancel)
        constraint = normalize_within(level, within)
        regexes = compile_patterns(pattern, kind="codes", name="pattern")
        column, from_column, namer, microdata = self._naming(generation, self._record(generation, product, cancel), level,
                                                              cancel)
        paths = self._paths(generation, record, constraint, cancel, budget)
        keys = [("codes", product, level, path, column) for path in paths]
        with self._lock:
            to_send = sum(1 for k in keys if k not in generation.values)
        budget.take(to_send)  # refused before anything of it is sent
        credential = self._credential_now() if to_send else None
        found: list = []
        for path, key in zip(paths, keys):
            work = self._lister(product, level, path, column, from_column, namer, microdata, credential)
            found += self._shared(generation, key, work, cancel)
            if len(found) > MAX_CODES:
                raise _unavailable(f"The listing holds more than {MAX_CODES:,} codes.", product=product)
        deadline = SearchDeadline(kind="codes", clock=self._clock.monotonic) if regexes else None
        out = []
        for n, r in enumerate(found):
            if n % CANCEL_EVERY == 0:
                check_cancel(cancel)
            if not within_admits(constraint, r.parents):
                continue
            if deadline is not None:
                matched = bool(r.name) and pattern_search(regexes[0], r.name)
                deadline.check()
                if not matched:
                    continue
            out.append(r)
        check_cancel(cancel)
        filters = (("within", repr(constraint)),) if constraint else ()
        if regexes:
            filters += (("pattern", regexes.texts[0]),)
        return Listing(kind="codes", records=unique_codes(out), products=(product,), generation=generation.number,
                       filters=filters)

    def _lister(self, product: ProductRef, level: LevelRef, path: tuple, column: str, from_column: bool, namer: Any,
                microdata: bool, credential: Any) -> Callable[[Any], tuple]:
        """The work of one listing request: its codes as records."""
        try:
            request = Request(endpoint="data", product=product, get=(column,), for_=(level.name, ALL), in_=path)
        except CendatError:
            raise _unavailable("The codes of this level cannot be asked for: its name cannot be written in a request.",
                               product=product) from None
        ceiling = min(MAX_LISTING_BYTES, self._settings.budgets.reply_bytes)

        def interpret(reply: Any) -> tuple:
            if reply.outcome == "empty":
                return ()
            if reply.outcome == "key_refused":
                raise CredentialError(Issue(code="credential.invalid", field="key",
                                            message="The API refused the key while listing codes."))
            if reply.failure is not None and reply.failure.kind == "reply_too_large":
                raise QueryError(Issue(code="query.too_large", field="within", product=product, level=level,
                                       message=f"The listing of these codes is larger than {ceiling:,} bytes; name more "
                                               f"of the parents in within."))
            if reply.outcome != "table":
                raise self._final(reply, "listing of codes", product)
            header, rows = reply.table.header, reply.table.rows
            if microdata:
                rows = _one_row_per_place(header, rows, request)
            checked = check_lookup(header, rows, request)
            if isinstance(checked, ReplyProblem):
                if checked.retryable:
                    raise _Retry(checked.reason)
                raise _unavailable(f"The listing of codes was refused: {clipped(checked.reason)}", product=product)
            return _code_records(product, level, header, rows, column if from_column else None, namer)

        def work(token: Any) -> tuple:
            return self._attempts(request, token, interpret, what="listing of codes", product=product, kind="lookup",
                                  credential=credential, max_bytes=ceiling)

        return work

    # -- search -----------------------------------------------------------------------

    def _search(self, generation: _Generation, kind: str, products: Any, patterns: Any, logic: Any, match_in: Any,
                years: Any, groups: Any, cancel: Any) -> Listing:
        # Each argument is read once (an iterator gives what a list would),
        # and everything is refused before anything is read.
        years = None if years is None else sorted(normalize_years(years)) if kind == "products" else years
        groups = None if groups is None else sorted(normalize_groups(groups)) if kind == "variables" else groups
        refs = check_search_filters(kind, products=products, years=years, groups=groups)
        field = check_match_in(kind, match_in)
        logic = check_logic(logic)
        compiled = compile_patterns(patterns, kind=kind)
        problems: list = []
        if kind == "products":
            records = self._products(generation, cancel)[0]
            if years is not None:
                wanted = set(years)
                records = tuple(r for r in records if r.ref.vintage in wanted)
            read = tuple(r.ref for r in records)
        else:
            getter = {"levels": self._levels, "groups": self._groups, "variables": self._variables}[kind]
            records, read = [], []
            for ref in refs:
                try:
                    found = getter(generation, ref, cancel)
                except MetadataUnavailableError as exc:
                    problems.extend(exc.issues)
                    continue
                records.extend(found)
                read.append(ref)
            if kind == "variables" and groups is not None:
                wanted = set(groups)
                records = [r for r in records if wanted & set(r.groups)]
        matched = search_records(kind, records, patterns=compiled, logic=logic, match_in=field, cancel=cancel,
                                 clock=self._clock.monotonic)
        listing = Listing(kind=kind, records=matched, products=tuple(read), generation=generation.number,
                          filters=listing_filters(patterns=None if patterns is None else compiled, logic=logic, match_in=field,
                                                  years=years, groups=groups))
        if problems:
            raise MetadataUnavailableError(tuple(problems), partial=listing)
        return listing

    # -- identifiers -------------------------------------------------------------------

    def _identifiers(self, generation: _Generation, product: Any, level: Any, cancel: Any) -> tuple:
        self._level_record(generation, product, level, cancel)
        record = self._record(generation, product, cancel)
        offered = self._offered(generation, record, cancel, lambda names: set(IDENTIFIER_COLUMNS) <= names)
        return tuple(n for n in IDENTIFIER_COLUMNS if n in offered)


# --------------------------------------------------------------------------
# Codes from a checked reply
# --------------------------------------------------------------------------


def _one_row_per_place(header: Any, rows: Any, request: Request) -> Any:
    """A microdata reply's rows, the first of each place only (its rows are
    observations: many share a place). A reply that is not a table of the
    expected columns is passed on as it is, for the check to refuse."""
    try:
        places = [header.index(n) for n, _ in request.in_] + [header.index(request.for_[0])]
        seen: dict = {}
        for row in rows:
            seen.setdefault(tuple(row[q] for q in places), row)
        return tuple(seen.values())
    except (ValueError, TypeError, IndexError, AttributeError):
        return rows


def _code_records(product: ProductRef, level: LevelRef, header: tuple, rows: tuple, column: Optional[str], namer: Any) -> tuple:
    """The codes of a reply that passed the lookup check, each with its
    name (from ``column``, else from ``namer``, else None) and its full
    parent path."""
    if len(rows) > MAX_CODES:
        raise _unavailable(f"The listing holds more than {MAX_CODES:,} codes.", product=product)
    at = header.index(level.name)
    parents = [(n, header.index(n)) for n in level.requires]
    named = header.index(column) if column is not None else None
    out = []
    for row in rows:
        code = row[at]
        name = row[named] if named is not None else (namer(code) if namer is not None else None)
        out.append(CodeRecord(product=product, level=level, code=code, name=name, parents=tuple((n, row[q]) for n, q in parents)))
    return tuple(out)


def _code_chunks(codes: tuple) -> list:
    """``codes`` (sorted) as lists of at most :data:`MAX_CODES_IN_REQUEST`
    codes and :data:`MAX_CODE_LIST_BYTES` bytes, commas counted, in order;
    each list is one request, remembered under its own path."""
    chunks: list = []
    current: list = []
    size = 0
    for code in codes:
        cost = len(code.encode("utf-8")) + (1 if current else 0)
        if current and (len(current) >= MAX_CODES_IN_REQUEST or size + cost > MAX_CODE_LIST_BYTES):
            chunks.append(tuple(current))
            current, size, cost = [], 0, len(code.encode("utf-8"))
        current.append(code)
        size += cost
    if current:
        chunks.append(tuple(current))
    return chunks


def _label_namer(pairs: tuple) -> Optional[Callable[[str], Optional[str]]]:
    """A function from a code to the value label that names it, or None
    when the labels name nothing (there are none, or every one of several
    is the same text, as the 1,150 labels of ``PUMA`` were when measured).
    A label names a code when its key is the code or, both being all
    digits, the same number (``'1'`` names ``'01'``: the labels of
    ``GESTFIPS`` are not padded)."""
    labels = dict(pairs)
    if not labels or (len(labels) > 1 and len(set(labels.values())) == 1):
        return None
    by_number: dict = {}
    for key, label in labels.items():
        if key.isascii() and key.isdigit():
            by_number.setdefault(int(key), label)

    def name(code: str) -> Optional[str]:
        if code in labels:
            return labels[code]
        if code.isascii() and code.isdigit():
            return by_number.get(int(code))
        return None

    return name


class _Budget:
    """The requests one :meth:`MetadataCatalog.codes` call may cause, its
    listings of parents included (:data:`MAX_CODE_REQUESTS`, read when the
    call begins); a remembered listing costs nothing."""

    __slots__ = ("limit", "spent")

    def __init__(self) -> None:
        self.limit = MAX_CODE_REQUESTS
        self.spent = 0

    def _refuse(self) -> QueryError:
        return QueryError(Issue(code="query.too_large", field="within",
                                message=f"Listing these codes would take more than {self.limit:,} requests; "
                                        f"name more of the parents in within."))

    def take(self, n: int) -> None:
        """Spend ``n`` requests, or refuse before any of them is sent."""
        if self.spent + n > self.limit:
            raise self._refuse()
        self.spent += n

    def check_paths(self, n: int) -> None:
        """Refuse a call whose parent paths at one level number more than
        :data:`_MAX_PATHS` (a bound on memory; requests are counted by
        :meth:`take`, where a remembered listing costs nothing)."""
        if n > max(self.limit, _MAX_PATHS):
            raise self._refuse()
