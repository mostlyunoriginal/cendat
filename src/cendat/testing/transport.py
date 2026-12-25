"""The transport the acceptance exercise injects: the fake services behind
the production decoder, with scripted faults and a trace.

:class:`FakeTransport` implements
:class:`cendat.contracts.transport.Transport`. For each send it:

1. builds the URL with :func:`cendat.contracts.transport.request_url`
   (and ``&key=`` for a data request, as a real transport does);
2. reads the request as the service would
   (:meth:`~cendat.testing.fake_api.FakeCensusAPI.receive`) and records it
   in the trace as a :class:`~cendat.testing.harness.Sent`, with the run,
   work and attempt the send's :class:`~cendat.contracts.transport.SendTrace`
   names;
3. asks the fake services for the true response, and, where a
   :class:`~cendat.testing.harness.Fault` matches the request as received,
   answers as that fault says instead (the fault decides from the request,
   the world and which occurrence of such a request this is; the trace's
   correlation tells a lookup from a data request, and never supplies any
   part of an answer);
4. enforces the context's ceiling on reply bytes, and turns the response
   into a :class:`~cendat.contracts.Reply` with
   :func:`cendat.engine.replies.decode_reply`, looking for every
   credential the context holds when the response arrives.

A transport that carries the request itself (over HTTP, through
:mod:`cendat.testing.http`) uses the same services, faults and trace through
:meth:`FakeTransport.serve` (steps 2 and 3, the holds included) and
:meth:`FakeTransport.record_reply`.

A send whose cancellation is already set when it enters is never sent:
nothing is recorded in the trace, nothing is asked of the services, it is
not counted on the wire, and the reply is
:func:`~cendat.contracts.transport.cancelled_reply`'s, as from every
transport. The transport never throttles: :meth:`FakeTransport.throttle`
says "no limit, no pause" for every host.

Sends are counted on a :class:`~cendat.engine.inflight.Wire` while inside
``send``. A send held by ``stall`` or ``hold_reply`` waits at the fault's
gate until the fault is lifted, or until the send's own deadline
(``SendContext.deadline``) passes on the clock, when it is answered as a
real transport's hard deadline is (``connection_error``). A cancel never
interrupts it: it is a send on the wire. An engine that stops waiting for
it (its run was cancelled, or it gave up at its deadline) must keep it in
its account until it returns; nothing here helps or hinders that.
"""

from __future__ import annotations

import dataclasses
import json
import threading
from typing import Any, Optional

from cendat.contracts import ALL, Reply
from cendat.contracts.transport import UNTHROTTLED, HostThrottle, cancelled_in_flight_reply, cancelled_reply, request_url
from cendat.engine.replies import decode_reply
from cendat.engine.inflight import Wire, hold

from .fake_api import FakeCensusAPI, HttpRequest, HttpResponse, Received, key_refusal
from .harness import TEST_KEY, Fault, Sent
from .scenario import Gate
from .world import LEVELS

__all__ = ["FakeTransport", "FaultControl", "Served", "request_kind"]

_KINDS = {"metadata": "metadata", "lookup": "lookup", "data": "data", "confirm": "data", "geometry_count": "geometry",
          "geometry_page": "geometry"}
_HTML = b"<html><head><title>Service Unavailable</title></head><body><p>Please try again later.</p></body></html>"


class FaultControl:
    """An injected fault: its gate holds a send until lifted."""

    def __init__(self, fault: Fault) -> None:
        self.fault = fault
        self.gate = Gate(f"fault:{fault.kind}:{fault.behavior}")
        self.active = True
        self._hits = 0
        self._seen = 0
        self._left = fault.times

    def __repr__(self) -> str:
        return f"FaultHandle({self.fault!r}, hits={self._hits}, active={self.active})"

    def passes(self) -> bool:
        """Count a matching send; whether it is one of the first ``skip``,
        which pass untouched. Called under the transport's lock."""
        self._seen += 1
        return self._seen <= self.fault.skip

    def take(self) -> None:
        """Count a send this fault answers. Called under the transport's
        lock."""
        self._hits += 1
        if self._left is not None:
            self._left -= 1
            if self._left <= 0:
                self.active = False

    @property
    def hits(self) -> int:
        return self._hits

    @property
    def entered(self) -> bool:
        return self.gate.entered

    def wait_entered(self, timeout: float) -> bool:
        return self.gate.wait_entered(timeout)

    def lift(self) -> None:
        self.active = False
        self.gate.release()


@dataclasses.dataclass(frozen=True)
class Served:
    """What :meth:`FakeTransport.serve` did with one send: the trace's
    ``index`` of it, what the service read (``received``), and the
    ``response``, or ``error`` (``"deadline"``) when it was held past the
    send's deadline and no response came."""

    index: int
    received: Received
    response: Optional[HttpResponse]
    error: Optional[str] = None


def request_kind(received: Received, trace: Any) -> str:
    """The kind of a request (:data:`~cendat.testing.harness.REQUEST_KINDS`)
    as the trace records it: what the send's ``trace`` says its work is,
    else what the request reads as."""
    if trace is not None and trace.kind in _KINDS:
        return _KINDS[trace.kind]
    if received.endpoint in ("tiger_query", "tiger_count"):
        return "geometry"
    if received.endpoint == "data":
        return "data"
    return "metadata"


def _parse(response: HttpResponse) -> Any:
    if response.status != 200 or not response.body:
        return None
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _json(value: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status, (("Content-Type", "application/json;charset=utf-8"),),
                        json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def take_in(context: Any, *, status: int, headers: Any, body: bytes, piece: int = 64 * 1024, url_bytes: int = 0, batched: bool = False,
            now: Any = None) -> Any:
    """The reply of a data request whose ``body`` is given to whoever takes it
    in as it arrives (``context.decoding.receive``), ``piece`` bytes at a time;
    None when nobody does. What it comes to is what the HTTP transport makes of
    the same."""
    decoding = getattr(context, "decoding", None)
    receive = getattr(decoding, "receive", None)
    receiver = None if receive is None or decoding is None else receive(status, headers, url_bytes=url_bytes, batched=batched, now=now)
    if receiver is None:
        return None
    for at in range(0, len(body), piece):
        stop = receiver.take(body[at:at + piece])
        if stop is not None:
            receiver.abandon()
            if stop == "too_large":  # counted to the ceiling, as a real transport stops reading there
                return decode_reply(body=bytes(min(len(body), receiver.ceiling)), error=stop)
            return decode_reply(body=bytes(receiver.received), error=stop) if stop == "deadline" else cancelled_in_flight_reply()
        receiver.reading()
    if not decoding.arrived(len(body)):
        receiver.abandon()
        return cancelled_in_flight_reply()
    reply = receiver.finish(0.0)
    return cancelled_in_flight_reply() if reply is None else reply


class FakeTransport:
    """The transport over the fake services (see the module docstring).

    ``api`` answers each request; ``wire`` counts the sends on the wire
    (shared by the transports that count together);
    ``clock`` times the trace and a held send's deadline; ``echo_text`` is
    the key text an ``echo_key`` fault repeats. A data reply is given to the
    engine :attr:`piece` bytes at a time when it takes it so."""

    #: The bytes of a data reply that arrive at once.
    piece = 64 * 1024

    def __init__(self, api: FakeCensusAPI, *, wire: Optional[Wire] = None, clock: Any = None, echo_text: str = TEST_KEY) -> None:
        self.api = api
        self.world = api.world
        self.wire = wire if wire is not None else Wire()
        self.clock = clock
        self.echo_text = echo_text
        self._lock = threading.Lock()
        self._faults: list = []
        self._sends: list = []

    # -- faults and the trace ------------------------------------------------

    def inject(self, fault: Fault) -> FaultControl:
        """Answer matching requests as ``fault`` says, from now on."""
        if not isinstance(fault, Fault):
            raise TypeError("inject() takes a Fault")
        control = FaultControl(fault)
        with self._lock:
            self._faults.append(control)
        return control

    def lift_all(self) -> None:
        with self._lock:
            faults = list(self._faults)
        for control in faults:
            control.lift()

    def sends(self) -> tuple:
        """The trace: every send so far, in the order submitted."""
        with self._lock:
            return tuple(self._sends)

    def _now(self) -> Optional[float]:
        return None if self.clock is None else self.clock.monotonic()

    # -- the transport -------------------------------------------------------

    def on_throttle(self, callback: Any) -> Any:
        return lambda: None

    def throttle(self, host: str) -> HostThrottle:
        """No limit and no pause: this transport never throttles."""
        return UNTHROTTLED

    def close(self) -> None:
        pass

    def send(self, request: Any, context: Any) -> Reply:
        if context.cancelled:
            return cancelled_reply()  # cancelled before it entered: never sent
        url = request_url(request)
        credential = getattr(context, "credential", None)
        key = credential.reveal() if request.keyed and credential is not None else None
        full = url + (f"&key={key}" if key else "")
        wire = self.wire
        wire.enter()
        try:
            served = self.serve(HttpRequest(full), context)
            return self._deliver(served.index, served.response, request, served.received, full, context, error=served.error)
        finally:
            wire.exit()

    def serve(self, http: HttpRequest, context: Any) -> "Served":
        """The services' side of one send, for a transport that carries the
        request itself (over HTTP, say): read the request as the service
        would, record it in the trace with the send's
        :class:`~cendat.contracts.transport.SendTrace` (from ``context``),
        and answer it truthfully or as the first matching fault says,
        holding it at the fault's gate where the fault holds. Returns a
        :class:`Served`: the trace's index of the send, what the service
        read, and the response, or ``error="deadline"`` when the send was
        held past its own deadline on the clock. Record the reply the send
        came to with :meth:`record_reply`."""
        received = self.api.receive(http)
        trace = getattr(context, "trace", None)
        sent = Sent(
            request_kind(received, trace), received.product, received.level, received.path, received.codes, received.columns,
            received.keyed, vintage=received.vintage, run=None if trace is None else trace.run,
            work=None if trace is None else trace.work, attempt=None if trace is None else trace.attempt, url=received.url,
            sent_at=self._now(), endpoint=received.endpoint, for_=received.for_, in_=received.in_,
        )
        truth = self.api(http)
        started = self.clock.monotonic() if self.clock is not None else 0.0
        with self._lock:
            control = self._choose(sent, received, truth)
            if control is not None:
                control.take()
                sent = dataclasses.replace(sent, fault=control.fault.behavior)
            index = len(self._sends)
            self._sends.append(sent)
        behavior = None if control is None else control.fault.behavior
        if behavior == "stall" and not self._hold(control.gate, context, started):
            return Served(index, received, None, "deadline")
        if behavior in (None, "stall", "hold_reply"):
            response = truth
        elif behavior == "refuse_key":
            # As the live service refuses a key: its cookie repeats the
            # request's URL as sent, the key included.
            response = key_refusal(http.url)
        else:
            response = self._fault_response(control.fault, sent, received, truth)
        if behavior == "hold_reply" and not self._hold(control.gate, context, started):
            return Served(index, received, None, "deadline")
        return Served(index, received, response, None)

    def record_reply(self, index: int, reply: Reply) -> None:
        """Record in the trace the reply the send at ``index`` came to: its
        status, size, table or document, and when it was delivered."""
        table = (tuple(reply.table.header), tuple(reply.table.rows)) if reply.outcome == "table" else None
        document = reply.document if reply.outcome == "document" else None
        with self._lock:
            sent = self._sends[index]
            self._sends[index] = dataclasses.replace(sent, status=reply.status, nbytes=reply.bytes, reply=table, document=document,
                                                     answered_at=self._now())

    def _hold(self, gate: Gate, context: Any, started: float) -> bool:
        """Hold a send at ``gate`` until it is released (True), or until the
        send's deadline passes on the clock (False: a real transport's hard
        deadline). A cancel does not interrupt a send on the wire."""
        return hold(gate, context, self.clock, started) == "released"

    def _deliver(self, index: int, response: Optional[HttpResponse], request: Any, received: Received, full: str, context: Any,
                 error: Optional[str] = None) -> Reply:
        expects = "table" if received.endpoint == "data" else "document"
        batched = isinstance(received.codes, tuple) and len(received.codes) > 1
        body, status, headers = b"", None, ()
        if response is not None:
            status, headers, body = response.status, response.headers, response.body
            now = self.clock.now() if callable(getattr(self.clock, "now", None)) else None
            if request.endpoint == "data" and error is None:
                facts: dict = {"url_bytes": len(full.encode("utf-8")), "batched": batched, "now": now}
                keys = context.credentials
                reply = take_in(context, status=status, headers=headers, body=body, piece=self.piece, **facts)
                if reply is not None:
                    seen = reply
                    if reply.table is not None:  # the trace shows the rows, which the engine alone has
                        seen = decode_reply(status=status, headers=headers, body=body, expects=expects, credentials=keys, **facts)
                    self.record_reply(index, seen)
                    return reply
            ceiling = getattr(context, "max_reply_bytes", None)
            if ceiling is not None and len(body) > ceiling:
                # A real transport stops reading at the ceiling.
                error, body = "too_large", body[:ceiling]
        reply = decode_reply(status=status, headers=headers, body=body, expects=expects, credentials=context.credentials,
                             url_bytes=len(full.encode("utf-8")), batched=batched, error=error,
                             now=self.clock.now() if callable(getattr(self.clock, "now", None)) else None)
        self.record_reply(index, reply)
        return reply

    # -- choosing and applying a fault -----------------------------------------

    def _choose(self, sent: Sent, received: Received, truth: HttpResponse) -> Optional[FaultControl]:
        for control in self._faults:
            if not control.active or not control.fault.matches(sent):
                continue
            if control.passes():
                continue
            if not self._applies(control.fault, sent, received, truth):
                continue
            return control
        return None

    def _applies(self, fault: Fault, sent: Sent, received: Received, truth: HttpResponse) -> bool:
        """Whether a fault can change this answer as a service would: a
        withheld code never leaves a data reply empty (the API drops codes
        from a list, never all of them); rows are omitted or repeated only
        where there are rows."""
        behavior = fault.behavior
        if sent.kind == "geometry" or behavior not in ("withhold", "truncate", "repeat_row"):
            return True
        table = _parse(truth)
        if not isinstance(table, list) or len(table) < 2:
            return False
        if behavior == "truncate":
            return len(table) > 2
        if behavior == "repeat_row":
            return True
        k = table[0].index(received.level) if received.level in table[0] else None
        return k is not None and any(row[k] not in fault.withhold for row in table[1:])

    def _request_header(self, received: Received) -> list:
        """The columns the request asks for, as the service writes them."""
        columns: list = []
        for item in received.columns:
            if item.startswith("group(") and item.endswith(")") and received.product is not None:
                columns.extend(sorted(self.world.groups(received.product).get(item[6:-1], ())))
            else:
                columns.append(item)
        level = LEVELS.get(received.level or "")
        return columns + (list(level.hierarchy) if level is not None else [])

    def _fault_response(self, fault: Fault, sent: Sent, received: Received, truth: HttpResponse) -> HttpResponse:
        behavior = fault.behavior
        if behavior == "fail":
            return HttpResponse(503, (), b"")
        if behavior == "refuse_key":
            return key_refusal(received.url)  # the URL as sent is put in by serve()
        if behavior == "too_long":
            return HttpResponse(414, (), b"")
        if behavior == "empty":
            return HttpResponse(204, (), b"")
        if behavior == "html":
            return HttpResponse(200, (("Content-Type", "text/html"),), _HTML)
        if behavior == "oversized":
            return HttpResponse(200, (("Content-Type", "application/json"),), b"[" + b" " * (fault.size - 2) + b"]")
        if sent.kind == "geometry":
            return self._geometry_fault(fault, received, truth)
        if behavior == "fail_final":
            return HttpResponse(400, (("Content-Type", "text/plain"),), b"error: the request could not be answered")
        if sent.kind == "metadata":
            if behavior == "echo_key":
                return _json({"fips": [{"name": f"Echo {self.echo_text}"}]})
            return HttpResponse(200, (("Content-Type", "application/json"),), b'["not", "metadata"]')
        return self._table_fault(fault, sent, received, truth)

    def _table_fault(self, fault: Fault, sent: Sent, received: Received, truth: HttpResponse) -> HttpResponse:
        behavior = fault.behavior
        table = _parse(truth)
        if isinstance(table, list) and table:
            header, rows = list(table[0]), [list(r) for r in table[1:]]
        else:
            header, rows = self._request_header(received), []
        level = received.level
        if behavior == "malformed":
            return HttpResponse(200, (("Content-Type", "application/json"),), b'[["NAME"],["a","b"]]')
        if behavior == "withhold":
            k = header.index(level)
            return _json([header] + [r for r in rows if r[k] not in fault.withhold])
        if behavior == "truncate":
            return _json([header] + rows[:-1])
        if behavior == "repeat_row":
            return _json([header] + rows[:1] + rows)
        if behavior == "short_header":
            return _json([header[1:]] + [r[1:] for r in rows])
        if behavior == "bare_header":
            return _json([[level]] if sent.kind == "lookup" else [header[1:]])
        if behavior == "wrong_columns":
            at = len(header) - len(LEVELS[level].hierarchy) if level in LEVELS else len(header)
            bogus = header[:at] + ["BOGUS_COLUMN"] + header[at:]
            out = [r[:at] + ["1"] + r[at:] for r in rows] or [["1"] * len(bogus)]
            return _json([bogus] + out)
        if behavior == "echo_key":
            echo = f"Echo {self.echo_text}"
            if sent.kind == "lookup":
                row = [echo if h == "NAME" else "001" for h in received.columns]
                row += ["01" if c is ALL else c for _, c in received.path] + ["001"]
                return _json([list(received.columns) + [n for n, _ in received.path] + [level], row])
            if not rows:
                return _json([["NAME"], [echo]])
            k = header.index("NAME") if "NAME" in header else 0
            rows[0][k] = echo
            return _json([header] + rows)
        return truth  # short_page, conflicting: nothing to change in a table

    def _geometry_fault(self, fault: Fault, received: Received, truth: HttpResponse) -> HttpResponse:
        behavior = fault.behavior
        if behavior == "fail_final":
            return _json({"error": {"code": 400, "message": "Unable to complete operation.", "details": []}})
        if behavior in ("malformed", "short_header", "bare_header"):
            return _json({"type": "FeatureCollection", "features": "none"})
        doc = _parse(truth)
        if not isinstance(doc, dict) or not isinstance(doc.get("features"), list):
            return truth
        features = doc["features"]
        prefix = f"{LEVELS[received.level].sumlev}0000US" if received.level in LEVELS else ""
        if behavior == "withhold":
            doc["features"] = [f for f in features if prefix + str(f.get("properties", {}).get("GEOID")) not in fault.withhold]
        elif behavior == "wrong_columns":
            for f in features:
                props = f.get("properties", {})
                if "GEOID" in props:
                    props["GEOIDX"] = props.pop("GEOID")
        elif behavior == "echo_key":
            echo = f"Echo {self.echo_text}"
            if features:
                features[0].setdefault("properties", {})["NAME"] = echo
            else:
                features.append({"type": "Feature", "geometry": None, "properties": {"NAME": echo}})
        elif behavior == "short_page":
            doc["features"] = features[: len(features) // 2]
            doc["exceededTransferLimit"] = True
        elif behavior == "conflicting" and features:
            other = json.loads(json.dumps(features[0]))
            ring = [[-179.0, -89.0], [-178.0, -89.0], [-178.0, -88.0], [-179.0, -88.0], [-179.0, -89.0]]
            other["geometry"] = {"type": "Polygon", "coordinates": [ring]}
            features.append(other)
        elif behavior == "truncate":
            doc["features"] = features[:-1]
        elif behavior == "repeat_row" and features:
            features.append(json.loads(json.dumps(features[0])))
        return _json(doc)
