import time
import os
import re
import json
import threading
import requests
import itertools
import builtins
import contextlib
import copy
import functools
import traceback
import weakref
from collections import defaultdict
from typing import List, Union, Tuple, Dict, Optional, Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib3.util import parse_url
from .CenDatResponse import CenDatResponse, _write_line
from importlib.util import find_spec

# --- Key hygiene ---------------------------------------------------------------
#
# The API key is attached in exactly one place, CenDatHelper._request_with_retry,
# and only for HTTPS requests to api.census.gov on the default port. Redirects
# are never followed. Everything this module (CenDatHelper.py) prints goes
# through the `print` defined below, which removes any loaded key and any `key=`
# URL parameter, and every exception that leaves the sending path is scrubbed the
# same way. What CenDatResponse prints does not pass through it and is not cleaned.

_KEY_ORIGIN_HOST = "api.census.gov"
_REDACTED = "[REDACTED]"
_KEY_PARAM_IN_TEXT = re.compile(r"([?&;]key=)[^&#\s'\"<>]*", re.IGNORECASE)
# Every key ever loaded in this process; read without a lock, so it is copied
# to a tuple before use.
_loaded_keys = set()
# A loaded key shorter than this is not redacted as literal text (the `key=`
# pattern still applies), so that loading a short string such as "state"
# cannot blank ordinary words out of every message. Real keys are 40 characters.
_MIN_REDACTED_KEY_LENGTH = 8
_key_pattern_cache = {}


def _remember_key(key: Optional[str]) -> None:
    if key:
        _loaded_keys.add(str(key))


def _key_char_pattern(char: str) -> str:
    """A regex for one character of a key, in either letter case: the
    character itself or its percent-encoding (a space also as '+')."""
    options = [re.escape(char)]
    for form in dict.fromkeys((char, char.lower(), char.upper())):
        options.append("".join(f"%{b:02X}" for b in form.encode("utf-8")))
    if char == " ":
        options.append(r"\+")
    return "(?:" + "|".join(options) + ")"


def _key_pattern(keys: frozenset):
    """One regex matching every loaded key in any letter case, with each of
    its characters either as itself or percent-encoded (%XX, either hex case),
    so a partly encoded echo is caught as well as a plain or fully encoded one."""
    pattern = _key_pattern_cache.get(keys)
    if pattern is None:
        alternatives = [
            "".join(_key_char_pattern(c) for c in key)
            for key in sorted(keys, key=len, reverse=True)
        ]
        pattern = re.compile("|".join(alternatives), re.IGNORECASE) if alternatives else None
        _key_pattern_cache.clear()
        _key_pattern_cache[keys] = pattern
    return pattern


def _redact(text) -> str:
    """Return `text` as a string with any loaded key and `key=` value removed."""
    text = str(text)
    keys = frozenset(k for k in tuple(_loaded_keys) if len(k) >= _MIN_REDACTED_KEY_LENGTH)
    if keys:
        pattern = _key_pattern(keys)
        if pattern is not None:
            text = pattern.sub(_REDACTED, text)
    return _KEY_PARAM_IN_TEXT.sub(r"\1" + _REDACTED, text)


def _carries_key(text: str) -> bool:
    """True if `text` holds a loaded key (in any form `_redact` removes) or a
    `key=` URL parameter whose value is not already redacted."""
    keys = frozenset(k for k in tuple(_loaded_keys) if len(k) >= _MIN_REDACTED_KEY_LENGTH)
    if keys:
        pattern = _key_pattern(keys)
        if pattern is not None and pattern.search(text):
            return True
    return any(
        not text[m.end(1):].startswith(_REDACTED) and m.end() > m.end(1)
        for m in _KEY_PARAM_IN_TEXT.finditer(text)
    )


def _redact_deep(value):
    """`value` as plain data with every string inside it redacted, at any
    depth: dict keys and values, and the items of lists, tuples, sets and
    frozensets (all stored as lists; a set's items in a stable order).
    None and exact `bool`, `int` and `float` values are returned as they
    are. A dict key that is not a string is stored as its redacted `repr`,
    and so is any other object, a subclass of a number (such as an IntEnum)
    included, so a record never holds anything but plain data."""
    if value is None or type(value) in (bool, int, float):
        return value
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, dict):
        return {
            _redact(k) if isinstance(k, str) else _redact(repr(k)): _redact_deep(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_deep(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return [_redact_deep(v) for v in sorted(value, key=repr)]
    return _redact(repr(value))


# What defines a geography level of a product: real metadata can give two
# different levels the same summary-level code (geoLevelDisplay).
_GEO_IDENTITY = ("url", "sumlev", "desc", "requires", "wildcard", "optionalWithWCFor")


def _unique(items, *fields) -> List:
    """`items` with each item kept once, the first occurrence, in order. Two
    dicts are the same item when they agree on `fields` (such as the product
    URL and the summary level); anything else is compared by identity."""
    seen = set()
    kept = []
    for item in items:
        if isinstance(item, dict):
            key = ("dict",) + tuple(item.get(f) for f in fields)
            try:
                hash(key)
            except TypeError:
                key = ("text",) + tuple(_sort_text(item.get(f)) for f in fields)
        else:
            key = ("other", id(item))
        if key not in seen:
            seen.add(key)
            kept.append(item)
    return kept


def _sort_text(value) -> str:
    """`value` as text to sort by: its JSON with keys sorted, or, where that
    fails (keys of mixed types), its repr. Never raises."""
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(value)


# Geography codes that came from the network (discovery replies) or that go
# into a TIGERweb `where` clause must look like codes: an ASCII letter or digit,
# then up to 19 more letters, digits, hyphens, underscores, periods or spaces.
# The check keeps reply values out of a quoted `where` clause (no quote,
# backslash or control character can pass) and stops a key being echoed
# onward; it does not police real codes.
_GEO_CODE = re.compile(r"[0-9A-Za-z][0-9A-Za-z\-_. ]{0,19}")
_GEO_CODE_TEXT = "a letter or digit, then up to 19 letters, digits, '-', '_', '.' or spaces"


def _is_geo_code(value) -> bool:
    """True if `value` is a plausible geography code and is not a loaded key.

    Only keys long enough to be redacted count (see _MIN_REDACTED_KEY_LENGTH),
    so a short string loaded as a key, such as "10", does not make the
    geography code "10" invalid."""
    if not isinstance(value, str) or not _GEO_CODE.fullmatch(value):
        return False
    lowered = value.lower()
    return not any(
        lowered == str(k).lower()
        for k in tuple(_loaded_keys)
        if len(str(k)) >= _MIN_REDACTED_KEY_LENGTH
    )


def print(*args, **kwargs):  # noqa: A001 - deliberately shadows the builtin
    """The module's print: the builtin's, but redacted, and never raising for
    an encoding reason (see CenDatResponse._write_line): redact first, then
    write."""
    _write_line(*(_redact(arg) for arg in args), **kwargs)


def _printable_params(params: Optional[Dict]) -> Dict:
    """Params for display: the `key` entry is left out entirely."""
    return {k: v for k, v in (params or {}).items() if k != "key"}


def _is_key_origin(url: str) -> bool:
    """True only for https://api.census.gov (default port, no userinfo)."""
    try:
        parts = urlsplit(url)
        host = parse_url(url).host
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.netloc.lower() in (_KEY_ORIGIN_HOST, _KEY_ORIGIN_HOST + ":443")
        and (host or "").lower() == _KEY_ORIGIN_HOST
    )


def _census_product_url(access_url) -> Optional[str]:
    """The https form of a catalog access URL under api.census.gov/data/, or None."""
    if not isinstance(access_url, str):
        return None
    try:
        parts = urlsplit(access_url.strip())
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in ("http", "https")
        or parts.hostname != _KEY_ORIGIN_HOST
        or parts.username is not None
        or port is not None
        or not parts.path.startswith("/data/")
        or len(parts.path) <= len("/data/")
    ):
        return None
    return urlunsplit(("https", _KEY_ORIGIN_HOST, parts.path, "", ""))


def _scrub_url_holder(holder) -> None:
    """Redact the `url` of a requests Response or PreparedRequest in place."""
    if isinstance(holder, (requests.Response, requests.PreparedRequest)):
        if isinstance(holder.url, str):
            holder.url = _redact(holder.url)
    if isinstance(holder, requests.Response):
        _scrub_url_holder(holder.request)
        for earlier in holder.history or []:
            _scrub_url_holder(earlier)


def _exception_text(exc: BaseException, seen=None) -> str:
    """Everything `exc` could show: its repr, args, str and formatted traceback,
    and the same for every exception chained to it (`__cause__`, `__context__`,
    even when suppressed by `raise ... from None`, and exceptions in `args`).
    May raise if a repr or str raises."""
    seen = seen if seen is not None else set()
    if exc is None or id(exc) in seen:
        return ""
    seen.add(id(exc))
    parts = [repr(exc), repr(exc.args), str(exc), ""]
    parts.extend(traceback.format_exception(type(exc), exc, exc.__traceback__))
    for arg in exc.args:
        if isinstance(arg, BaseException):
            parts.append(_exception_text(arg, seen))
    parts.append(_exception_text(exc.__cause__, seen))
    parts.append(_exception_text(exc.__context__, seen))
    return "\n".join(parts)


def _scrub_exception(exc: BaseException) -> BaseException:
    """Return `exc`, or a copy of it with the key removed if it carries one.

    The copy has the same type where possible and no chained exceptions, so
    neither a formatted traceback nor `__context__` / `__cause__` can reveal
    the original. If the original's repr or str raises, or no clean copy can
    be built, a generic `requests.exceptions.RequestException` is returned.
    """
    request = getattr(exc, "request", None)
    response = getattr(exc, "response", None)
    _scrub_url_holder(request)
    _scrub_url_holder(response)
    try:
        if not _carries_key(_exception_text(exc)):
            return exc
        message = _redact(str(exc))
    except Exception:
        return requests.exceptions.RequestException(
            "request failed (the error could not be described safely)"
        )
    try:
        if isinstance(exc, requests.exceptions.RequestException):
            clean = type(exc)(message, request=request, response=response)
        else:
            clean = type(exc)(message)
        clean.__cause__ = None
        clean.__context__ = None
        clean.__suppress_context__ = True
        if _carries_key(_exception_text(clean)):
            raise ValueError("copy still carries the key")
    except Exception:
        clean = requests.exceptions.RequestException(
            message, request=request, response=response
        )
    return clean


# --- Failure visibility ----------------------------------------------------------
#
# Every request get_data() makes must end as data, an API-confirmed empty
# result (HTTP 204, or a header-only reply), or a failure record on
# CenDatHelper.failures / CenDatResponse.failures. The fetch helpers keep their
# (result, status) return values; the detail of a failure (kind, reason) travels
# beside them in a thread-local slot that the caller reads in the same thread
# right after the call (see _call_with_outcome).

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_KEY_SIGNUP_URL = "https://api.census.gov/data/key_signup.html"
_KEY_ERROR_LABELS = {
    "missing_key": "missing API key: the Census API refuses data queries without one",
    "invalid_key": "invalid API key: the Census API did not accept the loaded key",
}
_KEY_ADVICE = (
    "ℹ️ Load a valid key with `load_key()` or `CenDatHelper(key=...)`; "
    f"request one at {_KEY_SIGNUP_URL}"
)
# "planning" covers what never became a request: a refused query, a `within`
# clause that was rejected, geometry that was requested but not planned.
_STAGE_ORDER = {"planning": 0, "discovery": 1, "data": 2, "geometry": 3}
_REPORT_MAX_REASONS = 8
_REPORT_MAX_SCOPES = 3
_MESSAGE_LIMIT = 300

# Geography level names the geometry path maps to TIGERweb fields.
_GEOMETRY_FIELDS = {
    "region": "REGION",
    "division": "DIVISION",
    "state": "STATE",
    "county": "COUNTY",
    "county subdivision": "COUSUB",
    "tract": "TRACT",
    "block group": "BLKGRP",
    "place": "PLACE",
}

_outcome = threading.local()
_failures_lock = threading.Lock()


def _set_outcome(failure: Optional[Dict]) -> None:
    _outcome.failure = failure


def _call_with_outcome(fn, *args, **kwargs):
    """Call a fetch helper; return (its result, the failure detail it left)."""
    result, failure, _ = _call_counted(fn, *args, **kwargs)
    return result, failure


def _call_counted(fn, *args, **kwargs):
    """Like _call_with_outcome, plus the number of HTTP requests the call
    actually sent (every attempt, including connection-level retries inside
    _request_with_retry)."""
    _outcome.failure = None
    _outcome.sent = 0
    result = fn(*args, **kwargs)
    failure = getattr(_outcome, "failure", None)
    _outcome.failure = None
    return result, failure, getattr(_outcome, "sent", 0)


def _quiet() -> bool:
    return getattr(_outcome, "quiet", False)


def _short_text(text, limit: int = _MESSAGE_LIMIT) -> str:
    """One line of redacted text, at most `limit` characters."""
    if not isinstance(text, str):
        return ""
    text = _redact(" ".join(text.split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _tigerweb_error(payload) -> Optional[str]:
    """The reason carried by a TIGERweb error object, or None if it is not one."""
    if not isinstance(payload, dict) or "error" not in payload:
        return None
    error = payload["error"]
    if not isinstance(error, dict):
        return f"TIGERweb returned an error: {_short_text(str(error))}"
    parts = [str(error.get("message") or "no message")]
    details = error.get("details")
    if isinstance(details, list):
        parts.extend(str(d) for d in details if d)
    code = error.get("code")
    prefix = f"TIGERweb returned an error (code {code})" if code else "TIGERweb returned an error"
    return f"{prefix}: {_short_text(' '.join(parts))}"


def _is_count(value) -> bool:
    """True for a non-negative int (bool excluded)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _not_a_table_reason(payload) -> str:
    """Why a JSON reply that is not a list is unusable, with the API's own
    message when an object carries one."""
    if isinstance(payload, dict):
        for field in ("error", "message", "errorMessage"):
            message = payload.get(field)
            if isinstance(message, (str, int, float)) and str(message).strip():
                return f"reply was an error object, not a table: {_short_text(str(message))}"
            if isinstance(message, dict) and message.get("message"):
                return (
                    "reply was an error object, not a table: "
                    f"{_short_text(str(message['message']))}"
                )
        return "reply was a JSON object, not a table"
    if payload is None:
        return "reply was JSON null, not a table"
    return f"reply was a JSON {type(payload).__name__}, not a table"


def _table_problem(payload, required=()) -> Optional[str]:
    """None if `payload` is a usable Census table, else why it is not.

    A usable table is a JSON list whose first element is a non-empty list of
    strings (the header) and whose other elements are lists as long as the
    header. Every name in `required` must be in the header (compared without
    regard to letter case). A header-only table is usable (and empty).
    """
    if not isinstance(payload, list):
        return _not_a_table_reason(payload)
    if not payload:
        return "reply was an empty list, not a table"
    header = payload[0]
    if (
        not isinstance(header, list)
        or not header
        or not all(isinstance(name, str) for name in header)
    ):
        return "reply had no header row of column names"
    width = len(header)
    for n, row in enumerate(payload[1:], start=1):
        if not isinstance(row, list) or len(row) != width:
            got = f"{len(row)} values" if isinstance(row, list) else "not a list"
            return f"row {n} of the reply does not match its {width}-column header ({got})"
    if required:
        present = {name.lower() for name in header}
        missing = [name for name in required if name.lower() not in present]
        if missing:
            shown = ", ".join(_short_text(m, 40) for m in missing[:5])
            more = f" and {len(missing) - 5} more" if len(missing) > 5 else ""
            return f"reply lacks requested column(s) {shown}{more}"
    return None


def _sent_note(sent: int) -> str:
    """'; sent N times' for a request sent more than once (retried, then
    failed for a reason that is not retried), else ''."""
    return f"; sent {sent} times" if isinstance(sent, int) and sent > 1 else ""


def _is_coverage_summary(record: Dict) -> bool:
    """True for the per-parameter-set geometry coverage summary (an
    'incomplete_geometry' record that belongs to no single request)."""
    return (
        record.get("stage") == "geometry"
        and record.get("kind") == "incomplete_geometry"
        and record.get("url") is None
    )


def _row_key(row):
    """A hashable stand-in for a data row, to spot exact duplicates."""
    key = tuple(row)
    try:
        hash(key)
    except TypeError:
        key = json.dumps(row, sort_keys=True, default=str)
    return key


def _code_problem(value) -> Optional[str]:
    """Why a `within` code is unusable, or None.

    A code is a non-empty string, or a non-empty list or tuple of non-empty
    strings. 'empty' is returned for None, a blank string, an empty list or
    tuple, or one holding a blank string or None; 'not_text' for anything else
    (a number, a bool, a dict, a nested list). Nothing false-valued may become
    a wildcard, and nothing may reach the planner as a non-string.
    """
    if value is None:
        return "empty"
    if isinstance(value, str):
        return None if value.strip() else "empty"
    if isinstance(value, (list, tuple)):
        if not value:
            return "empty"
        problems = [_code_problem(v) if isinstance(v, str) or v is None else "not_text"
                    for v in value]
        if "not_text" in problems:
            return "not_text"
        return "empty" if "empty" in problems else None
    return "not_text"


def _split_geo_clause(text) -> List[Tuple[str, List[str]]]:
    """[(level, [codes])] from a `for` value ('county:001,003') or an `in`
    value ('state:10 county:003'); parts that cannot be read are left out."""
    if not isinstance(text, str):
        return []
    return [
        (m.group(1).strip(), m.group(2).split(","))
        for m in re.finditer(r"\s*([^:]+?):(\S+)", text)
    ]


def _same_code(a, b: str) -> bool:
    """True if reply value `a` is requested code `b` (letter case and
    leading zeros aside: '08' and '8' name the same code)."""
    if not isinstance(a, str):
        return False
    a, b = a.strip().lower(), b.strip().lower()
    return a == b or (a.lstrip("0") or "0") == (b.lstrip("0") or "0")


def _geography_problem(params: Optional[Dict], header: List[str], body) -> Optional[str]:
    """None if a data reply covers the geography it was asked for, else why not.

    The header must have the level asked `for`. Where the request named
    concrete codes (anything but '*') for that level or for a level in `in`,
    every row's value in that level's column must be one of them. An `in`
    level whose column the reply lacks is not checked (only `for` is
    required)."""
    params = params or {}
    targets = _split_geo_clause(params.get("for"))
    if not targets:
        return None
    level = targets[0][0]
    positions = {}
    for i, name in enumerate(header):
        positions.setdefault(name.lower(), []).append(i)
    if level.lower() not in positions:
        return f"reply lacks the geography column '{_short_text(level, 60)}' it was asked for"
    checks = []
    for name, codes in targets + _split_geo_clause(params.get("in")):
        if "*" in codes or name.lower() not in positions:
            continue
        exact = {c.strip().lower() for c in codes}
        for index in positions[name.lower()]:
            checks.append((name, index, exact, codes))
    for name, index, exact, codes in checks:
        for row in body:
            value = row[index]
            if isinstance(value, str) and value.lower() in exact:
                continue
            if not any(_same_code(value, c) for c in codes):
                return (
                    f"reply has a '{_short_text(name, 60)}' value that was not asked for "
                    f"(asked for {_short_text(','.join(codes), 60)}); rows not used"
                )
    return None


def _realign_order(header: List[str], schema: List[str]) -> Optional[List[int]]:
    """Positions in `header` of each `schema` column, matching repeated names
    by occurrence (the first NAME to the first NAME, and so on), or None if
    the two do not hold the same columns."""
    if len(header) != len(schema):
        return None
    positions = {}
    for i, name in enumerate(header):
        positions.setdefault(name, []).append(i)
    order = []
    for name in schema:
        slots = positions.get(name)
        if not slots:
            return None
        order.append(slots.pop(0))
    return order


# --- Selection state ---------------------------------------------------------------
#
# Each setter owns one selection and one filtered listing (what the user's
# last `list_*` call found, used by an argument-less setter call). Only the
# user's own `list_*` calls make a listing: an explicit setter, and every
# other internal `list_*` call, leaves the listings as they were.
#
# A listing of products can always be used. A listing of geographies, groups
# or variables remembers the set of products it was made under and is used
# only while the same set (by product URL, in any order) is selected. A
# variables listing made under the groups selected now is always used; once
# the selected groups change, it is used only if no group is selected or the
# group of each of its variables has the name of a selected group (as
# list_variables filters). Otherwise an argument-less setter refuses, so a
# listing can never be used stale.
#
# A setter that fails clears its own selection and the selections downstream
# of it, so nothing earlier can be used in its place. It leaves its listing:
# what the user listed stays usable under the rules above. A `list_*` call
# that fails or raises empties its listing.

_SETTER_STATE = {
    "set_products": ("products", "_filtered_products_cache"),
    "set_geos": ("geos", "_filtered_geos_cache"),
    "set_groups": ("groups", "_filtered_groups_cache"),
    "set_variables": ("variables", "_filtered_variables_cache"),
}
_DOWNSTREAM = {
    "set_products": ("set_geos", "set_groups", "set_variables"),
    "set_geos": (),
    "set_groups": ("set_variables",),
    "set_variables": (),
}
# Metadata endpoint -> (field holding its contents, the type that field must have)
_METADATA_FIELDS = {
    "geography": ("fips", list),
    "groups": ("groups", list),
    "variables": ("variables", dict),
}


def _guarded_listing(cache: str):
    """Leave listing `cache` empty if the `list_*` method raises (for example
    in a user-supplied `logic` callable), then let the exception propagate."""

    def decorate(method):
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            try:
                return method(self, *args, **kwargs)
            except BaseException:
                setattr(self, cache, [])
                raise

        return wrapper

    return decorate


def _guarded_setter(name: str):
    """Mark setter `name` as failed if it raises, exactly as if it had
    returned an error, then let the exception propagate."""

    def decorate(method):
        @functools.wraps(method)
        def wrapper(self, *args, **kwargs):
            try:
                return method(self, *args, **kwargs)
            except BaseException:
                self._setter_failed(name)
                raise

        return wrapper

    return decorate


# One get_data() at a time per helper. The locks are kept here rather than on
# the helper, so a helper can still be deep-copied and pickled (a copy gets a
# lock of its own). They are keyed by object identity, never by equality or
# hash: every helper has its own lock, whatever its class defines. Each entry
# holds a weak reference to its helper, whose callback removes the entry when
# the helper is collected; a lookup also checks that the entry's helper is
# this one, so a later object that reuses the id gets a new lock.
_retrieval_locks = {}  # id(helper) -> (weakref.ref(helper), lock)
# Reentrant: the weak-reference callback may run in a thread that holds it.
_retrieval_locks_guard = threading.RLock()


def _forget_retrieval_lock(key: int, ref) -> None:
    """Remove the entry `key` if it still belongs to the collected helper `ref`."""
    with _retrieval_locks_guard:
        entry = _retrieval_locks.get(key)
        if entry is not None and entry[0] is ref:
            del _retrieval_locks[key]


def _retrieval_lock(helper) -> threading.Lock:
    key = id(helper)
    with _retrieval_locks_guard:
        entry = _retrieval_locks.get(key)
        if entry is not None and entry[0]() is helper:
            return entry[1]
        lock = threading.Lock()
        ref = weakref.ref(helper, functools.partial(_forget_retrieval_lock, key))
        _retrieval_locks[key] = (ref, lock)
        return lock


def _active_runs() -> frozenset:
    """The retrieval locks of the get_data() runs this thread belongs to: runs
    it started, or, in a worker thread, the runs of the thread that submitted
    its task (see _carry_run)."""
    return getattr(_outcome, "runs", frozenset())


class _RunHold:
    """Hold a helper's retrieval lock for one get_data() call and mark the
    calling thread as part of that run (see _active_runs), as one step.

    With `wait`, the lock is waited for; without, it is taken only if free.
    `__enter__` returns whether it was taken. On exit, for whatever reason,
    the thread's marker is restored and the lock released. Both happen here,
    in one place, so no line of get_data() lies between taking the lock and
    being certain to give it back.
    """

    def __init__(self, lock, saved: frozenset, wait: bool):
        self.lock = lock
        self.saved = saved
        self.wait = wait
        self.held = False

    def __enter__(self) -> bool:
        try:
            self.held = self.lock.acquire(self.wait)
            if self.held:
                _outcome.runs = self.saved | {self.lock}
            return self.held
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *exc_info) -> None:
        if self.held:
            self.held = False
            try:
                _outcome.runs = self.saved
            finally:
                self.lock.release()


def _carry_run(fn):
    """`fn`, to be run in a worker thread as part of the current thread's
    get_data() runs, so that a get_data() it makes on the same helper is
    refused instead of waiting for a lock its own run holds."""
    runs = _active_runs()
    if not runs:
        return fn

    def carried(*args, **kwargs):
        saved = _active_runs()
        _outcome.runs = runs
        try:
            return fn(*args, **kwargs)
        finally:
            _outcome.runs = saved

    return carried


def _response(data: List[Dict], failures: List[Dict]) -> CenDatResponse:
    """A CenDatResponse for `data`, carrying the run's `failures`."""
    response = CenDatResponse(data)
    response.failures = failures
    return response


def _get_items(params: Optional[Dict]) -> List[str]:
    get = (params or {}).get("get")
    if not isinstance(get, str):
        return []
    return [name.strip() for name in get.split(",") if name.strip()]


def _requested_names(params: Optional[Dict]) -> Tuple[str, ...]:
    """The names a data call asks for in `get`, other than group(...) items:
    every one must be a column of the reply."""
    return tuple(n for n in _get_items(params) if not n.lower().startswith("group("))


def _requested_groups(params: Optional[Dict]) -> Tuple[str, ...]:
    """The group names of a data call's group(...) items."""
    groups = []
    for item in _get_items(params):
        match = re.fullmatch(r"group\((.*)\)", item, re.IGNORECASE)
        if match and match.group(1).strip():
            groups.append(match.group(1).strip())
    return tuple(groups)


def _group_problem(
    params: Optional[Dict], header: List[str], param: Optional[Dict] = None
) -> Optional[str]:
    """None unless a group(...) call's reply holds nothing of the group.

    Membership is decided from the parameter set `param`: a header column
    that is one of its `names` (the group's variables from metadata) or one
    of the names in its `attributes` belongs to the group; failing those, a
    column containing the group's name does (as the conversion code
    decides). Group variables need not contain the group's name (County
    Business Patterns, the Economic Census). Without a parameter set the
    check is skipped: it only catches a reply for something else entirely.
    """
    groups = _requested_groups(params)
    if not groups or not isinstance(param, dict):
        return None
    members = set()
    for name in param.get("names") or []:
        if isinstance(name, str):
            members.add(name)
    for attributes in param.get("attributes") or []:
        if isinstance(attributes, str) and attributes != "N/A":
            members.update(a.strip() for a in attributes.split(",") if a.strip())
    if any(column in members for column in header):
        return None
    for group in groups:
        if any(group in column for column in header):
            return None
    shown = _short_text(", ".join(groups), 40)
    return f"reply has no column of the requested group '{shown}'"


class CenDatHelper:
    """
    A helper for exploring and retrieving data from the US Census Bureau API.

    This class provides a chainable, stateful interface to list, select, and
    combine datasets, geographies, and variables to build and execute API calls.

    Attributes:
        years (List[int]): The primary year or years of interest for data queries.
        products (List[Dict]): The currently selected data product details.
        geos (List[Dict]): The currently selected geographies.
        groups (List[Dict]): The currently selected variable groups.
        variables (List[Dict]): The currently selected variables.
        params (List[Dict]): The combined geo/variable parameters for API calls.
        n_calls (int): The number of API calls that will be made by get_data().
    """

    def __init__(
        self, years: Optional[Union[int, List[int]]] = None, key: Optional[str] = None
    ):
        """
        Initializes the CenDatHelper object.

        Args:
            years (Union[int, List[int]], optional): The year or years of
                interest. If provided, they are set upon initialization.
                Defaults to None.
            key (str, optional): A Census Bureau API key to load upon
                initialization. Defaults to None.
        """
        self.years: Optional[List[int]] = None
        self.products: List[Dict] = []
        self.geos: List[Dict] = []
        self.groups: List[Dict] = []
        self.variables: List[Dict] = []
        self.params: List[Dict] = []
        self.__key: Optional[str] = None
        self._products_cache: Optional[List[Dict[str, str]]] = None
        self._filtered_products_cache: Optional[List[Dict]] = None
        self._filtered_geos_cache: Optional[List[Dict]] = None
        self._filtered_groups_cache: Optional[List[Dict]] = None
        self._filtered_variables_cache: Optional[List[Dict]] = None
        self.n_calls: Optional[int] = None
        self.call_type: Optional[str] = None
        # Failures recorded by the last get_data() run (see CenDatResponse.failures).
        self.failures: List[Dict] = []
        # Setters whose last call failed. While any is listed, get_data()
        # refuses to run, so an earlier selection is never used by mistake.
        self._failed_setters: List[str] = []
        # Names given to set_geos / set_groups / set_variables that matched
        # nothing, by setter; reported by the next get_data() until that
        # setter succeeds with none, or an upstream setter resets it.
        self._unknown_names: Dict[str, List] = {}
        # Metadata of a selected product that could not be used, keyed by
        # (product URL, endpoint), from the most recent fetch of that
        # endpoint. Only detail: whether a run is complete is decided by
        # coverage (every selected product must contribute a parameter set).
        self._metadata_problems: Dict[Tuple[str, str], Dict] = {}
        # The set of products each filtered listing was made under (see
        # _selection_key); a listing is used only while it still applies.
        self._listing_under: Dict[str, object] = {}
        # By product URL, the geography names that more than one summary
        # level of that product uses (for example 'county'), from the last
        # geography metadata list_geos read for it.
        self._shared_level_names: Dict[str, frozenset] = {}
        # Names given explicitly to the last successful set_variables(); each
        # selected product must have them (an argument-less call has none).
        self._explicit_variable_names: List[str] = []

        if years is not None:
            self.set_years(years)
        if key is not None:
            self.load_key(key)

    def __getitem__(self, key: str) -> Union[List[Dict], Optional[int]]:
        """
        Allows dictionary-style access to key attributes.

        Args:
            key (str): The attribute to access. One of 'products', 'geos',
                       'groups', 'variables', 'params', or 'n_calls'.

        Returns:
            The value of the requested attribute.

        Raises:
            KeyError: If the key is not a valid attribute name.
        """
        if key == "products":
            return self.products
        elif key == "geos":
            return self.geos
        elif key == "groups":
            return self.groups
        elif key == "variables":
            return self.variables
        elif key == "params":
            return self.params
        elif key == "n_calls":
            return self.n_calls
        else:
            raise KeyError(
                f"'{key}' is not a valid key. Available keys are: 'products', 'geos', 'groups', 'variables', 'params', 'n_calls'"
            )

    def _setter_failed(self, name: str) -> None:
        """Note that setter `name` failed; get_data() refuses until it succeeds.

        Its own selection, and the selections of the setters downstream of
        it, are cleared, so no earlier selection survives; so are `params`,
        so an earlier `in_place` result does not look current. Listings are
        kept, its own included: each is used only while it applies to the
        current selection (see _current_listing).
        """
        for setter in (name,) + _DOWNSTREAM[name]:
            setattr(self, _SETTER_STATE[setter][0], [])
            self._unknown_names.pop(setter, None)
        if "set_variables" in (name,) + _DOWNSTREAM[name]:
            self._explicit_variable_names = []
        self.params = []
        if name not in self._failed_setters:
            self._failed_setters.append(name)

    def _selection_key(self, cache: str):
        """The selection a listing in `cache` depends on: the set of selected
        products (by URL, in any order) for geographies and groups; for
        variables, that set and the set of selected groups, as (product URL,
        name); nothing for products (see _current_listing)."""
        if cache in (
            "_filtered_geos_cache", "_filtered_groups_cache", "_filtered_variables_cache"
        ):
            products = frozenset(
                p.get("url") if isinstance(p, dict) else repr(p) for p in self.products
            )
            if cache != "_filtered_variables_cache":
                return products
            groups = frozenset(
                (g.get("url"), g.get("name")) if isinstance(g, dict) else repr(g)
                for g in self.groups
            )
            return (products, groups)
        return None

    def _store_listing(self, cache: str, listing: List[Dict]) -> None:
        """Keep `listing` in `cache`, made under the current selection."""
        setattr(self, cache, listing)
        if not isinstance(getattr(self, "_listing_under", None), dict):
            self._listing_under = {}
        self._listing_under[cache] = self._selection_key(cache)

    def _current_listing(self, cache: str) -> List[Dict]:
        """The listing in `cache` if it applies to the current selection,
        else [] (an argument-less setter then fails).

        A products listing always applies. Any other listing applies if it
        was made under the set of products selected now. A variables listing
        made under the groups selected now always applies, whatever it holds
        (a listing just made is never refused). Once the selected groups have
        changed, it applies if no group is selected, or if the group of each
        of its variables has the name of a selected group (as list_variables
        filters by the selected groups).
        """
        listing = getattr(self, cache, None)
        if not listing:
            return []
        if cache == "_filtered_products_cache":
            return listing
        under = getattr(self, "_listing_under", {}) or {}
        if cache not in under:
            return []
        made, now = under[cache], self._selection_key(cache)
        if cache != "_filtered_variables_cache":
            return listing if made == now else []
        if not (isinstance(made, tuple) and len(made) == 2 and made[0] == now[0]):
            return []
        if made[1] != now[1] and self.groups:
            selected = {g.get("name") for g in self.groups if isinstance(g, dict)}
            if not all(isinstance(v, dict) and v.get("group") in selected for v in listing):
                return []
        return listing

    @contextlib.contextmanager
    def _keeping_listings(self, *caches: str):
        """Run internal `list_*` / `set_*` calls without touching the user's
        listings: each listing in `caches`, and the selection it was made
        under, is restored afterwards, whatever happens."""
        under = getattr(self, "_listing_under", None)
        if not isinstance(under, dict):
            under = self._listing_under = {}
        saved = {c: (getattr(self, c, None), c in under, under.get(c)) for c in caches}
        try:
            yield
        finally:
            under = getattr(self, "_listing_under", None)
            if not isinstance(under, dict):
                under = self._listing_under = {}
            for cache, (listing, had_key, key) in saved.items():
                setattr(self, cache, listing)
                if had_key:
                    under[cache] = key
                else:
                    under.pop(cache, None)

    def _listing_missing_message(self, cache: str, listing: str, noun: str) -> str:
        """Why an argument-less setter has nothing to set: no listing at all,
        or one made under another product or group selection."""
        if getattr(self, cache, None):
            return (
                f"❌ Error: The last `{listing}` result was made under a different "
                f"product or group selection. Run `{listing}` again."
            )
        return f"❌ Error: No {noun} to set. Run `{listing}` first."

    def _setter_succeeded(self, name: str) -> None:
        if name in self._failed_setters:
            self._failed_setters.remove(name)

    def _note_unknown(self, name: str, unknown: List) -> None:
        """Remember the names setter `name` just skipped (none clears them)."""
        if unknown:
            self._unknown_names[name] = list(unknown)
        else:
            self._unknown_names.pop(name, None)

    def _product_metadata(self, product: Dict, endpoint: str):
        """The contents of `product`'s `{endpoint}.json` (the `fips` or
        `groups` list, or the `variables` object), or None.

        None means the metadata could not be fetched or is not what it should
        be. That product is then left out of the listing, and the problem is
        remembered so that get_data() reports it; a later successful fetch
        of the same endpoint for the same product forgets it.
        """
        field, expected = _METADATA_FIELDS[endpoint]
        url = f"{product['base_url']}/{endpoint}.json"
        _outcome.status = None
        data, failure = _call_with_outcome(self._get_json_from_url, url)
        # Only a known HTTP status other than 200 (such as a 206 partial
        # reply) is refused; a stand-in fetcher in tests may not say.
        status = getattr(_outcome, "status", None)
        status = status if isinstance(status, int) and not isinstance(status, bool) else None
        value = data.get(field) if isinstance(data, dict) else None
        problem_key = (product.get("url"), endpoint)
        if failure is None and isinstance(value, expected) and status in (None, 200):
            self._metadata_problems.pop(problem_key, None)
            return value
        if failure is not None:
            status, why = failure["status"], failure["reason"]
        else:
            noun = "object" if expected is dict else "list"
            if status not in (None, 200):
                why = f"the reply had HTTP status {status}, not 200"
            elif data is None:
                why = "the reply was empty"
            else:
                why = f"the reply had no '{field}' {noun}"
            status = status if isinstance(status, int) else None
            print(
                f"⚠️ Warning: The {endpoint} metadata of '{product.get('title')}' "
                f"(Vintage: {product.get('vintage')}) is unusable: {why}. Skipping "
                "that product."
            )
        self._metadata_problems[problem_key] = {
            "url": url,
            "status": status,
            "reason": f"its {endpoint} metadata could not be used ({why})",
            "product": product.get("title"),
            "vintage": product.get("vintage"),
        }
        return None

    def _remember_shared_names(self, url, fips) -> None:
        """Record which names more than one summary level of product `url`
        uses, from its geography metadata `fips`: an explicit target on such
        a level needs care (see _get_data)."""
        levels_by_name = defaultdict(set)
        for geo_info in fips:
            if (
                isinstance(geo_info, dict)
                and isinstance(geo_info.get("name"), str)
                and geo_info.get("geoLevelDisplay")
            ):
                levels_by_name[geo_info["name"]].add(str(geo_info["geoLevelDisplay"]))
        if not isinstance(getattr(self, "_shared_level_names", None), dict):
            self._shared_level_names = {}
        self._shared_level_names[url] = frozenset(
            name for name, levels in levels_by_name.items() if len(levels) > 1
        )

    def _shared_names_of(self, product: Dict, looked_up: set) -> frozenset:
        """The names more than one summary level of `product` uses.

        Recorded by list_geos in every ordinary flow. For a product the
        helper has no record of (a selection assigned to the helper
        directly), the geography metadata is fetched once per run, quietly
        and without touching the user's listings or the metadata problems a
        run reports; if that fails, no name counts as shared, as before.
        """
        url = product.get("url")
        known = getattr(self, "_shared_level_names", None) or {}
        if url in known:
            return known[url]
        if url not in looked_up:
            looked_up.add(url)
            base = product.get("base_url") or url
            try:
                data, status, failure, _ = self._fetch_json(f"{base}/geography.json")
            except Exception:
                data, status, failure = None, None, True
            fips = data.get("fips") if isinstance(data, dict) else None
            if failure is None and status == 200 and isinstance(fips, list):
                self._remember_shared_names(url, fips)
                return self._shared_level_names[url]
        return frozenset()

    def _record_coverage(self, group_mode: bool) -> None:
        """Record every selected product that contributes no parameter set
        ('product_not_covered'), and, for names given explicitly to
        `set_variables`, every covered product that lacks one of them
        ('name_not_in_product'): its results will miss that column.

        Not run when the selection as a whole is unusable (no geography, no
        variables or group, more than one group for a product): that is
        reported once as 'no_parameters'.
        """
        if not self.geos:
            return
        if group_mode:
            groups_by_url = defaultdict(set)
            for group in self.groups:
                groups_by_url[group.get("url")].add(group.get("name"))
            if not groups_by_url or any(len(n) > 1 for n in groups_by_url.values()):
                return
        elif not self.variables:
            return
        covered = {param.get("url") for param in self.params}
        geo_urls = {geo.get("url") for geo in self.geos}
        variables_by_url = {}
        for var_group in self.variables:
            variables_by_url.setdefault(var_group.get("url"), set()).update(var_group["names"])
        unmatched = getattr(self, "_unmatched_groups", {}) or {}
        for product in self.products:
            url = product.get("url")
            title, vintage = product.get("title"), product.get("vintage")
            if url not in covered:
                if url not in geo_urls:
                    why, endpoint = "no selected geography belongs to it", "geography"
                elif group_mode and url in unmatched:
                    why = (
                        f"no variables of its selected group '{unmatched[url]}' were "
                        "found in its variable metadata"
                    )
                    endpoint = "variables"
                elif group_mode and url not in groups_by_url:
                    why, endpoint = "no selected group belongs to it", "groups"
                elif not group_mode and url not in variables_by_url:
                    why, endpoint = "none of the selected variables belong to it", "variables"
                else:
                    why, endpoint = "no parameter set could be built for it", None
                detail = self._metadata_problems.get((url, endpoint))
                self._record_failure(
                    "planning", None, None, None, "product_not_covered",
                    f"this selected product was left out of the query: {why}"
                    + (f"; {detail['reason']}" if detail else ""),
                    product=title, vintage=vintage,
                )
            elif not group_mode:
                have = variables_by_url.get(url, set())
                for name in getattr(self, "_explicit_variable_names", None) or []:
                    if name not in have:
                        self._record_failure(
                            "planning", None, None, None, "name_not_in_product",
                            f"variable '{name}' was given to `set_variables()` but is "
                            "not in this product, so its results lack that column",
                            product=title, vintage=vintage,
                        )

    def _record_selection_problems(self) -> None:
        """Record, for this run, the names setters skipped (see `_note_unknown`)."""
        for setter, names in self._unknown_names.items():
            for name in names:
                self._record_failure(
                    "planning", None, None, None, "unknown_name",
                    f"`{setter}()` was given '{name}', which matched nothing; "
                    "it was skipped",
                )

    @staticmethod
    def _given_names(values, noun: str, hint: str) -> Tuple[List[str], List[str]]:
        """Split what a setter was given into its names (text, each once, in
        order) and descriptions of the items that are not text.

        An item that is not text is a name that was not found: it is skipped
        with a warning, which for a dict (an entry of a listing) says how to
        list names as text. Nothing here raises for the type of the argument
        or of an item: a string subclass is text (kept as a plain string, so
        it is never hashed itself), and an argument that claims to be
        iterable but cannot be iterated is one item. Such an item that holds
        a single value (a zero-dimensional array, through its `item()`)
        counts as that value.
        """
        if isinstance(values, (str, dict)) or not hasattr(values, "__iter__"):
            items = [values]
        else:
            try:
                items = list(values)
            except TypeError:
                items = [values]
                unwrap = getattr(values, "item", None)
                if callable(unwrap):
                    try:
                        items = [unwrap()]
                    except Exception:
                        pass
        names = list(dict.fromkeys(str.__str__(v) for v in items if isinstance(v, str)))
        others = [v for v in items if not isinstance(v, str)]
        if not others:
            return names, []
        shown = [_short_text(repr(v), 60) for v in others]
        message = (
            f"⚠️ Warning: {noun} are text; {len(others)} "
            f"{'item that is' if len(others) == 1 else 'items that are'} not text "
            f"{'was' if len(others) == 1 else 'were'} skipped: {', '.join(shown)}."
        )
        if any(isinstance(v, dict) for v in others):
            message += f" {hint}"
        print(message)
        return names, list(dict.fromkeys(shown))

    @staticmethod
    def _warn_unknown(what: str, unknown: List) -> None:
        """Warn about names given to a setter that matched nothing."""
        if unknown:
            names = ", ".join(f"'{u}'" for u in unknown)
            print(f"⚠️ Warning: No {what} {names} found. Skipping.")

    def set_years(self, years: Union[int, List[int]]):
        """
        Sets the object's active years for filtering API metadata.

        Args:
            years (Union[int, List[int]]): The year or list of years to set.

        Raises:
            TypeError: If `years` is not an integer or a list of integers.
        """
        if isinstance(years, int):
            self.years = [years]
        elif isinstance(years, list) and all(isinstance(y, int) for y in years):
            self.years = sorted(list(set(years)))
        else:
            raise TypeError("'years' must be an integer or a list of integers.")
        print(f"✅ Years set to: {self.years}")

    def load_key(self, key: Optional[str] = None):
        """
        Loads a Census API key for authenticated requests.

        Data queries need a key: the Census API currently redirects keyless
        data queries to a "Missing Key" page. Metadata (product, geography,
        group and variable lists) can still be browsed without one.

        Args:
            key (str, optional): The API key string. Defaults to None.
        """
        if key:
            self.__key = key
            _remember_key(key)
            print("✅ API key loaded successfully.")
        else:
            print(
                "⚠️ No API key provided. Data queries need a key: the Census API "
                "currently redirects keyless data queries to a 'Missing Key' page. "
                f"Get a free key at {_KEY_SIGNUP_URL}"
            )

    def _request_with_retry(
        self,
        url: str,
        params: Optional[Dict] = None,
        timeout: int = 30,
        max_retries: int = 3,
        backoff_base: int = 2,
    ) -> requests.Response:
        """
        Makes an HTTP GET request with automatic retry on connection errors.

        This is the only place that sends HTTP requests. It attaches the API
        key, to a copy of `params`, only when `url` is https://api.census.gov;
        any `key` the caller passed is dropped. Redirects are not followed: a
        3xx reply raises `requests.exceptions.HTTPError` naming the target
        without its query string. Exceptions it raises carry no key.

        Handles transient network failures (ConnectionError, Timeout, OSError)
        with exponential backoff. Does NOT retry on HTTP error status codes
        (those are handled by the caller via raise_for_status).

        Args:
            url (str): The URL to fetch.
            params (Dict, optional): Query parameters.
            timeout (int): Request timeout in seconds.
            max_retries (int): Maximum retry attempts on connection errors.
            backoff_base (int): Base for exponential backoff calculation.

        Returns:
            requests.Response: The response object.

        Raises:
            requests.exceptions.RequestException: If all retries fail.
        """
        send_params = _printable_params(params)
        if self.__key and _is_key_origin(url):
            _remember_key(self.__key)
            send_params["key"] = self.__key

        last_exception = None
        for attempt in range(max_retries + 1):
            # Every request actually sent is counted, so batch reports can
            # say how many were made (see _call_counted).
            _outcome.sent = getattr(_outcome, "sent", 0) + 1
            try:
                response = requests.get(
                    url, params=send_params, timeout=timeout, allow_redirects=False
                )
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                OSError,
            ) as e:
                last_exception = _scrub_exception(e)
                if attempt < max_retries:
                    backoff = backoff_base ** (attempt + 1)
                    print(
                        f"⚠️ Connection error ({_redact(type(e).__name__)}), retrying in "
                        f"{backoff}s... (retry {attempt + 1}/{max_retries})"
                    )
                    time.sleep(backoff)
                    continue
                attempts = attempt + 1
                print(
                    f"❌ Connection failed after {attempts} "
                    f"attempt{'s' if attempts != 1 else ''}: {last_exception}"
                )
                break
            except Exception as e:
                last_exception = _scrub_exception(e)
                break
            else:
                _scrub_url_holder(response)
                self._refuse_redirect(url, response)
                return response
        # Raised outside the `except` blocks so the scrubbed copy is not chained
        # to the original exception.
        raise last_exception

    @staticmethod
    def _refuse_redirect(url: str, response) -> None:
        """Raise HTTPError for a 3xx reply, naming the target without its query."""
        status = getattr(response, "status_code", None)
        if not isinstance(status, int) or not 300 <= status < 400:
            return
        headers = getattr(response, "headers", None)
        location = headers.get("Location") if hasattr(headers, "get") else None
        if isinstance(location, str) and location:
            target = urlsplit(urljoin(url, location))
            target = urlunsplit((target.scheme, target.netloc, target.path, "", ""))
            detail = f"to {_redact(target)}"
        else:
            detail = "with no target"
        raise requests.exceptions.HTTPError(
            f"HTTP {status} redirect {detail} was not followed", response=response
        )

    def _get_json_from_url(
        self, url: str, params: Optional[Dict] = None, timeout: int = 30
    ) -> Optional[List[List[str]]]:
        """
        Internal helper to fetch and parse JSON from a URL with error handling.

        Args:
            url (str): The URL to fetch.
            params (Dict, optional): Dictionary of query parameters.
            timeout (int): Request timeout in seconds.

        Returns:
            Optional[List[List[str]]]: The parsed JSON data (typically a list of lists), or None if an error occurs or the API answered 204 (no data).
        """
        data, status, failure, exc = self._fetch_json(url, params, timeout)
        _set_outcome(failure)
        # The HTTP status, for callers that need a 200 (see _product_metadata).
        _outcome.status = status
        if failure is None or _quiet():
            return data
        kind = failure["kind"]
        if kind == "malformed_reply":
            print(f"❌ Failed to decode JSON from {url}. Server response: {exc}")
            print(f"Query parameters: {_printable_params(params)}")
        elif kind in _KEY_ERROR_LABELS:
            print(f"❌ The Census API refused the request to {url}: {failure['reason']}")
            print(_KEY_ADVICE)
        else:
            error_message = str(exc)
            response = getattr(exc, "response", None)
            api_error = getattr(response, "text", None) if response is not None else None
            if isinstance(api_error, str) and api_error.strip():
                error_message += f" - API Message: {api_error.strip()}"
            print(
                f"❌ Error fetching data from {url} with params "
                f"{_printable_params(params)}: {error_message}"
            )
        return None

    def _fetch_json(
        self, url: str, params: Optional[Dict] = None, timeout: int = 30
    ) -> Tuple[Optional[object], Optional[int], Optional[Dict], Optional[BaseException]]:
        """Fetch and parse JSON without printing anything.

        Returns (data, status, failure, exception). `failure` is None when the
        reply is data or an API-confirmed empty result (HTTP 204); otherwise a
        dict with `kind`, `status` and `reason`. Exceptions other than
        `requests` exceptions propagate, as before.
        """
        status = None
        try:
            response = self._request_with_retry(url, params=params, timeout=timeout)
            status = response.status_code
            response.raise_for_status()
            if status == 204:
                return None, status, None, None
            return response.json(), status, None, None
        except requests.exceptions.JSONDecodeError as e:
            code = status if isinstance(status, int) else None
            failure = {
                "kind": "malformed_reply",
                "status": code,
                "reason": f"reply was not valid JSON (HTTP {code})",
            }
            return None, status, failure, e
        except requests.exceptions.RequestException as e:
            failure = self._describe_request_error(url, e)
            return None, failure["status"], failure, e

    def _describe_request_error(self, url: str, exc: BaseException) -> Dict:
        """Classify a failed request as {kind, status, reason} (reason redacted)."""
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None) if response is not None else None
        if not isinstance(status, int):
            status = None
        if status is None:
            kind = "connection_error"
            if isinstance(
                exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
            ):
                reason = f"connection failed or timed out ({type(exc).__name__})"
            else:
                reason = f"request failed ({type(exc).__name__}: {_short_text(str(exc))})"
        elif 300 <= status < 400:
            kind = self._key_error_kind(url, response) or "redirect"
            detail = _short_text(str(exc))
            if kind in _KEY_ERROR_LABELS:
                reason = f"{_KEY_ERROR_LABELS[kind]} ({detail})"
            else:
                reason = detail
        elif status in _RETRYABLE_STATUS_CODES:
            kind = "server_error"
            reason = f"HTTP {status} server error"
        else:
            kind = "http_error"
            message = _short_text(getattr(response, "text", None))
            reason = f"HTTP {status}: {message}" if message else f"HTTP {status}"
        return {"kind": kind, "status": status, "reason": reason}

    def _key_error_kind(self, url: str, response) -> Optional[str]:
        """'missing_key' / 'invalid_key' for the API's key-error redirect, else None.

        Recognised by the redirect target (missing_key.html, invalid_key.html)
        or by the `x-datawebapi-keyerror` header the API sets on it.
        """
        headers = getattr(response, "headers", None)
        if not hasattr(headers, "get"):
            return None
        location = headers.get("Location")
        path = ""
        if isinstance(location, str) and location:
            try:
                path = urlsplit(urljoin(url, location)).path.lower()
            except ValueError:
                path = ""
        if path.endswith("/missing_key.html"):
            return "missing_key"
        if path.endswith("/invalid_key.html"):
            return "invalid_key"
        flag = headers.get("x-datawebapi-keyerror")
        if isinstance(flag, str) and flag.strip() not in ("", "0", "false"):
            return "invalid_key" if self.__key else "missing_key"
        return None

    # --- Failure records ------------------------------------------------------

    def _record_failure(
        self,
        stage: str,
        url: Optional[str],
        params: Optional[Dict],
        status: Optional[int],
        kind: str,
        reason: str,
        param_index: Optional[int] = None,
        product: Optional[str] = None,
        vintage=None,
    ) -> None:
        """Append one failure record (a plain dict, key-free) to self.failures.

        Shape: {stage, kind, url, params, status, reason, product, vintage,
        sumlev}. `stage` is 'planning' (never became a request: a refused
        query or `within` clause, geometry not planned), 'discovery', 'data'
        or 'geometry'; `url` has no
        query string; `params` never holds `key`; `status` is the HTTP status
        or None; product / vintage / sumlev are None when not known. They
        come from the parameter set `param_index`, or else from `product` and
        `vintage`.
        """
        param = {"product": product, "vintage": vintage}
        if isinstance(param_index, int) and 0 <= param_index < len(self.params or []):
            if isinstance(self.params[param_index], dict):
                param = self.params[param_index]
        clean_url = None
        if isinstance(url, str):
            parts = urlsplit(url)
            clean_url = _redact(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))
        vintage = param.get("vintage")
        record = {
            "stage": stage,
            "kind": kind,
            "url": clean_url,
            "params": _printable_params(params),
            "status": status if isinstance(status, int) else None,
            "reason": reason,
            "product": param.get("product"),
            "vintage": list(vintage) if isinstance(vintage, (list, tuple)) else vintage,
            "sumlev": param.get("sumlev"),
        }
        # Every field is redacted, at any depth (a `within` dict, lists, and
        # values that came from metadata, such as `sumlev`).
        record = _redact_deep(record)
        with _failures_lock:
            if not isinstance(getattr(self, "failures", None), list):
                self.failures = []
            self.failures.append(record)

    def _attach_param_info(self, start: int, param_index: int) -> None:
        """Fill product / vintage / sumlev on records added since `start`."""
        param = self.params[param_index] if param_index < len(self.params) else {}
        vintage = param.get("vintage")
        for record in self.failures[start:]:
            if record.get("product") is None:
                record["product"] = _redact_deep(param.get("product"))
                record["vintage"] = _redact_deep(
                    list(vintage) if isinstance(vintage, (list, tuple)) else vintage
                )
                record["sumlev"] = _redact_deep(param.get("sumlev"))

    def _finish_failures(self) -> List[Dict]:
        """Sort this run's failures, print the report if any, return a copy."""
        self.failures = sorted(
            self.failures,
            key=lambda f: (
                _STAGE_ORDER.get(f["stage"], 9),
                _is_coverage_summary(f),
                f["url"] or "",
                _sort_text(f["params"]),
            ),
        )
        if self.failures:
            self._print_failure_report(self.failures)
        return copy.deepcopy(self.failures)

    @staticmethod
    def _failure_scope(record: Dict) -> str:
        params = record.get("params") or {}
        if "where" in params:
            scope = f"where {params['where']}"
            if params.get("resultOffset") is not None:
                scope += f" (records from {params['resultOffset']})"
            return scope
        if "for" in params:
            scope = f"for={params['for']}"
            if params.get("in"):
                scope += f" in={params['in']}"
            return scope
        if "within" in params:
            return f"within={params['within']!r}"
        if record.get("url"):
            return record["url"]
        if record.get("sumlev"):
            return f"summary level {record['sumlev']}"
        return "(no request)"

    def _print_failure_report(self, failures: List[Dict]) -> None:
        """One line per distinct reason, with a count and a few scopes."""
        groups = {}
        summaries = [r for r in failures if _is_coverage_summary(r)]
        for record in failures:
            if _is_coverage_summary(record):
                continue
            group_key = (record["stage"], record["reason"])
            groups.setdefault(group_key, []).append(record)
        for n, ((stage, reason), records) in enumerate(groups.items()):
            if n == _REPORT_MAX_REASONS:
                rest = list(groups.values())[n:]
                print(
                    f"   ... and {len(rest)} more distinct failure reasons "
                    f"({sum(len(r) for r in rest)} requests)."
                )
                break
            count = len(records)
            if stage == "planning":
                noun = "part" if count == 1 else "parts"
                print(f"❌ {count} {noun} of the query could not be planned: {reason}")
            else:
                noun = "request" if count == 1 else "requests"
                print(f"❌ {count} {stage} {noun} failed: {reason}")
            scopes = "; ".join(self._failure_scope(r) for r in records[:_REPORT_MAX_SCOPES])
            more = (
                f" (and {count - _REPORT_MAX_SCOPES} more)"
                if count > _REPORT_MAX_SCOPES
                else ""
            )
            print(f"   e.g. {scopes}{more}")
        # Geometry coverage summaries come last and are never cut off by the
        # limit above: they say how much of the result lacks geometry.
        for record in summaries:
            print(
                f"❌ Geometry is incomplete ({self._failure_scope(record)}): "
                f"{record['reason']}"
            )
        if any(r["kind"] in _KEY_ERROR_LABELS for r in failures):
            print(_KEY_ADVICE)
        total = len(failures)
        print(
            f"⚠️ The result is incomplete: {total} "
            f"{'request' if total == 1 else 'requests'} failed or could not be planned. "
            "See `.failures` on the response (or `CenDatHelper.failures` after "
            "`in_place=True`) for details."
        )

    def _get_json_from_url_with_status(
        self, url: str, params: Optional[Dict] = None, timeout: int = 30
    ) -> Tuple[Optional[List[List[str]]], Optional[int]]:
        """
        Internal helper to fetch and parse JSON from a URL, returning status code.

        This variant of _get_json_from_url returns a tuple of (data, status_code)
        to enable retry logic to distinguish between retryable server errors
        (429, 5xx) and non-retryable client errors (4xx).

        Args:
            url (str): The URL to fetch.
            params (Dict, optional): Dictionary of query parameters.
            timeout (int): Request timeout in seconds.

        Returns:
            Tuple[Optional[List[List[str]]], Optional[int]]: A tuple of (parsed JSON data, HTTP status code). Returns (None, status_code) on error, or (None, None) on connection/timeout errors.

        The detail of a failure (including a 200 reply that is not JSON, and
        the API's key-error redirects) is left for the caller in a
        thread-local slot; see `_call_with_outcome`. Key errors are not
        printed here: get_data reports them once for the whole batch.
        """
        data, status_code, failure, exc = self._fetch_json(url, params, timeout)
        _set_outcome(failure)
        if failure is not None and failure["kind"] == "redirect":
            print(f"❌ Error fetching data from {url}: {exc}")
        return data, status_code

    def _parse_vintage(self, vintage_input: Union[str, int]) -> List[int]:
        """
        Internal helper to parse a vintage value, which can be a single year
        (e.g., 2022) or a multi-year range (e.g., "2018-2022").

        Robustly parses a vintage value which can be a single year or a range.

        Args:
            vintage_input (Union[str, int]): The vintage string or integer
                                             (e.g., 2020, "2010-2014").

        Returns:
            List[int]: A list of integer years.
        """
        if not vintage_input:
            return []
        vintage_str = str(vintage_input)
        try:
            if "-" in vintage_str:
                start, end = map(int, vintage_str.split("-"))
                return list(range(start, end + 1))
            return [int(vintage_str)]
        except (ValueError, TypeError):
            return []

    @_guarded_listing("_filtered_products_cache")
    def list_products(
        self,
        years: Optional[Union[int, List[int]]] = None,
        patterns: Optional[Union[str, List[str]]] = None,
        to_dicts: bool = True,
        logic: Callable[[iter], bool] = all,
        match_in: str = "title",
    ) -> Union[List[str], List[Dict[str, str]]]:
        """
        Lists available data products, with options for filtering.

        Fetches all available datasets from the main Census API endpoint and
        filters them based on year and string patterns. Results are cached
        for subsequent calls.

        Args:
            years (Union[int, List[int]], optional): Filter products available
                for this year or list of years. Defaults to years set on the object.
            patterns (Union[str, List[str]], optional): A regex pattern or list
                of patterns to search for in the product metadata.
            to_dicts (bool): If True (default), returns a list of dictionaries
                with full product details. If False, returns a list of titles.
            logic (Callable): The function to apply when multiple `patterns` are
                provided. Use `all` (default) for AND logic or `any` for OR logic.
            match_in (str): The metadata field to search within. Must be 'title'
                (default) or 'desc'.

        Returns:
            A list of product dictionaries or a list of product titles.
        """
        # Strategy: Fetch all products from the main data.json endpoint once and cache them.
        # Subsequent calls will use the cache and apply filters.
        if not self._products_cache:
            data = self._get_json_from_url("https://api.census.gov/data.json")
            if not data or "dataset" not in data:
                self._filtered_products_cache = []
                return []
            products = []
            for d in data["dataset"]:
                is_micro = str(d.get("c_isMicrodata", "false")).lower() == "true"
                is_agg = str(d.get("c_isAggregate", "false")).lower() == "true"
                # We only support aggregate and microdata products, not timeseries or other types.
                if not is_micro and not is_agg:
                    continue

                # Only api.census.gov/data/ URLs are accepted, always as https,
                # since the API key is sent to this URL.
                access_url = next(
                    (
                        url
                        for url in (
                            _census_product_url(dist.get("accessURL"))
                            for dist in d.get("distribution", [])
                        )
                        if url
                    ),
                    None,
                )
                if not access_url:
                    continue
                c_dataset_val = d.get("c_dataset")
                dataset_type = "N/A"
                if isinstance(c_dataset_val, list) and len(c_dataset_val) > 1:
                    dataset_type = "/".join(c_dataset_val)
                elif isinstance(c_dataset_val, str):
                    dataset_type = c_dataset_val

                # Create a more descriptive and unique title by appending the API path fragment.
                # This helps distinguish between similarly named products (e.g., ACS1 vs ACS5).
                # The catalog may advertise http or https access URLs; strip either.
                title = d.get("title")
                api_path = re.sub(r"^https?://api\.census\.gov/data/", "", access_url)
                title = f"{title} ({api_path})"

                products.append(
                    {
                        "title": title,
                        "desc": d.get("description"),
                        "vintage": self._parse_vintage(d.get("c_vintage")),
                        "type": dataset_type,
                        "url": access_url,
                        "is_microdata": is_micro,
                        "is_aggregate": is_agg,
                    }
                )
            self._products_cache = products

        # Apply filters based on the provided arguments or the object's state.
        target_years = self.years
        if years is not None:
            target_years = [years] if isinstance(years, int) else list(years)

        filtered = self._products_cache
        if target_years:
            target_set = set(target_years)
            filtered = [
                p
                for p in filtered
                if p.get("vintage") and target_set.intersection(p["vintage"])
            ]

        if patterns:
            if match_in not in ["title", "desc"]:
                print("❌ Error: `match_in` must be either 'title' or 'desc'.")
                self._filtered_products_cache = []
                return []
            pattern_list = [patterns] if isinstance(patterns, str) else patterns
            try:
                regexes = [re.compile(p, re.IGNORECASE) for p in pattern_list]
                filtered = [
                    p
                    for p in filtered
                    if p.get(match_in)
                    and logic(regex.search(p[match_in]) for regex in regexes)
                ]
            except re.error as e:
                print(f"❌ Invalid regex pattern: {e}")
                self._filtered_products_cache = []
                return []

        # A listing holds each catalog entry once (by URL and title, so no
        # title a user could select disappears); a selection then holds
        # each product URL once (see set_products).
        filtered = _unique(filtered, "url", "title")
        self._store_listing("_filtered_products_cache", filtered)
        return filtered if to_dicts else [p["title"] for p in filtered]

    @_guarded_setter("set_products")
    def set_products(self, titles: Optional[Union[str, List[str]]] = None):
        """
        Sets the active data products for subsequent method calls.

        Args:
            titles (Union[str, List[str]], optional): The title or list of
                titles of the products to set. If None, sets all products from
                the last `list_products` call.
        """
        prods_to_set = []
        unknown = []
        if titles is None:
            prods_to_set = self._current_listing("_filtered_products_cache")
            if not prods_to_set:
                print("❌ Error: No products to set. Run `list_products` first.")
                self._setter_failed("set_products")
                return
        else:
            title_list, unknown = self._given_names(
                titles, "Product titles",
                "`list_products(to_dicts=False)` returns the titles as text.",
            )
            # An internal listing: the user's own is left as it was.
            with self._keeping_listings("_filtered_products_cache"):
                all_prods = self.list_products(to_dicts=True, years=self.years or [])
            for title in title_list:
                matching_products = [p for p in all_prods if p.get("title") == title]
                if not matching_products:
                    if title not in unknown:
                        unknown.append(title)
                    print(
                        f"⚠️ Warning: No product with the title '{title}' found. Skipping."
                    )
                    continue
                prods_to_set.extend(matching_products)

        # A selection holds each product once (by URL), in the order given.
        prods_to_set = _unique(prods_to_set, "url")
        if not prods_to_set:
            print("❌ Error: No valid products were found to set.")
            self._setter_failed("set_products")
            return

        # The selections set_products resets can no longer be stale.
        for name in ("set_products", "set_geos", "set_groups", "set_variables"):
            self._setter_succeeded(name)
        self._unknown_names.clear()
        self._note_unknown("set_products", unknown)
        self._metadata_problems.clear()
        self._explicit_variable_names = []
        # The listings of other products are not used from here on: each is
        # tied to the set of products it was made under (see _current_listing).
        self.products = []
        self.groups = []
        self.variables = []
        self.geos = []
        for product in prods_to_set:
            product["base_url"] = product.get("url", "")
            self.products.append(product)
            print(
                f"✅ Product set: '{product['title']}' (Vintage: {product.get('vintage')})"
            )

    @_guarded_listing("_filtered_geos_cache")
    def list_geos(
        self,
        to_dicts: bool = False,
        patterns: Optional[Union[str, List[str]]] = None,
        logic: Callable[[iter], bool] = all,
    ) -> Union[List[str], List[Dict[str, str]]]:
        """
        Lists available geographies for the currently set products.

        Args:
            to_dicts (bool): If True, returns a list of dictionaries with full
                geography details. If False (default), returns a sorted list of
                unique summary level names ('sumlev').
            patterns (Union[str, List[str]], optional): A regex pattern or list
                of patterns to search for in the geography description.
            logic (Callable): The function to apply when multiple `patterns` are
                provided. Use `all` (default) for AND logic or `any` for OR logic.

        Returns:
            A list of geography dictionaries or a list of summary level strings.
        """
        # Strategy: Iterate through each set product, fetch its specific geography.json,
        # and aggregate all available geographies into a single flat list.
        if not self.products:
            print("❌ Error: Products must be set first via `set_products()`.")
            self._filtered_geos_cache = []
            return []
        flat_geo_list = []
        if not isinstance(getattr(self, "_shared_level_names", None), dict):
            self._shared_level_names = {}
        for product in self.products:
            fips = self._product_metadata(product, "geography")
            if fips is None:
                continue
            self._remember_shared_names(product.get("url"), fips)
            for geo_info in fips:
                if not isinstance(geo_info, dict):
                    continue
                sumlev = geo_info.get("geoLevelDisplay")
                if not sumlev:
                    continue
                # Capture all relevant metadata for each geography, including the keys
                # needed to determine API call structure (requires, wildcard, etc.).
                flat_geo_list.append(
                    {
                        "sumlev": sumlev,
                        "desc": geo_info.get("name"),
                        "product": product["title"],
                        "vintage": product["vintage"],
                        "requires": geo_info.get("requires"),
                        "wildcard": geo_info.get("wildcard"),
                        "optionalWithWCFor": geo_info.get("optionalWithWCFor"),
                        "url": product["url"],
                    }
                )
        result_list = flat_geo_list
        if patterns:
            pattern_list = [patterns] if isinstance(patterns, str) else patterns
            try:
                regexes = [re.compile(p, re.IGNORECASE) for p in pattern_list]
                result_list = [
                    g
                    for g in result_list
                    if g.get("desc")
                    and logic(regex.search(g["desc"]) for regex in regexes)
                ]
            except re.error as e:
                print(f"❌ Invalid regex pattern: {e}")
                self._filtered_geos_cache = []
                return []
        # A listing holds each level of each product once. Two entries are
        # the same level only if they agree on everything that defines it:
        # a summary-level code alone can be shared by two different levels.
        result_list = _unique(result_list, *_GEO_IDENTITY)
        self._store_listing("_filtered_geos_cache", result_list)
        return (
            result_list
            if to_dicts
            else sorted(list(set([g["sumlev"] for g in result_list])))
        )

    @_guarded_setter("set_geos")
    def set_geos(
        self,
        values: Optional[Union[str, List[str]]] = None,
        by: str = "sumlev",
    ):
        """
        Sets the active geographies for data retrieval.

        Args:
            values (Union[str, List[str]], optional): The geography values to set.
                If None, sets all geos from the last `list_geos` call.
            by (str): The key to use for matching `values`. Must be either
                'sumlev' (default) or 'desc'.
        """
        if by not in ["sumlev", "desc"]:
            print("❌ Error: `by` must be either 'sumlev' or 'desc'.")
            self._setter_failed("set_geos")
            return

        geos_to_set = []
        if values is None:
            geos_to_set = self._current_listing("_filtered_geos_cache")
            if not geos_to_set:
                print(
                    self._listing_missing_message(
                        "_filtered_geos_cache", "list_geos", "geos"
                    )
                )
                self._setter_failed("set_geos")
                return
        else:
            value_list, not_text = self._given_names(
                values, "Geography values",
                "`list_geos()` returns summary levels as text (its default, "
                "`to_dicts=False`).",
            )
            # An internal listing: the user's own is left as it was.
            with self._keeping_listings("_filtered_geos_cache"):
                all_geos = self.list_geos(to_dicts=True)
            geos_to_set = [g for g in all_geos if g.get(by) in value_list]
            known = {g.get(by) for g in all_geos}
            unknown = [v for v in value_list if v not in known]
            self._warn_unknown(f"geography with {by}", unknown)
            unknown += not_text

        # A selection holds each level of each product once (see list_geos).
        geos_to_set = _unique(geos_to_set, *_GEO_IDENTITY)
        if not geos_to_set:
            print("❌ Error: No valid geographies were found to set.")
            self._setter_failed("set_geos")
            return

        # Microdata products have a constraint: you can only query for one type of
        # geography at a time (e.g., PUMAs within states).
        is_microdata_present = any(
            p.get("is_microdata")
            for p in self.products
            if p["title"] in [g["product"] for g in geos_to_set]
        )

        unique_geos = set(g["desc"] for g in geos_to_set)
        if is_microdata_present and len(unique_geos) > 1:
            print(
                "❌ Error: Only a single geography type (e.g., 'public use microdata area') can be set when working with microdata products."
            )
            self._setter_failed("set_geos")
            return

        self._setter_succeeded("set_geos")
        self._note_unknown("set_geos", unknown if values is not None else [])
        self.geos = geos_to_set
        # Create a user-friendly message summarizing the requirements for the set geos.
        # This helps the user know what to provide in the `get_data` `within` clause.
        messages = {}
        for geo in self.geos:
            desc = geo["desc"]
            reqs = geo.get("requires") or []
            if desc not in messages:
                messages[desc] = set(reqs)
            else:
                messages[desc].update(reqs)
        message_parts = []
        for desc, reqs in messages.items():
            if reqs:
                message_parts.append(
                    f"'{desc}' (requires `within` for: {', '.join(sorted(list(reqs)))})"
                )
            else:
                message_parts.append(f"'{desc}'")
        print(f"✅ Geographies set: {', '.join(message_parts)}")

    @_guarded_listing("_filtered_groups_cache")
    def list_groups(
        self,
        to_dicts: bool = True,
        patterns: Optional[Union[str, List[str]]] = None,
        logic: Callable[[iter], bool] = all,
        match_in: str = "description",
    ) -> Union[List[str], List[Dict[str, str]]]:
        """
        Lists available variable groups for the currently set products.

        Args:
            to_dicts (bool): If True (default), returns a list of dictionaries
                with full group details. If False, returns a sorted list of
                unique group names.
            patterns (Union[str, List[str]], optional): A regex pattern or list
                of patterns to search for in the group metadata.
            logic (Callable): The function to apply when multiple `patterns` are
                provided. Use `all` (default) for AND logic or `any` for OR logic.
            match_in (str): The metadata field to search within. Must be
                'description' (default) or 'name'.

        Returns:
            A list of group dictionaries or a list of group name strings.
        """
        # Strategy: Similar to list_geos, iterate through each set product,
        # fetch its groups.json, and aggregate the results.
        if not self.products:
            print("❌ Error: Products must be set first via `set_products()`.")
            self._filtered_groups_cache = []
            return []

        flat_group_list = []
        for product in self.products:
            groups = self._product_metadata(product, "groups")
            if groups is None:
                continue
            for group_details in groups:
                if not isinstance(group_details, dict):
                    continue
                flat_group_list.append(
                    {
                        "name": group_details.get("name", "N/A"),
                        "description": group_details.get("description", "N/A"),
                        "product": product["title"],
                        "vintage": product["vintage"],
                        "url": product["url"],
                    }
                )
        result_list = flat_group_list

        if match_in not in ["description", "name"]:
            print("❌ Error: `match_in` must be either 'description' or 'name'.")
            self._filtered_groups_cache = []
            return []

        if patterns:
            pattern_list = [patterns] if isinstance(patterns, str) else patterns
            try:
                regexes = [re.compile(p, re.IGNORECASE) for p in pattern_list]
                result_list = [
                    g
                    for g in result_list
                    if g.get(match_in)
                    and logic(regex.search(g[match_in]) for regex in regexes)
                ]
            except re.error as e:
                print(f"❌ Invalid regex pattern: {e}")
                self._filtered_groups_cache = []
                return []

        # A listing holds each group of each product once.
        result_list = _unique(result_list, "url", "name")
        self._store_listing("_filtered_groups_cache", result_list)
        return (
            result_list
            if to_dicts
            else sorted(list(set([g["name"] for g in result_list])))
        )

    @_guarded_setter("set_groups")
    def set_groups(self, names: Optional[Union[str, List[str]]] = None):
        """
        Sets the active variable groups for subsequent method calls.

        Args:
            names (Union[str, List[str]], optional): The name or list of names
                of the groups to set. If None, sets all groups from the
                last `list_groups` call.
        """
        groups_to_set = []
        if names is None:
            groups_to_set = self._current_listing("_filtered_groups_cache")
            if not groups_to_set:
                print(
                    self._listing_missing_message(
                        "_filtered_groups_cache", "list_groups", "groups"
                    )
                )
                self._setter_failed("set_groups")
                return
        else:
            name_list, not_text = self._given_names(
                names, "Group names",
                "`list_groups(to_dicts=False)` returns the names as text.",
            )
            # An internal listing: the user's own is left as it was.
            with self._keeping_listings("_filtered_groups_cache"):
                all_groups = self.list_groups(to_dicts=True)
            groups_to_set = [g for g in all_groups if g.get("name") in name_list]
            known = {g.get("name") for g in all_groups}
            unknown = [n for n in name_list if n not in known]
            self._warn_unknown("group named", unknown)
            unknown += not_text

        # A selection holds each group of each product once.
        groups_to_set = _unique(groups_to_set, "url", "name")
        if not groups_to_set:
            print("❌ Error: No valid groups were found to set.")
            self._setter_failed("set_groups")
            return

        # set_groups also resets the variables selection.
        self._setter_succeeded("set_groups")
        self._setter_succeeded("set_variables")
        self._note_unknown("set_groups", unknown if names is not None else [])
        self._unknown_names.pop("set_variables", None)
        self._explicit_variable_names = []
        self.groups = list(groups_to_set)
        self.variables = []
        unique_names = sorted(list(set(g["name"] for g in self.groups)))
        print(f"✅ Groups set: {', '.join(unique_names)}")

    def describe_groups(self, groups: Optional[Union[str, List[str]]] = None):
        """
        Displays the variables within specified groups in a formatted, indented list.

        This method fetches all variables for the currently set products and
        filters them to show only those belonging to the specified groups. The
        output is formatted to reflect the hierarchical structure of the variables
        as indicated by their labels.

        Args:
            groups (Union[str, List[str]], optional): A group name or list of
                names to describe. If None, it will use the groups previously
                set on the helper object via `set_groups()`.
        """
        if not self.products:
            print("❌ Error: Products must be set first via `set_products()`.")
            return

        # Determine which groups to filter by
        groups_to_filter = None
        if groups is not None:
            groups_to_filter = groups
        elif self.groups:
            groups_to_filter = [g["name"] for g in self.groups]

        if not groups_to_filter:
            print(
                "❌ Error: No groups specified or set. Use `set_groups()` or the 'groups' parameter."
            )
            return

        if isinstance(groups_to_filter, str):
            groups_to_filter = [groups_to_filter]

        # A set is used for efficient lookup of whether a variable's group
        # is in the list of groups to be described.
        group_set = set(groups_to_filter)

        # Fetch all variables and group descriptions. The user's own
        # listings (for argument-less setters) are left as they were.
        with self._keeping_listings("_filtered_variables_cache", "_filtered_groups_cache"):
            all_vars = self.list_variables(to_dicts=True)
            all_groups_details = self.list_groups(to_dicts=True)

        # Create a lookup for group descriptions
        group_descriptions = {g["name"]: g["description"] for g in all_groups_details}

        # Filter variables that belong to the selected groups
        group_vars = [v for v in all_vars if v.get("group") in group_set]

        if not group_vars:
            print(
                f"ℹ️ No variables found for the specified group(s): "
                f"{', '.join(str(g) for g in group_set)}"
            )
            return

        # Organize variables by group and product/vintage for structured printing
        vars_by_group_product = {}
        for var in group_vars:
            key = (var["group"], var["product"], var["vintage"][0])
            if key not in vars_by_group_product:
                vars_by_group_product[key] = []
            vars_by_group_product[key].append(var)

        # Print the formatted output
        last_group_printed = None
        for key in sorted(vars_by_group_product.keys()):
            group_name, product_title, vintage = key

            if group_name != last_group_printed:
                group_desc = group_descriptions.get(
                    group_name, "No description available."
                )
                # Print a header for each new group.
                print(f"\n--- Group: {group_name} ({group_desc}) ---")
                last_group_printed = group_name

            print(f"\n  Product: {product_title} (Vintage: {vintage})")

            sorted_vars = sorted(vars_by_group_product[key], key=lambda x: x["name"])

            for var in sorted_vars:
                label = var.get("label", "")

                # The Census API uses "!!" in variable labels to denote hierarchy.
                # We can use the count of this delimiter to determine indentation depth.
                depth = label.count("!!")
                indent = "  " * depth

                # Get the last part of the label after splitting by '!!'
                final_label_part = label.split("!!")[-1]

                print(f"    {indent}{var['name']}: {final_label_part.strip()}")

    @_guarded_listing("_filtered_variables_cache")
    def list_variables(
        self,
        to_dicts: bool = True,
        patterns: Optional[Union[str, List[str]]] = None,
        logic: Callable[[iter], bool] = all,
        match_in: str = "label",
        groups: Optional[Union[str, List[str]]] = None,
    ) -> Union[List[str], List[Dict[str, str]]]:
        """
        Lists available variables for the currently set products.

        Args:
            to_dicts (bool): If True (default), returns a list of dictionaries
                with full variable details. If False, returns a sorted list of
                unique variable names.
            patterns (Union[str, List[str]], optional): A regex pattern or list
                of patterns to search for in the variable metadata.
            logic (Callable): The function to apply when multiple `patterns` are
                provided. Use `all` (default) for AND logic or `any` for OR logic.
            match_in (str): The metadata field to search within. Must be 'label'
                (default), 'name', or 'concept'.
            groups (Union[str, List[str]], optional): A group name or list of
                names to filter variables by. If provided, only variables
                belonging to these groups will be returned.

        Returns:
            A list of variable dictionaries or a list of variable name strings.
        """
        # Strategy: Iterate through each set product, fetch its variables.json,
        # and aggregate all available variables into a single flat list.
        if not self.products:
            print("❌ Error: Products must be set first via `set_products()`.")
            self._filtered_variables_cache = []
            return []
        flat_variable_list = []
        for product in self.products:
            variables = self._product_metadata(product, "variables")
            if variables is None:
                continue
            for name, details in variables.items():
                # Exclude reserved names used by the API for query parameters.
                if name in ["GEO_ID", "for", "in", "ucgid"] or not isinstance(details, dict):
                    continue
                flat_variable_list.append(
                    {
                        "name": name,
                        "label": details.get("label", "N/A"),
                        "concept": details.get("concept", "N/A"),
                        "group": details.get("group", "N/A"),
                        "values": details.get("values", "N/A"),
                        "type": details.get("predicateType", "N/A"),
                        "attributes": details.get("attributes", "N/A"),
                        "sugg_wgt": details.get("suggested-weight", "N/A"),
                        "product": product["title"],
                        "vintage": product["vintage"],
                        "url": product["url"],
                    }
                )
        result_list = flat_variable_list

        # Determine which groups to filter by: use the 'groups' parameter if
        # provided, otherwise fall back to the groups set on the object.
        groups_to_filter = None
        if groups is not None:
            groups_to_filter = groups
        elif self.groups:
            # Extract group names from the list of group dictionaries
            groups_to_filter = [g["name"] for g in self.groups]

        # Apply the group filter if there are any groups to filter by
        if groups_to_filter:
            # Ensure groups_to_filter is a list for set creation
            if isinstance(groups_to_filter, str):
                groups_to_filter = [groups_to_filter]
            group_set = set(groups_to_filter)
            result_list = [v for v in result_list if v.get("group") in group_set]

        if match_in not in ["label", "name", "concept"]:
            print("❌ Error: `match_in` must be either 'label', 'name', or 'concept'.")
            self._filtered_variables_cache = []
            return []

        if patterns:
            pattern_list = [patterns] if isinstance(patterns, str) else patterns
            try:
                regexes = [re.compile(p, re.IGNORECASE) for p in pattern_list]
                result_list = [
                    v
                    for v in result_list
                    if v.get(match_in)
                    and logic(regex.search(v[match_in]) for regex in regexes)
                ]
            except re.error as e:
                print(f"❌ Invalid regex pattern: {e}")
                self._filtered_variables_cache = []
                return []

        # A listing holds each variable of each product once.
        result_list = _unique(result_list, "url", "name")
        self._store_listing("_filtered_variables_cache", result_list)
        return (
            result_list
            if to_dicts
            else sorted(list(set([v["name"] for v in result_list])))
        )

    @_guarded_setter("set_variables")
    def set_variables(
        self,
        names: Optional[Union[str, List[str]]] = None,
    ):
        """
        Sets the active variables for data retrieval.

        Args:
            names (Union[str, List[str]], optional): The name or list of names
                of the variables to set. If None, sets all variables from the
                last `list_variables` call.
        """
        vars_to_set = []
        if names is None:
            vars_to_set = self._current_listing("_filtered_variables_cache")
            if not vars_to_set:
                print(
                    self._listing_missing_message(
                        "_filtered_variables_cache", "list_variables", "variables"
                    )
                )
                self._setter_failed("set_variables")
                return
        else:
            name_list, not_text = self._given_names(
                names, "Variable names",
                "`list_variables(to_dicts=False)` returns the names as text.",
            )
            # An internal listing: the user's own is left as it was.
            with self._keeping_listings("_filtered_variables_cache"):
                all_vars = self.list_variables(to_dicts=True, patterns=None)
            vars_to_set = [v for v in all_vars if v.get("name") in name_list]
            known = {v.get("name") for v in all_vars}
            unknown = [n for n in name_list if n not in known]
            self._warn_unknown("variable named", unknown)
            unknown += not_text
        # A selection holds each variable of each product once.
        vars_to_set = _unique(vars_to_set, "url", "name")
        if not vars_to_set:
            print("❌ Error: No valid variables were found to set.")
            self._setter_failed("set_variables")
            return
        self._setter_succeeded("set_variables")
        # A failed set_groups leaves no group selection behind, so it cannot
        # affect a query for named variables.
        self._setter_succeeded("set_groups")
        self._note_unknown("set_variables", unknown if names is not None else [])
        # Explicit names every selected product must have (see
        # _record_coverage); an argument-less call names none.
        self._explicit_variable_names = (
            [n for n in dict.fromkeys(name_list) if n in known] if names is not None else []
        )
        self.variables = self._collapse_variables(vars_to_set)
        self.call_type = "variable"
        print("✅ Variables set:")
        for var_group in self.variables:
            print(
                f"  - Product: {var_group['product']} (Vintage: {var_group['vintage']})"
            )
            print(f"    Variables: {', '.join(var_group['names'])}")

    @staticmethod
    def _collapse_variables(vars_to_set: List[Dict]) -> List[Dict]:
        """Variable dicts collapsed into one entry per product identity
        (title, vintage, URL), with lists of names, labels and so on."""
        # Collapse the list of variables by product and vintage. This is a crucial
        # step to group all variables that can be requested in a single API call,
        # as each call is specific to one product/vintage.
        collapsed_vars = {}
        for var_info in vars_to_set:
            key = (var_info["product"], tuple(var_info["vintage"]), var_info["url"])
            if key not in collapsed_vars:
                collapsed_vars[key] = {
                    "product": var_info["product"],
                    "vintage": var_info["vintage"],
                    "url": var_info["url"],
                    "names": [],
                    "labels": [],
                    "values": [],
                    "types": [],
                    "attributes": [],
                    "sugg_wgts": [],
                }
            for collapsed, granular in zip(
                ["names", "labels", "values", "types", "attributes", "sugg_wgts"],
                ["name", "label", "values", "type", "attributes", "sugg_wgt"],
            ):
                collapsed_vars[key][collapsed].append(var_info[granular])
        return list(collapsed_vars.values())

    def _create_params(self):
        """
        Internal method to combine set geos, variables, and/or groups into API parameters.

        This method joins the user-selected geographies with either selected
        variables or a single selected group, based on matching product and vintage.
        This creates the final parameter sets for `get_data`.

        The logic handles two main scenarios:
        1. The user has explicitly set variables via `set_variables()`.
        2. The user has set groups via `set_groups()` and expects the library to
           fetch all variables within those groups. This is only valid if exactly
           one group is specified per product/vintage combination.
        This creates the final parameter sets for `get_data`.

        `self.params` always starts empty, so the parameters of an earlier
        query can never survive. Returns None, or the reason no parameters
        could be created.
        """
        self.params = []  # Reset params
        self._unmatched_groups = {}

        if not self.geos:
            print("❌ Error: Geographies must be set before creating parameters.")
            return "no geographies are set (use `set_geos()`)"

        micro_indicators = {
            p["url"]: p.get("is_microdata", False) for p in self.products
        }

        # Case 1: Variables are set (standard behavior)
        if self.variables and not self.call_type == "group":
            for geo in self.geos:
                for var_group in self.variables:
                    if (
                        geo["product"] == var_group["product"]
                        and geo["vintage"] == var_group["vintage"]
                        and geo["url"] == var_group["url"]
                    ):
                        # Combine the geography and variable information into a single
                        # parameter dictionary.
                        self.params.append(
                            {
                                "product": geo["product"],
                                "vintage": geo["vintage"],
                                "sumlev": geo["sumlev"],
                                "desc": geo["desc"],
                                "requires": geo.get("requires"),
                                "wildcard": geo.get("wildcard"),
                                "optionalWithWCFor": geo.get("optionalWithWCFor"),
                                "names": var_group["names"],
                                "labels": var_group["labels"],
                                "values": var_group["values"],
                                "types": var_group["types"],
                                "attributes": var_group["attributes"],
                                "url": geo["url"],
                                "is_microdata": micro_indicators[geo["url"]],
                            }
                        )

        # Case 2: No variables, but exactly one group is set per vintage * geo
        elif self.groups:
            # First, verify that exactly one group is set for each product URL.
            # The Census API's `group()` parameter can only handle one group at a time.
            groups_by_url = defaultdict(set)
            for group in self.groups:
                groups_by_url[group["url"]].add(group["name"])

            # Check if any product/vintage has more than one group selected.
            # This is invalid because we can only request one 'group()' per API call.
            if any(len(names) > 1 for names in groups_by_url.values()):
                print(
                    "❌ Error: You must set variables if any set product has more than 1 set group."
                )
                return "more than one group is set for a product, and no variables are set"

            # An internal call: its outcome must not change which of the
            # user's own setter calls are marked as failed. The variables of
            # an earlier run are never reused: they are listed afresh, and
            # each group's are found by product identity, not list position.
            failed_setters = list(self._failed_setters)
            unknown_names = dict(self._unknown_names)
            self.variables = []
            try:
                # The user's variables listing is left as it was.
                with self._keeping_listings("_filtered_variables_cache"):
                    listed = self.list_variables()
                    self.set_variables()
            finally:
                self._failed_setters = failed_setters
                self._unknown_names = unknown_names
            self.call_type = "group"
            by_group = defaultdict(list)
            for var in listed:
                identity = (var["product"], tuple(var["vintage"]), var["url"], var["group"])
                by_group[identity].append(var)

            unmatched = {}
            for geo in self.geos:
                for group in self.groups:
                    if (
                        geo["product"] == group["product"]
                        and geo["vintage"] == group["vintage"]
                        and geo["url"] == group["url"]
                    ):
                        found = by_group.get(
                            (group["product"], tuple(group["vintage"]), group["url"], group["name"])
                        )
                        if not found:
                            unmatched[(group["url"], group["name"])] = group
                            continue
                        group_vars = self._collapse_variables(found)[0]
                        self.params.append(
                            {
                                "product": geo["product"],
                                "vintage": geo["vintage"],
                                "sumlev": geo["sumlev"],
                                "desc": geo["desc"],
                                "requires": geo.get("requires"),
                                "wildcard": geo.get("wildcard"),
                                "optionalWithWCFor": geo.get("optionalWithWCFor"),
                                "group_name": group["name"],
                                "names": group_vars["names"],
                                "labels": group_vars["labels"],
                                "values": group_vars["values"],
                                "types": group_vars["types"],
                                "attributes": group_vars["attributes"],
                                "url": geo["url"],
                                "is_microdata": micro_indicators[geo["url"]],
                            }
                        )
            # A product left without parameters is recorded by the coverage
            # check in _get_data; this says why.
            self._unmatched_groups = {url: name for (url, name) in unmatched}

        # Case 3: Invalid state
        else:
            print(
                "❌ Error: You must set variables (using `set_variables`) OR set exactly one group (using `set_groups`) before getting data."
            )
            return "no variables or group are set (use `set_variables()` or `set_groups()`)"

        if not self.params:
            print(
                "⚠️ Warning: No matching product-vintage combinations found between set geos and variables/groups."
            )
            return "no set geography matches the product and vintage of the set variables or groups"
        else:
            print(
                f"✅ Parameters created for {len(self.params)} geo-variable/group combinations."
            )

    def _get_parent_geo_combinations(
        self,
        base_url: str,
        required_geos: List[str],
        current_in_clause: Dict = {},
        timeout: int = 30,
        max_workers: Optional[int] = None,
    ) -> List[Dict]:
        """
        Recursively fetches all valid combinations of parent geographies.

        For aggregate data, if a geography requires parent geos (e.g., a county
        requires a state), this method fetches all possible parent FIPS codes
        to build the necessary `in` clauses for the final data query.

        Args:
            base_url (str): The base API URL for the product.
            required_geos (List[str]): A list of parent geo levels to fetch.
            current_in_clause (Dict): The `in` clause built so far in the recursion.
            timeout (int): Request timeout in seconds.
            max_workers (int, optional): Max concurrent threads for fetching.

        Returns:
            List[Dict]: A list of dictionaries, where each dict is a valid `in` clause for a data request.

        Strategy: This is a recursive function.
        - Base Case: If there are no more required geographies to fetch, return the
          `in` clause that has been built up so far.
        - Recursive Step: Fetch all FIPS codes for the current level of geography.
          Then, for each FIPS code, make a recursive call to fetch the next level down.
        """
        if not required_geos:
            return [current_in_clause]
        level_to_fetch = required_geos[0]
        remaining_levels = required_geos[1:]
        params = {"get": "NAME", "for": f"{level_to_fetch}:*"}
        if current_in_clause:
            in_parts = []
            for k, v in current_in_clause.items():
                if isinstance(v, list):
                    in_parts.append(f"{k}:{','.join(v)}")
                else:
                    in_parts.append(f"{k}:{v}")
            params["in"] = " ".join(in_parts)
        def discovery_failure(status, kind, why, failed_params=params):
            self._record_failure(
                "discovery", base_url, failed_params, status, kind,
                f"parent geography discovery failed ({why}), "
                "so the calls beneath it were not planned",
            )

        # Nothing is printed per call: a failure here is recorded and reported
        # once by get_data. A reply is used only if it is an HTTP 200 table
        # that has the level asked for; HTTP 204 (or a header-only table) is
        # the API's confirmed "none here", not a failure.
        try:
            data, status, failure, _ = self._fetch_json(base_url, params, timeout)
        except Exception as exc:
            discovery_failure(
                None, "exception",
                f"unexpected error: {_redact(type(exc).__name__)}: {_short_text(str(exc))}",
            )
            return []
        if failure is not None:
            discovery_failure(failure["status"], failure["kind"], failure["reason"])
            return []
        if status == 204:
            self._discovery_confirmed_empty = True
            return []
        if status != 200:
            discovery_failure(status, "unexpected_status", f"unexpected HTTP status {status}")
            return []
        problem = _table_problem(data, (level_to_fetch,))
        if problem is not None:
            discovery_failure(status, "malformed_reply", problem)
            return []
        if len(data) < 2:
            self._discovery_confirmed_empty = True
            return []
        fips_index = [name.lower() for name in data[0]].index(level_to_fetch.lower())

        codes = []
        for row in data[1:]:
            code = row[fips_index]
            if _is_geo_code(code):
                codes.append(code)
            else:
                # The value itself is never repeated: it may not be a code at all.
                discovery_failure(
                    status, "invalid_code",
                    f"a '{level_to_fetch}' value in the reply is not a geography code "
                    f"({_GEO_CODE_TEXT})",
                )
        codes = list(dict.fromkeys(codes))
        if not remaining_levels:
            return [{**current_in_clause, level_to_fetch: code} for code in codes]

        all_combinations = []
        # Use a ThreadPoolExecutor to fetch combinations for the next level in parallel,
        # significantly speeding up discovery for deep geographic hierarchies.
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_clause = {
                executor.submit(
                    _carry_run(self._get_parent_geo_combinations),
                    base_url,
                    remaining_levels,
                    {**current_in_clause, level_to_fetch: code},
                    timeout=timeout,
                    max_workers=max_workers,
                ): {**current_in_clause, level_to_fetch: code}
                for code in codes
            }
            for future in as_completed(future_to_clause):
                try:
                    all_combinations.extend(future.result())
                except Exception as exc:
                    clause = future_to_clause[future]
                    discovery_failure(
                        None, "exception",
                        f"unexpected error: {_redact(type(exc).__name__)}: "
                        f"{_short_text(str(exc))}",
                        {"within": clause},
                    )
        return all_combinations

    def _get_gdf_from_url(
        self,
        layer_id: int,
        where_clause: str,
        service: str = "TIGERweb/tigerWMS_Current",
        timeout: int = None,
        offset: int = None,
        n_records: int = None,
        count_only: bool = False,
    ) -> Union["gpd.GeoDataFrame", int]:
        """
        Fetches geographic polygons or a feature count from the US Census TIGERweb REST API.

        Args:
            layer_id (int): The numeric ID for the desired geography layer.
            where_clause (str): An SQL-like clause to filter the geographies.
            service (str): The name of the TIGERweb map service to query.
            timeout (int, optional): Request timeout in seconds.
            offset (int, optional): The starting record offset for pagination.
            n_records (int, optional): The number of records to return per page.
            count_only (bool): If True, returns only the count of matching records.

        Returns:
            If count_only is True, returns an integer count. Otherwise, returns a GeoDataFrame with the requested geometries.
        """
        import geopandas as gpd

        API_URL = f"https://tigerweb.geo.census.gov/arcgis/rest/services/{service}/MapServer/{layer_id}/query"

        params = {
            "where": where_clause,
            "outFields": "GEOID,NAME",
            "outSR": "4326",
            "f": "geojson",
            "returnGeometry": "true" if not count_only else "false",
            "returnCountOnly": str(count_only).lower(),
            "resultOffset": offset,
            "resultRecordCount": n_records,
            "timeout": timeout,
        }
        # Filter out None values before making the request
        params = {k: v for k, v in params.items() if v is not None}

        try:
            response = self._request_with_retry(API_URL, params=params)
            response.raise_for_status()
            json_response = response.json()

            if count_only:
                return json_response.get("count", 0)

            return gpd.GeoDataFrame.from_features(json_response["features"])

        except requests.exceptions.RequestException as e:
            print(f"❌ HTTP Request failed: {e}")
        except (KeyError, ValueError) as e:
            print(f"❌ Failed to parse response JSON: {e}")
            print(f"   Server Response: {response.text[:200]}...")

        return gpd.GeoDataFrame() if not count_only else 0

    def _get_gdf_from_url_with_status(
        self,
        layer_id: int,
        where_clause: str,
        service: str = "TIGERweb/tigerWMS_Current",
        timeout: int = None,
        offset: int = None,
        n_records: int = None,
        count_only: bool = False,
    ) -> Tuple[Union["gpd.GeoDataFrame", int], Optional[int]]:
        """
        Fetches geographic data from TIGERweb, returning status code for retry logic.

        This variant of _get_gdf_from_url returns a tuple of (result, status_code)
        to enable retry logic to distinguish between retryable server errors
        (429, 5xx) and non-retryable client errors (4xx). Connection errors
        return status_code=None, which should also be treated as retryable.

        Args:
            layer_id (int): The numeric ID for the desired geography layer.
            where_clause (str): An SQL-like clause to filter the geographies.
            service (str): The name of the TIGERweb map service to query.
            timeout (int, optional): Request timeout in seconds.
            offset (int, optional): The starting record offset for pagination.
            n_records (int, optional): The number of records to return per page.
            count_only (bool): If True, returns only the count of matching records.

        Returns:
            Tuple of (result, status_code). Result is either an int (count) or GeoDataFrame. status_code is None for connection errors.
        """
        import geopandas as gpd

        API_URL = f"https://tigerweb.geo.census.gov/arcgis/rest/services/{service}/MapServer/{layer_id}/query"

        params = {
            "where": where_clause,
            "outFields": "GEOID,NAME",
            "outSR": "4326",
            "f": "geojson",
            "returnGeometry": "true" if not count_only else "false",
            "returnCountOnly": str(count_only).lower(),
            "resultOffset": offset,
            "resultRecordCount": n_records,
            "timeout": timeout,
        }
        params = {k: v for k, v in params.items() if v is not None}
        empty = gpd.GeoDataFrame() if not count_only else 0
        malformed = {
            "kind": "malformed_reply",
            "status": 200,
            "reason": "TIGERweb reply was not valid JSON or lacked the expected "
            + ("'count'" if count_only else "'features'"),
        }
        # The detail of any failure is left for the caller in a thread-local
        # slot (see _call_with_outcome); the return values are unchanged.
        _set_outcome(None)
        status_code = None
        try:
            response = self._request_with_retry(API_URL, params=params, timeout=timeout or 30)
            status_code = response.status_code
            response.raise_for_status()
            if status_code != 200:
                # Any other 2xx (such as a 206 partial reply) is not used.
                _set_outcome(
                    {
                        "kind": "unexpected_status",
                        "status": status_code if isinstance(status_code, int) else None,
                        "reason": f"unexpected HTTP status {status_code} from TIGERweb; "
                        "the reply was not used",
                    }
                )
                return empty, status_code
            json_response = response.json()

            # TIGERweb answers some failures with HTTP 200 and an error object.
            error_reason = _tigerweb_error(json_response)
            if error_reason is not None:
                code = status_code if isinstance(status_code, int) else None
                _set_outcome(
                    {"kind": "error_object", "status": code, "reason": error_reason}
                )
                return empty, status_code

            if count_only:
                if not isinstance(json_response, dict) or "count" not in json_response:
                    _set_outcome(malformed)
                    return 0, status_code
                count = json_response["count"]
                if not _is_count(count):
                    _set_outcome(
                        {
                            "kind": "malformed_reply",
                            "status": status_code if isinstance(status_code, int) else None,
                            "reason": "TIGERweb count was not a non-negative integer "
                            f"({_short_text(repr(count), 40)})",
                        }
                    )
                    return 0, status_code
                return count, status_code

            gdf = gpd.GeoDataFrame.from_features(json_response["features"])
            # Whether TIGERweb says more records exist beyond this page; the
            # caller checks that a later page followed.
            properties = json_response.get("properties")
            gdf.attrs["exceededTransferLimit"] = bool(
                json_response.get("exceededTransferLimit")
                or (
                    isinstance(properties, dict)
                    and properties.get("exceededTransferLimit")
                )
            )
            return gdf, status_code

        except requests.exceptions.JSONDecodeError:
            # Returned as before (status None, so it is retried), but recorded
            # as a malformed reply if it is still failing at the end.
            _set_outcome(malformed)
            return empty, None
        except requests.exceptions.RequestException as e:
            failure = self._describe_request_error(API_URL, e)
            _set_outcome(failure)
            status_code = e.response.status_code if e.response is not None else None
            if isinstance(status_code, int) and 300 <= status_code < 400:
                print(f"❌ HTTP Request failed: {e}")
            return empty, status_code
        except (KeyError, ValueError, TypeError, AttributeError):
            # JSON parse error - treat as non-retryable (likely bad response format)
            _set_outcome(malformed)
            return empty, 200

    def _retry_or_record(
        self,
        stage: str,
        failed: List[Dict],
        total: int,
        retry_count: int,
        current_workers: Optional[int],
        auto_retry: bool,
        max_retries: int,
        min_workers: int,
        what: str,
        exceeded: str,
        max_workers: Optional[int] = None,
    ):
        """Decide what happens to a pass's retryable failures.

        Retryable failures are retried, whatever share of the pass failed,
        while `auto_retry` is on and the retry budget lasts; workers are
        halved (to no fewer than `min_workers`) only when more than 10% of
        the pass failed, and never raised above the caller's `max_workers`
        (None means the thread pool's default size). Whatever is still
        failing at the end is recorded.

        Each entry may carry `attempts`: the HTTP requests actually sent for
        that task so far, over all passes. A pass is one batch attempt; within
        a pass, _request_with_retry itself retries connection errors (up to
        3 times), so a task can be sent more often than it has passes. The
        reasons recorded say how many requests were really sent.

        Returns (tasks to run next, retry_count, current_workers).
        """
        if not failed:
            return [], retry_count, current_workers
        if auto_retry and retry_count < max_retries:
            retry_count += 1
            backoff_time = 2 ** retry_count
            if len(failed) / total > 0.1:
                # Reduce workers by 50%, but don't go below minimum, and
                # never above what the caller allowed.
                default_workers = min(32, (os.cpu_count() or 1) + 4)
                ceiling = max_workers if max_workers is not None else default_workers
                current = current_workers if current_workers is not None else ceiling
                current_workers = max(1, min(ceiling, max(min_workers, current // 2)))
                action = (
                    f"reducing workers to {current_workers} and waiting {backoff_time}s..."
                )
            else:
                action = f"waiting {backoff_time}s..."
            print(
                f"⚠️ {len(failed)}/{total} {what}. "
                f"Batch retry {retry_count}/{max_retries}: {action}"
            )
            time.sleep(backoff_time)
            return [entry["task"] for entry in failed], retry_count, current_workers

        passes = retry_count + 1
        pass_words = f"{passes} batch pass{'es' if passes != 1 else ''}"
        if auto_retry:
            print(
                f"❌ Maximum batch retries ({max_retries}) exceeded{exceeded}. "
                f"{len(failed)} requests could not be completed."
            )

        def note_for(sent):
            times = f"sent {sent} time{'s' if sent != 1 else ''}"
            inner = (
                "; connection errors are also retried within each pass"
                if sent > passes
                else ""
            )
            if auto_retry:
                if sent:
                    return f"retries exhausted: {times} over {pass_words}{inner}"
                return f"retries exhausted after {pass_words}"
            if sent > 1:
                return (
                    f"no batch retry (auto_retry=False), but {times}: connection "
                    "errors are retried within a request"
                )
            if sent == 1:
                return f"{times}; not retried (auto_retry=False)"
            return "no batch retry (auto_retry=False)"

        for entry in failed:
            note = note_for(entry.get("attempts") or 0)
            failure = entry["failure"]
            status = entry["status"]
            if failure is not None:
                kind, reason = failure["kind"], failure["reason"]
                status = failure["status"] if failure["status"] is not None else status
            elif status is None:
                kind, reason = "connection_error", "connection failed or timed out"
            else:
                kind, reason = "server_error", f"HTTP {status} server error"
            self._record_failure(
                stage,
                entry["url"],
                entry["params"],
                status,
                kind,
                f"{reason}; {note}",
                entry["param_index"],
            )
        return [], retry_count, current_workers

    def _data_fetching(
        self,
        tasks: List[Tuple[str, Dict, Dict]] = None,
        max_workers: Optional[int] = None,
        timeout: Optional[int] = None,
        auto_retry: bool = True,
        max_retries: int = 3,
        min_workers: int = 5,
        dedupe_rows: frozenset = frozenset(),
    ):
        """
        Takes data API tasks and runs them in a thread pool with adaptive retry.

        When server errors (429, 5xx) or connection errors are detected, this
        method automatically (see `_retry_or_record`):
        1. Waits with exponential backoff
        2. Reduces worker count by 50% when more than 10% of a pass failed
        3. Retries failed requests, up to `max_retries` passes

        Every task ends as data, an empty result (a header-only reply or HTTP
        204), or a record in `self.failures`. A reply is used only if it is
        an HTTP 200 table (see `_table_problem`) that has every column the call
        named, a column of any requested group, and the geography asked for
        (see `_geography_problem`); anything else is a failure and none of its
        rows are kept. Handling one reply never affects another: an
        exception while validating or stacking a reply is recorded against
        that request.

        Args:
            tasks: List of (url, params, context) tuples for API calls.
            max_workers: Size limit of this thread pool (geometry has its own).
            timeout: Request timeout in seconds.
            auto_retry: If True, automatically retry on server errors.
            max_retries: Maximum batch passes that retry what failed.
            min_workers: Floor for worker reduction (won't go below this).
            dedupe_rows: Indices of the parameter sets in which a row
                identical in every column to one already stacked is dropped
                (aggregate data queried with more than one `within` clause,
                whose clauses can overlap). One line reports how many.
        """
        seen_rows = defaultdict(set)  # param index -> keys of rows stacked
        dropped_rows = [0]
        results_aggregator = {
            i: {"schema": None, "data": []} for i in range(len(self.params))
        }

        pending_tasks = list(tasks)
        current_workers = max_workers
        retry_count = 0
        # Requests actually sent per task, over all passes (keyed by id: the
        # same task tuple is resubmitted on retry).
        sent_by_task = defaultdict(int)

        def stack(url, params, param_index, data, status_code):
            """Validate one reply and stack its rows; record it if unusable."""
            if status_code == 204:
                return  # the API's "valid query, no data"
            if status_code != 200:
                self._record_failure(
                    "data", url, params, status_code, "unexpected_status",
                    f"unexpected HTTP status {status_code}; the reply was not used",
                    param_index,
                )
                return
            problem = _table_problem(data, _requested_names(params))
            if problem is None:
                param = (
                    self.params[param_index]
                    if isinstance(param_index, int) and 0 <= param_index < len(self.params)
                    else None
                )
                problem = _group_problem(params, data[0], param)
            if problem is None:
                problem = _geography_problem(params, data[0], data[1:])
            if problem is not None:
                self._record_failure(
                    "data", url, params, status_code, "malformed_reply",
                    problem, param_index,
                )
                return
            if len(data) < 2:
                return  # a header-only table: no data
            header, body = data[0], data[1:]
            aggregate = results_aggregator[param_index]
            schema = aggregate["schema"]
            # The rows to add are built in full before anything is stored,
            # so a reply that fails half way adds nothing.
            order = None if schema is None or header == schema else _realign_order(header, schema)
            if schema is None or header == schema:
                new_rows = list(body)
            elif order is not None:
                # Same columns in another order: realign by name (repeated
                # names, such as NAME and GEO_ID in a group call, by occurrence).
                new_rows = [[row[j] for j in order] for row in body]
            else:
                self._record_failure(
                    "data", url, params, status_code, "schema_mismatch",
                    "reply columns differ from the first reply for this "
                    f"query (expected {_short_text(str(schema), 120)}, got "
                    f"{_short_text(str(header), 120)}); rows not stacked",
                    param_index,
                )
                return
            if param_index in dedupe_rows:
                seen, new_keys, kept = seen_rows[param_index], set(), []
                for row in new_rows:
                    row_key = _row_key(row)
                    if row_key in seen or row_key in new_keys:
                        continue
                    new_keys.add(row_key)
                    kept.append(row)
                dropped_rows[0] += len(new_rows) - len(kept)
                seen.update(new_keys)
                new_rows = kept
            if schema is None:
                aggregate["schema"] = list(header)
            aggregate["data"].extend(new_rows)

        while pending_tasks:
            # Retryable failures of this pass, as entries for _retry_or_record
            failed_tasks = []

            with ThreadPoolExecutor(max_workers=current_workers) as executor:
                future_to_task = {
                    executor.submit(
                        _carry_run(_call_counted),
                        self._get_json_from_url_with_status,
                        task[0],
                        task[1],
                        timeout,
                    ): task
                    for task in pending_tasks
                }

                for future in as_completed(future_to_task):
                    task = future_to_task[future]
                    url, params, context = task
                    param_index = context["param_index"]

                    try:
                        (data, status_code), failure, sent = future.result()
                    except Exception as exc:
                        self._record_failure(
                            "data", url, params, None, "exception",
                            f"unexpected error: {_redact(type(exc).__name__)}: "
                            f"{_short_text(str(exc))}",
                            param_index,
                        )
                        continue
                    sent_by_task[id(task)] += sent

                    try:
                        # Server overload (429, 5xx) and connection errors
                        # (status_code is None) are retryable.
                        if status_code in _RETRYABLE_STATUS_CODES or status_code is None:
                            failed_tasks.append(
                                {
                                    "task": task,
                                    "url": url,
                                    "params": params,
                                    "param_index": param_index,
                                    "status": status_code,
                                    "failure": failure,
                                    "attempts": sent_by_task[id(task)],
                                }
                            )
                        elif failure is not None:
                            self._record_failure(
                                "data", url, params, failure["status"], failure["kind"],
                                failure["reason"] + _sent_note(sent_by_task[id(task)]),
                                param_index,
                            )
                        elif isinstance(status_code, int) and status_code >= 300:
                            self._record_failure(
                                "data", url, params, status_code, "http_error",
                                f"HTTP {status_code}" + _sent_note(sent_by_task[id(task)]),
                                param_index,
                            )
                        else:
                            stack(url, params, param_index, data, status_code)
                    except Exception as exc:
                        # Contained: this request is recorded, the others'
                        # rows are kept.
                        self._record_failure(
                            "data", url, params, None, "exception",
                            "unexpected error handling the reply: "
                            f"{_redact(type(exc).__name__)}: {_short_text(str(exc))}",
                            param_index,
                        )

            pending_tasks, retry_count, current_workers = self._retry_or_record(
                "data",
                failed_tasks,
                len(pending_tasks),
                retry_count,
                current_workers,
                auto_retry=auto_retry,
                max_retries=max_retries,
                min_workers=min_workers,
                what="requests failed with server errors",
                exceeded="",
                max_workers=max_workers,
            )

        # After all tasks are complete, attach the aggregated data to self.params
        print("✅ Data fetching complete. Stacking results.")
        if dropped_rows[0]:
            n = dropped_rows[0]
            print(
                f"ℹ️ Dropped {n} duplicate row{'s' if n != 1 else ''}: overlapping "
                "`within` clauses returned the same geography more than once."
            )
        for i, param in enumerate(self.params):
            aggregated_result = results_aggregator[i]
            if aggregated_result["schema"]:
                param["schema"] = aggregated_result["schema"]
                param["data"] = aggregated_result["data"]
            else:
                # Ensure 'data' key exists, even if empty, for downstream consistency.
                param["data"] = []

    def _geometry_fetching(
        self,
        tasks: List[Dict],
        max_workers: Optional[int] = None,
        timeout: Optional[int] = None,
        verbose: bool = False,
        auto_retry: bool = True,
        max_retries: int = 3,
        min_workers: int = 5,
    ):
        """
        Takes TIGERweb tasks, handles pagination, and fetches geometries in a thread pool.

        This method uses an iterative approach for pagination to avoid Python's
        recursion depth limits, which is safer for queries that could return
        many thousands of features.

        When server errors (429, 5xx) or connection errors are detected, this method
        automatically:
        1. Waits with exponential backoff
        2. Reduces worker count by 50%
        3. Retries failed requests

        Strategy:
        1. For each initial task, make a pre-flight request to get the total count
           of geometries. These requests are run concurrently.
        2. Based on the count, calculate how many paginated requests are needed.
        3. Create a list of all sub-tasks (one for each page).
        4. Execute all sub-tasks concurrently in a thread pool with retry logic.
        5. Compare the distinct features (by GEOID) each task received with its
           count: a shortfall, or a last page flagged `exceededTransferLimit`,
           is a recorded failure. Aggregate the GeoDataFrames, each GEOID once
           per parameter set, and attach them to the item in `self.params`.

        A count that is not a non-negative integer is a recorded failure, and
        an exception handling one reply is recorded against that request.
        """
        # This will hold all the individual page-fetching tasks
        paginated_tasks = []

        RECORDS_PER_PAGE = 1000

        if not tasks:
            return

        import pandas as pd
        import geopandas as gpd

        if verbose:
            print("ℹ️ Pre-querying for geometry counts to determine pagination...")

        # Step 1 & 2: Concurrently pre-flight requests to get counts and create paginated tasks
        # Pre-flight requests also use retry logic
        pending_preflight = list(tasks)
        current_workers = max_workers
        retry_count = 0

        def tiger_url(service, layer_id):
            return (
                "https://tigerweb.geo.census.gov/arcgis/rest/services/"
                f"{service}/MapServer/{layer_id}/query"
            )

        def tiger_failure(stage_failed, entry_url, entry_params, param_index, status, failure,
                          sent=0):
            """Record a non-retryable TIGERweb failure (or a mock's bare status)."""
            if failure is not None:
                kind, reason = failure["kind"], failure["reason"]
                status = failure["status"] if failure["status"] is not None else status
            else:
                kind, reason = "http_error", f"HTTP {status}"
            self._record_failure(
                "geometry", entry_url, entry_params, status, kind,
                f"{reason} ({stage_failed}){_sent_note(sent)}", param_index,
            )

        # Reconciliation state. A geometry task is identified by what it asks
        # TIGERweb for; its pre-flight count is compared with the distinct
        # features its pages actually returned.
        expected = {}  # task key -> count
        planned_offsets = {}  # task key -> offsets planned
        received_pages = defaultdict(dict)  # task key -> {offset: GeoDataFrame}
        geometry_param_indices = set()
        sent_by_task = defaultdict(int)

        def task_key(param_index, service, layer_id, where_clause):
            return (param_index, service, layer_id, where_clause)

        while pending_preflight:
            failed_preflight = []

            with ThreadPoolExecutor(max_workers=current_workers) as executor:
                future_to_task = {
                    executor.submit(
                        _carry_run(_call_counted),
                        self._get_gdf_from_url_with_status,
                        layer_id=task["layer_id"],
                        where_clause=task["where_clause"],
                        service=task["map_server"],
                        timeout=timeout,
                        count_only=True,
                    ): task
                    for task in pending_preflight
                }

                for future in as_completed(future_to_task):
                    task = future_to_task[future]
                    where_clause = task["where_clause"]
                    entry_url = tiger_url(task["map_server"], task["layer_id"])
                    entry_params = {"where": where_clause, "returnCountOnly": "true"}
                    try:
                        (total_records, status_code), failure, sent = future.result()
                    except Exception as exc:
                        self._record_failure(
                            "geometry", entry_url, entry_params, None, "exception",
                            f"unexpected error during the geometry count: "
                            f"{_redact(type(exc).__name__)}: {_short_text(str(exc))}",
                            task["param_index"],
                        )
                        continue
                    sent_by_task[id(task)] += sent

                    try:
                        geometry_param_indices.add(task["param_index"])
                        # Check if this is a retryable error
                        if status_code in _RETRYABLE_STATUS_CODES or status_code is None:
                            failed_preflight.append(
                                {
                                    "task": task,
                                    "url": entry_url,
                                    "params": entry_params,
                                    "param_index": task["param_index"],
                                    "status": status_code,
                                    "failure": failure,
                                    "attempts": sent_by_task[id(task)],
                                }
                            )
                            continue

                        if failure is not None or (
                            isinstance(status_code, int) and status_code >= 300
                        ):
                            tiger_failure(
                                "geometry count", entry_url, entry_params,
                                task["param_index"], status_code, failure,
                                sent_by_task[id(task)],
                            )
                            continue

                        if not _is_count(total_records):
                            self._record_failure(
                                "geometry", entry_url, entry_params, status_code,
                                "malformed_reply",
                                "TIGERweb count was not a non-negative integer "
                                f"({_short_text(repr(total_records), 40)}); "
                                "no geometry was fetched for this scope",
                                task["param_index"],
                            )
                            continue

                        if total_records == 0:
                            if verbose:
                                print(
                                    "  - No geometries found for WHERE "
                                    f"'{_short_text(where_clause, 60)}'. Skipping."
                                )
                            continue

                        if verbose:
                            print(
                                f"  - Found {total_records} geometries for WHERE "
                                f"'{_short_text(where_clause, 60)}'. Building paginated tasks."
                            )

                        key = task_key(
                            task["param_index"], task["map_server"], task["layer_id"],
                            where_clause,
                        )
                        if key in expected:
                            continue  # the same request, already planned
                        expected[key] = total_records
                        # Step 3: Create sub-tasks for each page
                        offsets = list(range(0, total_records, RECORDS_PER_PAGE))
                        planned_offsets[key] = offsets
                        for offset in offsets:
                            paginated_tasks.append(
                                {
                                    "param_index": task["param_index"],
                                    "layer_id": task["layer_id"],
                                    "where_clause": where_clause,
                                    "service": task["map_server"],
                                    "offset": offset,
                                    "n_records": RECORDS_PER_PAGE,
                                    "key": key,
                                }
                            )
                    except Exception as exc:
                        self._record_failure(
                            "geometry", entry_url, entry_params, None, "exception",
                            "unexpected error handling the geometry count: "
                            f"{_redact(type(exc).__name__)}: {_short_text(str(exc))}",
                            task["param_index"],
                        )

            # Retry what failed, or record it
            pending_preflight, retry_count, current_workers = self._retry_or_record(
                "geometry",
                failed_preflight,
                len(pending_preflight),
                retry_count,
                current_workers,
                auto_retry=auto_retry,
                max_retries=max_retries,
                min_workers=min_workers,
                what="pre-flight requests failed",
                exceeded=" for pre-flight",
                max_workers=max_workers,
            )

        if not paginated_tasks and verbose:
            print("ℹ️ No paginated geometry tasks to execute.")

        # Step 4: Execute all paginated tasks concurrently with retry logic
        if paginated_tasks and verbose:
            print(
                f"ℹ️ Fetching geometries across {len(paginated_tasks)} paginated calls..."
            )

        pending_tasks = list(paginated_tasks)
        current_workers = max_workers  # Reset workers for this phase
        retry_count = 0

        while pending_tasks:
            failed_tasks = []

            with ThreadPoolExecutor(max_workers=current_workers) as executor:
                future_to_context = {
                    executor.submit(
                        _carry_run(_call_counted),
                        self._get_gdf_from_url_with_status,
                        layer_id=p_task["layer_id"],
                        where_clause=p_task["where_clause"],
                        service=p_task["service"],
                        timeout=timeout,
                        offset=p_task["offset"],
                        n_records=p_task["n_records"],
                    ): p_task
                    for p_task in pending_tasks
                }

                for future in as_completed(future_to_context):
                    context = future_to_context[future]
                    param_index = context["param_index"]
                    entry_url = tiger_url(context["service"], context["layer_id"])
                    entry_params = {
                        "where": context["where_clause"],
                        "resultOffset": context["offset"],
                        "resultRecordCount": context["n_records"],
                    }
                    try:
                        (gdf, status_code), failure, sent = future.result()
                    except Exception as exc:
                        self._record_failure(
                            "geometry", entry_url, entry_params, None, "exception",
                            f"unexpected error fetching geometry: "
                            f"{_redact(type(exc).__name__)}: {_short_text(str(exc))}",
                            param_index,
                        )
                        continue
                    sent_by_task[id(context)] += sent

                    try:
                        # Check if this is a retryable error
                        if status_code in _RETRYABLE_STATUS_CODES or status_code is None:
                            failed_tasks.append(
                                {
                                    "task": context,
                                    "url": entry_url,
                                    "params": entry_params,
                                    "param_index": param_index,
                                    "status": status_code,
                                    "failure": failure,
                                    "attempts": sent_by_task[id(context)],
                                }
                            )
                        elif failure is not None or (
                            isinstance(status_code, int) and status_code >= 300
                        ):
                            tiger_failure(
                                "geometry page", entry_url, entry_params,
                                param_index, status_code, failure,
                                sent_by_task[id(context)],
                            )
                        elif not isinstance(gdf, pd.DataFrame):
                            self._record_failure(
                                "geometry", entry_url, entry_params, status_code,
                                "malformed_reply",
                                "TIGERweb page was not a table of features",
                                param_index,
                            )
                        else:
                            # Kept even when empty: an empty page still counts
                            # as received when reconciling with the count.
                            received_pages[context["key"]][context["offset"]] = gdf
                    except Exception as exc:
                        self._record_failure(
                            "geometry", entry_url, entry_params, None, "exception",
                            "unexpected error handling a geometry page: "
                            f"{_redact(type(exc).__name__)}: {_short_text(str(exc))}",
                            param_index,
                        )

            # Retry what failed, or record it
            pending_tasks, retry_count, current_workers = self._retry_or_record(
                "geometry",
                failed_tasks,
                len(pending_tasks),
                retry_count,
                current_workers,
                auto_retry=auto_retry,
                max_retries=max_retries,
                min_workers=min_workers,
                what="geometry requests failed",
                exceeded=" for geometry fetching",
                max_workers=max_workers,
            )

        def distinct_features(frame):
            """`frame` with only usable features, each GEOID once: a feature
            with no GEOID, or with a null or empty geometry, is dropped."""
            if "GEOID" not in frame.columns:
                return frame.iloc[0:0]
            geoid = frame["GEOID"]
            usable = geoid.notna() & (geoid.astype(str).str.strip() != "")
            if "geometry" in frame.columns:
                shapes = gpd.GeoSeries(frame["geometry"])
                usable &= ~(shapes.isna() | shapes.is_empty).to_numpy()
            else:
                usable &= False
            frame = frame[usable]
            return frame[~frame.duplicated(subset=["GEOID"])]

        # Step 5: reconcile each task with its count, then stack per param.
        frames_by_param = defaultdict(list)
        for key, count in expected.items():
            param_index, service, layer_id, where_clause = key
            entry_url = tiger_url(service, layer_id)
            try:
                pages = received_pages.get(key, {})
                if set(pages) != set(planned_offsets[key]):
                    # A page failed; that failure is already recorded.
                    frames = [pages[o] for o in sorted(pages)]
                    frames_by_param[param_index].extend(f for f in frames if not f.empty)
                    continue
                frames = [pages[o] for o in sorted(pages)]
                last_flagged = bool(frames and frames[-1].attrs.get("exceededTransferLimit"))
                for frame in frames:
                    frame.attrs.pop("exceededTransferLimit", None)
                non_empty = [f for f in frames if not f.empty]
                combined = (
                    distinct_features(pd.concat(non_empty, ignore_index=True))
                    if non_empty
                    else None
                )
                received = 0 if combined is None else len(combined)
                if received < count or last_flagged:
                    reason = (
                        f"TIGERweb counted {count} features but {received} distinct "
                        f"feature{'s were' if received != 1 else ' was'} received"
                    )
                    if last_flagged:
                        reason += "; the last page said more records exist"
                    self._record_failure(
                        "geometry", entry_url, {"where": where_clause}, 200,
                        "incomplete_geometry", f"{reason} (expected {count}, received {received})",
                        param_index,
                    )
                if combined is not None:
                    frames_by_param[param_index].append(combined)
            except Exception as exc:
                self._record_failure(
                    "geometry", entry_url, {"where": where_clause}, None, "exception",
                    "unexpected error checking the geometry received: "
                    f"{_redact(type(exc).__name__)}: {_short_text(str(exc))}",
                    param_index,
                )

        if paginated_tasks:
            print("✅ Geometry fetching complete. Stacking results.")
        for i, param in enumerate(self.params):
            try:
                if frames_by_param.get(i):
                    # Concatenate all the GeoDataFrame pages into a single one,
                    # each GEOID once.
                    combined_gdf = distinct_features(
                        pd.concat(frames_by_param[i], ignore_index=True)
                    )
                    param["geometry"] = gpd.GeoDataFrame(combined_gdf).reset_index(drop=True)
                else:
                    param["geometry"] = gpd.GeoDataFrame()
            except Exception as exc:
                param["geometry"] = gpd.GeoDataFrame()
                self._record_failure(
                    "geometry", None, None, None, "exception",
                    "unexpected error stacking geometry: "
                    f"{_redact(type(exc).__name__)}: {_short_text(str(exc))}",
                    i,
                )

    def _check_geometry_coverage(self, indices) -> None:
        """Record, for each parameter set in `indices` whose geometry was
        planned and fetched, one 'incomplete_geometry' summary if any data row
        has no geometry: no stored feature with the row's identifier (from
        GEO_ID, as `to_gpd` derives it) and a usable geometry. It is recorded
        whatever per-request geometry failures were recorded for that set:
        those say what went wrong, the summary says how much is missing. The
        data is kept either way."""
        for i in sorted(indices):
            if not 0 <= i < len(self.params):
                continue
            param = self.params[i]
            data = param.get("data") or []
            if not data:
                continue
            try:
                schema = param.get("schema") or []
                position = schema.index("GEO_ID") if "GEO_ID" in schema else None
                geometry = param.get("geometry")
                have = set()
                if geometry is not None and "GEOID" in getattr(geometry, "columns", ()):
                    have = {str(g) for g in geometry["GEOID"]}
                missing = []
                for row in data:
                    value = row[position] if position is not None else None
                    identifier = value[9:] if isinstance(value, str) else None
                    if identifier is None or identifier not in have:
                        missing.append(identifier)
                if missing:
                    shown = ", ".join(_short_text(str(m), 30) for m in missing[:5])
                    more = ", ..." if len(missing) > 5 else ""
                    self._record_failure(
                        "geometry", None, None, None, "incomplete_geometry",
                        f"{len(missing)} of {len(data)} data rows have no geometry "
                        "(no feature with the same GEOID and a usable geometry), "
                        f"for example {shown}{more}; the data is kept. TIGERweb can "
                        "answer the same query incompletely: running the query "
                        "again may fill the gaps",
                        i,
                    )
            except Exception as exc:
                self._record_failure(
                    "geometry", None, None, None, "exception",
                    "unexpected error checking geometry coverage: "
                    f"{_redact(type(exc).__name__)}: {_short_text(str(exc))}",
                    i,
                )

    def get_data(
        self,
        within: Union[str, Dict, List[Dict]] = "us",
        max_workers: Optional[int] = 25,
        timeout: int = 30,
        preview_only: bool = False,
        include_names: bool = False,
        include_geoids: bool = False,
        include_attributes: bool = False,
        include_geometry: bool = False,
        in_place: bool = False,
        verbose: bool = False,
        auto_retry: bool = True,
        max_retries: int = 3,
        min_workers: int = 5,
    ) -> "CenDatResponse":
        """
        Retrieves data from the Census API based on the set parameters.

        This is the final method in the chain. It constructs and executes all
        necessary API calls in parallel, aggregates the results, and returns
        a CenDatResponse object for further processing.

        Args:
            within (Union[str, Dict, List[Dict]]): Specifies the geographic
                scope. Can be "us" (default), or a dictionary defining parent
                geographies (e.g., `{'state': '06'}` for California), or a list
                of such dictionaries for multiple scopes.
            max_workers (int, optional): The size limit of each thread pool
                that sends requests. Data and geometry are fetched by two pools
                side by side, so with `include_geometry=True` up to twice this
                many requests can be in flight. The lookup of parent geographies
                opens its own pool for each geography it expands, and these pools
                nest, so a lookup that descends three or more levels can also
                have more than this many requests in flight. Defaults to 25.
            timeout (int): Request timeout in seconds for each API call.
                Defaults to 30.
            preview_only (bool): If True, builds the list of API calls but does
                not execute them. Useful for debugging. Defaults to False.
            auto_retry (bool): If True (default), automatically retry failed
                requests caused by server overload (429, 5xx errors) with
                reduced worker count and exponential backoff.
            max_retries (int): Maximum number of batch passes that retry
                what failed, when auto_retry is enabled. Within each pass, a
                connection error is also retried (up to 3 times) before the
                request counts as failed. Defaults to 3.
            min_workers (int): Minimum number of workers to use when
                retrying. Worker count won't be reduced below this. Defaults to 5.

        Returns:
            CenDatResponse: An object containing the aggregated data from all
                successful API calls. Its `failures` list and `complete` flag
                say whether anything is missing. With `in_place=True` nothing
                is returned; the failures are on `CenDatHelper.failures`.

        When requests fail:
            A failed request does not stop the run and is not silently
            dropped. Retryable failures (HTTP 429, 500, 502, 503 and 504, and
            connection errors) are retried while `auto_retry` is True, up to
            `max_retries` times. Whatever still fails, and every other failure
            (for example an HTTP 400 for an unknown variable, a missing or
            invalid API key, a reply that is not valid JSON or not a usable
            table, a redirect, a failed lookup of parent geographies, or
            fewer geometry features than TIGERweb counted), is recorded as one dict in
            `CenDatResponse.failures`, and `CenDatResponse.complete` is False.
            So are parts of the query that could not be planned: a `within`
            clause that was rejected, geometry that was requested but could
            not be fetched, or a selection from which no API calls could be
            built. At the end of the run, one line is printed per distinct
            reason, followed by a line saying the result is incomplete. The
            data that could be fetched is still returned.

            A reply is used only if it is an HTTP 200 JSON table with a
            header row, rows as long as the header, every column the call
            named (NAME and GEO_ID beside a group too), at least one column
            of a requested group, and the column of the geography level asked
            `for`; where the request named codes (in `for` or `in`), every
            row must hold one of them. HTTP 204 or a header-only table is an
            empty result. Any other reply is recorded, none of its rows are
            used, and the rows of other requests are kept. A geometry
            problem never discards the data: geometry is complete only if
            every data row has a feature with its identifier (from GEO_ID)
            and a usable geometry, else one 'incomplete_geometry' summary
            per parameter set says how many rows have none, alongside any
            per-request geometry failures; it is printed last. TIGERweb can
            answer the same query incompletely, so running the query again
            may fill the gaps.

            `get_data` does not run at all, and returns an empty, incomplete
            response (a 'planning' failure of kind 'failed_selection'), if
            the last call to `set_products`, `set_geos`, `set_groups` or
            `set_variables` failed or raised. A failed setter clears its own
            selection and those that depend on it, and `params`. Calling that setter again
            with valid values lifts the refusal; so does a successful
            `set_products` for every setter, a successful `set_groups` for
            `set_variables`, and a successful `set_variables` for
            `set_groups`.

            The failures of the last run are also kept on
            `CenDatHelper.failures`, which is where to look after
            `in_place=True`.

            Completeness follows the selection: every selected product must
            contribute at least one parameter set (a geography, and variables
            or a group, of its own). A product that contributes none, for
            example because its metadata could not be fetched while a setter
            ran, is a 'planning' failure of kind 'product_not_covered' saying
            what it lacks; and for names given explicitly to `set_variables`,
            each selected product that lacks one is a 'name_not_in_product'
            failure, since its results miss that column. Metadata that could
            not be fetched while only browsing does not, by itself, make a
            run incomplete. Names
            given to `set_products`, `set_geos`, `set_groups` or
            `set_variables` that matched nothing are recorded as
            'unknown_name' failures until that setter next succeeds with
            every name matched, or `set_products` (or, for
            `set_variables`, `set_groups`) succeeds.

            Each record has the keys `stage` ('planning', 'discovery',
            'data' or 'geometry'), `kind`, `url`, `params`, `status`,
            `reason`, `product`, `vintage` and `sumlev`; see
            `CenDatResponse` for every `kind`. No record contains the API
            key.

        Concurrency:
            Calls on one helper are serialized: a `get_data` call made while
            another is running on the same helper (from another thread)
            waits for it to finish. A `get_data` call made from inside a
            running one on the same helper (from the same thread, for
            example in an overridden method, or from one of that run's worker
            threads) is refused at once: it returns an empty, incomplete
            response with a 'planning' failure of kind 'reentrant_call'.
            Each helper object has its own lock, whatever its class defines
            for equality or hashing, so different helpers run side by side.
            A call made from inside a running `get_data` (its thread or one
            of its worker threads) never waits: on another helper that is
            idle it runs normally; on another helper that is running a
            `get_data` of its own it is refused at once, as 'reentrant_call'.
            So helpers that call each other cannot wait for each other
            forever. Calls from ordinary threads wait their turn. A thread
            that is not part of a run, started by code inside the run (for
            example a callback) and waited for there, is an ordinary thread:
            if it calls `get_data` on the running helper, it waits for a run
            that is waiting for it. `list_...` and
            `set_...` calls, and `load_key`, made from another thread while
            `get_data` runs are not synchronized with it.

        Scope codes:
            A code in `within` is text: a non-empty string (codes are
            usually zero-padded, for example "08"), or a list or tuple of
            them. Anything else is an 'invalid_scope' failure. A key that
            restricts some selected geography levels but not others is
            ignored for those others, and a note says so.

        High-level Strategy:
        1. Generate parameter sets by combining set products, geos, and variables/groups.
        2. For each parameter set, determine the necessary API calls based on the `within` clause.
        3. This involves handling microdata vs. aggregate data, and for aggregate data, determining if parent geography discovery or wildcards are needed.
        4. Build a list of all API call tasks (URL + parameters).
        5. If not in preview mode, execute all tasks concurrently using a thread pool.
        6. Aggregate the results and return them in a `CenDatResponse` object.

        Every planned request ends as data, an API-confirmed empty result, or
        a failure record. Failures are reported when the run ends and are kept
        on `CenDatResponse.failures` (with `CenDatResponse.complete`) and, for
        the last run, on `CenDatHelper.failures`.
        """
        arguments = dict(
            within=within,
            max_workers=max_workers,
            timeout=timeout,
            preview_only=preview_only,
            include_names=include_names,
            include_geoids=include_geoids,
            include_attributes=include_attributes,
            include_geometry=include_geometry,
            in_place=in_place,
            verbose=verbose,
            auto_retry=auto_retry,
            max_retries=max_retries,
            min_workers=min_workers,
        )
        lock = _retrieval_lock(self)
        saved = _active_runs()
        if lock in saved:
            return self._refuse_reentry()
        # Only a call made outside every running get_data() may wait for a
        # busy helper. A call made from inside a run (its own thread or one
        # of its workers) takes a free lock or is refused at once, so a
        # thread that holds a lock never waits for another: no cycle of
        # helpers waiting for each other can form.
        # _RunHold takes and gives back the lock and this thread's run
        # marker. The statement is kept on one line on purpose: Python
        # reports no new line between taking them and giving them back, so
        # an interruption (such as KeyboardInterrupt) cannot fall between.
        with _RunHold(lock, saved, wait=not saved) as held: return self._run_held(held, arguments)  # noqa: E501, E701

    def _run_held(self, held: bool, arguments: Dict) -> "CenDatResponse":
        """The body of get_data() once _RunHold has tried the lock: run, or,
        if the lock was busy (only a call made from inside a running
        get_data() does not wait for it), refuse at once."""
        if not held:
            return self._refuse_reentry(
                "get_data() was called on this helper from inside a running "
                "get_data() of another helper, while this helper was running a "
                "get_data() of its own; a call made from inside a running "
                "get_data() does not wait, so it was refused"
            )
        return self._get_data(**arguments)

    def _refuse_reentry(self, reason: Optional[str] = None) -> "CenDatResponse":
        """The answer to get_data() called from inside a running get_data()
        that may not wait: on the same helper (its own thread, or a worker of
        that run), or on a helper that is busy. An empty, incomplete
        response; nothing of any running run is touched."""
        reason = reason or (
            "get_data() was called on this helper from inside its own running "
            "get_data() (from the same thread or one of its workers); it was refused "
            "rather than wait for itself"
        )
        print(f"❌ Error: {reason}.")
        record = _redact_deep(
            {
                "stage": "planning",
                "kind": "reentrant_call",
                "url": None,
                "params": {},
                "status": None,
                "reason": reason,
                "product": None,
                "vintage": None,
                "sumlev": None,
            }
        )
        self._print_failure_report([record])
        return _response([], [record])

    def _get_data(
        self,
        within: Union[str, Dict, List[Dict]] = "us",
        max_workers: Optional[int] = 25,
        timeout: int = 30,
        preview_only: bool = False,
        include_names: bool = False,
        include_geoids: bool = False,
        include_attributes: bool = False,
        include_geometry: bool = False,
        in_place: bool = False,
        verbose: bool = False,
        auto_retry: bool = True,
        max_retries: int = 3,
        min_workers: int = 5,
    ) -> "CenDatResponse":
        """The body of get_data(), run under the helper's retrieval lock."""
        self.failures = []
        # Nothing is planned yet: a refused or failed run leaves no count behind.
        self.n_calls = 0

        # A setter that failed since it last succeeded would leave an earlier
        # selection in place: refuse rather than run a query not asked for.
        if self._failed_setters:
            self.params = []
            clears = {
                "set_products": "",
                "set_geos": ", or `set_products()` to start a new selection",
                "set_groups": ", or `set_variables()` (named variables) or "
                "`set_products()` to start a new selection",
                "set_variables": ", or `set_groups()` (whole-group mode) or "
                "`set_products()` to start a new selection",
            }
            for name in self._failed_setters:
                print(
                    f"❌ Error: The last call to `{name}()` failed, so `get_data()` will "
                    f"not run an earlier selection in its place. Call `{name}()` again "
                    f"with valid values{clears.get(name, '')} first."
                )
                self._record_failure(
                    "planning", None, None, None, "failed_selection",
                    f"the last call to `{name}()` failed; get_data() did not run, so "
                    "that an earlier selection is not used in its place",
                )
            return _response([], self._finish_failures())

        # Group mode, as _create_params decides it: groups set, and no
        # variables other than those of an earlier group-mode run.
        group_mode = bool(self.groups) and not (
            self.variables and self.call_type != "group"
        )
        params_error = self._create_params()
        # A selected product that contributes no parameter set, an explicit
        # variable a product lacks, and names that matched nothing make the
        # result incomplete (see _record_coverage).
        self._record_coverage(group_mode)
        self._record_selection_problems()

        if not self.params:
            print(
                "❌ Error: Could not create parameters. Please set geos and variables."
            )
            self._record_failure(
                "planning", None, None, None, "no_parameters",
                "no parameters could be created: "
                + (params_error or "the selection is incomplete"),
            )
            return _response([], self._finish_failures())

        if include_geometry:
            if find_spec("geopandas") is None or find_spec("pandas") is None:
                print(
                    "❌ GeoPandas and/or Pandas are not installed. Please install them with 'pip install geopandas pandas'"
                )
                self._record_failure(
                    "planning", None, None, None, "missing_dependency",
                    "include_geometry=True needs GeoPandas and pandas, which are not "
                    "installed; nothing was fetched",
                )
                return _response([], self._finish_failures())

            include_geoids = True

            valid_sumlevs_geometry = {
                "020": ["Census Regions"],
                "030": ["Census Divisions"],
                "040": ["States"],
                "050": ["Counties"],
                "060": ["County Subdivisions"],
                "140": ["Census Tracts"],
                "150": ["Census Block Groups"],
                "160": ["Incorporated Places", "Census Designated Places"],
            }

            desc_map = _GEOMETRY_FIELDS

            state_codes = {
                "WA": "53",
                "DE": "10",
                "DC": "11",
                "WI": "55",
                "WV": "54",
                "HI": "15",
                "FL": "12",
                "WY": "56",
                "PR": "72",
                "NJ": "34",
                "NM": "35",
                "TX": "48",
                "LA": "22",
                "NC": "37",
                "ND": "38",
                "NE": "31",
                "TN": "47",
                "NY": "36",
                "PA": "42",
                "AK": "02",
                "NV": "32",
                "NH": "33",
                "VA": "51",
                "CO": "08",
                "CA": "06",
                "AL": "01",
                "AR": "05",
                "VT": "50",
                "IL": "17",
                "GA": "13",
                "IN": "18",
                "IA": "19",
                "MA": "25",
                "AZ": "04",
                "ID": "16",
                "CT": "09",
                "ME": "23",
                "MD": "24",
                "OK": "40",
                "OH": "39",
                "UT": "49",
                "MO": "29",
                "MN": "27",
                "MI": "26",
                "RI": "44",
                "KS": "20",
                "MT": "30",
                "MS": "28",
                "SC": "45",
                "KY": "21",
                "OR": "41",
                "SD": "46",
            }

            url = (
                "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb?f=pjson"
            )

            map_servers = []  # Initialize to empty list
            map_servers_fetched = False

            try:
                response = self._request_with_retry(url)
                response.raise_for_status()
                lookup_kind = "error_object"
                if response.status_code != 200:
                    lookup_kind = "unexpected_status"
                    lookup_error = f"unexpected HTTP status {response.status_code}"
                else:
                    payload = response.json()
                    lookup_error = _tigerweb_error(payload)
                if lookup_error is None:
                    map_servers = [
                        item["name"]
                        for item in payload["services"]
                        if re.search(r"ACS|Census|Current", item["name"])
                    ]
                    map_servers_fetched = True
                    if verbose:
                        print("✅ Successfully fetched map servers.")
                else:
                    print(f"❌ Could not fetch the list of map servers: {lookup_error}")
                    self._record_failure(
                        "geometry", url, {"f": "pjson"}, response.status_code,
                        lookup_kind,
                        f"{lookup_error} (map server list; geometry skipped)",
                    )

            except requests.exceptions.JSONDecodeError:
                print("❌ Could not fetch the list of map servers: the reply was not valid JSON.")
                self._record_failure(
                    "geometry", url, {"f": "pjson"}, response.status_code,
                    "malformed_reply",
                    "reply was not valid JSON (map server list; geometry skipped)",
                )
            except requests.exceptions.RequestException as e:
                print(f"❌ HTTP Request failed: {e}")
                failure = self._describe_request_error(url, e)
                self._record_failure(
                    "geometry", url, {"f": "pjson"}, failure["status"], failure["kind"],
                    f"{failure['reason']} (map server list; geometry skipped)",
                )
            except (KeyError, TypeError, ValueError):
                print("❌ Could not fetch the list of map servers: the reply had no service list.")
                self._record_failure(
                    "geometry", url, {"f": "pjson"}, 200, "malformed_reply",
                    "reply lacked the expected 'services' (map server list; geometry skipped)",
                )

        def tiger_where(items):
            """The TIGERweb WHERE clause for geography `items` (name -> code or
            list of codes), as (clause, None), or (None, why not).

            A "*" code means every value, so it adds no condition. Every other
            code must look like a geography code (see `_is_geo_code`): nothing
            else is ever interpolated into the clause.
            """
            conditions = []
            for key, value in items:
                values = value if isinstance(value, list) else [value]
                values = [str(v) if isinstance(v, int) and not isinstance(v, bool) else v
                          for v in values]
                if "*" in values:
                    continue
                if key not in _GEOMETRY_FIELDS:
                    return None, f"'{_short_text(str(key), 60)}' has no TIGERweb field"
                if not values or not all(_is_geo_code(v) for v in values):
                    return None, (
                        f"a '{key}' code is not a geography code ({_GEO_CODE_TEXT})"
                    )
                # Map the user-facing geo name (e.g., 'state') to the TIGERweb
                # field name (e.g., 'STATE'): "STATE IN ('08','10')".
                quoted = ",".join(f"'{v}'" for v in values)
                conditions.append(f"{_GEOMETRY_FIELDS[key]} IN ({quoted})")
            return (" AND ".join(conditions) if conditions else "1=1"), None

        def refuse_geometry_scope(param_index, scope, why):
            print(f"❌ Skipping geometry for one scope: {why}.")
            self._record_failure(
                "geometry", None, {"within": scope}, None, "invalid_scope",
                f"geometry not fetched for this scope: {why}; data only",
                param_index,
            )

        data_tasks = []
        geo_tasks = []
        # Set when a discovery call is answered "no geographies here" (HTTP
        # 204 or a header-only table): an empty result, not a failure.
        self._discovery_confirmed_empty = False

        raw_within_clauses = within if isinstance(within, list) else [within]
        # "us" in any case is the nationwide scope.
        raw_within_clauses = [
            "us" if isinstance(c, str) and c.lower() == "us" else c
            for c in raw_within_clauses
        ]
        nationwide = raw_within_clauses == ["us"]
        if not raw_within_clauses:
            # An empty list names no scope at all; it is not "us".
            print(
                "❌ Error: `within` is an empty list, so it names no scope; nothing "
                "was planned. Use 'us' for the whole country."
            )
            self._record_failure(
                "planning", None, {"within": []}, None, "invalid_scope",
                "`within` is an empty list, so it names no scope; nothing was "
                "planned (use 'us' for the whole country)",
            )

        # A scope is never silently broadened: a clause that is not "us" or a
        # dict whose every key applies to at least one selected level (its own
        # name, or one of its `requires`, `wildcard` or `optionalWithWCFor`
        # levels) is rejected and recorded. No request is made to find them.
        level_names = set()
        for geo in self.geos:
            for field in ("desc", "requires", "wildcard", "optionalWithWCFor"):
                value = geo.get(field)
                values = value if isinstance(value, list) else [value]
                level_names.update(v for v in values if isinstance(v, str))
        recognized = ", ".join(sorted(level_names))
        checked_clauses = []
        for clause in raw_within_clauses:
            if clause == "us":
                checked_clauses.append(clause)
                continue
            if isinstance(clause, builtins.dict):
                # A tuple of codes means exactly what the same list means.
                clause = {
                    k: list(v) if isinstance(v, tuple) else v for k, v in clause.items()
                }
                unknown = [k for k in clause if k not in level_names]
                # A missing, empty or non-text code would otherwise become a
                # wildcard, make the clause vanish, or break the planner.
                code_problems = {k: _code_problem(v) for k, v in clause.items()}
                empty = [k for k, why in code_problems.items() if why == "empty"]
                not_text = [k for k, why in code_problems.items() if why == "not_text"]
                if not unknown and not empty and not not_text:
                    checked_clauses.append(clause)
                    continue
                if unknown:
                    problem = (
                        f"key {', '.join(repr(k) for k in unknown)} "
                        f"{'does' if len(unknown) == 1 else 'do'} not apply to any "
                        "selected geography"
                    )
                elif not_text:
                    problem = (
                        f"the code for {', '.join(repr(k) for k in not_text)} is not "
                        "text: codes are text, usually zero-padded, for example \"08\" "
                        "(a non-empty string, or a list of them)"
                    )
                else:
                    problem = (
                        f"the code for {', '.join(repr(k) for k in empty)} is "
                        "missing or empty (use '*' for every value)"
                    )
            else:
                problem = f"{clause!r} is neither 'us' nor a dict of geography codes"
            print(
                f"❌ Error: `within` {problem}; this clause was skipped. "
                f"Names that apply to the selected geographies: {recognized}."
            )
            self._record_failure(
                "planning", None, {"within": clause}, None, "invalid_scope",
                f"`within` {problem}; the clause was skipped (names that apply to "
                f"the selected geographies: {recognized})",
            )
        raw_within_clauses = checked_clauses

        # Products whose shared level names this run looked up (see
        # _shared_names_of): each is looked up at most once.
        shared_lookups = set()

        def shared_name_missing(param, product_info, clause, own_wildcard):
            """The required parents a clause leaves out when it names, as an
            explicit target, a level that shares its name with another level
            of the product and those parents cannot be wildcarded: the clause
            is then refused for that level (the API would answer for the
            other level). Otherwise []."""
            target = param.get("desc")
            if (
                not isinstance(clause, builtins.dict)
                or not product_info
                or product_info.get("is_microdata")
                or not product_info.get("is_aggregate")
                or not clause.get(target)
            ):
                return []
            missing = [
                g for g in (param.get("requires") or [])
                if g not in clause and g not in own_wildcard
            ]
            if missing and target in self._shared_names_of(product_info, shared_lookups):
                return missing
            return []

        def product_of(param):
            return next((p for p in self.products if p["title"] == param["product"]), None)

        # A key that applies to some selected levels but not to others does
        # not restrict those others: say so once per key (a note, not a
        # failure). What applies is decided per parameter set (product and
        # summary level), as the planner decides it: the level itself and the
        # parents it requires. A level whose name another selected level
        # shares is named with its summary level. A parameter set the clause
        # is refused for (see shared_name_missing) is not planned for it, so
        # it gets no note.
        names_by_level = defaultdict(set)
        for param in self.params:
            if isinstance(param.get("desc"), str):
                names_by_level[param["desc"]].add(param.get("sumlev"))
        level_labels = []
        level_sets = []  # (label, keys that apply, parameter set)
        for param in self.params:
            level = param.get("desc")
            if not isinstance(level, str):
                continue
            label = (
                f"{level} (summary level {param.get('sumlev')})"
                if len(names_by_level[level]) > 1
                else level
            )
            if label not in level_labels:
                level_labels.append(label)
            requires = param.get("requires")
            requires = requires if isinstance(requires, list) else [requires]
            level_sets.append(
                (label, {level} | {v for v in requires if isinstance(v, str)}, param)
            )
        noted = []
        for clause in raw_within_clauses:
            if not isinstance(clause, builtins.dict):
                continue
            planned = [
                (label, keys) for label, keys, param in level_sets
                if not shared_name_missing(
                    param, product_of(param), clause,
                    param.get("wildcard") if isinstance(param.get("wildcard"), list) else [],
                )
            ]
            for key in clause:
                if key in noted:
                    continue
                unrestricted = [
                    lv for lv in level_labels
                    if any(label == lv and key not in keys for label, keys in planned)
                ]
                if unrestricted:
                    noted.append(key)
                    one = len(unrestricted) == 1
                    print(
                        f"ℹ️ Note: the `within` key '{key}' does not restrict "
                        f"{', '.join(unrestricted)}, so it is ignored for "
                        f"{'that level' if one else 'those levels'}, which "
                        f"{'is' if one else 'are'} returned without it (for the whole "
                        "country if no other key applies)."
                    )

        if (
            include_geometry
            and nationwide
            and any(param["sumlev"] == "040" for param in self.params)
        ):
            raw_within_clauses = [{"state": list(state_codes.values())}]

        # Expand the `within` clauses. If a user provides a list of codes for a
        # geography (e.g., `{'state': '08', 'county': ['001', '005']}`), this
        # logic expands it into separate clauses for each combination.
        expanded_within_clauses = []
        for clause in raw_within_clauses:
            # Use builtins.dict to prevent shadowing errors with local variables
            if not isinstance(clause, builtins.dict):
                expanded_within_clauses.append(clause)
                continue

            # Separate keys with list values from those with single values
            list_items = {k: v for k, v in clause.items() if isinstance(v, list)}
            single_items = {k: v for k, v in clause.items() if not isinstance(v, list)}

            if not list_items:
                expanded_within_clauses.append(clause)
                continue

            # Create all combinations of the list values
            keys, values = zip(*list_items.items())
            for v_combination in itertools.product(*values):
                new_clause = single_items.copy()
                new_clause.update(builtins.dict(zip(keys, v_combination)))
                expanded_within_clauses.append(new_clause)

        # Repeated clauses (e.g. {'state': ['08', '08']}) are planned once.
        unique_clauses = {}
        for clause in expanded_within_clauses:
            unique_clauses.setdefault(_sort_text(clause), clause)
        expanded_within_clauses = list(unique_clauses.values())

        # Iterate through each parameter set (a unique product/vintage/geo combination)
        # and each `within` clause to build the full list of API calls.
        for i, param in enumerate(self.params):
            product_info = next(
                (p for p in self.products if p["title"] == param["product"]), None
            )
            if not product_info:
                continue

            if include_geometry:
                skip_geometry = False
                # Why geometry is refused for this parameter set, recorded once.
                refusal = None
                if product_info.get("is_microdata"):
                    refusal = (
                        "geometry_unsupported",
                        "geometry is not available for microdata; data only",
                    )
                if not map_servers_fetched:
                    skip_geometry = True
                    print("❌ Skipping geometry: could not fetch available map servers.")
                elif (
                    product_info["type"].split("/")[0] == "dec"
                    and product_info["vintage"][0] >= 2010
                ):
                    map_server = f"TIGERweb/tigerWMS_Census{product_info['vintage'][0]}"
                elif product_info["type"].split("/")[0] == "acs":
                    if (
                        product_info["vintage"][0] >= 2012
                        and product_info["vintage"][0] != 2020
                    ):
                        map_server = (
                            f"TIGERweb/tigerWMS_ACS{product_info['vintage'][0]}"
                        )
                    elif product_info["vintage"][0] >= 2012:
                        map_server = "TIGERweb/tigerWMS_Census2020"
                    else:
                        map_server = "TIGERweb/tigerWMS_Census2010"
                else:
                    map_server = "TIGERweb/tigerWMS_Current"

                # map_server is unassigned when the services list could not be fetched.
                if not skip_geometry and map_server not in map_servers:
                    skip_geometry = True
                    print(
                        f"❌ Error: the requested map server '{map_server}' is not available."
                    )
                    refusal = refusal or (
                        "geometry_unavailable",
                        f"map server '{map_server}' is not available; data only",
                    )
                if param["sumlev"] not in valid_sumlevs_geometry.keys():
                    skip_geometry = True
                    print(
                        f"❌ Error: the requested summary level ({param['sumlev']}) is not currently supported for geometry."
                    )
                    refusal = refusal or (
                        "geometry_unsupported",
                        f"geometry is not supported for summary level {param['sumlev']}; "
                        "data only",
                    )
                if not skip_geometry:
                    url = f"https://tigerweb.geo.census.gov/arcgis/rest/services/{map_server}/MapServer?f=pjson"

                    # Reset per parameter set so a failed lookup can never reuse
                    # the layer IDs found for a previous one.
                    map_server_layers = []
                    layer_failure = None
                    try:
                        response = self._request_with_retry(url)
                        response.raise_for_status()
                        lookup_kind = "error_object"
                        if response.status_code != 200:
                            lookup_kind = "unexpected_status"
                            lookup_error = f"unexpected HTTP status {response.status_code}"
                        else:
                            payload = response.json()
                            lookup_error = _tigerweb_error(payload)
                        if lookup_error is None:
                            map_server_layers = [
                                item["id"]
                                for item in payload["layers"]
                                if item["name"] in valid_sumlevs_geometry[param["sumlev"]]
                            ]
                            if verbose:
                                print("✅ Successfully fetched map server layers.")
                        else:
                            print(f"❌ Could not fetch the layer list of map server '{map_server}': {lookup_error}")
                            layer_failure = (response.status_code, lookup_kind, lookup_error)

                    except requests.exceptions.JSONDecodeError:
                        layer_failure = (
                            response.status_code, "malformed_reply", "reply was not valid JSON",
                        )
                    except requests.exceptions.RequestException as e:
                        print(f"❌ HTTP Request failed: {e}")
                        failure = self._describe_request_error(url, e)
                        layer_failure = (failure["status"], failure["kind"], failure["reason"])
                    except (KeyError, TypeError, ValueError):
                        layer_failure = (
                            200, "malformed_reply", "reply lacked the expected 'layers'",
                        )
                    if layer_failure is None and not map_server_layers:
                        refusal = refusal or (
                            "geometry_unavailable",
                            f"map server '{map_server}' has no layer for summary level "
                            f"{param['sumlev']}; data only",
                        )
                    if layer_failure is not None:
                        skip_geometry = True
                        print(
                            f"❌ Skipping geometry for summary level {param['sumlev']}: could not fetch the layers of map server '{map_server}'."
                        )
                        status, kind, reason = layer_failure
                        self._record_failure(
                            "geometry", url, {"f": "pjson"}, status, kind,
                            f"{reason} (layer list of '{map_server}'; geometry skipped)",
                            i,
                        )
                if refusal is not None:
                    skip_geometry = True
                    self._record_failure("planning", None, None, None, *refusal, i)

            # Conditionally build the 'get' parameter string based on call type
            if "group_name" in param:  # This is a group-based call, not variable-based
                vars_to_get = [f"group({param['group_name']})"]
                if include_geoids and param["is_microdata"]:
                    print("ℹ️ GEO_ID not valid for microdata - request ignored.")
                elif include_geoids:
                    vars_to_get.insert(0, "GEO_ID")
                if include_names and param["is_microdata"]:
                    print("ℹ️ NAME not valid for microdata - request ignored.")
                elif include_names:
                    vars_to_get.insert(0, "NAME")
                # `include_attributes` is ignored for group calls as it's not applicable.
            else:
                vars_to_get = param["names"].copy()
                if include_geoids and param["is_microdata"]:
                    print("ℹ️ GEO_ID not valid for microdata - request ignored.")
                elif include_geoids:
                    vars_to_get.insert(0, "GEO_ID")
                if include_names and param["is_microdata"]:
                    print("ℹ️ NAME not valid for microdata - request ignored.")
                elif include_names:
                    vars_to_get.insert(0, "NAME")
                if include_attributes:
                    all_attributes = set()
                    # Iterate through the list of attribute strings for the selected variables
                    for attr_string in param.get("attributes", []):
                        # Check if the string is valid and not the "N/A" placeholder
                        if attr_string and attr_string != "N/A":
                            # The 'attributes' key contains a comma-separated string of variable names.
                            # We split this string and add the names to our set.
                            all_attributes.update(attr_string.split(","))

                    # Add the unique, valid attributes to the list of variables to request.
                    # Sorted, so the request and the column order never vary.
                    if all_attributes:
                        vars_to_get.extend(sorted(all_attributes))

            variable_names = ",".join(vars_to_get)
            target_geo = param["desc"]
            vintage_url = param["url"]
            context = {"param_index": i}
            # The level's own wildcard metadata, before geometry narrows it.
            own_wildcard = param.get("wildcard") if isinstance(param.get("wildcard"), list) else []
            # With geometry, the first wildcard level is dropped (so the
            # parents above the level being fetched are discovered) once per
            # parameter set, the first time a clause needs it: every clause
            # is planned as the first one is.
            geometry_wildcard_applied = False

            for within_clause in expanded_within_clauses:
                # --- Microdata Path ---
                # Microdata requests are simpler: they require a dictionary specifying
                # the target geography and its codes, plus any parent geographies.
                if product_info.get("is_microdata"):
                    if not isinstance(within_clause, builtins.dict):
                        print(
                            "❌ Error: A `within` dictionary or list of dictionaries is required for microdata requests."
                        )
                        self._record_failure(
                            "planning", None, {"within": within_clause}, None,
                            "invalid_scope",
                            "microdata needs a `within` dict naming the target "
                            f"geography ('{target_geo}'); the clause was skipped",
                            i,
                        )
                        continue

                    if include_geometry:
                        print("ℹ️ Geometry not valid for microdata - request ignored.")

                    within_copy = within_clause.copy()
                    target_geo_codes = within_copy.pop(target_geo, None)

                    if target_geo_codes is None:
                        print(
                            f"❌ Error: `within` dictionary must contain the target geography: '{target_geo}'"
                        )
                        self._record_failure(
                            "planning", None, {"within": within_clause}, None,
                            "invalid_scope",
                            "microdata needs the target geography "
                            f"('{target_geo}') in the `within` dict; the clause was skipped",
                            i,
                        )
                        continue

                    codes_str = (
                        target_geo_codes
                        if isinstance(target_geo_codes, str)
                        else ",".join(target_geo_codes)
                    )

                    api_params = {
                        "get": variable_names,
                        "for": f"{target_geo}:{codes_str}",
                    }
                    if within_copy:
                        api_params["in"] = " ".join(
                            [f"{k}:{v}" for k, v in within_copy.items()]
                        )
                    data_tasks.append((vintage_url, api_params, context))

                # --- Aggregate Data Path ---
                # This path is more complex as it needs to handle geographic hierarchies.
                elif product_info.get("is_aggregate"):
                    required_geos = param.get("requires") or []
                    provided_parent_geos = {}
                    target_geo_codes = None
                    # If `within` is a dictionary, parse out the target geography codes
                    # and any provided parent geographies.
                    if isinstance(within_clause, builtins.dict):
                        within_copy = within_clause.copy()
                        target_geo_codes = within_copy.pop(target_geo, None)
                        provided_parent_geos = {
                            k: v for k, v in within_copy.items() if k in required_geos
                        }

                    # Case A: The target geography itself is specified in `within`.
                    # No discovery or wildcards needed; we can build the call directly.
                    if target_geo_codes:
                        # A level that shares its name with another level of
                        # the product: with a required parent neither given
                        # nor wildcardable, the API would answer for the
                        # other level. Refuse the clause rather than return
                        # those rows under this level.
                        missing = shared_name_missing(
                            param, product_info, within_clause, own_wildcard
                        )
                        if missing:
                            names = ", ".join(f"'{g}'" for g in missing)
                            why = (
                                f"'{target_geo}' (summary level {param.get('sumlev')}) "
                                "shares its name with another level of this product, "
                                f"and the clause names '{target_geo}' without {names}, "
                                "so the API would answer for the other level; name "
                                f"{names} in `within`, or leave '{target_geo}' out of "
                                "`within` so the missing parents are looked up"
                            )
                            print(f"❌ Error: {why}. This clause was skipped for that level.")
                            self._record_failure(
                                "planning", None, {"within": within_clause}, None,
                                "invalid_scope",
                                f"{why}; the clause was skipped for this level",
                                i,
                            )
                            continue
                        codes_str = (
                            target_geo_codes
                            if isinstance(target_geo_codes, str)
                            else ",".join(map(str, target_geo_codes))
                        )
                        api_params = {
                            "get": variable_names,
                            "for": f"{target_geo}:{codes_str}",
                        }
                        if provided_parent_geos:
                            api_params["in"] = " ".join(
                                [f"{k}:{v}" for k, v in provided_parent_geos.items()]
                            )
                        data_tasks.append((vintage_url, api_params, context))
                        if include_geometry and not skip_geometry:
                            # Only the keys that apply to this level: the
                            # level itself and its required parents, as in
                            # the data call.
                            where_clause, why = tiger_where(
                                [
                                    (k, v) for k, v in within_clause.items()
                                    if k == target_geo or k in required_geos
                                ]
                            )
                            if where_clause is None:
                                refuse_geometry_scope(i, within_clause, why)
                            else:
                                geo_tasks.extend(
                                    {
                                        "param_index": i,
                                        "map_server": map_server,
                                        "layer_id": map_server_layer,
                                        "where_clause": where_clause,
                                    }
                                    for map_server_layer in map_server_layers
                                )
                        continue

                    # Case B: Target geography is not specified. We need to figure out
                    # the `for` and `in` clauses using wildcards or discovery.
                    # `final_in_clause` will store the components of the `in` parameter.
                    # A value of `None` indicates a level that needs discovery.
                    final_in_clause = {}
                    if include_geometry and not geometry_wildcard_applied:
                        geometry_wildcard_applied = True
                        param.pop("optionalWithWCFor", None)
                        if "wildcard" in param and isinstance(param["wildcard"], list):
                            param["wildcard"] = param["wildcard"][1:]
                    if required_geos:
                        for geo in required_geos:
                            if geo in provided_parent_geos:
                                final_in_clause[geo] = provided_parent_geos[geo]
                            elif param.get("wildcard") and geo in param["wildcard"]:
                                final_in_clause[geo] = "*"
                            else:
                                final_in_clause[geo] = None  # Needs discovery

                    # Some geographies have an optional parent for wildcards.
                    # If that optional parent isn't provided, we should not include it
                    # in the `in` clause at all.

                    optional_level = param.get("optionalWithWCFor")
                    if optional_level and optional_level not in provided_parent_geos:
                        final_in_clause.pop(optional_level, None)

                    geos_to_fetch = [
                        geo for geo, code in final_in_clause.items() if code is None
                    ]

                    # If there are levels that need discovery, call the recursive helper.
                    combinations = []
                    if geos_to_fetch:
                        if verbose:
                            print(
                                f"ℹ️ Discovering parent geographies for: {geos_to_fetch}"
                            )
                        resolved_parents = {
                            k: v
                            for k, v in final_in_clause.items()
                            if v is not None and v != "*"
                        }
                        first_new_failure = len(self.failures)
                        combinations = self._get_parent_geo_combinations(
                            vintage_url,
                            geos_to_fetch,
                            resolved_parents,
                            timeout=timeout,
                            max_workers=max_workers,
                        )
                        self._attach_param_info(first_new_failure, i)
                    else:
                        combinations = [final_in_clause]

                    if combinations and verbose:
                        print(
                            f"✅ Found {len(combinations)} combinations. Building API queries..."
                        )

                    # Build an API task for each discovered parent geography combination.
                    for combo in combinations:
                        call_in_clause = final_in_clause.copy()
                        call_in_clause.update(combo)
                        call_in_clause = {
                            k: v for k, v in call_in_clause.items() if v is not None
                        }

                        api_params = {"get": variable_names, "for": f"{target_geo}:*"}
                        if call_in_clause:
                            api_params["in"] = " ".join(
                                [f"{k}:{v}" for k, v in call_in_clause.items()]
                            )
                        data_tasks.append((vintage_url, api_params, context))

                        # Corrected logic for geometry task creation
                        if include_geometry and not skip_geometry:
                            # The WHERE clause from the call_in_clause dictionary;
                            # '1=1' (select all) when there are no conditions,
                            # e.g. a nationwide query for "us".
                            final_where_clause, why = tiger_where(call_in_clause.items())
                            if final_where_clause is None:
                                refuse_geometry_scope(i, call_in_clause, why)
                            else:
                                geo_tasks.extend(
                                    {
                                        "param_index": i,
                                        "map_server": map_server,
                                        "layer_id": map_server_layer,
                                        "where_clause": final_where_clause,
                                    }
                                    for map_server_layer in map_server_layers
                                )

        # Each distinct call is planned once: identical data calls for the
        # same parameter set, and identical geometry tasks.
        seen = set()
        unique_data_tasks = []
        for task in data_tasks:
            task_key = (
                task[0],
                json.dumps(task[1], sort_keys=True, default=str),
                task[2]["param_index"],
            )
            if task_key not in seen:
                seen.add(task_key)
                unique_data_tasks.append(task)
        data_tasks = unique_data_tasks
        seen = set()
        unique_geo_tasks = []
        for task in geo_tasks:
            task_key = json.dumps(task, sort_keys=True, default=str)
            if task_key not in seen:
                seen.add(task_key)
                unique_geo_tasks.append(task)
        geo_tasks = unique_geo_tasks

        if not data_tasks and self._discovery_confirmed_empty and not self.failures:
            # Discovery found no parent geographies, and the API said so: a
            # valid query with no data, not a failure.
            print("ℹ️ The API reports no geographies in this scope; there is no data to fetch.")
            self.n_calls = 0
            return _response([], self._finish_failures())

        if not data_tasks:
            print("❌ Error: Could not determine any API calls to make.")
            if not self.failures:
                self._record_failure(
                    "planning", None, None, None, "no_calls",
                    "no API calls could be determined for this query and `within` scope",
                )
            return _response([], self._finish_failures())

        self.n_calls = len(data_tasks)

        # If in preview mode, print the first few planned calls and exit.
        if preview_only:
            print(f"ℹ️ Preview: this will yield {self.n_calls} API call(s).")
            for i, (url, params, _) in enumerate(data_tasks[:5]):
                print(
                    f"  - Call {i+1}: {url}?get={params.get('get')}&for={params.get('for')}&in={params.get('in','')}"
                )
            if len(data_tasks) > 5:
                print(f"  ... and {len(data_tasks) - 5} more.")
            return _response([], self._finish_failures())

        else:
            if verbose:
                print(f"ℹ️ Making {self.n_calls} API call(s)...")
            # Execute all API calls concurrently.
            try:
                with ThreadPoolExecutor(max_workers=2) as executor:
                    # Submit the two master jobs for data and geometry fetching.
                    future_geo = executor.submit(
                        _carry_run(self._geometry_fetching),
                        geo_tasks,
                        max_workers,
                        timeout,
                        verbose,
                        auto_retry,
                        max_retries,
                        min_workers,
                    )
                    # Overlapping `within` clauses can return the same
                    # aggregate row twice; microdata records may legitimately
                    # repeat, and a single clause cannot overlap itself.
                    dedupe_rows = (
                        frozenset(
                            i for i, p in enumerate(self.params)
                            if not p.get("is_microdata")
                        )
                        if len(expanded_within_clauses) > 1
                        else frozenset()
                    )
                    future_data = executor.submit(
                        _carry_run(self._data_fetching),
                        data_tasks,
                        max_workers,
                        timeout,
                        auto_retry,
                        max_retries,
                        min_workers,
                        dedupe_rows=dedupe_rows,
                    )

                    # Wait for both futures to complete. The .result() call will
                    # re-raise any exceptions that occurred in the thread. A
                    # geometry failure never discards the tabular data.
                    geometry_ran = True
                    try:
                        future_geo.result()
                    except Exception as geo_exc:
                        geometry_ran = False
                        print(f"❌ Geometry fetching failed: {geo_exc}")
                        self._record_failure(
                            "geometry", None, None, None, "exception",
                            "geometry fetching failed: "
                            f"{_redact(type(geo_exc).__name__)}: "
                            f"{_short_text(str(geo_exc))}; data only",
                        )
                        try:
                            import geopandas as gpd

                            for param in self.params:
                                param["geometry"] = gpd.GeoDataFrame()
                        except Exception:
                            pass
                    future_data.result()

            except Exception as exc:
                print(f"❌ A master fetching task failed: {exc}")
                self._record_failure(
                    "data", None, None, None, "exception",
                    f"a master fetching task failed: {type(exc).__name__}: "
                    f"{_short_text(str(exc))}; no results were kept",
                )
                # Return an empty response if a master task fails
                return _response([], self._finish_failures())

            if geometry_ran:
                self._check_geometry_coverage({task["param_index"] for task in geo_tasks})
            failures = self._finish_failures()
            if in_place is False:
                params_copy = copy.deepcopy(self.params)
                self.params = []
                return _response(params_copy, failures)
