"""The catalog: the metadata an engine reads, and how it is listed and
searched.

:class:`Catalog` is the interface every engine's catalog implements (the
production catalog, and the reference catalog in :mod:`cendat.testing`).
The pure functions below are the parts of its behavior that must not differ
between implementations: how patterns are bounded, compiled and matched,
how a listing records its filters, how a ``within`` constraint on codes is
read, how a code is identified and ordered, and how a long search observes
cancellation.

**Identity of a code.** A code is identified by its product, its level (a
full :class:`~.ids.LevelRef`), its full parent path and its own text
(:func:`code_identity`): ``county 001`` of state ``10`` and ``county 001``
of state ``44`` are two records. Codes are listed in the order of their
parent path, then their own text (:func:`code_order`).

**Errors**, the same in every implementation:

=====================================================  ==================================================
A product the catalog does not list                    ``SelectionError`` ``selection.unknown_product``
A level the product does not have (``codes``)          ``SelectionError`` ``selection.unknown_level``
A group the product does not have (``group_schema``)   ``SelectionError`` ``selection.unknown_group``
``within`` names a level that is not a parent          ``ScopeError`` ``scope.key_not_in_hierarchy``
``within`` holds a value that is not a code, a list    ``QueryError`` ``query.bad_code`` or
of codes or ``"*"``                                    ``query.bad_scope``
A pattern that is not a valid regular expression, is   ``QueryError`` ``query.bad_pattern``
longer than :data:`MAX_PATTERN_LENGTH`, or more
patterns than :data:`MAX_PATTERNS`
An unknown ``kind``, ``logic`` or ``match_in``; a      ``QueryError`` ``query.bad_value``
filter given for a kind it does not apply to
Metadata that cannot be read                           ``MetadataUnavailableError``
                                                       ``metadata.unavailable``; ``retryable`` says
                                                       whether trying again can help; ``partial``
                                                       holds a :class:`~.records.Listing` of what
                                                       was read (``search`` over several products),
                                                       else ``None``
The call's ``cancel`` token was cancelled              ``OperationCancelled`` ``operation.cancelled``
=====================================================  ==================================================

No match is an empty listing, never an error; a listing is never silently
short.

**Generation.** A catalog has a generation number, at least 1. Each
endpoint is read at most once per generation; :meth:`Catalog.refresh`
starts a new generation and returns its number. Values already handed out
stay valid; every :class:`~.records.Listing` carries the generation it was
read from; a run keeps the generation it started with.

**Cancellation.** Every call takes ``cancel``, a token with a ``cancelled``
flag. It is checked before each metadata fetch and, in a search, every
:data:`CANCEL_EVERY` records, so a long search over a large variable list
stops promptly. A caller that cancels stops waiting; a fetch shared with
other callers goes on for them.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional, Protocol, Sequence

from . import errors as E
from .ids import ALL, LevelRef, ProductRef, code_sort_key
from .records import CodeRecord, GroupSchema, Listing

#: The kinds :meth:`Catalog.search` lists.
SEARCH_KINDS = ("products", "levels", "groups", "variables")
#: The fields a pattern may be matched against, per kind; the first is the
#: default. A product's ``title`` is matched as its display title
#: (``"title (vintage/dataset)"``).
MATCH_FIELDS = {
    "products": ("title", "desc"),
    "levels": ("name",),
    "groups": ("description", "name"),
    "variables": ("label", "name", "concept"),
}
#: The longest pattern, in characters.
MAX_PATTERN_LENGTH = 1000
#: The most patterns one search takes.
MAX_PATTERNS = 100
#: A search checks its cancel token at least this often, in records.
CANCEL_EVERY = 256

#: The control a pattern belongs to, per kind (codes are found by level).
_FIELD_OF_KIND = {"products": "products", "levels": "levels", "groups": "groups", "variables": "variables", "codes": "levels"}


class Cancellable(Protocol):
    """A cancel token: anything with a ``cancelled`` flag (the engine's
    ``CancelToken``)."""

    @property
    def cancelled(self) -> bool: ...


def cancelled_error(what: str = "The catalog call was cancelled.") -> E.OperationCancelled:
    return E.OperationCancelled(E.Issue(code=E.OPERATION_CANCELLED, message=what))


def check_cancel(cancel: Optional[Cancellable]) -> None:
    """Raise ``OperationCancelled`` when ``cancel`` is cancelled."""
    if cancel is not None and cancel.cancelled:
        raise cancelled_error()


def _bad(code: str, message: str, *, field: Optional[str] = None, path: tuple = (), value: Any = None) -> E.QueryError:
    return E.QueryError(
        E.Issue(code=code, message=message, field=field, path=path, value=None if value is None else E.describe_value(value))
    )


def check_kind(kind: Any) -> str:
    if kind not in SEARCH_KINDS:
        raise _bad(E.QUERY_BAD_VALUE, f"kind is one of {', '.join(SEARCH_KINDS)}.", path=("kind",), value=kind)
    return kind


def check_logic(logic: Any) -> str:
    """``"all"`` or ``"any"``; the built-in functions ``all`` and ``any`` are
    accepted too."""
    if logic is all or logic is any:
        return logic.__name__
    if logic not in ("all", "any"):
        raise _bad(E.QUERY_BAD_VALUE, "logic is 'all' or 'any'.", path=("logic",), value=logic)
    return logic


def check_match_in(kind: str, match_in: Any) -> str:
    """The field a pattern is matched against: ``match_in``, or the kind's
    default when None."""
    fields = MATCH_FIELDS[check_kind(kind)]
    if match_in is None:
        return fields[0]
    if match_in not in fields:
        raise _bad(E.QUERY_BAD_VALUE, f"match_in for {kind} is one of {', '.join(fields)}.", path=("match_in",), value=match_in)
    return match_in


def compile_patterns(patterns: Any, *, kind: str = "variables", name: str = "patterns") -> tuple:
    """``patterns`` (None, one text, or texts) as compiled, case-insensitive
    regular expressions, bounded in length and number. ``name`` is the
    argument's name, where an issue's path starts."""
    field = _FIELD_OF_KIND.get(kind)
    if patterns is None:
        return ()
    single = isinstance(patterns, str)
    if single:
        patterns = (patterns,)
    elif isinstance(patterns, (bytes, bytearray)) or not isinstance(patterns, Iterable):
        raise _bad(E.QUERY_BAD_PATTERN, f"{name} is a text or a list of texts.", field=field, path=(name,), value=patterns)
    patterns = list(patterns)
    if len(patterns) > MAX_PATTERNS:
        raise _bad(E.QUERY_BAD_PATTERN, f"A search takes at most {MAX_PATTERNS} patterns.", field=field, path=(name,), value=len(patterns))
    out = []
    for i, p in enumerate(patterns):
        where = (name,) if single else (name, i)
        if not isinstance(p, str):
            raise _bad(E.QUERY_BAD_PATTERN, "A pattern is text.", field=field, path=where, value=p)
        if len(p) > MAX_PATTERN_LENGTH:
            raise _bad(E.QUERY_BAD_PATTERN, f"A pattern is at most {MAX_PATTERN_LENGTH} characters.", field=field, path=where, value=len(p))
        try:
            out.append(re.compile(p, re.IGNORECASE))
        except (re.error, RecursionError, OverflowError):
            raise _bad(E.QUERY_BAD_PATTERN, "A pattern is not a valid regular expression.", field=field, path=where, value=p) from None
    return tuple(out)


def record_text(kind: str, field: str, record: Any) -> str:
    """The text of ``record`` a pattern on ``field`` is matched against."""
    if kind == "products":
        return record.display if field == "title" else record.description
    if kind == "levels":
        return record.level.name
    return getattr(record, field) or ""


def search_records(kind: str, records: Iterable, *, patterns: Any = None, logic: Any = "all", match_in: Any = None,
                   cancel: Optional[Cancellable] = None) -> tuple:
    """The records of ``kind`` that match: every pattern (``logic="all"``)
    or any (``"any"``), searched in ``match_in``; all of them with no
    pattern. Order is kept. ``cancel`` is checked every
    :data:`CANCEL_EVERY` records."""
    regexes = compile_patterns(patterns, kind=kind)
    combine = all if check_logic(logic) == "all" else any
    field = check_match_in(kind, match_in)
    out = []
    for n, record in enumerate(records):
        if n % CANCEL_EVERY == 0:
            check_cancel(cancel)
        if not regexes:
            out.append(record)
            continue
        text = record_text(kind, field, record)
        if combine(x.search(text) for x in regexes):
            out.append(record)
    check_cancel(cancel)
    return tuple(out)


def listing_filters(*, patterns: Any = None, logic: Any = "all", match_in: Optional[str] = None, years: Any = None,
                    groups: Any = None) -> tuple:
    """What a listing records of how it was filtered, as text pairs:
    ``logic`` and ``match_in`` always, ``patterns``, ``years`` and
    ``groups`` when given (as JSON arrays)."""
    out = [("logic", check_logic(logic))]
    if match_in is not None:
        out.append(("match_in", match_in))
    if patterns is not None:
        out.append(("patterns", json.dumps([patterns] if isinstance(patterns, str) else list(patterns))))
    if years is not None:
        out.append(("years", json.dumps(sorted(normalize_years(years)))))
    if groups is not None:
        out.append(("groups", json.dumps(sorted(normalize_groups(groups)))))
    return tuple(out)


def normalize_years(years: Any) -> frozenset:
    if isinstance(years, int) and not isinstance(years, bool):
        return frozenset({years})
    if isinstance(years, (str, bytes)) or not isinstance(years, Iterable):
        raise _bad(E.QUERY_BAD_VALUE, "years is a vintage or a list of vintages.", field="years", path=("years",), value=years)
    out = list(years)
    if not all(isinstance(y, int) and not isinstance(y, bool) for y in out):
        raise _bad(E.QUERY_BAD_VALUE, "years holds whole numbers.", field="years", path=("years",), value=out)
    return frozenset(out)


def normalize_groups(groups: Any) -> frozenset:
    if isinstance(groups, str):
        return frozenset({groups})
    if isinstance(groups, (bytes, bytearray)) or not isinstance(groups, Iterable):
        raise _bad(E.QUERY_BAD_VALUE, "groups is a group name or a list of names.", field="groups", path=("groups",), value=groups)
    out = list(groups)
    if not all(isinstance(g, str) for g in out):
        raise _bad(E.QUERY_BAD_VALUE, "groups holds names.", field="groups", path=("groups",), value=out)
    return frozenset(out)


def check_search_filters(kind: str, *, products: Any, years: Any, groups: Any) -> Optional[tuple]:
    """The products a search reads, checked against its kind: ``years``
    filters products only, ``groups`` variables only, and every kind but
    products needs one or more products. Returns the products (None for a
    product search)."""
    check_kind(kind)
    if years is not None and kind != "products":
        raise _bad(E.QUERY_BAD_VALUE, "years filters products only.", field="years", path=("years",))
    if groups is not None and kind != "variables":
        raise _bad(E.QUERY_BAD_VALUE, "groups filters variables only.", field="groups", path=("groups",))
    if kind == "products":
        return None
    if isinstance(products, ProductRef):
        products = (products,)
    if products is None or isinstance(products, (str, bytes)) or not isinstance(products, Iterable):
        raise _bad(E.QUERY_BAD_VALUE, f"Listing {kind} needs the products to list them for.", field="products", path=("products",))
    products = tuple(dict.fromkeys(products))
    if not products or not all(isinstance(p, ProductRef) for p in products):
        raise _bad(E.QUERY_BAD_VALUE, "products holds one or more ProductRef.", field="products", path=("products",), value=products)
    return products


def normalize_within(level: LevelRef, within: Any) -> tuple:
    """A ``within`` constraint on the codes of ``level``, as ``(parent name,
    codes or ALL)`` pairs in the level's parent order. ``within`` maps a
    parent name to one code, a list of codes or ``"*"``; None means no
    constraint. A name that is not a parent of the level is
    ``ScopeError`` (``scope.key_not_in_hierarchy``); a value that is not a
    code, a list of codes or ``"*"`` is ``QueryError``."""
    from .query import _normalize_where  # the same reading as a clause's

    if within is None or (isinstance(within, dict) and not within):
        return ()
    problems = E.Problems("within")
    pairs = _normalize_where(within, problems, ("within",))
    problems.raise_if_any()
    unknown = [name for name, _ in pairs if name not in level.requires]
    if unknown:
        raise E.ScopeError(
            tuple(
                E.Issue(
                    code=E.SCOPE_KEY_NOT_IN_HIERARCHY,
                    message=f"{name!r} is not a parent of level {level.name!r}, whose parents are "
                    f"{', '.join(repr(r) for r in level.requires) or 'none'}.",
                    field="within",
                    path=("within", name),
                    level=level,
                    value=name,
                )
                for name in unknown
            )
        )
    order = {name: i for i, name in enumerate(level.requires)}
    return tuple(sorted(pairs, key=lambda kv: order[kv[0]]))


def within_admits(constraint: Sequence, parents: Sequence) -> bool:
    """Whether a code whose parent path is ``parents`` (``(name, code)``
    pairs) lies inside ``constraint`` (from :func:`normalize_within`)."""
    own = dict(parents)
    for name, codes in constraint:
        if codes is ALL:
            continue
        if own.get(name) not in codes:
            return False
    return True


def code_identity(record: CodeRecord) -> tuple:
    """What identifies a code: product, level, full parent path and text."""
    return (record.product, record.level, tuple(record.parents), record.code)


def code_order(record: CodeRecord) -> tuple:
    """The order codes are listed in: parent path, then the code's text."""
    return (tuple(code_sort_key(c) for _, c in record.parents), code_sort_key(record.code))


def unique_codes(records: Iterable[CodeRecord]) -> tuple:
    """Codes without repeats (by :func:`code_identity`, first kept), in
    :func:`code_order`."""
    seen: dict = {}
    for r in records:
        seen.setdefault(code_identity(r), r)
    return tuple(sorted(seen.values(), key=code_order))


class Catalog(Protocol):
    """The metadata of one engine (see the module docstring for errors,
    generation and cancellation, which hold for every method).

    * :attr:`generation`: the current generation (1 or more).
    * :meth:`products`: every listed product, by dataset then vintage.
    * :meth:`levels`: a product's geography levels, in the metadata's order.
    * :meth:`groups`: a product's groups, by name.
    * :meth:`variables`: a product's variables from its full variable list,
      by name, each with its attribute columns (``attributes``) and, on an
      attribute column, the variable it belongs to (``attribute_of``).
    * :meth:`group_schema`: the exact columns a ``group(NAME)`` request
      returns, by name.
    * :meth:`codes`: the codes of one level of one product, optionally under
      parent codes (``within``: a parent name to one code, a list or
      ``"*"``) and filtered by a pattern on the name (a code without a name
      never matches a pattern); a :class:`~.records.Listing` of
      :class:`~.records.CodeRecord`, each with its full parent path, unique
      by :func:`code_identity`, in :func:`code_order`. Reading codes sends a
      data request, so it needs the key; without one it raises
      ``CredentialError`` (``credential.missing``).
    * :meth:`search`: what every ``list_*`` method of the helper uses:
      the records of ``kind`` for ``products`` (required for every kind but
      products), matched by ``patterns`` with ``logic`` in ``match_in``
      (:func:`search_records`), products filtered by ``years`` and variables
      by ``groups`` (a variable in any of them); a
      :class:`~.records.Listing` whose ``filters`` are
      :func:`listing_filters` and whose ``products`` are the products read.
      Several products are listed product by product, each in its own
      order.
    * :meth:`refresh`: start a new generation; returns its number.
    """

    @property
    def generation(self) -> int: ...

    def products(self, *, cancel: Optional[Cancellable] = None) -> tuple: ...

    def levels(self, product: ProductRef, *, cancel: Optional[Cancellable] = None) -> tuple: ...

    def groups(self, product: ProductRef, *, cancel: Optional[Cancellable] = None) -> tuple: ...

    def variables(self, product: ProductRef, *, cancel: Optional[Cancellable] = None) -> tuple: ...

    def group_schema(self, product: ProductRef, group: str, *, cancel: Optional[Cancellable] = None) -> GroupSchema: ...

    def codes(self, product: ProductRef, level: LevelRef, *, within: Any = None, pattern: Optional[str] = None,
              cancel: Optional[Cancellable] = None) -> Listing: ...

    def search(self, kind: str, *, products: Any = None, patterns: Any = None, logic: Any = "all", match_in: Optional[str] = None,
               years: Any = None, groups: Any = None, cancel: Optional[Cancellable] = None) -> Listing: ...

    def refresh(self) -> int: ...
