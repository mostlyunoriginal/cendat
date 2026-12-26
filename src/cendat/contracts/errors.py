"""Issues, the closed list of issue codes, and the exception hierarchy.

An :class:`Issue` describes one problem: a code from the closed list below, a
sentence that is safe to show, and where the problem is (``field`` and
``path``). Every exception of the library derives from :class:`CendatError` and
carries at least one issue, so a front end can show every problem at once,
each beside the control it concerns.

The list of codes is closed: an ``Issue`` whose code is not in
:data:`ISSUE_CODES` cannot be constructed (``ValueError``), so no exception can
carry an undocumented code. Adding a code means adding a constant here.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

# --------------------------------------------------------------------------
# Issue codes
# --------------------------------------------------------------------------

# A value has the wrong shape.
QUERY_BAD_CODE = "query.bad_code"
QUERY_BAD_SCOPE = "query.bad_scope"
QUERY_BAD_NAME = "query.bad_name"
QUERY_BAD_PRODUCT = "query.bad_product"
QUERY_BAD_LEVEL = "query.bad_level"
QUERY_BAD_VALUE = "query.bad_value"
QUERY_BAD_PATTERN = "query.bad_pattern"
#: A search used up its time budget before every record was matched.
QUERY_PATTERN_TOO_SLOW = "query.pattern_too_slow"
QUERY_BAD_FILTER = "query.bad_filter"
QUERY_EMPTY_SCOPE = "query.empty_scope"
QUERY_NO_TARGETS = "query.no_targets"
QUERY_TOO_LARGE = "query.too_large"
#: The query holds the value of an API key the engine holds: it is refused
#: before anything is sent, and the issue never repeats the value.
QUERY_CONTAINS_KEY = "query.contains_key"

# A saved document cannot be accepted.
FILE_MALFORMED = "file.malformed"
FILE_UNKNOWN_FIELD = "file.unknown_field"
FILE_MISSING_FIELD = "file.missing_field"
FILE_NEWER_SCHEMA = "file.newer_schema"
FILE_NOT_FOUND = "file.not_found"
FILE_DAMAGED = "file.damaged"
FILE_EXISTS = "file.exists"
#: A file of a saved result cannot be opened *now*, and nothing says that
#: anything is wrong with it: the process has no more files to open. The message
#: says why and what helps; trying again may (the issue is ``retryable``).
FILE_UNAVAILABLE = "file.unavailable"
#: A query file whose bytes are not one JSON document at all: not UTF-8
#: text, not well-formed JSON, or nested too deeply to read.
FILE_NOT_JSON = "file.not_json"
#: A query file holding well-formed JSON that is not a query document: not
#: a JSON object, or an object with none of a query's members
#: (``targets``, ``scope``, ``options``).
FILE_NOT_A_QUERY = "file.not_a_query"

#: The codes a :class:`QueryFileError` from reading or writing a query file
#: (``load_query``, ``save_query``) carries, each one kind of refusal; see
#: :class:`QueryFileError`. Stable: a front end may tell the kinds apart by
#: these codes.
QUERY_FILE_CODES = (
    FILE_NOT_JSON,
    FILE_NOT_A_QUERY,
    FILE_NEWER_SCHEMA,
    FILE_UNKNOWN_FIELD,
    FILE_MISSING_FIELD,
    FILE_MALFORMED,
    QUERY_TOO_LARGE,
    FILE_NOT_FOUND,
    FILE_DAMAGED,
    FILE_EXISTS,
)

# The selection is incomplete or names something that does not exist.
SELECTION_NO_PRODUCTS = "selection.no_products"
#: A call that reads one product (such as listing codes) was given none
#: while several are selected: it needs to be told which.
SELECTION_PRODUCT_REQUIRED = "selection.product_required"
SELECTION_NO_LEVELS = "selection.no_levels"
SELECTION_NO_MEASURES = "selection.no_measures"
SELECTION_NO_SCOPE = "selection.no_scope"
SELECTION_NOT_EDITABLE = "selection.not_editable"
SELECTION_EDIT_FAILED = "selection.edit_failed"
SELECTION_PRODUCT_NOT_SELECTED = "selection.product_not_selected"
SELECTION_EMPTY = "selection.empty"
SELECTION_AMBIGUOUS_LEVEL = "selection.ambiguous_level"
SELECTION_MISSING_IN_PRODUCT = "selection.missing_in_product"
SELECTION_UNKNOWN_PRODUCT = "selection.unknown_product"
SELECTION_UNKNOWN_LEVEL = "selection.unknown_level"
SELECTION_UNKNOWN_VARIABLE = "selection.unknown_variable"
SELECTION_UNKNOWN_GROUP = "selection.unknown_group"
LISTING_REQUIRED = "listing.required"
OPTIONS_UNSUPPORTED = "options.unsupported"

# The scope does not fit the targets, or a part of it returned nothing.
SCOPE_LEVEL_UNRESTRICTED = "scope.level_unrestricted"
SCOPE_CLAUSE_APPLIES_TO_NOTHING = "scope.clause_applies_to_nothing"
SCOPE_KEY_NOT_IN_HIERARCHY = "scope.key_not_in_hierarchy"
SCOPE_CODE_RETURNED_NOTHING = "scope.code_returned_nothing"
SCOPE_PARENT_NOT_LISTABLE = "scope.parent_not_listable"
SCOPE_CODE_RECOVERED = "scope.code_recovered"

# Planning limits.
PLAN_TOO_LARGE = "plan.too_large"
PLAN_TOO_MANY_COLUMNS = "plan.too_many_columns"
PLAN_REQUEST_TOO_LONG = "plan.request_too_long"
#: A warning of a plan: a listing of places its resolving needed could not
#: be read, so the requests under it are not in the plan.
PLAN_LOOKUP_FAILED = "plan.lookup_failed"

# Geometry remarks a plan or a run can make.
GEOMETRY_UNSUPPORTED = "geometry.unsupported"
GEOMETRY_LIMIT_EXCEEDED = "geometry.limit_exceeded"
#: Every row got its boundary although the count announced more features
#: than arrived.
GEOMETRY_COUNT_MISMATCH = "geometry.count_mismatch"
#: The same identifier arrived with two different shapes: its rows have no
#: boundary.
GEOMETRY_CONFLICTING_FEATURE = "geometry.conflicting_feature"

# Everything else.
METADATA_UNAVAILABLE = "metadata.unavailable"
CREDENTIAL_MISSING = "credential.missing"
CREDENTIAL_INVALID = "credential.invalid"
RESULT_INCOMPLETE = "result.incomplete"
CONVERT_MISSING_PACKAGE = "convert.missing_package"
CONVERT_FAILED = "convert.failed"
CONVERT_TYPE_MISMATCH = "convert.type_mismatch"
#: A notice of a tabulation: a set it was asked to consider lacks a column
#: named, and is left out.
CONVERT_SET_LEFT_OUT = "convert.set_left_out"
#: A conversion that is declared and not available in this version: the
#: data frames with boundaries (``to_geopandas``).
CONVERT_NOT_AVAILABLE = "convert.not_available"
TYPE_FALLBACK_TEXT = "type.fallback_text"
#: A measure declared a whole number whose cells include decimal numbers
#: (and are all numbers) is read as decimal numbers.
TYPE_WIDENED = "type.widened"
RETRY_INCOMPATIBLE = "retry.incompatible"
RETRY_NOT_RETRYABLE = "retry.not_retryable"
RETRY_ROWS_OMITTED = "retry.rows_omitted"
RUN_BAD_STATE = "run.bad_state"
OPERATION_CANCELLED = "operation.cancelled"
TRANSPORT_POLICY = "transport.policy"
ENGINE_INTERNAL = "engine.internal"
ENGINE_TEMPORARY_STORAGE = "engine.temporary_storage"
#: A ``Notice`` event only: nothing can be sent, because requests that were
#: given up on (a cancelled run's, or past their deadline) hold every place
#: until they return.
ENGINE_SENDS_LINGERING = "engine.sends_lingering"
SETTINGS_OUT_OF_RANGE = "settings.out_of_range"

#: Kinds of recorded failure: what a ``FailureRecord`` or a failed attempt
#: names in ``kind``.
FAILURE_KINDS = frozenset(
    {
        "connection_error",
        "error_object",
        "exception",
        "geometry_unavailable",
        "geometry_unsupported",
        "http_error",
        "incomplete_geometry",
        "invalid_key",
        "malformed_reply",
        "redirect",
        "schema_mismatch",
        "server_error",
        "unexpected_status",
        "cancelled",
        "certificate_unverified",
        "chunk_join_failed",
        "code_unconfirmed",
        "credential_echo",
        "level_mismatch",
        "limit_exceeded",
        "listing_conflict",
        "lookup_failed",
        "not_attempted",
        "parent_not_listable",
        "reply_too_large",
    }
)


def failure_code(kind: str) -> str:
    """The issue code under which a failure of ``kind`` is reported.

    A partition left unresolved by a failure carries an ``Issue`` whose code is
    ``"failure." + kind``.
    """
    if kind not in FAILURE_KINDS:
        raise ValueError(f"unknown failure kind {kind!r}")
    return "failure." + kind


def _declared_codes() -> frozenset:
    names = {
        value
        for key, value in globals().items()
        if key.isupper()
        and isinstance(value, str)
        and "." in value
        and key.split("_", 1)[0]
        in {
            "QUERY",
            "FILE",
            "SELECTION",
            "LISTING",
            "OPTIONS",
            "SCOPE",
            "PLAN",
            "GEOMETRY",
            "METADATA",
            "CREDENTIAL",
            "RESULT",
            "CONVERT",
            "TYPE",
            "RETRY",
            "RUN",
            "OPERATION",
            "TRANSPORT",
            "SETTINGS",
            "ENGINE",
        }
    }
    names.update("failure." + kind for kind in FAILURE_KINDS)
    return frozenset(names)


#: Every issue code the library can raise or record. Closed: see the module
#: docstring.
ISSUE_CODES: frozenset = _declared_codes()

#: The issue codes a result's ``notices`` (and ``Notice`` events, and a
#: plan's ``warnings``) may carry: remarks that are not failures.
NOTICE_CODES = frozenset(
    {
        SCOPE_CODE_RETURNED_NOTHING,
        SCOPE_CODE_RECOVERED,
        SCOPE_PARENT_NOT_LISTABLE,
        GEOMETRY_UNSUPPORTED,
        GEOMETRY_LIMIT_EXCEEDED,
        GEOMETRY_COUNT_MISMATCH,
        GEOMETRY_CONFLICTING_FEATURE,
        TYPE_FALLBACK_TEXT,
        TYPE_WIDENED,
        RETRY_NOT_RETRYABLE,
        RETRY_ROWS_OMITTED,
        PLAN_TOO_LARGE,
        PLAN_REQUEST_TOO_LONG,
        PLAN_LOOKUP_FAILED,
        CONVERT_SET_LEFT_OUT,
        ENGINE_SENDS_LINGERING,
    }
)

#: The values ``Issue.field`` may take: the control a problem belongs to.
ISSUE_FIELDS = frozenset(
    {
        "years",
        "products",
        "levels",
        "groups",
        "variables",
        "within",
        "options",
        "key",
        "file",
        "settings",
        "where",
        "targets",
    }
)

#: The longest ``Issue.value``; longer values are shortened to this length.
VALUE_LIMIT = 80
#: The most characters of a rejected text value an error repeats
#: (:func:`shown_text`): an error, a log line or a bug report never holds
#: a longer text the caller typed or a file supplied.
TEXT_SHOWN = 24
#: The longest ``Issue.message``: an issue always fits in the 1 MB an issue
#: document may take.
MESSAGE_LIMIT = 10_000
#: The most parts an ``Issue.path`` has, and the longest text part.
PATH_LIMIT = 32
PATH_PART_LIMIT = 200
#: The most issues one error lists; the rest are counted in a last issue.
MAX_ISSUES = 100


# --------------------------------------------------------------------------
# Issue
# --------------------------------------------------------------------------

#: **Where an issue is.** One convention holds for every issue the library
#: raises or records:
#:
#: * ``field`` names the control the problem belongs to, one of
#:   :data:`ISSUE_FIELDS`, or is None when it belongs to none (an engine
#:   failure, a remark about a run). A saved document that cannot be read
#:   is ``"file"``.
#: * ``path`` locates the offending value inside the value the raising call
#:   was given, from that value's top: its first part is a field name (or
#:   mapping key) of that value, or an index when the value is a sequence.
#:   So a constructor of one value (``Clause``, ``Variables``, ``Options``,
#:   a settings value) gives paths inside that value (``("state", 1)``,
#:   ``("names", 2)``, ``("max_workers",)``); a call given a whole query,
#:   selection, saved document or ``within`` argument gives paths from its
#:   top (``("targets", 1)``, ``("within", 1, "county", 3)``); a call given
#:   several arguments gives paths that start with the argument's name
#:   (``("within", "state")``, ``("patterns", 0)``).
#: * a non-empty ``path`` always has a ``field``.
#:
#: :func:`issue_location_problems` checks the parts that can be checked on
#: an issue alone.


@dataclass(frozen=True, slots=True, kw_only=True)
class Issue:
    """One problem, with where it is and whether trying again can help.

    **An issue never holds a rejected text in full.** ``value`` is the
    offending value as :func:`describe_value` shows it; a text ``value``
    given in any other form, and every text part of ``path``, is shortened
    here the same way (:func:`shown_text`: at most the first
    :data:`TEXT_SHOWN` characters, an ellipsis and the length), so the rule
    holds whatever code builds the issue. Texts read back from a saved
    issue are kept as they were written. A ``message`` never quotes a
    rejected text in full: it names the problem, and ``value`` shows the
    text.

    ``value`` is shortened to :data:`VALUE_LIMIT` characters (the last one
    becomes an ellipsis), ``message`` to :data:`MESSAGE_LIMIT`, each text
    part of ``path`` to :data:`PATH_PART_LIMIT` and ``path`` to
    :data:`PATH_LIMIT` parts; a lone surrogate in any text is written as a
    backslash escape. So an issue is always small and can always be saved,
    and what is read back is what was written. ``path`` locates the problem
    inside ``field``, for example ``("within", 1, "county", 3)``.
    """

    code: str
    message: str
    field: Optional[str] = None
    path: tuple = ()
    product: Any = None
    level: Any = None
    value: Optional[str] = None
    retryable: bool = False
    status: Optional[int] = None

    def __post_init__(self) -> None:
        from .ids import LevelRef, ProductRef  # ids imports this module

        if self.code not in ISSUE_CODES:
            raise ValueError(f"unknown issue code {self.code!r}")
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("an issue needs a non-empty message")
        object.__setattr__(self, "message", _shorten(safe_text(self.message), MESSAGE_LIMIT))
        if self.field is not None and self.field not in ISSUE_FIELDS:
            raise ValueError(f"unknown issue field {self.field!r}")
        path = self.path
        if isinstance(path, list):
            path = tuple(path)
        if not isinstance(path, tuple) or not all(
            isinstance(p, str) or (isinstance(p, int) and not isinstance(p, bool))
            for p in path
        ):
            raise ValueError("an issue path is a tuple of strings and integers")
        path = tuple(_held(p, PATH_PART_LIMIT) if isinstance(p, str) else p for p in path)
        if len(path) > PATH_LIMIT:
            path = path[: PATH_LIMIT - 1] + ("\u2026",)
        object.__setattr__(self, "path", path)
        if self.product is not None and not isinstance(self.product, ProductRef):
            raise ValueError("Issue.product must be a ProductRef or None")
        if self.level is not None and not isinstance(self.level, LevelRef):
            raise ValueError("Issue.level must be a LevelRef or None")
        if self.value is not None:
            if not isinstance(self.value, str):
                raise ValueError("Issue.value must be text or None")
            object.__setattr__(self, "value", _held(self.value, VALUE_LIMIT))
        if not isinstance(self.retryable, bool):
            raise ValueError("Issue.retryable must be a bool")
        if self.status is not None and (
            not isinstance(self.status, int) or isinstance(self.status, bool)
        ):
            raise ValueError("Issue.status must be an int or None")

    def with_prefix(self, *prefix: Any) -> "Issue":
        """The same issue with ``prefix`` put in front of its path."""
        return dataclasses.replace(self, path=tuple(prefix) + self.path)

    def to_json(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "field": self.field,
            "path": list(self.path),
            "product": None if self.product is None else self.product.to_json(),
            "level": None if self.level is None else self.level.to_json(),
            "value": self.value,
            "retryable": self.retryable,
            "status": self.status,
        }

    @classmethod
    def from_json(cls, data: Any) -> "Issue":
        """Read an untrusted issue document: JSON text, bytes or a mapping."""
        from ._json import Reader, load_document
        from .query import read_issue

        document = load_document(data, limit_bytes=1_000_000, what="issue")
        reader = Reader()
        return reader.finish(read_issue(reader, document, ()))


def issue_location_problems(issue: "Issue", roots: Any = None) -> list:
    """What breaks the location convention above in ``issue``: a ``field``
    outside :data:`ISSUE_FIELDS`, a path with no field, or (when ``roots``
    is given: the field names, keys or indices the raising call's value
    has at its top) a path whose first part is not among them."""
    out = []
    if issue.field is not None and issue.field not in ISSUE_FIELDS:
        out.append(f"{issue.code}: field {issue.field!r} is not a control")
    if issue.path and issue.field is None:
        out.append(f"{issue.code}: a path {issue.path!r} without a field")
    if roots is not None and issue.path and issue.path[0] not in roots and issue.path[0] != "\u2026":
        out.append(f"{issue.code}: path {issue.path!r} does not start at the top of the value given")
    return out


class _Described(str):
    """Text already in the form an issue holds (made by
    :func:`describe_value`, by an issue, or read back from a saved issue):
    :class:`Issue` keeps it as it is instead of shortening it again. A
    plain ``str``; the mark is never written out."""

    __slots__ = ()

    def __reduce__(self):
        return (_Described, (str(self),))


def described(text: str) -> str:
    """``text`` marked as already described, so an :class:`Issue` keeps
    it as it is. For readers of saved issues, whose texts were shortened
    when they were made."""
    return text if isinstance(text, _Described) else _Described(text)


def _held(text: str, limit: int) -> str:
    """A text of an issue (its value, or a part of its path) as the issue
    holds it: text not yet described is shortened by :func:`shown_text`;
    then any lone surrogate is escaped and the text is cut to ``limit``."""
    if not isinstance(text, _Described):
        text = shown_text(text)
    return _Described(_shorten(safe_text(text), limit))


def shown_text(text: str) -> str:
    """How a rejected text value is shown in an error: as it is when it has
    at most :data:`TEXT_SHOWN` characters, else its first
    :data:`TEXT_SHOWN` characters in quotes, an ellipsis and its full
    length, for example ``'B01001_001EB01001_002EB0…' (40 characters)``."""
    if len(text) <= TEXT_SHOWN:
        return text
    return f"'{text[:TEXT_SHOWN]}\u2026' ({len(text):,} characters)"


def quoted(value: Any) -> str:
    """``value`` as an error message quotes it. A text of at most
    :data:`TEXT_SHOWN` characters is its ``repr``; a longer one is shown by
    :func:`shown_text`; any other value as :func:`describe_value` shows it.
    Every value a caller supplied goes into a message through this
    function, :func:`shown_text` or :func:`clipped`."""
    if isinstance(value, str):
        return safe_text(repr(value) if len(value) <= TEXT_SHOWN else shown_text(value))
    return str(describe_value(value))


def clipped(text: Any) -> str:
    """``text`` (made a ``str``) with every run of more than
    :data:`TEXT_SHOWN` characters without a space cut to its first
    :data:`TEXT_SHOWN` - 1 and an ellipsis. For text the library worded
    that may hold a value it was given (an exception's text, a clause or
    a product written out): a word is kept whole, a long value is not.
    Applying it twice changes nothing more."""
    try:
        text = text if isinstance(text, str) else str(text)
    except Exception:  # noqa: BLE001 - a value whose str fails is still described
        text = f"<{type(text).__name__}>"
    return safe_text(_LONG_RUN.sub(lambda m: m.group()[: TEXT_SHOWN - 1] + "\u2026", text))


_LONG_RUN = re.compile(r"\S{%d,}" % (TEXT_SHOWN + 1))


def _brief(value: Any, depth: int = 0) -> str:
    """``repr(value)`` with every text and bytes inside a list, tuple, set or
    mapping shortened as :func:`shown_text` shortens text."""
    if isinstance(value, str):
        return repr(value) if len(value) <= TEXT_SHOWN else shown_text(value)
    if isinstance(value, (bytes, bytearray)):
        if len(value) <= TEXT_SHOWN:
            return repr(value)
        return f"{repr(bytes(value[:TEXT_SHOWN]))[:-1]}\u2026' ({len(value):,} bytes)"
    if depth < 3 and type(value) in (list, tuple, set, frozenset, dict):
        if isinstance(value, dict):
            items = [f"{_brief(k, depth + 1)}: {_brief(v, depth + 1)}" for k, v in list(value.items())[:8]]
        else:
            items = [_brief(v, depth + 1) for v in list(value)[:8]]
        if len(value) > 8:
            items.append("\u2026")
        inner = ", ".join(items)
        if isinstance(value, list):
            return f"[{inner}]"
        if isinstance(value, tuple):
            return f"({inner}{',' if len(value) == 1 else ''})"
        if isinstance(value, dict):
            return "{" + inner + "}"
        return f"{type(value).__name__}({{{inner}}})" if value else f"{type(value).__name__}()"
    if depth and type(value) not in (int, float, bool, type(None)):
        return f"<{type(value).__name__}>"
    return repr(value)


def describe_value(value: Any) -> str:
    """A short text form of an offending value, for ``Issue.value``.

    **A rejected text value is never repeated in full.** Text longer than
    :data:`TEXT_SHOWN` characters is shown by :func:`shown_text` (its first
    characters, an ellipsis and its length); so is text or bytes inside a
    list, tuple, set or mapping, whose other members are shown by type.
    Other values (numbers, None, objects) are their ``repr``. The result
    has at most :data:`VALUE_LIMIT` characters. Text that cannot be written
    as UTF-8 (a lone surrogate) is shown escaped, so an issue can always be
    saved."""
    try:
        text = shown_text(value) if isinstance(value, str) else _brief(value)
    except Exception:  # a value whose repr fails is still described
        text = f"<{type(value).__name__}>"
    if len(text) > VALUE_LIMIT:
        text = text[: VALUE_LIMIT - 1] + "\u2026"
    return _Described(safe_text(text))


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def safe_text(text: str) -> str:
    """``text`` with any lone surrogate written as a backslash escape."""
    if is_utf8_text(text):
        return text
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def is_utf8_text(text: Any) -> bool:
    """Whether ``text`` is a ``str`` that can be written as UTF-8 (it holds
    no lone surrogate)."""
    if not isinstance(text, str):
        return False
    if text.isascii():
        return True
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class CendatError(Exception):
    """Base of the library's own errors. An argument of the wrong type can
    still raise ``TypeError``, and a malformed value given to a contract type
    ``ValueError``.

    ``issues`` holds at least one :class:`Issue`. ``str(error)`` is the first
    issue's message, followed by ``(and N more)`` when there are others.
    """

    issues: tuple

    def __init__(self, issues: Any) -> None:
        if isinstance(issues, Issue):
            issues = (issues,)
        else:
            issues = tuple(issues)
        if not issues or not all(isinstance(i, Issue) for i in issues):
            raise TypeError(f"{type(self).__name__} needs one or more Issue values")
        self.issues = issues
        super().__init__(issues)

    def __str__(self) -> str:
        first = self.issues[0].message
        more = len(self.issues) - 1
        return f"{first} (and {more} more)" if more else first

    def __reduce__(self):
        return (type(self), (self.issues,), dict(self.__dict__))

    @property
    def codes(self) -> tuple:
        """The issue codes, in order."""
        return tuple(i.code for i in self.issues)


class QueryError(CendatError):
    """A value has the wrong shape."""


class QueryFileError(QueryError):
    """A saved document cannot be accepted: unknown fields, a newer schema,
    over the limits, or not well-formed JSON.

    Each issue's ``code`` says which kind of refusal it is; :attr:`code` is
    the first issue's. For a query file (``load_query``, ``save_query``)
    the codes are those of :data:`QUERY_FILE_CODES`, stable from one
    version to the next:

    * ``file.not_json`` (:data:`FILE_NOT_JSON`): the bytes are not one JSON
      document (not UTF-8 text, not well-formed JSON, nested too deeply);
    * ``file.not_a_query`` (:data:`FILE_NOT_A_QUERY`): well-formed JSON
      that is not a query document (not an object, or an object with none
      of ``targets``, ``scope`` and ``options``);
    * ``file.newer_schema`` (:data:`FILE_NEWER_SCHEMA`): written by a newer
      version of cendat than this one reads;
    * ``file.unknown_field`` (:data:`FILE_UNKNOWN_FIELD`): a member this
      version does not know;
    * ``file.missing_field`` (:data:`FILE_MISSING_FIELD`): a member a query
      must have is missing;
    * ``file.malformed`` (:data:`FILE_MALFORMED`): a member has the wrong
      type or shape (also a repeated member name, or a number that is not
      finite);
    * ``query.too_large`` (:data:`QUERY_TOO_LARGE`): over a size limit;
    * ``file.not_found`` (:data:`FILE_NOT_FOUND`): no file at the path, the
      folder to write in does not exist, or the path cannot name a file;
    * ``file.damaged`` (:data:`FILE_DAMAGED`): the file cannot be read from
      disk or written to it (an error of the system, or not a plain file);
    * ``file.exists`` (:data:`FILE_EXISTS`): writing would overwrite a file
      and ``overwrite`` was not given, or the path holds something that is
      not a file.

    A query file that is a query document with a value the query refuses
    (a code that is not one, an empty scope) carries that value's own
    ``query.*`` code, as :meth:`~.query.Query.from_json` gives it.
    Elsewhere (archives, catalogs, records) the same ``file.*`` codes keep
    their meaning; a document that is not JSON is ``file.malformed`` there, and
    a saved result whose files cannot be opened for the moment is
    ``file.unavailable`` (:data:`FILE_UNAVAILABLE`), never ``file.damaged``."""

    @property
    def code(self) -> str:
        """The first issue's code."""
        return self.issues[0].code


class SelectionError(CendatError):
    """The selection is incomplete, or metadata says a name does not exist or is
    ambiguous, or an earlier edit failed."""


class ScopeError(CendatError):
    """The scope does not fit the targets."""


class MetadataUnavailableError(CendatError):
    """Metadata could not be read. ``partial`` holds what was read, if any."""

    def __init__(self, issues: Any, partial: Any = None) -> None:
        super().__init__(issues)
        self.partial = partial

    @property
    def retryable(self) -> bool:
        """Whether trying again can help."""
        return any(i.retryable for i in self.issues)


class CredentialError(CendatError):
    """A request needs a key and none is loaded, a key is malformed, or the
    service refused the key. When a run of ``get_data`` ended that way, the
    helper sets ``.result`` on it: the result of the run."""


class PlanLimitError(CendatError):
    """The plan would exceed a limit."""


class IncompleteResultError(CendatError):
    """Something requested is missing. ``result`` holds the result so far."""

    def __init__(self, issues: Any, result: Any = None) -> None:
        super().__init__(issues)
        self.result = result


class ConversionError(CendatError):
    """An optional package is missing, or a conversion cannot be done as asked."""


class OperationCancelled(CendatError):
    """A blocking call outside a run was cancelled through its token."""


class RunStateError(CendatError):
    """A run handle was asked for something its state cannot give."""


class TransportPolicyError(CendatError):
    """A programming error: a request outside the approved endpoints."""


# --------------------------------------------------------------------------
# Collecting problems
# --------------------------------------------------------------------------


_omitted_tail = "more problem(s) were found and not listed."


def omitted_count(issue: Issue) -> int:
    """For the last issue of an error that left some out, how many it left
    out; 0 for any other issue."""
    if issue.message.startswith("And ") and issue.message.endswith(_omitted_tail) and issue.value and issue.value.isdigit():
        return int(issue.value)
    return 0


class Problems:
    """Collects issues while a value is checked, then raises them all at once.

    Not a contract value: a short-lived helper used inside constructors.

    Keeps the first :data:`MAX_ISSUES` issues and counts the rest; the
    issues it raises end with one more issue that says how many were left
    out (with the code of the first one left out).
    """

    __slots__ = ("_issues", "field", "_omitted", "_omitted_code")

    def __init__(self, field: Optional[str] = None) -> None:
        self._issues: list = []
        self.field = field
        self._omitted = 0
        self._omitted_code: Optional[str] = None

    def add(self, code: str, message: str, *, path: tuple = (), value: Any = None, **kw: Any) -> None:
        if len(self._issues) >= MAX_ISSUES:
            self._omit(code)
            return
        kw.setdefault("field", self.field)
        self._issues.append(
            Issue(
                code=code,
                message=message,
                path=tuple(path),
                value=None if value is None else describe_value(value),
                **kw,
            )
        )

    def _omit(self, code: str) -> None:
        if self._omitted_code is None:
            self._omitted_code = code
        self._omitted += 1

    def extend(self, issues: Iterable[Issue], prefix: tuple = ()) -> None:
        for issue in issues:
            count = omitted_count(issue)
            if count:  # an inner collection's count of what it left out
                if self._omitted_code is None:
                    self._omitted_code = issue.code
                self._omitted += count
                continue
            if len(self._issues) >= MAX_ISSUES:
                self._omit(issue.code)
                continue
            self._issues.append(issue.with_prefix(*prefix) if prefix else issue)

    @property
    def omitted(self) -> int:
        """How many issues were counted but not kept."""
        return self._omitted

    @property
    def issues(self) -> tuple:
        if not self._omitted:
            return tuple(self._issues)
        last = Issue(
            code=self._omitted_code or QUERY_BAD_VALUE,
            message=f"And {self._omitted:,} {_omitted_tail}",
            field=self.field,
            value=str(self._omitted),
        )
        return tuple(self._issues) + (last,)

    def __bool__(self) -> bool:
        return bool(self._issues) or bool(self._omitted)

    def __len__(self) -> int:
        return len(self._issues) + self._omitted

    def raise_if_any(self, error: type = QueryError) -> None:
        if self:
            raise error(self.issues)
