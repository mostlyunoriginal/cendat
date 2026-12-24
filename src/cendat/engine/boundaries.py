"""The boundary service: shapes of geographic areas from the Census Bureau's
TIGERweb, fetched as the service was measured to need (2026-12-22).
:class:`BoundaryService` takes a
:class:`~cendat.contracts.boundaries.BoundaryRequest` and returns a
:class:`~cendat.contracts.boundaries.BoundarySet` in which every
identifier asked for is a feature, an area of water only, not published,
or a recorded failure with its reason. It is not yet part of a run.

**Which layer.** A layer is found by its name, never by its number
(the numbers differ between vintages): the root's listing of folders, the
folder's listing of services and the service's own description are read,
and the layer is the one data layer of that name outside the group named
``Labels`` (whose copies carry no identifiers; a copy may sit in a group
inside that group). The number goes into the URL only after that. What is
read is remembered for the life of the service with a generation, as the
metadata catalog does (:meth:`BoundaryService.refresh` starts the next);
"not published" is concluded, and remembered, only from a listing read
whole that lacks the folder, the service or the layer. A failure to read
is never remembered.

**The filters.** A query names its folder and filters only by
``GEOID IN (...)``, ``GEOID LIKE 'prefix%'``, ``STATE =`` or
``STATE IN`` (:class:`~cendat.contracts.TigerWhere`), the shapes that were
right every time they were measured; a list of counties or a condition on
tracts cannot be written. Every query is a GET of at most
:data:`MAX_URL_CHARS` characters, ordered by ``OBJECTID``; a list of
identifiers is cut to fit that and the byte target. The server-side time
limit is not sent. The key never goes to this host: no request of the
service carries one.

**Pages by bytes.** A reply aims at :data:`TARGET_BYTES` (8 MiB): the bytes
a feature takes are estimated from a table of measured sizes
(:data:`PRIOR_BYTES`), then from the bytes the features have taken so far;
a page is never sized to be expected over :data:`MAX_EXPECTED_BYTES`. A
filter that pages is followed by ``resultOffset`` while
``exceededTransferLimit`` is true at the top of the reply or in its
``properties`` (it is absent on the last page). **The size refusal** (the
service's 188-byte "Request Rejected" page, HTTP 200, for a reply above
about 33.6 MB; or a reply over the transport's ceiling) is never sent
again unchanged: a list is halved, a page is halved, and the estimate
raised; an area refused alone ends as a failure of that area, naming the
cause. An error object on HTTP 200 and an HTML 404 (an unknown layer) are
failures with reasons of their own.

**Reconciliation.** Every reply is checked against exactly what was asked
(:attr:`~cendat.contracts.boundaries.BoundaryRequest.asked`): a feature
not asked for is dropped and counted; an identical copy collapses; two
different shapes for one identifier refuse it (``conflicting``). A short
answer is never complete: an identifier still missing after its filter is
asked for once more by its identifier; for cartographic shapes, an
identifier missing at a coarse scale is then fetched at each finer one
published, and recorded at the scale it came from. An identifier still
missing from a cartographic layer is ``water_only`` only when the legal
layer of the same vintage (one attributes-only request) gives it no land
and some water; otherwise ``unresolved``. A level or vintage without a
layer of the kind and scale asked for is ``not_published``: the service
does not fetch the other kind in its place.

**Shapes** are kept as compact GeoJSON text, ``type`` then
``coordinates``, longitude then latitude (``outSR=4326``), with their land
and water area. A shape that is not a boundary, or longer than
:data:`~cendat.contracts.boundaries.MAX_FEATURE_CHARS`, is a failure of
its area.

**As the rest of the engine.** A fetch is carried by a thread of its own,
an activity on the supervisor's register (started through
:meth:`~cendat.engine.supervisor.Supervisor.life`); each send takes a
place under the supervisor's limit on sends in flight until the transport
returns; a failure that may pass is sent again (``1 + retries`` sends,
the waits on the injected clock, as ``Retry-After`` says or doubling); the
caller's cancel stops the wait at once (``OperationCancelled``) and the
fetch at its next step; ``deadline`` bounds the whole fetch (each send is
given what is left of it); every send is counted, and the caller's
budgets of sends and of features bound it. An identifier the fetch could
not settle when it stopped (a budget spent, the deadline passed) ends as
``failed`` with that reason: nothing is dropped silently.
"""

from __future__ import annotations

import contextlib
import json
import random
import threading
import time
from typing import Any, Callable, Iterator, Optional

from cendat.contracts import (
    BoundaryBatch,
    BoundaryFeature,
    BoundaryLayer,
    BoundaryMissing,
    BoundaryRequest,
    BoundarySet,
    BoundarySource,
    CendatError,
    Issue,
    MetadataUnavailableError,
    QueryError,
    Request,
    RunSettings,
    RunStateError,
    TigerQuery,
    TigerWhere,
)
from cendat.contracts.boundaries import KINDS, LEVELS, MAX_FEATURE_CHARS, SCALES, STEPS, finer_scales, layer_name
from cendat.contracts.catalog import cancelled_error, check_cancel
from cendat.contracts.errors import clipped
from cendat.contracts.result import boundary_rings
from cendat.contracts.settings import EngineSettings
from cendat.contracts.transport import MAX_RETRY_WAIT, SendContext, SendTrace, request_url

from .clock import Clock
from .credential import CancelToken, Credential
from .permit import crossing, decoding, put_down
from .scheduler import Want
from .supervisor import Handoff, Supervisor, SupervisorClosing
from .work import _Cancelled as _NoPlace

__all__ = [
    "BoundaryService",
    "MAX_EXPECTED_BYTES",
    "MAX_URL_CHARS",
    "PRIOR_BYTES",
    "TARGET_BYTES",
]

_MIB = 1024 * 1024
#: The bytes one reply aims at.
TARGET_BYTES = 8 * _MIB
#: No page is sized to be expected over this many bytes (the service
#: refuses replies above about 33.6 MB).
MAX_EXPECTED_BYTES = 30 * _MIB
#: The ceiling on one reply's body the transport enforces for the service
#: (or the run settings' ``budgets.reply_bytes``, when smaller).
REPLY_CEILING = 48 * _MIB
#: The longest URL of a query (a GET of 32,000 characters was answered;
#: one of 32,768 got no reply).
MAX_URL_CHARS = 30_000
#: The most features one reply holds, whatever is asked for.
MAX_PAGE = 100_000
#: Bytes a feature takes, before any reply has said: legal shapes at full
#: resolution, by level, measured on 2026-12-22 (all fields) and rounded
#: up; the other kinds, scales and steps are fractions of these
#: (:data:`_FACTORS`), with the cartographic states, which keep many parts,
#: measured on their own.
PRIOR_BYTES = {"state": 800_000, "county": 110_000, "county subdivision": 40_000, "tract": 25_000, "block group": 15_000}
_FACTORS = {"full": 1.0, "0.0001": 0.12, "0.0005": 0.05, "0.002": 0.03, "500k": 0.14, "5m": 0.04, "20m": 0.015}
_STATES_CARTOGRAPHIC = {"500k": 220_000, "5m": 60_000, "20m": 25_000}
#: Bytes a feature of an attributes-only reply takes.
_ATTRIBUTE_BYTES = 300
_FLOOR_BYTES = 200
#: The fields asked for.
_FIELDS = ("OBJECTID", "GEOID", "AREALAND", "AREAWATER")
#: Defaults of a fetch's budgets.
DEFAULT_MAX_SENDS = 1_000
DEFAULT_MAX_FEATURES = 1_000_000
#: The kind of a fetch on the supervisor's register.
FETCH_KIND = "fetch"
_TRACE_RUN = "boundaries"
#: How often a caller whose cancel token cannot notify (it has no
#: ``on_cancel``) looks at it, in seconds. Every other wait is woken by what
#: it waits for, or by a cancel that notifies.
_POLL = 0.02
#: The longest a thread blocks at once while waiting (so that an
#: interruption such as Ctrl+C reaches it on every platform); waking is
#: never by this timeout but by the event waited for or the cancel.
_INTERRUPTIBLE = 0.25
_MAX_DEPTH = 6


# --------------------------------------------------------------------------
# What stops a fetch
# --------------------------------------------------------------------------


class _Cancelled(Exception):
    """The fetch was cancelled (by its caller or the service's close)."""


class _Stop(Exception):
    """A budget or the deadline ends the fetch; the identifiers not settled
    are failures with this reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Unread(Exception):
    """Something of the service could not be read (not remembered)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _unavailable(message: str) -> MetadataUnavailableError:
    return MetadataUnavailableError(Issue(code="metadata.unavailable", message=message, retryable=True))


class _NotPublished(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------
# Reading the service's descriptions
# --------------------------------------------------------------------------


def _mapping(value: Any) -> bool:
    return hasattr(value, "keys") and hasattr(value, "get") and not isinstance(value, (str, bytes))


def _sequence(value: Any) -> bool:
    return isinstance(value, (tuple, list))


def parse_folders(document: Any) -> frozenset:
    """The folders the root lists, from its ``folders``."""
    if not _mapping(document) or not _sequence(document.get("folders")):
        raise _Unread("the service's list of folders is not the document it should be")
    folders = document["folders"]
    if not all(isinstance(f, str) for f in folders):
        raise _Unread("the service's list of folders holds something other than names")
    return frozenset(folders)


def parse_services(folder: str, document: Any) -> frozenset:
    """The map services a folder lists (``folder/name`` in its
    ``services``), by name."""
    if not _mapping(document) or not _sequence(document.get("services")):
        raise _Unread(f"the list of services of {folder} is not the document it should be")
    out = set()
    for entry in document["services"]:
        if not _mapping(entry) or not isinstance(entry.get("name"), str):
            raise _Unread(f"the list of services of {folder} holds an entry without a name")
        if entry.get("type") != "MapServer":
            continue
        head, _, name = entry["name"].rpartition("/")
        if head == folder and name:
            out.add(name)
    return frozenset(out)


def parse_layers(where: str, document: Any) -> tuple:
    """A service's layers, ``(id, name, parent, group)`` each, from its
    description's ``layers``."""
    if not _mapping(document) or not _sequence(document.get("layers")):
        raise _Unread(f"the description of {where} is not the document it should be")
    out = []
    for entry in document["layers"]:
        if not _mapping(entry):
            raise _Unread(f"the description of {where} holds a layer that is not described")
        number, name, parent = entry.get("id"), entry.get("name"), entry.get("parentLayerId", -1)
        subs = entry.get("subLayerIds")
        if not (isinstance(number, int) and not isinstance(number, bool) and 0 <= number <= 9999 and isinstance(name, str)
                and isinstance(parent, int) and not isinstance(parent, bool)):
            raise _Unread(f"the description of {where} holds a layer without a number or a name")
        group = entry.get("type") == "Group Layer" or (_sequence(subs) and len(subs) > 0)
        out.append((number, name, parent, group))
    if len({entry[0] for entry in out}) != len(out):
        raise _Unread(f"the description of {where} numbers two layers alike")
    return tuple(out)


def find_layer(layers: tuple, name: str) -> Optional[int]:
    """The number of the one data layer named ``name`` that is not inside
    the group named ``Labels`` (at any depth); None when there is none.
    Two such layers are a description that cannot be read."""
    by_id = {entry[0]: entry for entry in layers}

    def in_labels(entry: tuple) -> bool:
        seen = set()
        parent = entry[2]
        while parent != -1 and parent in by_id and parent not in seen:
            seen.add(parent)
            above = by_id[parent]
            if above[1] == "Labels":
                return True
            parent = above[2]
        return False

    found = [entry[0] for entry in layers if entry[1] == name and not entry[3] and not in_labels(entry)]
    if len(found) > 1:
        raise _Unread(f"the service lists more than one layer named {name!r} outside its Labels group")
    return found[0] if found else None


# --------------------------------------------------------------------------
# Reading a reply of features
# --------------------------------------------------------------------------


def _plain(value: Any, depth: int = 0) -> Any:
    """Coordinates as lists of numbers (the reply's document is frozen)."""
    if depth > _MAX_DEPTH:
        raise ValueError("coordinates nested too deep")
    if _sequence(value):
        return [_plain(v, depth + 1) for v in value]
    return value


def _area(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not (value == value and value.is_integer()):
        return None
    number = int(value)
    return number if number >= 0 else None


def _flag(document: Any) -> bool:
    """Whether a reply says more features remain: ``exceededTransferLimit``
    true at its top, or in its ``properties`` (absent on the last page)."""
    if document.get("exceededTransferLimit") is True:
        return True
    properties = document.get("properties")
    return _mapping(properties) and properties.get("exceededTransferLimit") is True


def read_features(document: Any, *, geometry: bool) -> tuple:
    """``(features, more)`` of a reply: each feature as ``(geoid, shape
    text or a reason it has none, land, water)``, and whether more remain.
    Raises ``ValueError`` when the reply is not a collection of features."""
    if not _mapping(document) or not _sequence(document.get("features")):
        raise ValueError("the reply is not a collection of features")
    out = []
    for item in document["features"]:
        if not _mapping(item) or not _mapping(item.get("properties")):
            raise ValueError("a feature of the reply has no properties")
        props = item["properties"]
        geoid = props.get("GEOID")
        if not isinstance(geoid, str) or not geoid:
            raise ValueError("a feature of the reply has no identifier")
        shape: Any = None
        if geometry:
            shape = _shape(item.get("geometry"))
        out.append((geoid, shape, _area(props.get("AREALAND")), _area(props.get("AREAWATER"))))
    return tuple(out), _flag(document)


class _NoShape(str):
    """The reason a feature of a reply has no usable shape."""


def _shape(geometry: Any) -> Any:
    """A shape as compact GeoJSON text, or a :class:`_NoShape` reason."""
    if geometry is None:
        return _NoShape("the service returned no shape")
    if not _mapping(geometry):
        return _NoShape("the shape is not a geometry")
    try:
        obj = {"type": geometry.get("type"), "coordinates": _plain(geometry.get("coordinates"))}
    except ValueError:
        return _NoShape("the shape is nested deeper than a boundary")
    rings = boundary_rings(obj)
    if isinstance(rings, str):
        return _NoShape(f"the shape is not a boundary: {rings}")
    text = json.dumps(obj, separators=(",", ":"), allow_nan=False)
    if len(text) > MAX_FEATURE_CHARS:
        return _NoShape(f"its shape is {len(text):,} characters, over the limit of {MAX_FEATURE_CHARS:,} for one feature")
    return text


# --------------------------------------------------------------------------
# One fetch
# --------------------------------------------------------------------------


class _Job:
    """The state of one fetch: its token, deadline and budgets, what it has
    received, and how each identifier asked for has ended so far."""

    def __init__(self, request: Optional[BoundaryRequest], *, clock: Any, deadline: Optional[float], max_sends: int,
                 max_features: int) -> None:
        self.request = request
        self.token = CancelToken()
        self.clock = clock
        self.ends_at = None if deadline is None else clock.monotonic() + deadline
        self.max_sends = max_sends
        self.max_features = max_features
        self.sends = 0
        self.bytes = 0
        self.received = 0
        self.unasked = 0
        self.duplicates = 0
        self.asked = frozenset(request.asked) if request is not None else frozenset()
        self.held: dict = {}  # geoid -> BoundaryFeature
        self.ended: dict = {}  # geoid -> (status, reason): settled without a feature
        self.batches: list = []
        self.estimate_bytes = 0
        self.estimate_features = 0
        self.done = threading.Event()
        self.wake = threading.Event()  # set when the job ends or its caller cancels
        self.value: Any = None
        self.error: Optional[BaseException] = None
        self.activity: Any = None
        self.handoff = Handoff()
        self.me: Any = None  # the fetch among those a virtual clock waits for (Participant)

    def check(self) -> None:
        if self.token.cancelled:
            raise _Cancelled()
        if self.ends_at is not None and self.clock.monotonic() >= self.ends_at:
            raise _Stop("the fetch's deadline passed before it was settled")

    def left(self) -> Optional[float]:
        return None if self.ends_at is None else self.ends_at - self.clock.monotonic()

    def spend_send(self) -> None:
        self.check()
        if self.sends >= self.max_sends:
            raise _Stop(f"the fetch's budget of {self.max_sends:,} sends was spent before it was settled")
        self.sends += 1

    def unsent(self) -> BaseException:
        """The deadline came before the send last spent was made: it is not
        spent. What to raise."""
        self.sends -= 1
        return _Cancelled() if self.token.cancelled else _Stop("the fetch's deadline passed before it was settled")

    def open(self) -> list:
        """The identifiers asked for that are neither held nor settled."""
        return sorted(g for g in self.asked if g not in self.held and g not in self.ended)

    def settle(self, geoid: str, status: str, reason: str) -> None:
        if geoid in self.asked and geoid not in self.held and geoid not in self.ended:
            self.ended[geoid] = (status, reason)


class _Batch:
    """The counts of one layer's work, made into a BoundaryBatch at the end."""

    def __init__(self, layer: BoundaryLayer, purpose: str) -> None:
        self.layer, self.purpose = layer, purpose
        self.sends = self.features = self.bytes = 0

    def made(self) -> BoundaryBatch:
        return BoundaryBatch(layer=self.layer, purpose=self.purpose, sends=self.sends, features=self.features, bytes=self.bytes)


class _Located:
    """A layer found: where it is and its number."""

    __slots__ = ("folder", "service", "name", "number")

    def __init__(self, folder: str, service: str, name: str, number: int) -> None:
        self.folder, self.service, self.name, self.number = folder, service, name, number


class _Pending:
    """A read of the service in progress: whether it is settled, and the
    events of the waiters to wake when it is."""

    __slots__ = ("done", "wakes")

    def __init__(self) -> None:
        self.done = False
        self.wakes: set = set()


class _Generation:
    __slots__ = ("number", "values", "pending")

    def __init__(self, number: int) -> None:
        self.number = number
        self.values: dict = {}
        self.pending: dict = {}


class BoundaryService:
    """Shapes of areas from the boundary service (see the module docstring).

    * ``transport``: a :class:`~cendat.contracts.transport.Transport`;
    * ``settings``: the :class:`~cendat.contracts.RunSettings` whose
      ``retries``, ``timeout``, ``deadline`` (of one send) and
      ``budgets.reply_bytes`` the sends follow;
    * ``supervisor``: the engine's register (None: a register of the
      service's own, closed by :meth:`close`);
    * ``clock``: the clock waits and deadlines are measured on;
    * ``held``: the keys every reply is searched for (a tuple of
      credentials or a function returning one); the service sends none;
    * ``rng``: the random numbers of the backoff's jitter;
    * ``target_bytes`` and ``max_expected_bytes``: the byte target of a
      reply and the most a page may be expected to hold (at most
      :data:`TARGET_BYTES` and :data:`MAX_EXPECTED_BYTES`; smaller values
      are for tests)."""

    def __init__(self, transport: Any, *, settings: Optional[RunSettings] = None, supervisor: Optional[Supervisor] = None,
                 clock: Any = None, held: Any = (), rng: Optional[random.Random] = None, target_bytes: int = TARGET_BYTES,
                 max_expected_bytes: int = MAX_EXPECTED_BYTES) -> None:
        if settings is not None and not isinstance(settings, RunSettings):
            raise TypeError("settings is a RunSettings")
        if not (isinstance(target_bytes, int) and 1 <= target_bytes <= TARGET_BYTES):
            raise ValueError(f"target_bytes is a whole number from 1 to {TARGET_BYTES}")
        if not (isinstance(max_expected_bytes, int) and target_bytes <= max_expected_bytes <= MAX_EXPECTED_BYTES):
            raise ValueError(f"max_expected_bytes is a whole number from target_bytes to {MAX_EXPECTED_BYTES}")
        self._transport = transport
        self._settings = settings or RunSettings()
        self._own_register = supervisor is None
        self._supervisor = Supervisor(EngineSettings().max_in_flight) if supervisor is None else supervisor
        self._clock = clock if clock is not None else Clock()
        self._held = held
        self._rng = rng if rng is not None else random.Random()
        self._target = min(target_bytes, max(1, self._settings.budgets.reply_bytes // 4))
        self._max_expected = max_expected_bytes
        #: Every fetch takes its turns for a place to send as one requester.
        self._requester = self._supervisor.grants.requester("the boundary service", clock=self._clock)
        self._lock = threading.Lock()
        self._current = _Generation(1)
        self._names = 0

    def __repr__(self) -> str:
        return f"BoundaryService(generation={self.generation})"

    # -- generations and closing ----------------------------------------------------

    @property
    def generation(self) -> int:
        return self._current.number

    @property
    def supervisor(self) -> Supervisor:
        return self._supervisor

    def refresh(self) -> int:
        """Start a new generation: what was read of the service is read
        again. A fetch in progress keeps the generation it began in."""
        with self._lock:
            self._current = _Generation(self._current.number + 1)
            return self._current.number

    def close(self, timeout: float = 5.0) -> tuple:
        """Close the service's own register (a service made without a
        supervisor): every fetch is cancelled, and the names of those still
        running after ``timeout`` seconds are returned. With an engine's
        supervisor this does nothing: the engine's ``close()`` does it."""
        if not self._own_register:
            return ()
        end = time.monotonic() + max(0.0, float(timeout))
        for token in self._supervisor.begin_close():
            token.cancel()
        return self._supervisor.wait_empty(lambda: end - time.monotonic())

    # -- the calls ----------------------------------------------------------------------

    def fetch(self, request: BoundaryRequest, *, cancel: Any = None, deadline: Optional[float] = None,
              max_sends: int = DEFAULT_MAX_SENDS, max_features: int = DEFAULT_MAX_FEATURES) -> BoundarySet:
        """The shapes ``request`` asks for (see the module docstring).
        ``deadline``: seconds on the service's clock the fetch may take
        (None: no limit but each send's own); ``max_sends``: the most sends
        it may make, retries and discovery included; ``max_features``: the
        most features it may receive. ``OperationCancelled`` when ``cancel``
        is cancelled (the fetch stops at its next step);
        ``RunStateError`` once the service's register is closing."""
        if not isinstance(request, BoundaryRequest):
            raise TypeError("request is a BoundaryRequest")
        job = self._job(request, deadline, max_sends, max_features)
        return self._carry_and_wait(job, lambda: self._fetch(job), cancel)

    def published(self, source: BoundarySource, level: str, kind: str, *, cancel: Any = None,
                  deadline: Optional[float] = None, max_sends: int = 20) -> tuple:
        """The scales (cartographic) or steps (legal) ``source`` publishes
        for ``level``, as read from the service: () when none is."""
        if not isinstance(source, BoundarySource):
            raise TypeError("source is a BoundarySource")
        if level not in LEVELS or kind not in KINDS:
            raise QueryError(Issue(code="query.bad_value", message=f"level is one of {tuple(LEVELS)} and kind one of {KINDS}."))
        job = self._job(None, deadline, max_sends, 1)

        def work() -> tuple:
            generation = self._current
            if kind == "legal":
                return STEPS if self._locate_or_none(job, generation, source, level, kind, None) is not None else ()
            return tuple(s for s in SCALES if self._locate_or_none(job, generation, source, level, kind, s) is not None)

        return self._carry_and_wait(job, work, cancel)

    # -- carrying a job on a thread of its own ----------------------------------------

    def _job(self, request: Optional[BoundaryRequest], deadline: Any, max_sends: Any, max_features: Any) -> _Job:
        if deadline is not None and not (isinstance(deadline, (int, float)) and not isinstance(deadline, bool) and deadline > 0):
            raise QueryError(Issue(code="query.bad_value", message="deadline is a positive number of seconds, or None."))
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 1 for v in (max_sends, max_features)):
            raise QueryError(Issue(code="query.bad_value", message="max_sends and max_features are whole numbers of 1 or more."))
        return _Job(request, clock=self._clock, deadline=deadline, max_sends=max_sends, max_features=max_features)

    @put_down
    def _carry_and_wait(self, job: _Job, work: Callable[[], Any], cancel: Any) -> Any:
        check_cancel(cancel)
        with self._lock:
            self._names += 1
            name = f"cendat-fetch-boundaries-{self._names}"
        try:
            life = self._supervisor.life()
            thread = threading.Thread(target=life.wrap(self._carry), args=(job, work), name=name, daemon=True)
        except Exception as exc:  # noqa: BLE001 - no thread could be made
            raise RunStateError(Issue(code="run.bad_state", message="The boundary fetch could not be started.")) from exc
        timers = self._supervisor.timers(self._clock)
        (job.activity,) = self._supervisor.admit((FETCH_KIND, name, job.token, thread))
        # From before its thread is started until its caller is woken, the
        # fetch holds a virtual clock back, but while it waits itself.
        job.me = timers.join(name)
        try:
            life.start(thread)
        except BaseException as exc:
            # The thread never took the fetch over: it is ended here, and the
            # caller is told. A thread that did come up finds the fetch taken
            # back, returns at once, and settles its own life; one that never
            # did is no longer waited for (ThreadLife.withdrawn).
            if job.handoff.take_back():
                job.activity.end()
                job.me.leave()
                life.withdrawn()
            if isinstance(exc, Exception):
                raise RunStateError(Issue(code="run.bad_state", message="The boundary fetch could not be started.")) from exc
            raise
        with timers.parked(lambda: job.done.is_set() or (cancel is not None and cancel.cancelled), f"the fetch {name}"):
            return self._wait(job, cancel)

    def _carry(self, job: _Job, work: Callable[[], Any]) -> None:
        if not job.handoff.take():
            return
        try:
            job.me.bind()
            job.activity.running()
            job.value = work()
        except _Cancelled:
            job.error = cancelled_error("The boundary fetch was cancelled.")
        except CendatError as exc:
            job.error = exc
        except BaseException as exc:  # noqa: BLE001 - a defect is still an answer for the caller
            job.error = exc
        finally:
            job.done.set()
            job.wake.set()
            try:
                job.activity.end()
            finally:
                job.me.leave()

    def _wait(self, job: _Job, cancel: Any) -> Any:
        """The job's outcome; a cancel stops the wait at once and the job at
        its next step. The wait is woken by the job's end, and by a cancel
        token that notifies (``on_cancel``, as the engine's do); a token
        that cannot is looked at every :data:`_POLL` seconds."""
        crossing("a wait for a fetch")
        subscribe = getattr(cancel, "on_cancel", None)
        unlink = None
        if callable(subscribe):
            unlink = subscribe(job.wake.set)
        try:
            notified = cancel is None or unlink is not None
            while not job.done.is_set():
                if cancel is not None and cancel.cancelled:
                    job.token.cancel()
                    raise cancelled_error("The boundary fetch was cancelled.")
                job.wake.wait(_INTERRUPTIBLE if notified else _POLL)
        finally:
            if callable(unlink):
                unlink()
        if cancel is not None and cancel.cancelled:
            raise cancelled_error("The boundary fetch was cancelled.")
        if job.error is not None:
            raise job.error
        return job.value

    # -- discovery -------------------------------------------------------------------

    def _known(self, job: _Job, generation: _Generation, key: tuple, read: Callable[[], Any]) -> Any:
        """What ``key`` is in ``generation``: remembered, or read once (one
        reader at a time; the others wait for it). A failure to read is not
        remembered."""
        while True:
            with self._lock:
                if key in generation.values:
                    return generation.values[key]
                pending = generation.pending.get(key)
                mine = pending is None
                if mine:
                    pending = generation.pending[key] = _Pending()
            if not mine:
                self._until(job, pending)
                continue
            try:
                value = read()
                with self._lock:
                    generation.values[key] = value
                return value
            finally:
                with self._lock:
                    generation.pending.pop(key, None)
                    pending.done = True
                    wakes, pending.wakes = pending.wakes, set()
                for wake in wakes:
                    wake.set()

    @contextlib.contextmanager
    def _woken_at_its_deadline(self, job: _Job, wake: threading.Event) -> Iterator[Callable[[], bool]]:
        """While inside, the job's own deadline (when it has one) sets
        ``wake`` on the service's clock; gives what says whether it did."""
        entry = None
        timers = self._supervisor.timers(self._clock) if job.ends_at is not None else None
        try:
            if timers is not None:
                entry = timers.arm(job.ends_at, wake, item=wake, participant=timers.current())
            yield lambda: entry is not None and entry.state == "due"
        finally:
            if entry is not None:
                entry.drop()
            elif timers is not None:
                timers.forget(wake)

    def _until(self, job: _Job, pending: "_Pending") -> None:
        """Wait until ``pending`` is settled, woken by its reader or by the
        job's cancel (never by a tick; the job's deadline bounds the wait),
        then look at the job (its cancel and its deadline)."""
        crossing("a wait for a fetch")
        wake = threading.Event()
        with self._lock:
            if pending.done:
                wake.set()
            else:
                pending.wakes.add(wake)
        parked = self._supervisor.timers(self._clock).parked
        unlink = job.token.on_cancel(wake.set)
        try:
            with self._woken_at_its_deadline(job, wake) as passed:
                while not wake.is_set():
                    left = job.left()
                    if left is not None and left <= 0:
                        break
                    with parked(lambda: wake.is_set() or job.token.cancelled or passed(), "another fetch's read"):
                        wake.wait(_INTERRUPTIBLE if left is None else min(_INTERRUPTIBLE, left))
        finally:
            unlink()
            with self._lock:
                pending.wakes.discard(wake)
        job.check()

    def _document(self, job: _Job, request: Request, what: str) -> Any:
        reply = self._exchange(job, request, kind="metadata")
        if reply.outcome == "document":
            return reply.document
        raise _Unread(f"{what} could not be read: {_why(reply)}")

    def _folders(self, job: _Job, generation: _Generation) -> frozenset:
        return self._known(job, generation, ("root",),
                           lambda: parse_folders(self._document(job, Request(endpoint="tiger_root"), "the list of folders")))

    def _services(self, job: _Job, generation: _Generation, folder: str) -> frozenset:
        request = Request(endpoint="tiger_folder", tiger=TigerQuery(folder=folder))
        return self._known(job, generation, ("folder", folder),
                           lambda: parse_services(folder, self._document(job, request, f"the list of services of {folder}")))

    def _layers(self, job: _Job, generation: _Generation, folder: str, service: str) -> tuple:
        request = Request(endpoint="tiger_layers", tiger=TigerQuery(folder=folder, service=service))
        where = f"{folder}/{service}"
        return self._known(job, generation, ("service", folder, service),
                           lambda: parse_layers(where, self._document(job, request, f"the description of {where}")))

    def _locate(self, job: _Job, generation: _Generation, source: BoundarySource, level: str, kind: str,
                scale: Optional[str]) -> _Located:
        """The layer of ``level`` of ``kind`` (at ``scale``), found by name;
        ``_NotPublished`` on the service's evidence; ``_Unread``."""
        folder = source.folder(kind)
        what = "cartographic" if kind == "cartographic" else "legal"
        if folder is None:
            raise _NotPublished(f"No {what} boundaries are published for {source.family} {source.vintage}.")
        if folder not in self._folders(job, generation):
            raise _NotPublished(f"The boundary service has no folder {folder}: no {what} boundaries are published for "
                                f"{source.family} {source.vintage}.")
        service = source.service(kind, level)
        if service not in self._services(job, generation, folder):
            raise _NotPublished(f"The boundary service's folder {folder} has no service {service}.")
        name = layer_name(level, kind, scale)
        number = find_layer(self._layers(job, generation, folder, service), name)
        if number is None:
            raise _NotPublished(f"The boundary service's {folder}/{service} has no layer {name!r}.")
        return _Located(folder, service, name, number)

    def _locate_or_none(self, job: _Job, generation: _Generation, source: BoundarySource, level: str, kind: str,
                        scale: Optional[str]) -> Optional[_Located]:
        try:
            return self._locate(job, generation, source, level, kind, scale)
        except _NotPublished:
            return None
        except _Unread as exc:
            raise _unavailable(f"The boundary service could not be read: {clipped(exc.reason)}.") from None
        except _Stop as stop:
            raise _unavailable(f"The boundary service could not be read: {clipped(stop.reason)}.") from None

    # -- sending ---------------------------------------------------------------------------

    def _held_now(self) -> tuple:
        held = self._held() if callable(self._held) else self._held
        return tuple(c for c in (held or ()) if isinstance(c, Credential))

    @contextlib.contextmanager
    def _sent(self, job: _Job, request: Request, attempt: int, kind: str) -> Iterator[Any]:
        """One send, its reply given inside the block: it holds a place under
        the supervisor's limit until the transport returns, and the reply's
        bytes until the block ends. The wait for the place ends with the
        fetch's cancel, its deadline, or the register closing."""
        settings, supervisor = self._settings, self._supervisor
        ceiling = min(settings.budgets.reply_bytes, REPLY_CEILING)
        if supervisor.grants.bytes.limit is not None:
            ceiling = min(ceiling, supervisor.grants.bytes.limit)  # a larger one could not be sent
        job.check()
        want = Want(f"cendat-send-boundaries-{job.sends}-{attempt}", cancel=job.token, ceiling=ceiling,
                    host=supervisor.grants.host(self._transport, request, self._clock))
        try:
            grant = supervisor.grants.wait(self._requester, want, supervisor.timers(self._clock), ends_at=job.ends_at)
        except (_NoPlace, SupervisorClosing):
            raise _Cancelled() from None
        if grant is None:
            raise job.unsent()
        body = None
        try:
            try:
                left = job.left()  # what the wait for the place left of the fetch's time
                if left is not None and left <= 0:
                    raise job.unsent()
                deadline = settings.deadline if left is None else min(settings.deadline, left)
                context = SendContext(credential=None, timeout=min(settings.timeout, deadline), deadline=deadline,
                                      max_reply_bytes=ceiling, cancel=job.token, held=self._held_now,
                                      decoding=decoding(supervisor.timers(self._clock), job.token),
                                      trace=SendTrace(run=_TRACE_RUN, attempt=attempt, kind=kind))
                grant.activity.running()
                reply = self._transport.send(request, context)
                body = grant.keep(reply.bytes)
            finally:
                grant.abandon()
            yield reply
        finally:
            if body is not None:
                body.release()

    def _exchange(self, job: _Job, request: Request, *, kind: str = "geometry_page", batch: Optional[_Batch] = None,
                  check: Optional[Callable[[Any], Any]] = None) -> Any:
        """Send ``request`` until it gives an answer: ``1 + retries`` sends
        at most, every one spent from the job's budget. A retryable reply,
        or one ``check`` refuses (returning a reason), is sent again after a
        wait; the last reply is returned whatever it is (with ``check``'s
        reason as ``job``-side text when it refused it)."""
        limit = 1 + self._settings.retries
        for attempt in range(1, limit + 1):
            job.spend_send()
            with self._sent(job, request, attempt, kind) as reply:
                job.bytes += reply.bytes
                if batch is not None:
                    batch.sends += 1
                    batch.bytes += reply.bytes
                if job.token.cancelled:
                    raise _Cancelled()
                retry = reply.outcome == "retryable"
                wait = reply.retry_after
                if not retry and check is not None:
                    problem = check(reply)
                    if problem is not None:
                        retry, wait = True, None
                        if attempt == limit:
                            return _Malformed(problem, reply)
                if not retry or attempt == limit:
                    return reply
            delay = min(MAX_RETRY_WAIT, wait) if wait is not None else self._backoff(attempt)
            left = job.left()
            if left is not None and delay >= left:
                raise _Stop("the fetch's deadline passed before it was settled")
            if self._supervisor.timers(self._clock).wait(delay, job.token):
                raise _Cancelled()
        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, attempt: int) -> float:
        return min(MAX_RETRY_WAIT, float(2 ** (attempt - 1))) * (0.5 + 0.5 * self._rng.random())

    # -- the estimate of a feature's bytes -----------------------------------------------

    def _per_feature(self, job: _Job, level: str, detail: Optional[str], geometry: bool) -> float:
        if not geometry:
            return float(_ATTRIBUTE_BYTES)
        if job.estimate_features > 0:
            return max(float(_FLOOR_BYTES), job.estimate_bytes / job.estimate_features)
        if level == "state" and detail in _STATES_CARTOGRAPHIC:
            return float(_STATES_CARTOGRAPHIC[detail])
        return max(float(_FLOOR_BYTES), PRIOR_BYTES[level] * _FACTORS.get(detail or "full", 1.0))

    def _page_size(self, per_feature: float) -> int:
        n = int(self._target // per_feature)
        n = max(1, min(MAX_PAGE, n))
        while n > 1 and n * per_feature > self._max_expected:
            n -= 1  # pragma: no cover - the target is below the most expected
        return n

    # -- the fetch -----------------------------------------------------------------------

    def _fetch(self, job: _Job) -> BoundarySet:
        request = job.request
        generation = self._current
        try:
            if request.kind == "legal":
                self._legal(job, generation, request)
            else:
                self._cartographic(job, generation, request)
        except _Stop as stop:
            for geoid in job.open():
                job.settle(geoid, "failed", f"Not settled: {stop.reason}.")
        return self._made(job)

    def _made(self, job: _Job) -> BoundarySet:
        missing = [BoundaryMissing(geoid=g, status=status, reason=reason) for g, (status, reason) in job.ended.items()]
        return BoundarySet(request=job.request, batches=tuple(b.made() for b in job.batches), features=tuple(job.held.values()),
                           missing=tuple(missing), unasked=job.unasked, duplicates=job.duplicates, sends=job.sends,
                           bytes=job.bytes)

    def _find(self, job: _Job, generation: _Generation, request: BoundaryRequest, kind: str,
              scale: Optional[str]) -> Optional[_Located]:
        """The layer, or None after settling every open identifier as not
        published, or failed when the service could not be read."""
        try:
            return self._locate(job, generation, request.source, request.level, kind, scale)
        except _NotPublished as exc:
            for geoid in job.open():
                job.settle(geoid, "not_published", exc.reason)
        except _Unread as exc:
            for geoid in job.open():
                job.settle(geoid, "failed", f"The boundary service could not be read: {exc.reason}.")
        return None

    def _legal(self, job: _Job, generation: _Generation, request: BoundaryRequest) -> None:
        located = self._find(job, generation, request, "legal", None)
        if located is None:
            return
        step = request.step
        layer = BoundaryLayer(kind="legal", vintage=request.source.vintage, folder=located.folder, service=located.service,
                              layer=located.name, step=step)
        batch = self._batch(job, layer, "shapes")
        self._by_filter(job, request, located, batch, scale=None, step=step)
        self._by_list(job, request, located, batch, job.open(), scale=None, step=step)
        for geoid in job.open():
            job.settle(geoid, "unresolved", "The service returned no shape for it, asked for by its filter and again by its "
                                            "identifier.")

    def _cartographic(self, job: _Job, generation: _Generation, request: BoundaryRequest) -> None:
        located = self._find(job, generation, request, "cartographic", request.scale)
        if located is None:
            return
        source = request.source

        def layer_of(where: _Located, scale: str) -> BoundaryLayer:
            return BoundaryLayer(kind="cartographic", vintage=source.vintage, folder=where.folder, service=where.service,
                                 layer=where.name, scale=scale)

        batch = self._batch(job, layer_of(located, request.scale), "shapes")
        self._by_filter(job, request, located, batch, scale=request.scale, step=None)
        self._by_list(job, request, located, batch, job.open(), scale=request.scale, step=None)
        absent = {request.scale}
        for scale in finer_scales(request.scale):
            if not job.open():
                break
            try:
                finer = self._locate(job, generation, source, request.level, "cartographic", scale)
            except (_NotPublished, _Unread):
                continue
            absent.add(scale)
            batch = self._batch(job, layer_of(finer, scale), "shapes")
            self._by_list(job, request, finer, batch, job.open(), scale=scale, step=None)
            self._by_list(job, request, finer, batch, job.open(), scale=scale, step=None)
        if job.open():
            self._evidence(job, generation, request, sorted(absent, key=SCALES.index))

    def _batch(self, job: _Job, layer: BoundaryLayer, purpose: str) -> _Batch:
        batch = _Batch(layer, purpose)
        job.batches.append(batch)
        return batch

    # -- queries ----------------------------------------------------------------------------

    def _query(self, located: _Located, where: TigerWhere, *, step: Optional[str], offset: int, page: int,
               geometry: bool = True) -> Request:
        return Request(endpoint="tiger_query", tiger=TigerQuery(
            folder=located.folder, service=located.service, layer=located.number, where=where,
            step=None if step == "full" else step,
            return_geometry=geometry, out_fields=_FIELDS, order_by="OBJECTID", offset=offset, page_size=page))

    def _by_filter(self, job: _Job, request: BoundaryRequest, located: _Located, batch: _Batch, *, scale: Optional[str],
                   step: Optional[str]) -> None:
        """The request's own filter: a list by identifiers, or a prefix or
        states, paged."""
        if request.geoids is not None:
            self._by_list(job, request, located, batch, job.open(), scale=scale, step=step)
            return
        if request.prefix is not None:
            where = TigerWhere(field="GEOID", op="like", values=(request.prefix,))
        elif len(request.states) == 1:
            where = TigerWhere(field="STATE", op="eq", values=request.states)
        else:
            where = TigerWhere(field="STATE", op="in", values=request.states)
        detail = scale if scale is not None else step
        offset = 0
        cap = MAX_PAGE  # after a refusal, no page is larger than the half that was refused
        page = self._page_size(self._per_feature(job, request.level, detail, True))
        while True:
            reply = self._exchange(job, self._query(located, where, step=step, offset=offset, page=page), batch=batch,
                                   check=_collection)
            if _refused(reply):
                if page == 1:
                    # This one feature cannot come back by the filter: it is
                    # passed over, asked for alone later (where it ends as a
                    # failure naming the refusal), and the pages after it
                    # are sized afresh.
                    offset += 1
                    cap = MAX_PAGE
                    page = self._page_size(self._per_feature(job, request.level, detail, True))
                    continue
                cap = page = max(1, page // 2)
                continue
            if reply.failed or isinstance(reply, _Malformed):
                return  # the identifiers still open are asked for by their identifiers
            features, more = read_features(reply.document, geometry=True)
            self._take(job, request, batch, features, scale=scale, step=step, nbytes=reply.bytes)
            if not more:
                return
            if not features:
                return  # a page that says more remain but holds nothing: the rest by identifiers
            offset += len(features)
            page = min(cap, self._page_size(self._per_feature(job, request.level, detail, True)))

    def _chunks(self, located: _Located, geoids: list, per_page: int, step: Optional[str], geometry: bool) -> list:
        """``geoids`` cut into lists that fit a URL of :data:`MAX_URL_CHARS`
        and ``per_page`` features each."""
        chunks = []
        i = 0
        while i < len(geoids):
            n = min(per_page, len(geoids) - i)
            while True:
                where = TigerWhere(field="GEOID", op="in", values=tuple(geoids[i:i + n]))
                url = request_url(self._query(located, where, step=step, offset=0, page=n, geometry=geometry))
                if len(url) <= MAX_URL_CHARS or n == 1:
                    break
                n = max(1, (n * MAX_URL_CHARS) // len(url) - 1)
            chunks.append(geoids[i:i + n])
            i += n
        return chunks

    def _by_list(self, job: _Job, request: BoundaryRequest, located: _Located, batch: _Batch, geoids: list, *,
                 scale: Optional[str], step: Optional[str]) -> None:
        """Ask for ``geoids`` by their identifiers, in lists; a list the
        service refuses as too large is halved, and an identifier refused
        alone is a failure of its own."""
        if not geoids:
            return
        detail = scale if scale is not None else step
        queue = self._chunks(located, geoids, self._page_size(self._per_feature(job, request.level, detail, True)), step, True)
        while queue:
            chunk = [g for g in queue.pop(0) if g not in job.held and g not in job.ended]
            if not chunk:
                continue
            where = TigerWhere(field="GEOID", op="in", values=tuple(chunk))
            reply = self._exchange(job, self._query(located, where, step=step, offset=0, page=len(chunk)), batch=batch,
                                   check=_collection)
            if _refused(reply):
                if len(chunk) == 1:
                    job.settle(chunk[0], "failed", f"The service refused the reply for this area alone as too large: "
                                                   f"{_why(reply)}")
                    continue
                # Halve it, and no later list is longer than the half.
                half = len(chunk) // 2
                queue = [part for c in [chunk[:half], chunk[half:]] + queue for part in _cut(c, half)]
                continue
            if isinstance(reply, _Malformed) or reply.failed:
                for geoid in chunk:
                    job.settle(geoid, "failed", f"The service's reply could not be used: {_why(reply)}")
                continue
            features, more = read_features(reply.document, geometry=True)
            self._take(job, request, batch, features, scale=scale, step=step, nbytes=reply.bytes)
            if more:
                # The list holds more features than one reply gave: ask again
                # for what is still open of it, in smaller lists.
                rest = [g for g in chunk if g not in job.held and g not in job.ended]
                if rest and len(rest) < len(chunk):
                    queue[:0] = [rest]

    def _take(self, job: _Job, request: BoundaryRequest, batch: _Batch, features: tuple, *, scale: Optional[str],
              step: Optional[str], nbytes: int) -> None:
        """Reconcile one reply's features with what was asked."""
        if features:
            job.estimate_bytes += nbytes
            job.estimate_features += len(features)
        for geoid, shape, land, water in features:
            job.received += 1
            batch.features += 1
            if job.received > job.max_features:
                raise _Stop(f"the fetch's budget of {job.max_features:,} features was reached")
            if geoid not in job.asked:
                job.unasked += 1
                continue
            if geoid in job.ended:
                if job.ended[geoid][0] == "conflicting":
                    job.duplicates += 1
                continue
            if isinstance(shape, _NoShape):
                job.settle(geoid, "failed", f"The service's shape for it was refused: {shape}.")
                continue
            held = job.held.get(geoid)
            if held is not None:
                if held.geometry == shape:
                    job.duplicates += 1
                    continue
                job.held.pop(geoid, None)
                job.ended[geoid] = ("conflicting", "The service returned two different shapes for it; both were refused.")
                continue
            feature = BoundaryFeature(geoid=geoid, geometry=shape, area_land=land, area_water=water, scale=scale, step=step)
            job.held[geoid] = feature

    # -- the evidence for a missing cartographic shape --------------------------------------

    def _evidence(self, job: _Job, generation: _Generation, request: BoundaryRequest, scales: list) -> None:
        """Ask the legal layer of the same vintage for the land and water
        area of every identifier still missing (attributes only)."""
        tried = ", ".join(scales)
        try:
            located = self._locate(job, generation, request.source, request.level, "legal", None)
        except _NotPublished as exc:
            for geoid in job.open():
                job.settle(geoid, "unresolved", f"No cartographic layer ({tried}) has a shape for it, and there is no "
                                                f"evidence why: {exc.reason}")
            return
        except _Unread as exc:
            for geoid in job.open():
                job.settle(geoid, "failed", f"No cartographic layer ({tried}) has a shape for it, and the evidence could "
                                            f"not be read: {exc.reason}.")
            return
        layer = BoundaryLayer(kind="legal", vintage=request.source.vintage, folder=located.folder, service=located.service,
                              layer=located.name)
        batch = self._batch(job, layer, "evidence")
        geoids = job.open()
        areas: dict = {}
        unreadable: Optional[str] = None
        for chunk in self._chunks(located, geoids, self._page_size(_ATTRIBUTE_BYTES), None, False):
            where = TigerWhere(field="GEOID", op="in", values=tuple(chunk))
            reply = self._exchange(job, self._query(located, where, step=None, offset=0, page=len(chunk), geometry=False),
                                   batch=batch, check=_collection)
            if isinstance(reply, _Malformed) or reply.failed:
                unreadable = _why(reply)
                continue
            features, _ = read_features(reply.document, geometry=False)
            batch.features += len(features)
            for geoid, _shape_, land, water in features:
                if geoid in areas and areas[geoid] != (land, water):
                    areas[geoid] = None  # two different answers: no evidence either way
                elif geoid not in areas:
                    areas[geoid] = (land, water)
        for geoid in geoids:
            found = areas.get(geoid)
            if geoid in areas and found is None:
                job.settle(geoid, "unresolved", f"No cartographic layer ({tried}) has a shape for it, and the legal layer of "
                                                f"the same vintage gave two different land and water areas for it.")
                continue
            if found is None:
                if unreadable is not None:
                    job.settle(geoid, "failed", f"No cartographic layer ({tried}) has a shape for it, and the evidence could "
                                                f"not be read: {unreadable}")
                else:
                    job.settle(geoid, "unresolved", f"No cartographic layer ({tried}) has a shape for it, and the legal layer "
                                                    f"of the same vintage does not list it either.")
                continue
            land, water = found
            if land == 0 and isinstance(water, int) and water > 0:
                job.settle(geoid, "water_only", f"An area of water only: the legal layer of the same vintage gives it no land "
                                                f"and {water:,} square metres of water, and cartographic layers ({tried}) "
                                                f"have no shape for it.")
            else:
                job.settle(geoid, "unresolved", f"No cartographic layer ({tried}) has a shape for it, though the legal layer "
                                                f"of the same vintage does not show it as water only.")


class _Malformed:
    """A reply the service gave every time in a shape that cannot be used."""

    failed = True
    outcome = "malformed"

    def __init__(self, problem: str, reply: Any) -> None:
        self.problem = problem
        self.reply = reply
        self.bytes = reply.bytes
        self.status = reply.status
        self.failure = None


def _collection(reply: Any) -> Optional[str]:
    """None when a document reply is a collection of features (or the reply
    is no document); else the reason it is not."""
    if reply.outcome != "document":
        return None
    try:
        read_features(reply.document, geometry=False)
    except ValueError as exc:
        return str(exc)
    return None


def _cut(items: list, size: int) -> list:
    """``items`` in lists of at most ``size``."""
    size = max(1, size)
    return [items[i:i + size] for i in range(0, len(items), size)]


def _refused(reply: Any) -> bool:
    """Whether a reply is a refusal as too large: the service's refusal page
    (``too_long``), or a reply over the transport's ceiling."""
    failure = getattr(reply, "failure", None)
    return failure is not None and failure.kind == "reply_too_large"


def _why(reply: Any) -> str:
    """Why a reply could not be used, newly written."""
    if isinstance(reply, _Malformed):
        return f"{reply.problem}, every time it was asked for."
    if reply.outcome == "document":
        return "the reply is not what was asked for."
    failure = reply.failure
    if failure is None:
        return f"the reply was {reply.outcome}."
    if failure.kind == "unexpected_status" and reply.status == 404:
        return "the layer was not found (HTTP 404): the service's layers may have changed since they were read; refresh."
    if failure.kind == "error_object":
        return "the service answered with its error message (HTTP 200)."
    return failure.reason
