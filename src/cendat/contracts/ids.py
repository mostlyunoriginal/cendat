"""Identity: products, geography levels, codes, ``ALL`` and identifiers.

A product is its dataset path and vintage, never its title. A level is its
name, its summary level (which may be absent) and its ordered parents. A code
is text compared exactly; ``ALL`` is the single value meaning "every code".
"""

from __future__ import annotations

import re
import secrets
import types
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from . import errors as E

# --------------------------------------------------------------------------
# Grammars
# --------------------------------------------------------------------------

DATASET_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,39}")
CODE_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z\-_. ]{0,19}")
NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
SUMLEV_RE = re.compile(r"[0-9A-Za-z]{1,20}")
INTENT_ID_RE = re.compile(r"i[0-9]{4,}")
WORK_ID_RE = re.compile(r"w[0-9]{6,}")
PARTITION_ID_RE = re.compile(r"p[0-9]{6,}(\.[0-9]+)*")
RUN_ID_RE = re.compile(r"r-[0-9a-f]{8,64}")
FRAGMENT_ID_RE = re.compile(r"f[0-9]{6,}")

MIN_VINTAGE = 1900
MAX_VINTAGE = 2199
MAX_DATASET_SEGMENTS = 6
MAX_LEVEL_NAME = 200



def is_code(value: Any) -> bool:
    """True when ``value`` is text matching the code grammar."""
    return isinstance(value, str) and CODE_RE.fullmatch(value) is not None


def is_name(value: Any) -> bool:
    """True when ``value`` is a valid variable or group name."""
    return isinstance(value, str) and NAME_RE.fullmatch(value) is not None


def is_level_name(value: Any) -> bool:
    """True when ``value`` can be a geography level name.

    Level names are the product's own text (``"county"``, ``"state (or
    part)"``): 1 to 200 printable characters without surrounding spaces.
    Printable is Python's ``str.isprintable``: no control, format, separator
    (other than the ASCII space), surrogate or unassigned character.
    """
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_LEVEL_NAME
        and value == value.strip()
        and value.isprintable()
    )


# --------------------------------------------------------------------------
# ALL
# --------------------------------------------------------------------------


class _AllType:
    """The type of :data:`ALL`. There is exactly one instance."""

    __slots__ = ()
    _instance: Optional["_AllType"] = None

    def __new__(cls) -> "_AllType":
        if cls._instance is None:
            cls._instance = object.__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "ALL"

    def __str__(self) -> str:
        return "*"

    def __reduce__(self) -> str:
        return "ALL"

    def __copy__(self) -> "_AllType":
        return self

    def __deepcopy__(self, memo: Any) -> "_AllType":
        return self


#: Every code. Written ``"*"`` in JSON and in ``within``.
ALL = _AllType()


def code_sort_key(value: Any) -> tuple:
    """Sort key for a code or ``ALL``: codes in text order, ``ALL`` last."""
    return (1, "") if value is ALL else (0, value)


# --------------------------------------------------------------------------
# Mappings stored as sorted pairs
# --------------------------------------------------------------------------


def sorted_pairs(value: Any, what: str = "mapping") -> tuple:
    """A mapping, or an iterable of ``(key, value)`` pairs, as a tuple of pairs
    sorted by key. Duplicate keys raise ``ValueError``."""
    if isinstance(value, Mapping):
        items = list(value.items())
    else:
        items = []
        for pair in value:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise ValueError(f"{what}: expected (key, value) pairs")
            items.append((pair[0], pair[1]))
    keys = [k for k, _ in items]
    if len(set(keys)) != len(keys):
        raise ValueError(f"{what}: duplicate keys")
    return tuple(sorted(items, key=lambda kv: kv[0]))


def mapping_view(pairs: Iterable) -> Mapping:
    """A read-only mapping view of a tuple of pairs."""
    return types.MappingProxyType(dict(pairs))


# --------------------------------------------------------------------------
# ProductRef and LevelRef
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True, order=True)
class ProductRef:
    """A product: its dataset path and vintage. ``str(ref)`` is
    ``"acs/acs5@2023"``; :attr:`api_path` is ``"2023/acs/acs5"``.

    Ordering is by dataset, then vintage.
    """

    dataset: str
    vintage: int

    def __post_init__(self) -> None:
        problems = E.Problems("products")
        dataset_ok = isinstance(self.dataset, str)
        if dataset_ok:
            segments = self.dataset.split("/")
            dataset_ok = 1 <= len(segments) <= MAX_DATASET_SEGMENTS and all(
                DATASET_SEGMENT_RE.fullmatch(s) for s in segments
            )
        if not dataset_ok:
            problems.add(
                E.QUERY_BAD_PRODUCT,
                "A dataset path is 1 to 6 segments joined by '/', each of lower-case "
                "letters, digits and underscores.",
                path=("dataset",),
                value=self.dataset,
            )
        if (
            not isinstance(self.vintage, int)
            or isinstance(self.vintage, bool)
            or not MIN_VINTAGE <= self.vintage <= MAX_VINTAGE
        ):
            problems.add(
                E.QUERY_BAD_PRODUCT,
                f"A vintage is a whole year from {MIN_VINTAGE} to {MAX_VINTAGE}.",
                path=("vintage",),
                value=self.vintage,
            )
        problems.raise_if_any()

    def __str__(self) -> str:
        return f"{self.dataset}@{self.vintage}"

    @property
    def api_path(self) -> str:
        """The path of the product under the API's ``/data/``."""
        return f"{self.vintage}/{self.dataset}"

    @classmethod
    def parse(cls, text: str) -> "ProductRef":
        """Read ``"acs/acs5@2023"``."""
        if not isinstance(text, str) or text.count("@") != 1:
            raise E.QueryError(
                E.Issue(
                    code=E.QUERY_BAD_PRODUCT,
                    message="A product reference is written dataset@vintage, e.g. 'acs/acs5@2023'.",
                    field="products",
                    value=E.describe_value(text),
                )
            )
        dataset, vintage = text.split("@")
        if not vintage.isascii() or not vintage.isdigit() or len(vintage) > 4:
            raise E.QueryError(
                E.Issue(
                    code=E.QUERY_BAD_PRODUCT,
                    message="A product reference ends in a four-digit vintage, e.g. '@2023'.",
                    field="products",
                    value=E.describe_value(text),
                )
            )
        return cls(dataset=dataset, vintage=int(vintage))

    def to_json(self) -> dict:
        return {"dataset": self.dataset, "vintage": self.vintage}


@dataclass(frozen=True, slots=True, kw_only=True)
class LevelRef:
    """A geography level of a product: its name, its summary level (``None``
    where the metadata gives none) and the names of its parents, outermost
    first. All three fields together identify the level."""

    name: str
    sumlev: Optional[str] = None
    requires: tuple = ()

    def __post_init__(self) -> None:
        problems = E.Problems("levels")
        if not is_level_name(self.name):
            problems.add(
                E.QUERY_BAD_LEVEL,
                "A level name is 1 to 200 printable characters without surrounding spaces.",
                path=("name",),
                value=self.name,
            )
        if self.sumlev is not None and (
            not isinstance(self.sumlev, str) or not SUMLEV_RE.fullmatch(self.sumlev)
        ):
            problems.add(
                E.QUERY_BAD_LEVEL,
                "A summary level is 1 to 20 letters or digits, or None.",
                path=("sumlev",),
                value=self.sumlev,
            )
        requires = self.requires
        if isinstance(requires, list):
            requires = tuple(requires)
        if not isinstance(requires, tuple):
            problems.add(
                E.QUERY_BAD_LEVEL,
                "A level's parents are a sequence of level names.",
                path=("requires",),
                value=requires,
            )
        else:
            for i, parent in enumerate(requires):
                if not is_level_name(parent):
                    problems.add(
                        E.QUERY_BAD_LEVEL,
                        "A parent of a level must be a level name.",
                        path=("requires", i),
                        value=parent,
                    )
            if len(set(r for r in requires if isinstance(r, str))) != len(requires):
                problems.add(
                    E.QUERY_BAD_LEVEL,
                    "A level names each parent once.",
                    path=("requires",),
                    value=requires,
                )
            if isinstance(self.name, str) and self.name in requires:
                problems.add(
                    E.QUERY_BAD_LEVEL,
                    "A level cannot be its own parent.",
                    path=("requires",),
                    value=self.name,
                )
        problems.raise_if_any()
        object.__setattr__(self, "requires", requires)

    @property
    def hierarchy(self) -> tuple:
        """The parents, then the level itself."""
        return self.requires + (self.name,)

    def to_json(self) -> dict:
        return {"name": self.name, "sumlev": self.sumlev, "requires": list(self.requires)}

    def sort_key(self) -> tuple:
        return (self.name, self.sumlev or "", self.requires)


# --------------------------------------------------------------------------
# Identifiers
# --------------------------------------------------------------------------


def new_run_id() -> str:
    """A new run identifier, ``"r-"`` and 16 hexadecimal digits."""
    return "r-" + secrets.token_hex(8)


def intent_id(n: int) -> str:
    """The identifier of the ``n``-th intent of a plan (``i0007``)."""
    return f"i{_check_n(n):04d}"


def work_id(n: int) -> str:
    """The identifier of the ``n``-th work item of a plan (``w000123``)."""
    return f"w{_check_n(n):06d}"


def partition_id(n: int) -> str:
    """The identifier of the ``n``-th partition of a ledger (``p000004``)."""
    return f"p{_check_n(n):06d}"


def fragment_id(work: str) -> str:
    """The identifier of the fragment kept from the reply to work ``work``
    (``w000123`` gives ``f000123``)."""
    if not isinstance(work, str) or not WORK_ID_RE.fullmatch(work):
        raise ValueError(f"not a work id: {E.describe_value(work)}")
    return "f" + work[1:]


def child_partition_id(parent: str, k: int) -> str:
    """The identifier of the ``k``-th child of a split partition
    (``p000004.2``)."""
    if not isinstance(parent, str) or not PARTITION_ID_RE.fullmatch(parent):
        raise ValueError(f"not a partition id: {E.describe_value(parent)}")
    return f"{parent}.{_check_n(k)}"


def _check_n(n: Any) -> int:
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ValueError(f"an identifier number is a non-negative int, not {E.describe_value(n)}")
    return n
