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
first (a product the catalog does not list is ``selection.unknown_product``);
a search reads it once, and fails once when it cannot be read.
:meth:`~MetadataCatalog.group_schema` reads the group's own document and
nothing else of the product. A workflow that selects whole groups downloads
the full variable list only when it must learn which identifier columns
the product has (:meth:`~MetadataCatalog.identifiers`, and the first
listing of codes of an aggregate product): that is settled without it when
the product's first group's own document lists the columns asked about,
and reads ``variables.json`` otherwise. ``search`` reads only what its kind
needs.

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
on for the others and for the cache (a caller that cancelled before its wait
ended gets ``OperationCancelled`` even when the answer arrived at the same
moment). When every caller has gone the fetch still completes and its
answer is kept. A fetch others can see is always settled: whatever stops
its start, an interruption included, ends it for its waiters (retryable,
not remembered). Each send of a fetch takes a place under the supervisor's
limit on sends in flight, exactly as an engine's send does, and holds it
until the transport returns; waiting for a place ends when the fetch is
cancelled or the register closes. ``close()`` of the supervisor
reports the fetch by name and cancels its token: the fetch makes no further
send and no further wait, and ends when the send on the wire returns. A
catalog made without a supervisor keeps a register of its own (the same
:class:`~cendat.engine.supervisor.Supervisor`), which
:meth:`MetadataCatalog.close` closes.

**What is remembered** (per generation): every definite answer, an empty one
included, but only the service's own evidence of "none": a product with no
levels (``geography.json`` with its ``default`` entry and no ``fips``), no
groups (``groups.json`` answering an empty list), a group the product does
not have (a plain HTTP 404 on the group's own document, the service's page
for it: the only endpoint where a 404 is an answer; a 404 whose reply repeats
a key, or fails any other way, is that failure), a level with no codes under
the parents asked for (HTTP 204, or a table without rows). A document the
parser refuses is reported at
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
:meth:`~MetadataCatalog.level_record` gives a level's record,
:meth:`~MetadataCatalog.parent_level` the level that lists a parent's codes
(None when none can), and :meth:`~MetadataCatalog.listing_column` the
column a listing of a level asks for: the rules :meth:`~MetadataCatalog.codes`
follows, offered to whoever plans listings of its own.
"""

from __future__ import annotations

import contextlib
import dataclasses
import random
import threading
import time
import weakref
from collections.abc import Mapping
from typing import Any, Callable, Iterator, Optional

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
from cendat.contracts.plan import PlanPolicy, is_safe_name
from cendat.contracts.records import DECLARED_TYPES
from cendat.contracts.settings import EngineSettings
from cendat.contracts.transport import MAX_KEY_LENGTH, MAX_RETRY_WAIT, SendContext, SendTrace, encode_value

from .checks import ReplyProblem, check_lookup
from .clock import Clock
from .credential import CancelToken, Credential, reply_echoes
from .planner import url_length
from .permit import aside, crossing, decoding, put_down
from .scheduler import Want
from .supervisor import Handoff, Supervisor, SupervisorClosing
from .work import _Cancelled

__all__ = [
    "CatalogSnapshot",
    "FETCH_KIND",
    "IDENTIFIER_COLUMNS",
    "MAX_CATALOG_ENTRIES",
    "MAX_CODES",
    "MAX_CODES_IN_REQUEST",
    "MAX_CODE_REQUESTS",
    "MAX_GROUPS",
    "MAX_LEVELS",
    "MAX_LISTING_BYTES",
    "MAX_VALUE_LABELS",
    "MAX_VARIABLES",
    "MICRODATA_GEOGRAPHY",
    "MetadataCatalog",
    "NAME_COLUMNS",
    "finish_variables",
    "parse_catalog",
    "parse_group_schema",
    "parse_groups",
    "parse_levels",
    "parse_variables",
    "variable_record",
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
#: The most sends of data requests one :meth:`MetadataCatalog.codes` call
#: makes of the service, every retry counted, the listings of parents made
#: to name them included (a remembered listing costs nothing).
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
#: The most bytes the whole URL of one listing request may take, the key in
#: use included and every character encoded as it is sent: the planner's
#: URL budget (:class:`~cendat.contracts.PlanPolicy`), measured by the
#: planner's own function. When measured, a URL of 7,498 bytes was
#: accepted and one of 7,830 refused (HTTP 520 or 400 with an HTML page).
_URL_BUDGET = PlanPolicy().url_budget
#: The most parent paths one call of :meth:`MetadataCatalog.codes` builds
#: at one level, remembered listings included; counted before they are built.
_MAX_PATHS = 100_000
#: How often a waiting caller without a token that can notify looks at its
#: cancel token, in seconds.
_POLL = 0.02
#: The longest a caller's thread blocks at once while waiting (so that an
#: interruption such as Ctrl+C reaches it on every platform); waking is
#: never by this timeout but by the fetch or the token.
_INTERRUPTIBLE = 0.25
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
#: The failure kinds of an HTTP 404 that is the service saying "there is
#: none" (its HTML page, or its error text), and nothing stronger.
_NOT_FOUND_KINDS = ("unexpected_status", "error_object")


def _plain_not_found(reply: Any) -> bool:
    return (reply.status == 404 and reply.outcome == "final" and reply.failure is not None
            and reply.failure.kind in _NOT_FOUND_KINDS)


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
    ``optionalWithWCFor`` and ``referenceDate`` are read when present.

    A product with no levels is the service's own answer for one: a
    document with a ``default`` entry and no ``fips`` (42 products when
    measured). Any other document without a list of levels (no ``fips``
    and no ``default``, ``fips`` null, a document of another endpoint's
    shape) is not in the expected form."""
    what = "geography metadata"
    if not isinstance(document, Mapping):
        raise _malformed(what, "it is not a JSON object", product)
    if "fips" not in document:
        if "default" in document:
            return ()
        raise _malformed(what, "it has neither a list of levels nor the default entry of a product without levels",
                         product)
    entries = document["fips"]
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


#: The ``predicateType`` values that name one of the library's declared
#: types under another name. When measured, 90 variables of old ``sipp``,
#: ``cps`` and ``pep`` products were typed ``long`` (state and county codes,
#: month numbers), a whole number.
_TYPE_ALIASES = {"long": "int"}


def _declared_type(declared: Optional[str]) -> Optional[str]:
    """The declared type of a ``predicateType``: ``int``, ``float`` and
    ``string`` as written, ``long`` as ``int``, anything else (the
    predicate types ``fips-for``, ``fips-in`` and ``ucgid``) None."""
    if declared in DECLARED_TYPES:
        return declared
    return _TYPE_ALIASES.get(declared)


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
                              declared_type=_declared_type(declared), attributes=attributes,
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
    is ``int``, ``float`` or ``string``, ``long`` is read as ``int``, and any
    other is no declared type; ``values`` gives value labels and a
    range; ``suggested-weight`` and ``is-weight`` are read.

    It is :func:`variable_record` for each entry, in the document's order,
    then :func:`finish_variables`: a reader that builds the records an
    entry at a time gives the same records."""
    variables = _variables_of(document, "variable list", product)
    return finish_variables({name: variable_record(product, name, details) for name, details in variables.items()})


def variable_record(product: ProductRef, name: Any, details: Any) -> VariableRecord:
    """The record of one entry of a full variable list (``attribute_of``
    is set by :func:`finish_variables`). ``MetadataUnavailableError`` for an
    entry without the expected shape."""
    return _variable(product, name, details, "variable list", group=None)


def finish_variables(records: Mapping) -> tuple:
    """The records of a full variable list (``{name: record}``, from
    :func:`variable_record`) sorted by name, each named as an attribute by
    another given ``attribute_of`` (the first variable by name that names
    it)."""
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


def parse_group_schema(product: ProductRef, group: str, document: Any) -> GroupSchema:
    """The schema of ``group(NAME)`` from the group's own document: its
    members by name, each a variable of that group with its label and type.

    A document that lists no member is not in the expected form: the
    service answers a group a product does not have with HTTP 404, and
    when measured every one of the 71,017 groups the products list was
    named by at least one of their variables."""
    what = "group's metadata"
    variables = _variables_of(document, what, product)
    if not variables:
        raise _malformed(what, "it lists no member", product)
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
    ``close()`` cancels it by, the hand-over to its thread, the events of
    the callers waiting for it (``wakes``), and how many callers wait."""

    __slots__ = ("key", "name", "generation", "done", "value", "error", "token", "waiters", "activity", "handoff",
                 "wakes", "me")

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
        self.handoff = Handoff()
        self.wakes: set = set()
        self.me: Any = None  # the fetch among those a virtual clock waits for (Participant)


def _label(key: tuple) -> str:
    """The readable part of a fetch's name."""
    kind = key[0]
    if kind == "catalog":
        return "products"
    parts = [kind, str(key[1])]
    if kind == "group":
        parts.append(key[2])
    elif kind == "codes":
        name, path = key[2], key[3]
        parts.append(name.replace(" ", "_"))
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
        within one budget of :data:`MAX_CODE_REQUESTS` sends of the
        service, every retry counted (the refusal names the ceiling); a
        remembered listing costs nothing and needs no key. ``pattern`` is
        one text."""
        return self._owner._codes(self._generation(), product, level, within, pattern, cancel)

    def search(self, kind: str, *, products: Any = None, patterns: Any = None, logic: Any = "all", match_in: Optional[str] = None,
               years: Any = None, groups: Any = None, cancel: Any = None) -> Listing:
        return self._owner._search(self._generation(), kind, products, patterns, logic, match_in, years, groups, cancel)

    def level_record(self, product: ProductRef, level: Any, *, cancel: Any = None) -> LevelRecord:
        """The record of ``level`` (a :class:`~cendat.contracts.LevelRef`)
        among the product's levels, with the parents it lets stay a
        wildcard. ``selection.unknown_level`` when the product has no level
        with that name, summary level and parents. Reads the product list
        and the product's levels."""
        return self._owner._level_record(self._generation(), product, level, cancel)

    def parent_level(self, product: ProductRef, level: Any, parent: str, *, cancel: Any = None) -> Optional[LevelRef]:
        """The level whose codes are listed to name ``level``'s parent
        ``parent`` (one of ``level.requires``): the product's level of that
        name whose own parents are exactly the parents above it. None when
        the product has none: that parent cannot be listed and must be
        named in ``within`` (when measured, 493 of 12,174 parent references
        of the listed products had no such level). The level must be the
        product's (``selection.unknown_level``), and ``parent`` one of its
        parents (``query.bad_value``). Reads the product list and the
        product's levels."""
        record = self._owner._level_record(self._generation(), product, level, cancel)
        if not isinstance(parent, str) or parent not in record.level.requires:
            raise _bad_value("The parent is one of the level's parents, by name.", "levels", parent)
        return self._owner._listing_level(self._generation(), record, record.level.requires.index(parent), cancel)

    def listing_column(self, product: ProductRef, level: Any, *, cancel: Any = None) -> str:
        """The column a listing of ``level``'s codes asks the service for:
        the rule :meth:`codes` follows (an aggregate product's first name
        column of :data:`NAME_COLUMNS`, else ``GEO_ID``, else its first
        variable that can be asked for; a microdata product's ``NAME``, else
        the level's :data:`MICRODATA_GEOGRAPHY` variable, else its first
        variable that can be asked for). It reads what :meth:`codes` reads
        to choose the column, and sends no data request."""
        generation = self._generation()
        level = self._owner._level_record(generation, product, level, cancel).level
        record = self._owner._record(generation, product, cancel)
        return self._owner._naming(generation, record, level, cancel)[0]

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
      activity and each of its sends takes a place under the limit on sends
      in flight; None makes a register of the catalog's own, whose limit is
      the engine's default (``EngineSettings.max_in_flight``).
    * ``clock``: the clock retries wait on and a search's time budget is
      measured on (:class:`~cendat.engine.clock.Clock` when None).
    * ``credential``: the key :meth:`codes` sends, a
      :class:`~cendat.engine.Credential` or a function of no arguments
      returning one (or None), read at each call; metadata requests never
      carry it.
    * ``held``: the keys a reply is searched for
      (:attr:`~cendat.contracts.transport.SendContext.held`) besides the
      catalog's own ``credential``, which is always searched for: a tuple
      of credentials or a function returning one. Every text a caller gives
      that could reach a request, a fetch's name, a log or an error (a
      product's path, a level's names, a group's name, the codes and names
      of ``within``, a pattern, the groups a search filters by) is looked
      for these keys and the catalog's own before anything is built: one
      found is ``QueryError`` (``query.contains_key``), and nothing is sent.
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
        self._supervisor = Supervisor(EngineSettings().max_in_flight) if supervisor is None else supervisor
        self._clock = clock if clock is not None else Clock()
        self._credential = credential
        self._held = held
        self._rng = rng if rng is not None else random.Random()
        #: Every fetch takes its turns for a place to send as one requester.
        self._requester = self._supervisor.grants.requester("the catalog", clock=self._clock)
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
        supervisor = self._supervisor
        me = threading.current_thread()

        def remaining() -> float:
            return max(0.0, end - time.monotonic())

        with supervisor.closer(me):
            for token in supervisor.begin_close():
                token.cancel()
            left = supervisor.wait_empty(remaining, me)
            pending = list(left)
            # A starter can take a fetch back before its thread announces
            # itself. Its activity has ended but its life is still tracked.
            for life in supervisor.lives():
                if life.thread is me:
                    continue
                if not left:
                    life.join(remaining())
                if life.alive() and life.name not in pending:
                    pending.append(life.name)
            for thread in supervisor.ended_threads():
                if thread is me:
                    continue
                if not left:
                    thread.join(remaining())
                if thread.is_alive() and thread.name not in pending:
                    pending.append(thread.name)
            return tuple(pending)

    # -- the keys ------------------------------------------------------------------

    def _current_credential(self) -> Any:
        """The key :meth:`codes` would send now, or None."""
        return self._credential() if callable(self._credential) else self._credential

    def _held_now(self) -> tuple:
        """Every key a reply and a caller's text are searched for: ``held``
        and the catalog's own credential."""
        held = self._held() if callable(self._held) else self._held
        out = [c for c in (held or ()) if isinstance(c, Credential)]
        own = self._current_credential()
        if isinstance(own, Credential) and not any(c is own for c in out):
            out.append(own)
        return tuple(out)

    def _refuse_keyed(self, *values: Any) -> None:
        """Refuse a call any of whose ``values`` (texts, at any depth of
        lists, tuples and mappings) holds a key the catalog holds, in any
        form :func:`~cendat.engine.credential.reply_echoes` finds: nothing
        is built from it, nothing is sent, and the issue never repeats it."""
        keys = self._held_now()
        if keys and reply_echoes(keys, parsed=list(values)):
            raise QueryError(Issue(code="query.contains_key",
                                   message="The call contains the API key. Remove the key's value from every product, "
                                           "level, group, code and pattern given to the catalog."))

    # -- one shared fetch ----------------------------------------------------------

    def _shared(self, generation: _Generation, key: tuple, work: Callable[[_Fetch], Any], cancel: Any) -> Any:
        """The value of ``key`` in ``generation``: remembered, else from the
        fetch in flight for it, else from a new fetch carried by a thread
        of its own. ``work(fetch)`` reads it (on that thread) and returns a
        definite answer, or raises.

        **A fetch others can see is always settled.** From the moment a new
        fetch is published (``generation.fetching``) until its thread has
        taken it over (:class:`~cendat.engine.supervisor.Handoff`), the
        caller that made it owns it: any exit before the hand-over, an
        interruption included, settles it for its waiters (a retryable
        ``metadata.unavailable``, not remembered: the next caller starts a
        new fetch) and ends its activity if it was admitted."""
        check_cancel(cancel)
        mine: Optional[_Fetch] = None
        counted: Optional[_Fetch] = None
        try:
            with self._lock:
                if key in generation.values:
                    return generation.values[key]
                fetch = generation.fetching.get(key)
                if fetch is None:
                    mine = fetch = _Fetch(key, f"cendat-fetch-{_label(key)}-g{generation.number}", generation)
                    generation.fetching[key] = fetch
                counted, fetch.waiters = fetch, fetch.waiters + 1
            if mine is not None:
                with aside(lazy=True):  # a caller's turn is not held across a thread's start
                    self._start(mine, work)
                mine = None  # handed over (or already ended by _start): from here its thread ends it
            return self._wait(fetch, cancel)
        except BaseException:
            if mine is not None:
                self._abandon(mine, _unavailable("The metadata could not be read: its fetch was not started.",
                                                 retryable=True))
            raise
        finally:
            if counted is not None:
                with self._lock:
                    counted.waiters -= 1

    def _start(self, fetch: _Fetch, work: Callable[[_Fetch], Any]) -> None:
        """Register ``fetch`` and hand it to a thread of its own. A thread
        that cannot be made or started, or a register that is closing, ends
        the fetch for its waiters with the library's error; any other
        exception or interruption is left to :meth:`_shared`, which ends
        it. Once the thread has taken it over, the thread ends it."""
        try:
            life = self._supervisor.life()
            thread = threading.Thread(target=life.wrap(self._carry), args=(fetch, work), name=fetch.name, daemon=True)
        except Exception:  # noqa: BLE001 - its waiters get the library's error
            self._abandon(fetch, _unavailable("The metadata could not be read: no thread could be made.", retryable=True))
            return
        try:
            # The one moment no Python code can protect: an interruption after
            # admit has registered the fetch and before its result is assigned
            # leaves the activity on the register. From the assignment on, an
            # interruption reaches _shared, whose _abandon ends it (it ends
            # fetch.activity whenever that is set).
            (fetch.activity,) = self._supervisor.admit((FETCH_KIND, fetch.name, fetch.token, thread))
        except RunStateError as exc:
            self._abandon(fetch, exc)
            return
        # From before its thread is started until its waiters are woken, the
        # fetch holds a virtual clock back, but while it waits itself.
        fetch.me = self._supervisor.timers(self._clock).join(fetch.name)
        try:
            life.start(thread)
        except Exception:  # noqa: BLE001 - its waiters get the library's error
            self._abandon(fetch, _unavailable("The metadata could not be read: no thread could be started.",
                                              retryable=True))

    def _abandon(self, fetch: _Fetch, error: CendatError) -> None:
        """End a fetch its thread never took over: its waiters get ``error``
        (nothing is remembered) and its activity, if admitted, ends. Does
        nothing once the thread has taken it, or once it is ended."""
        if not fetch.handoff.take_back():
            return
        try:
            self._settle(fetch, None, error)
        finally:
            if fetch.activity is not None:
                fetch.activity.end()
            if fetch.me is not None:
                fetch.me.leave()

    def _carry(self, fetch: _Fetch, work: Callable[[_Fetch], Any]) -> None:
        """The fetch's own thread: take the fetch over, read, keep a definite
        answer, wake the waiters, then end the activity (its last act). It
        does nothing when its starter took the fetch back first. Whatever
        interrupts it before its protected body, the fetch is ended: as its
        starter would have ended it when the thread had not taken it yet,
        with the internal error once it had."""
        try:
            if not fetch.handoff.take():
                return
            fetch.me.bind()
            self._carry_taken(fetch, work)
        except BaseException:  # noqa: BLE001 - the waiters are answered whatever happened
            if fetch.handoff.take_back():
                self._settle(fetch, None, _unavailable("The metadata could not be read: its fetch was not started.",
                                                       retryable=True))
                if fetch.activity is not None:
                    fetch.activity.end()
            else:
                try:
                    self._settle(fetch, None, _unavailable("The metadata could not be read: an internal error stopped "
                                                           "the fetch."))
                finally:
                    if fetch.activity is not None:
                        fetch.activity.end()
        finally:
            fetch.me.leave()  # its waiters have been woken

    def _carry_taken(self, fetch: _Fetch, work: Callable[[_Fetch], Any]) -> None:
        """The body of a fetch its thread has taken over."""
        value: Any = None
        error: Optional[CendatError] = None
        try:
            fetch.activity.running()
            value = work(fetch)
        except CendatError as exc:
            error = exc
        except BaseException:  # noqa: BLE001 - a defect is still an answer for the waiters
            error = _unavailable("The metadata could not be read: an internal error stopped the fetch.")
        finally:
            try:
                self._settle(fetch, value, error)
            finally:
                fetch.activity.end()

    def _settle(self, fetch: _Fetch, value: Any, error: Optional[CendatError]) -> None:
        """Give the fetch its outcome, once: a definite answer is remembered
        in its own generation; every waiter is woken."""
        generation = fetch.generation
        with self._lock:
            if fetch.done.is_set():
                return
            if generation.fetching.get(fetch.key) is fetch:
                del generation.fetching[fetch.key]
            if error is None:
                generation.values[fetch.key] = value
            fetch.value, fetch.error = value, error
            fetch.done.set()
            wakes, fetch.wakes = fetch.wakes, set()
        for wake in wakes:
            wake.set()

    @put_down
    def _wait(self, fetch: _Fetch, cancel: Any) -> Any:
        """The outcome of ``fetch`` for one caller. The caller wakes when the
        fetch is settled or its token is cancelled (at once, for a token
        that notifies, as the engine's does; else within :data:`_POLL`
        seconds), then looks at its token first: a caller that cancelled
        before its wait ended gets ``OperationCancelled``, even when the
        answer has arrived (the fetch goes on, and its answer is remembered
        for the next caller); a cancel after that look changes nothing. A run
        or a preview that waits here lets a virtual clock move: the fetch it
        waits for may be waiting to try again."""
        with self._supervisor.timers(self._clock).parked(
                lambda: fetch.done.is_set() or (cancel is not None and cancel.cancelled), f"the fetch {fetch.name}"):
            self._until_settled(fetch, cancel)
        if cancel is not None and cancel.cancelled:
            raise cancelled_error("The catalog call was cancelled; the metadata is still being read for others.")
        if fetch.error is not None:
            raise _fresh(fetch.error)
        return fetch.value

    def _until_settled(self, fetch: _Fetch, cancel: Any) -> None:
        """Wait until ``fetch`` is settled or ``cancel`` is cancelled."""
        crossing("a wait for a fetch")
        if cancel is None:
            while not fetch.done.wait(_INTERRUPTIBLE):
                pass
            return
        subscribe = getattr(cancel, "on_cancel", None)
        if not callable(subscribe):
            while not fetch.done.wait(_POLL) and not cancel.cancelled:
                pass
            return
        wake = threading.Event()
        with self._lock:
            if not fetch.done.is_set():
                fetch.wakes.add(wake)
            else:
                wake.set()
        unsubscribe = subscribe(wake.set)
        try:
            while not wake.wait(_INTERRUPTIBLE):
                pass
        finally:
            with self._lock:
                fetch.wakes.discard(wake)
            if callable(unsubscribe):
                unsubscribe()

    # -- sending -------------------------------------------------------------------

    def _context(self, token: Any, attempt: int, kind: str, credential: Any = None,
                 max_bytes: Optional[int] = None) -> SendContext:
        settings = self._settings
        most = settings.budgets.reply_bytes if max_bytes is None else max_bytes
        # Never more than the engine could hold: a larger one could not be sent.
        room = self._supervisor.grants.bytes.limit
        return SendContext(credential=credential, timeout=settings.timeout, deadline=settings.deadline,
                           max_reply_bytes=most if room is None else min(most, room),
                           cancel=token, held=self._held_now, decoding=decoding(self._supervisor.timers(self._clock), token),
                           trace=SendTrace(run=_TRACE_RUN, attempt=attempt, kind=kind))

    def _backoff(self, attempt: int) -> float:
        return min(MAX_RETRY_WAIT, float(2 ** (attempt - 1))) * (0.5 + 0.5 * self._rng.random())

    @contextlib.contextmanager
    def _sent(self, fetch: _Fetch, request: Request, attempt: int, context: SendContext) -> Iterator[Any]:
        """One send, its reply given inside the block: it holds a place under
        the supervisor's limit on sends in flight (the engine's sends and the
        catalog's share it, in turn) until the transport returns, and the
        reply's bytes until the block ends. Waiting for a place ends with
        ``OperationCancelled`` when the fetch is cancelled or the register is
        closing."""
        supervisor = self._supervisor
        want = Want(f"cendat-send-{fetch.name[len('cendat-'):]}-{attempt:d}", cancel=fetch.token,
                    ceiling=context.max_reply_bytes, host=supervisor.grants.host(self._transport, request, self._clock))
        try:
            # The one moment no Python code can protect: an interruption after
            # the grant is returned and before it is assigned leaves the send
            # on the register. Everything after the assignment ends it.
            grant = supervisor.grants.wait(self._requester, want, supervisor.timers(self._clock))
        except _Cancelled:
            raise cancelled_error("The metadata fetch was cancelled.") from None
        except SupervisorClosing:
            raise cancelled_error("The metadata fetch was cancelled: the engine is closing.") from None
        body = None
        try:
            try:
                grant.activity.running()
                reply = self._transport.send(request, context)
                body = grant.keep(reply.bytes)
            finally:
                grant.abandon()
            yield reply
        finally:
            if body is not None:
                body.release()

    def _attempts(self, request: Request, fetch: _Fetch, interpret: Callable[[Any], Any], *, what: str,
                  product: Optional[ProductRef], kind: str = "metadata", credential: Any = None,
                  max_bytes: Optional[int] = None, budget: Optional["_Budget"] = None) -> Any:
        """Send ``request`` until ``interpret(reply)`` gives an answer:
        ``1 + retries`` sends at most. A retryable reply, or one
        ``interpret`` finds may be right the next time (:class:`_Retry`), is
        sent again after a wait; once the sends are spent it is
        ``MetadataUnavailableError``, retryable. ``interpret`` raises for a
        failure that will not pass. With ``budget`` (a listing of codes),
        every send, a retry included, is spent from it first."""
        token = fetch.token
        limit = 1 + self._settings.retries
        for attempt in range(1, limit + 1):
            if token.cancelled:
                raise cancelled_error("The metadata fetch was cancelled.")
            if budget is not None:
                budget.spend()
            with self._sent(fetch, request, attempt, self._context(token, attempt, kind, credential, max_bytes)) as reply:
                if reply.outcome == "retryable":
                    reason, wait = reply.failure.kind, reply.retry_after
                else:
                    try:
                        return interpret(reply)
                    except _Retry as again:
                        reason, wait = again.reason, again.wait
            if attempt == limit:
                raise _unavailable(f"The {clipped(what)}{_of(product)} could not be read after {limit:d} attempts: "
                                   f"{clipped(reason)}.",
                                   product=product, retryable=True, status=reply.status)
            delay = min(MAX_RETRY_WAIT, wait) if wait is not None else self._backoff(attempt)
            if self._supervisor.timers(self._clock).wait(delay, token):
                raise cancelled_error("The metadata fetch was cancelled.")
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _final(reply: Any, what: str, product: Optional[ProductRef]) -> MetadataUnavailableError:
        """A failure that will not pass, as the library's error."""
        kind = reply.failure.kind if reply.failure is not None else reply.outcome
        return _unavailable(f"The {clipped(what)}{_of(product)} could not be read: {clipped(kind)}.", product=product,
                            status=reply.status)

    def _document(self, request: Request, fetch: _Fetch, parse: Callable[[Any], Any], *, what: str,
                  product: Optional[ProductRef], absent: Any = None) -> Any:
        """A metadata document, parsed. A document the parser refuses is
        reported at once (one send; not retryable: the next send gives the
        same document). A plain HTTP 404 (the service's page for something
        that does not exist) is ``absent()`` when given (a definite "there
        is none", used for a group's own document only), else a failure
        that will not pass; a 404 classified as anything stronger (a reply
        that repeats a key, one over the ceiling) is that failure."""

        def interpret(reply: Any) -> Any:
            if reply.outcome == "document":
                return parse(reply.document)
            if reply.outcome == "empty" or reply.outcome == "table":
                raise _Retry("the reply is not a document")
            if absent is not None and _plain_not_found(reply):
                return absent()
            raise self._final(reply, what, product)

        return self._attempts(request, fetch, interpret, what=what, product=product)

    # -- what each endpoint gives ---------------------------------------------------

    def _products(self, generation: _Generation, cancel: Any) -> tuple:
        """``(records, by product)`` of the product list."""

        def work(fetch: _Fetch) -> tuple:
            records = self._document(Request(endpoint="catalog"), fetch, parse_catalog, what="product list", product=None)
            return records, {r.ref: r for r in records}

        return self._shared(generation, ("catalog",), work, cancel)

    def _record(self, generation: _Generation, product: Any, cancel: Any) -> ProductRecord:
        """The product's record; ``selection.unknown_product`` when it is not
        listed."""
        if not isinstance(product, ProductRef):
            raise _bad_value("A product is a ProductRef.", "products", product)
        self._refuse_keyed(product.dataset)
        record = self._products(generation, cancel)[1].get(product)
        if record is None:
            raise _unknown_product(product)
        return record

    def _levels(self, generation: _Generation, product: Any, cancel: Any) -> tuple:
        self._record(generation, product, cancel)

        def work(fetch: _Fetch) -> tuple:
            return self._document(Request(endpoint="geography", product=product), fetch,
                                  lambda d: parse_levels(product, d), what="geography metadata", product=product)

        return self._shared(generation, ("geography", product), work, cancel)

    def _groups(self, generation: _Generation, product: Any, cancel: Any) -> tuple:
        self._record(generation, product, cancel)

        def work(fetch: _Fetch) -> tuple:
            return self._document(Request(endpoint="groups", product=product), fetch, lambda d: parse_groups(product, d),
                                  what="group list", product=product)

        return self._shared(generation, ("groups", product), work, cancel)

    def _variables(self, generation: _Generation, product: Any, cancel: Any) -> tuple:
        self._record(generation, product, cancel)

        def work(fetch: _Fetch) -> tuple:
            return self._document(Request(endpoint="variables", product=product), fetch,
                                  lambda d: parse_variables(product, d), what="variable list", product=product)

        return self._shared(generation, ("variables", product), work, cancel)

    def _group_schema(self, generation: _Generation, product: Any, group: Any, cancel: Any) -> GroupSchema:
        if not isinstance(group, str):
            raise _bad_value("A group is named by text.", "groups", group)
        self._refuse_keyed(group)
        self._record(generation, product, cancel)

        def unknown() -> SelectionError:
            return SelectionError(Issue(code="selection.unknown_group", message="The product has no group of this name.",
                                        field="groups", product=product, value=describe_value(group)))

        try:
            request = Request(endpoint="group", product=product, group=group)
        except CendatError:
            raise unknown() from None  # not a name a group can have: nothing to read

        def work(fetch: _Fetch) -> Any:
            return self._document(request, fetch, lambda d: parse_group_schema(product, group, d),
                                  what="group's metadata", product=product, absent=lambda: _NO_SUCH_GROUP)

        schema = self._shared(generation, ("group", product, group), work, cancel)
        if schema is _NO_SUCH_GROUP:
            raise unknown()
        return schema

    def _level_record(self, generation: _Generation, product: Any, level: Any, cancel: Any) -> LevelRecord:
        if isinstance(level, LevelRef):
            self._refuse_keyed(level.name, level.sumlev or "", list(level.requires))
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
        variable list that is not predicate-only and every name an entry
        gives as an attribute (when measured, ``NAME`` was only an attribute
        of ``GEO_ID`` in 525 aggregate products). What is read is fixed by
        the product and by ``enough``, never by what happens to be in
        memory, so the answer is always the same."""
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
            if not v.predicate_only:
                seen.add(v.name)
            seen.update(v.attributes)
        return frozenset(seen)

    def _any_variable(self, generation: _Generation, product: ProductRef, cancel: Any) -> str:
        """The first variable by name that can be asked for: not
        predicate-only, and a name a request can carry."""
        usable = sorted(v.name for v in self._variables(generation, product, cancel)
                        if not v.predicate_only and is_safe_name(v.name))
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
        its first variable by name that can be asked for (names None). A
        microdata product is asked for ``NAME`` if it offers it, else for
        the first of the level's :data:`MICRODATA_GEOGRAPHY` variables it
        has, whose value labels name the codes, else for its first variable
        by name that can be asked for (names None). A predicate-only
        variable is never chosen: it cannot be asked for in ``get``."""
        product = record.ref
        if record.kind != "microdata":
            offered = self._offered(generation, record, cancel, lambda names: NAME_COLUMNS[0] in names)
            for column in NAME_COLUMNS:
                if column in offered:
                    return column, True, None, False
            if "GEO_ID" in offered:
                return "GEO_ID", False, None, False
            return self._any_variable(generation, product, cancel), False, None, False
        variables = {v.name: v for v in self._variables(generation, product, cancel) if not v.predicate_only}
        if "NAME" in variables or any("NAME" in v.attributes for v in variables.values()):
            return "NAME", True, None, True
        for column in MICRODATA_GEOGRAPHY.get(level.name, ()):
            if column in variables:
                return column, False, _label_namer(variables[column].value_labels), True
        return self._any_variable(generation, product, cancel), False, None, True

    def _paths(self, generation: _Generation, record: LevelRecord, constraint: tuple, cancel: Any, budget: "_Budget",
               measure: Callable[[tuple, str], tuple]) -> list:
        """The parent predicates (``in``) of the requests that list the
        level's codes under ``constraint``: given codes as given (a list of
        several kept as lists only at the last parent, each list of at most
        :data:`MAX_CODES_IN_REQUEST` codes in a request whose whole URL,
        measured by ``measure``, stays within the URL budget; split into
        single codes otherwise), a trailing run of open parents the level
        lets stay a wildcard written ``*``, and every other open parent
        listed first, under the parents above it, so that it can be named
        (those listings spend the same ``budget``).

        The paths are counted before they are built: an expansion by given
        codes is refused (``query.too_large``) when the count of paths times
        the count of codes passes the bound, and paths grown from listed or
        chunked codes are refused as soon as one more would pass it."""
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
                    paths = _grow(paths, parent, lambda p, codes=codes, parent=parent: measure(p, parent, codes), budget)
                else:
                    budget.check_paths(len(paths) * len(codes))
                    singles = [(c,) for c in codes]
                    paths = _grow(paths, parent, lambda p, singles=singles: singles, budget)
            else:
                above = self._parent_level(generation, record, i, cancel)

                def listed(p: tuple, above: LevelRef = above) -> list:
                    listing = self._codes(generation, record.product, above, {n: c[0] for n, c in p}, None, cancel, budget)
                    return [(r.code,) for r in listing]

                paths = _grow(paths, parent, listed, budget)
        return [p + tuple((n, ALL) for n in requires[tail:]) for p in paths]

    def _listing_level(self, generation: _Generation, record: LevelRecord, index: int, cancel: Any) -> Optional[LevelRef]:
        """The level of the ``index``-th parent of ``record``'s level: the
        product's level of that name whose own parents are the ones above
        it (the first in the document's order), or None when it has none."""
        level = record.level
        name, above = level.requires[index], level.requires[:index]
        for r in self._levels(generation, record.product, cancel):
            if r.level.name == name and r.level.requires == above:
                return r.level
        return None

    def _parent_level(self, generation: _Generation, record: LevelRecord, index: int, cancel: Any) -> LevelRef:
        """The level of the ``index``-th parent of ``record``'s level
        (:meth:`_listing_level`); ``scope.parent_not_listable`` when the
        product has none."""
        found = self._listing_level(generation, record, index, cancel)
        if found is not None:
            return found
        level = record.level
        name = level.requires[index]
        raise ScopeError(Issue(code="scope.parent_not_listable", field="within", product=record.product, level=level,
                               message="A parent of this level must be named in within: the product cannot list its codes.",
                               value=describe_value(name)))

    def _credential_now(self) -> Any:
        credential = self._current_credential()
        if credential is None:
            raise CredentialError(Issue(code="credential.missing", field="key",
                                        message="Listing codes sends a data request, which needs an API key; none is set."))
        return credential

    def _codes(self, generation: _Generation, product: Any, level: Any, within: Any, pattern: Any, cancel: Any,
               budget: Optional["_Budget"] = None) -> Listing:
        check_cancel(cancel)
        if pattern is not None and not isinstance(pattern, str):
            raise QueryError(Issue(code="query.bad_pattern", field="levels", path=("pattern",),
                                   message="pattern is one text: the codes' names are matched against one pattern.",
                                   value=describe_value(type(pattern).__name__)))
        if pattern is not None:
            self._refuse_keyed(pattern)
        budget = budget if budget is not None else _Budget()
        if isinstance(within, Mapping):  # looked at as given, before it is read or echoed in an error
            self._refuse_keyed([[name, codes if isinstance(codes, (str, list, tuple)) else ""]
                                for name, codes in within.items()])
        record = self._level_record(generation, product, level, cancel)
        constraint = normalize_within(level, within)
        self._refuse_keyed([[name, "*" if codes is ALL else list(codes)] for name, codes in constraint])
        regexes = compile_patterns(pattern, kind="codes", name="pattern")
        column, from_column, namer, microdata = self._naming(generation, self._record(generation, product, cancel), level,
                                                              cancel)
        self._refuse_keyed(column)
        current = self._current_credential()
        key_length = current.length if isinstance(current, Credential) else MAX_KEY_LENGTH

        def measure(path: tuple, parent: str, codes: tuple) -> list:
            return _code_chunks(Request(endpoint="data", product=product, get=(column,), for_=(level.name, ALL),
                                        in_=path + ((parent, codes[:1]),)), codes, key_length)

        paths = self._paths(generation, record, constraint, cancel, budget, measure)
        keys = [("codes", product, level.name, path, column) for path in paths]
        with self._lock:
            to_send = sum(1 for k in keys if k not in generation.values)
        budget.expect(to_send)  # refused before anything of it is sent
        credential = self._credential_now() if to_send else None
        found: list = []
        for path, key in zip(paths, keys):
            work = self._lister(product, level, path, column, from_column, namer, microdata, credential, budget)
            while True:
                try:
                    found += self._shared(generation, key, work, cancel)
                    break
                except QueryError as exc:
                    # A fetch this call joined was stopped by the ceiling of
                    # the call that started it (not remembered): list again,
                    # under this call's own budget. Each such refusal is
                    # another call's ceiling spent, so this ends.
                    if not budget.refused(exc):
                        raise
            if len(found) > MAX_CODES:
                raise _unavailable(f"The listing holds more than {MAX_CODES:,} codes.", product=product)
        deadline = SearchDeadline(kind="codes", clock=self._clock.monotonic) if regexes else None
        out = []
        for n, (code, name, parents) in enumerate(found):
            if n % CANCEL_EVERY == 0:
                check_cancel(cancel)
            if not within_admits(constraint, parents):
                continue
            if deadline is not None:
                matched = bool(name) and pattern_search(regexes[0], name)
                deadline.check()
                if not matched:
                    continue
            out.append(CodeRecord(product=product, level=level, code=code, name=name, parents=parents))
        check_cancel(cancel)
        filters = (("within", repr(constraint)),) if constraint else ()
        if regexes:
            filters += (("pattern", regexes.texts[0]),)
        return Listing(kind="codes", records=unique_codes(out), products=(product,), generation=generation.number,
                       filters=filters)

    def _lister(self, product: ProductRef, level: LevelRef, path: tuple, column: str, from_column: bool, namer: Any,
                microdata: bool, credential: Any, budget: "_Budget") -> Callable[[_Fetch], tuple]:
        """The work of one listing request: its codes, as ``(code, name,
        parents)``. Two levels that share a name and parents (and differ
        only in summary level) make the same request: one fetch serves both,
        and each caller labels the codes with its own level."""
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
            table = reply.table
            header = table.header
            if microdata:
                rows = _one_row_per_place(header, table.batches(), request)
            else:
                rows = tuple(row for batch in table.batches() for row in batch)
            checked = check_lookup(header, rows, request)
            if isinstance(checked, ReplyProblem):
                if checked.retryable:
                    raise _Retry(checked.reason)
                raise _unavailable(f"The listing of codes was refused: {clipped(checked.reason)}", product=product)
            return _code_rows(product, level, header, rows, column if from_column else None, namer)

        def work(fetch: _Fetch) -> tuple:
            return self._attempts(request, fetch, interpret, what="listing of codes", product=product, kind="lookup",
                                  credential=credential, max_bytes=ceiling, budget=budget)

        return work

    # -- search -----------------------------------------------------------------------

    def _search(self, generation: _Generation, kind: str, products: Any, patterns: Any, logic: Any, match_in: Any,
                years: Any, groups: Any, cancel: Any) -> Listing:
        # Each argument is read once (an iterator gives what a list would),
        # and everything is refused before anything is read: a filter the
        # kind of search cannot apply is refused, never ignored
        # (check_search_filters).
        years = None if years is None else sorted(normalize_years(years)) if kind == "products" else years
        groups = None if groups is None else sorted(normalize_groups(groups)) if kind == "variables" else groups
        refs = check_search_filters(kind, products=products, years=years, groups=groups)
        field = check_match_in(kind, match_in)
        logic = check_logic(logic)
        compiled = compile_patterns(patterns, kind=kind)
        self._refuse_keyed(list(compiled.texts), list(groups or ()), [r.dataset for r in refs or ()])
        problems: list = []
        # The product list is read once, for every kind: when it cannot be
        # read, the search fails here, once, with that one error.
        catalog_records = self._products(generation, cancel)[0]
        if kind == "products":
            records = catalog_records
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


def _one_row_per_place(header: tuple, batches: Any, request: Request) -> tuple:
    """A microdata reply's rows, read a batch at a time, the first of each
    place only (its rows are observations: many share a place). Every row
    is checked as it arrives, before it is collapsed: a row whose length is
    not the header's, or whose repeated columns disagree, makes the reply
    one that may be right the next time (:class:`_Retry`), even when it is
    a row collapsing would discard. A header without the expected columns
    gives no rows, for the lookup check to refuse."""
    try:
        places = [header.index(n) for n, _ in request.in_] + [header.index(request.for_[0])]
    except ValueError:
        return ()
    width = len(header)
    repeats = [(i, header.index(h)) for i, h in enumerate(header) if header.index(h) != i]
    seen: dict = {}
    for batch in batches:
        for row in batch:
            if len(row) != width:
                raise _Retry("A row is not as long as the header.")
            for i, j in repeats:
                if row[i] != row[j]:
                    raise _Retry(f"The repeated column {clipped(header[i])} holds different values.")
            seen.setdefault(tuple(row[q] for q in places), row)
    return tuple(seen.values())


def _code_rows(product: ProductRef, level: LevelRef, header: tuple, rows: tuple, column: Optional[str], namer: Any) -> tuple:
    """The codes of a reply that passed the lookup check, as ``(code, name,
    parents)``: the name from ``column``, else from ``namer``, else None,
    and the full parent path."""
    if len(rows) > MAX_CODES:
        raise _unavailable(f"The listing holds more than {MAX_CODES:,} codes.", product=product)
    at = header.index(level.name)
    parents = [(n, header.index(n)) for n in level.requires]
    named = header.index(column) if column is not None else None
    out = []
    for row in rows:
        code = row[at]
        name = row[named] if named is not None else (namer(code) if namer is not None else None)
        out.append((code, name, tuple((n, row[q]) for n, q in parents)))
    return tuple(out)


def _code_chunks(first: Request, codes: tuple, key_length: int) -> list:
    """``codes`` (sorted) as lists of at most :data:`MAX_CODES_IN_REQUEST`
    codes, each list as long as the URL budget allows, in order; each list
    is one request, remembered under its own path. ``first`` is the request
    with the list's first code alone: its whole URL, the key of
    ``key_length`` characters included, is measured by the planner's
    :func:`~cendat.engine.planner.url_length`, and each further code adds
    its encoded bytes and a comma (percent-encoding is character by
    character, so the sum is exact). A single code that does not fit is a
    list of its own."""
    base = url_length(first, key_length) - len(encode_value(codes[0]))
    chunks: list = []
    current: list = []
    size = base
    for code in codes:
        cost = len(encode_value(code)) + (1 if current else 0)
        if current and (len(current) >= MAX_CODES_IN_REQUEST or size + cost > _URL_BUDGET):
            chunks.append(tuple(current))
            current, size, cost = [], base, len(encode_value(code))
        current.append(code)
        size += cost
    if current:
        chunks.append(tuple(current))
    return chunks


def _grow(paths: list, parent: str, values_of: Callable[[tuple], Any], budget: "_Budget") -> list:
    """Every path of ``paths`` extended by ``parent`` with each of its
    ``values_of(path)`` (a tuple of codes each), in order; refused
    (``query.too_large``) before the path that would pass the bound on
    paths is built."""
    out: list = []
    for p in paths:
        for value in values_of(p):
            budget.check_paths(len(out) + 1)
            out.append(p + ((parent, value),))
    return out


def _digits(text: str) -> str:
    """A text of ASCII digits without its leading zeros (``"0"`` for zero)."""
    return text.lstrip("0") or "0"


def _label_namer(pairs: tuple) -> Optional[Callable[[str], Optional[str]]]:
    """A function from a code to the value label that names it, or None
    when the labels name nothing (there are none, or every one of several
    is the same text, as the 1,150 labels of ``PUMA`` were when measured).
    A label names a code when its key is the code or, both being all
    digits, the same number (``'1'`` names ``'01'``: the labels of
    ``GESTFIPS`` are not padded). Numbers are compared as digit strings
    without leading zeros, never converted, so no length of digits can
    fail."""
    labels = dict(pairs)
    if not labels or (len(labels) > 1 and len(set(labels.values())) == 1):
        return None
    by_number: dict = {}
    for key, label in labels.items():
        if key.isascii() and key.isdigit():
            by_number.setdefault(_digits(key), label)

    def name(code: str) -> Optional[str]:
        if code in labels:
            return labels[code]
        if code.isascii() and code.isdigit():
            return by_number.get(_digits(code))
        return None

    return name


class _Budget:
    """The sends one :meth:`MetadataCatalog.codes` call may make
    (:data:`MAX_CODE_REQUESTS`, read when the call begins): every send of a
    listing request, each retry counted, its listings of parents included;
    a remembered listing costs nothing, and a fetch another call started
    costs this one nothing. Spent from the fetches' threads, under a lock.

    A shared listing fetch spends the budget of the call that started it.
    When that budget refuses a send, the fetch fails for its waiters with a
    refusal marked as that budget's (not remembered); a joined call that
    receives another call's refusal lists again under its own budget, so a
    call is only ever refused by its own ceiling. (The other choice, a
    budget of the fetch's own with each call charged after the fact, would
    let a call pass its ceiling before it learned of it.)"""

    __slots__ = ("limit", "spent", "_lock")

    def __init__(self) -> None:
        self.limit = MAX_CODE_REQUESTS
        self.spent = 0
        self._lock = threading.Lock()

    def _refuse(self) -> QueryError:
        error = QueryError(Issue(code="query.too_large", field="within",
                                 message=f"Listing these codes would take more than {self.limit:,} requests of the "
                                         f"service, retries counted; name more of the parents in within."))
        error._cendat_budget = self  # whose ceiling it is: a caller is refused only by its own
        return error

    def refused(self, error: BaseException) -> bool:
        """Whether ``error`` is another call's budget refusing a fetch this
        call had joined (never this call's own)."""
        owner = getattr(error, "_cendat_budget", None)
        return owner is not None and owner is not self

    def expect(self, n: int) -> None:
        """Refuse, before any of them is sent, ``n`` listings that cannot
        all be made within what is left (each takes at least one send)."""
        with self._lock:
            if self.spent + n > self.limit:
                raise self._refuse()

    def spend(self) -> None:
        """Spend one send, or refuse it."""
        with self._lock:
            if self.spent + 1 > self.limit:
                raise self._refuse()
            self.spent += 1

    def check_paths(self, n: int) -> None:
        """Refuse a call whose parent paths at one level would number more
        than :data:`_MAX_PATHS` (a bound on memory, checked before the
        paths are built; sends are counted by :meth:`spend`, where a
        remembered listing costs nothing)."""
        if n > max(self.limit, _MAX_PATHS):
            raise QueryError(Issue(code="query.too_large", field="within",
                                   message=f"Listing these codes would build more than {max(self.limit, _MAX_PATHS):,} "
                                           f"parent paths; name fewer parent codes in within."))
