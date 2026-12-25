"""The scripted transport of a :class:`~cendat.testing.Scenario`.

:class:`ScenarioTransport` implements
:class:`cendat.contracts.transport.Transport` for the reference engine's
own unit tests, whose scenarios script outcomes by the engine's view of a
request (its kind, target, parent path, codes and chunk number). It is
**not** the acceptance boundary: the acceptance exercise runs the engine
against :class:`~cendat.testing.fake_api.FakeCensusAPI` through
:class:`~cendat.testing.transport.FakeTransport`, which sees only the
request.

What it is told and what it answers from:

* Before each send the reference engine says which case and target the
  send is for, and the work's view of it (:meth:`ScenarioTransport.note`,
  called through the engine's send observer, on the thread that sends);
  the case's scripts are matched against that (``Case.on``), as they always
  were. The work's view is not in the request: a column chunk's number and
  the index of a target that shares its product and level with another
  cannot be read from it.
* The content of an answer comes from the request: a data request's rows
  are the rows of the target's universe that its ``for`` and ``in`` select,
  projected onto its ``get`` (a request for another product than the
  target's is the API's 404); a boundary request's features are those of
  the target's rows that its filters select. A lookup lists the codes its
  request asks for.
* A scripted outcome becomes the :class:`~cendat.contracts.Reply` a
  transport would return for it: :class:`~cendat.testing.Retryable`,
  :class:`~cendat.testing.Fatal` and :class:`~cendat.testing.TooLong` as
  failed replies with their status and kind (a final failure with any
  status, as scripted, though a real service's 500 would be retryable);
  :class:`~cendat.testing.Rows` as a table, or as a malformed reply when it
  is not a table the decoder accepts (every table reply is judged by
  :func:`cendat.engine.replies.body_kind`, the decoder's own judge, over the
  JSON the service would send: a lone surrogate, a non-finite number, or a
  cell that is not text or null is a malformed reply here as from a
  service); :class:`~cendat.testing.Empty` as HTTP 204;
  :class:`~cendat.testing.EmptyTable` as a header without rows;
  :class:`~cendat.testing.Drop`, :class:`~cendat.testing.MissingFeatures`
  and :class:`~cendat.testing.Features` as the answer less, or exactly,
  what they name; :class:`~cendat.testing.Stall` holds the send at its
  gate (until released; by default the send is dropped, a connection
  error, when its run is cancelled meanwhile, and with ``ignore_cancel`` it
  stays until released whatever happens to its run). The send is counted
  on :attr:`ScenarioTransport.wire` while it is inside ``send``; the engine
  keeps its own account. :class:`~cendat.testing.InternalError` cannot be sent by any
  service: it raises :class:`InjectedInternalError`, a
  :class:`~cendat.engine.work.SendDefect`, which stands for a defect in the
  engine's own send path.

A send whose cancellation is already set when it enters is never sent: its
script is not consulted, it is not counted on the wire, and the reply is
:func:`~cendat.contracts.transport.cancelled_reply`'s, as from every
transport (the note said for it is used up). The transport never
throttles: :meth:`ScenarioTransport.throttle` says "no limit, no pause".

**The ceiling on reply bytes** (``SendContext.max_reply_bytes``) is
enforced as the fake services' transport enforces it: a reply whose body,
as a service would send it (the compact JSON of its table or document),
is longer than the ceiling is the failed reply ``reply_too_large``, with
the ceiling's bytes counted, before it is searched for a key: every data,
lookup and boundary reply. Scripted failures and empty answers have no body
to measure, and neither has a product's metadata here, which is a
stand-in (an empty document) for the services' much longer one and is not
measured.

Every reply is searched for every credential the context holds, as a
transport must. Reply bytes are counted as the reference engine always
counted them (a table's compact JSON,
:func:`cendat.engine.replies.reply_bytes`; a boundary reply's identifiers and
geometry texts), so results made before are made again byte for byte.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Optional

from cendat.contracts import FailureInfo, Reply, ReplyTable
from cendat.contracts.transport import MAX_RETRY_WAIT, UNTHROTTLED, HostThrottle, cancelled_in_flight_reply, cancelled_reply
from cendat.engine.checks import lookup_columns
from cendat.engine.credential import reply_echoes
from cendat.engine.inflight import Wire, hold
from cendat.engine.replies import body_kind, decode_reply, reply_bytes
from cendat.engine.work import SendDefect

from .scenario import (
    Drop,
    Empty,
    EmptyTable,
    Fatal,
    Features,
    InternalError,
    MissingFeatures,
    Retryable,
    Rows,
    Stall,
    TooLong,
)
from .transport import take_in

__all__ = ["ABANDONED", "InjectedInternalError", "OTHER_SHAPE", "ScenarioTransport"]

#: The second shape a case's ``conflicting`` identifiers arrive with: a
#: usable boundary unlike any the builders make.
OTHER_SHAPE = '{"type":"Polygon","coordinates":[[[-179,-89],[-178,-89],[-178,-88],[-179,-88],[-179,-89]]]}'

#: What a test transport returns for a held send it drops because the
#: send's run was cancelled (the run has stopped waiting for it): what every
#: transport returns for a send cancelled in flight.
ABANDONED = cancelled_in_flight_reply()


class InjectedInternalError(SendDefect):
    """A scripted defect inside the engine's send path (no service can
    send one): a :class:`~cendat.engine.work.SendDefect`, so the engine
    treats it as an internal error of the work in hand."""


def _echoed(context: Any, parsed: Any) -> bool:
    keys = context.credentials
    if not keys:
        return False
    try:
        body = json.dumps(parsed, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        body = None
    return reply_echoes(keys, body=body, parsed=parsed)


def _failed(outcome: str, kind: str, reason: str, status: Optional[int] = None, retry_after: Optional[float] = None) -> Reply:
    return Reply(outcome=outcome, status=status, failure=FailureInfo(kind=kind, reason=reason, retryable=outcome == "retryable"),
                 retry_after=retry_after if outcome == "retryable" else None)


_ECHO = _failed("final", "credential_echo", "The reply contained the API key; it was refused.", 200)
_MALFORMED = _failed("retryable", "malformed_reply", "The reply is not a well-formed table.", 200)


def _table(header: Any, rows: Any) -> Optional[ReplyTable]:
    """The table a scripted header and rows come to, judged as the decoder
    judges a reply: their JSON, as the service would send it (escaped, so a
    lone surrogate is sent as a service would send one), must be a table by
    :func:`~cendat.engine.replies.body_kind`, which gives the table backed
    by that JSON, exactly as :func:`~cendat.engine.replies.decode_reply`
    builds it. None for anything the decoder would refuse."""
    try:
        body = json.dumps([list(header)] + [list(r) for r in rows], separators=(",", ":")).encode("ascii")
    except (TypeError, ValueError, RecursionError):
        return None
    kind, parsed = body_kind(body)
    return parsed if kind == "table" and isinstance(parsed, ReplyTable) else None


def _served_bytes(value: Any) -> int:
    """The bytes of ``value`` as a service sends it: its compact JSON,
    UTF-8 (a text the JSON cannot hold as UTF-8 is counted escaped)."""
    try:
        text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return 0
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return len(json.dumps(value, separators=(",", ":")).encode("ascii"))


def _over_ceiling(size: int, context: Any) -> Optional[Reply]:
    """The failed reply ``reply_too_large``, as the fake services'
    transport makes it (reading stops at the ceiling), when ``size`` passes
    the context's ceiling; else None."""
    ceiling = getattr(context, "max_reply_bytes", None)
    if ceiling is None or size <= ceiling:
        return None
    return decode_reply(status=None, headers=(), body=bytes(min(size, ceiling)), error="too_large")


class _Note:
    __slots__ = ("case", "kind", "target", "path", "codes", "chunk")

    def __init__(self, case: Any, kind: str, target: int, path: tuple, codes: Any, chunk: Optional[int]) -> None:
        self.case, self.kind, self.target, self.path, self.codes, self.chunk = case, kind, target, path, codes, chunk


class ScenarioTransport:
    """A transport answering from a scenario's cases (see the module
    docstring). ``wire`` counts its sends while they are inside ``send``;
    ``clock`` is kept for callers (a scripted stall holds until it is
    released: the engine, not this transport, enforces a run's deadline). A data
    reply is given to the engine :attr:`piece` bytes at a time when it takes it
    so."""

    #: The bytes of a data reply that arrive at once.
    piece = 64 * 1024

    def __init__(self, *, wire: Optional[Wire] = None, clock: Any = None) -> None:
        self.wire = wire if wire is not None else Wire()
        self.clock = clock
        self._local = threading.local()

    def note(self, case: Any, kind: str, target: int, path: tuple = (), codes: Any = None, chunk: Optional[int] = None) -> None:
        """Say what the next send on this thread is for, as the case's
        scripts name it."""
        self._local.note = _Note(case, kind, target, tuple(path), codes, chunk)

    def on_throttle(self, callback: Any) -> Any:
        return lambda: None

    def throttle(self, host: str) -> HostThrottle:
        """No limit and no pause: this transport never throttles."""
        return UNTHROTTLED

    def close(self) -> None:
        pass

    def send(self, request: Any, context: Any) -> Reply:
        note = getattr(self._local, "note", None)
        self._local.note = None
        if note is None:
            raise RuntimeError("a scenario transport is told what each send is for before it is sent")
        if context.cancelled:
            return cancelled_reply()  # cancelled before it entered: never sent
        wire = self.wire
        wire.enter()
        try:
            outcome = note.case.next_outcome(note.kind, note.target, note.path, note.codes, note.chunk, request=request)
            while isinstance(outcome, Stall):
                # No clock: a scripted stall holds until released (the engine
                # enforces the run's deadline itself).
                if hold(outcome.gate, context, None, 0.0, drop_on_cancel=not outcome.ignore_cancel) == "cancelled":
                    return ABANDONED  # dropped: its run was cancelled
                outcome = outcome.then
            if isinstance(outcome, InternalError):
                raise InjectedInternalError(outcome.message)
            return self._reply(note, request, outcome, context)
        finally:
            wire.exit()

    # -- replies -------------------------------------------------------------

    def _reply(self, note: _Note, request: Any, outcome: Any, context: Any) -> Reply:
        if isinstance(outcome, Retryable):
            wait = None if outcome.retry_after is None else min(MAX_RETRY_WAIT, float(outcome.retry_after))
            return _failed("retryable", outcome.kind, f"The request failed: {outcome.kind}.", outcome.status, wait)
        if isinstance(outcome, Fatal):
            refused = outcome.kind == "invalid_key"
            return _failed("key_refused" if refused else "final", outcome.kind, f"The request failed: {outcome.kind}.", outcome.status)
        if isinstance(outcome, TooLong):
            return _failed("too_long", "http_error", "The request was too long for the service.", outcome.status)
        if note.kind == "metadata":
            if isinstance(outcome, Empty):
                return Reply(outcome="empty", status=204)
            # Not held to the ceiling: this document is a stand-in for a
            # product's metadata, not something a service sent, so its size
            # says nothing of what a service would send.
            return Reply(outcome="document", status=200, document={"fips": []})
        if note.kind == "geometry":
            return self._geometry(note, request, outcome, context)
        if note.kind == "lookup":
            return self._lookup(note, request, outcome, context)
        return self._data(note, request, outcome, context)

    def _arriving(self, header: Any, rows: Any, context: Any) -> Optional[Reply]:
        """A data reply given to the engine as it arrives, when it takes it
        so: the JSON a service would send. None: it does not, or the rows
        cannot be written so."""
        try:
            body = json.dumps([list(header)] + [list(r) for r in rows], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            return None
        reply = take_in(context, status=200, headers=(), body=body, piece=self.piece)
        if reply is not None and reply.failure is not None and reply.failure.kind in ("credential_echo", "malformed_reply"):
            return _ECHO if reply.failure.kind == "credential_echo" else _MALFORMED
        return reply

    def _rows_reply(self, header: Any, rows: Any, context: Any, nbytes: Optional[int] = None) -> Reply:
        served = _served_bytes([list(header)] + [list(r) for r in rows])  # the table's compact JSON: reply_bytes() of it
        too_large = _over_ceiling(served, context)
        if too_large is not None:
            return too_large
        table = _table(header, rows)
        if table is None:
            return _MALFORMED
        if _echoed(context, [list(table.header)] + [list(r) for r in table.rows]):
            return _ECHO
        size = served if nbytes is None else nbytes
        return Reply(outcome="table", status=200, table=table, bytes=size)

    def _lookup(self, note: _Note, request: Any, outcome: Any, context: Any) -> Reply:
        if isinstance(outcome, Empty):
            return Reply(outcome="empty", status=204)
        if isinstance(outcome, EmptyTable):
            return self._rows_reply(lookup_columns(request), (), context)
        if isinstance(outcome, Rows):
            return self._rows_reply(outcome.header, outcome.rows, context)
        universe = note.case.universes[note.target]
        level = request.for_[0]
        parents = [n for n, _ in request.in_]
        positions = [universe.position(n) for n in parents + [level]]
        if any(p is None for p in positions):
            return Reply(outcome="empty", status=204)
        keys = set()
        for row in universe.select(list(request.in_)):
            key = tuple(row[p] for p in positions)
            if any(c is None for c in key):
                continue
            if isinstance(outcome, Drop) and key[-1] in outcome.codes:
                continue
            keys.add(key)
        if not keys:
            return Reply(outcome="empty", status=204)
        found = sorted({k[-1] for k in keys})
        rows = [tuple("" for _ in request.get) + k for k in sorted(keys)]
        # Counted as the reference engine always counted a listing's bytes.
        size = reply_bytes(("NAME", level), [("", c) for c in found])
        return self._rows_reply(lookup_columns(request), rows, context, nbytes=size)

    def _data(self, note: _Note, request: Any, outcome: Any, context: Any) -> Reply:
        target = note.case.query.targets[note.target]
        if request.product != target.product:
            return _failed("final", "error_object", "The service does not hold this product.", 404)
        if request.group is not None:
            geography = set(target.level.hierarchy)
            names = [c.name for c in note.case.columns[note.target]]
            get = [n for n in names if n not in geography]
        else:
            get = list(request.get)
        header = get + [n for n, _ in request.in_] + [request.for_[0]]
        if isinstance(outcome, Empty):
            return Reply(outcome="empty", status=204)
        if isinstance(outcome, EmptyTable):
            return self._arriving(header, (), context) or self._rows_reply(header, (), context)
        if isinstance(outcome, Rows):
            return self._arriving(outcome.header, outcome.rows, context) or self._rows_reply(outcome.header, outcome.rows, context)
        universe = note.case.universes[note.target]
        positions = [universe.position(h) for h in header]
        rows = [tuple(None if q is None else row[q] for q in positions) for row in universe.select(list(request.in_) + [request.for_])]
        if isinstance(outcome, Drop):
            k = header.index(request.for_[0])
            rows = [r for r in rows if r[k] not in outcome.codes]
        if not rows:
            return Reply(outcome="empty", status=204)
        return self._arriving(header, rows, context) or self._rows_reply(header, rows, context)

    def _geometry(self, note: _Note, request: Any, outcome: Any, context: Any) -> Reply:
        if isinstance(outcome, Empty):
            return Reply(outcome="empty", status=204)
        case, t = note.case, note.target
        capability = case.capability(t)
        if isinstance(outcome, Features):
            pairs = list(outcome.items)
        elif isinstance(outcome, (Rows, EmptyTable)) or capability is None:
            pairs = []
        else:
            universe = case.universes[t]
            pos = universe.position("GEO_ID")
            level_of = {field: level for level, field in capability.filters}
            where = [(level_of[f], codes) for f, codes in request.tiger.filters if f in level_of]
            geoids = [] if pos is None else [row[pos] for row in universe.select(where)]
            if isinstance(outcome, MissingFeatures):
                geoids = [g for g in geoids if g not in outcome.geoids]
            pairs = []
            for g in geoids:
                f = case.feature(t, g)
                if f is not None:
                    pairs.append((g, f.geojson))
                    if g in case.conflicting:  # the same identifier with another shape
                        pairs.append((g, OTHER_SHAPE))
        prefix = capability.id_prefix if capability is not None else ""
        id_field = capability.id_field if capability is not None else "GEOID"
        features = []
        for geoid, text in pairs:
            own = geoid[len(prefix):] if isinstance(geoid, str) and prefix and geoid.startswith(prefix) else geoid
            try:
                geometry = json.loads(text) if isinstance(text, str) else text
            except ValueError:
                geometry = text
            features.append({"type": "Feature", "properties": {id_field: own}, "geometry": geometry})
        too_large = _over_ceiling(_served_bytes({"type": "FeatureCollection", "features": features}), context)
        if too_large is not None:
            return too_large
        if _echoed(context, [[g, x] for g, x in pairs]):
            return _ECHO
        size = sum(len(x.encode("utf-8")) + len(g.encode("utf-8")) for g, x in pairs if isinstance(g, str) and isinstance(x, str))
        return Reply(outcome="document", status=200, document={"type": "FeatureCollection", "features": features}, bytes=size)

