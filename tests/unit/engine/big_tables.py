"""Large table replies driven through the engine's own path, for measuring
what a reply costs while it is decoded, checked and stored.

A shape is a query and a way of writing rows: :func:`shape` gives the
query's case and a function that writes a body of about a given size for
the one data request the query makes (one leaf, no lookup). A
:class:`BodyTransport` answers that request with the body, through the
engine's decoder, so everything after the transport is the engine's:
:func:`run` plans the query, builds the body, and then runs it, measuring
with ``tracemalloc`` (when asked) from just before the run starts to just
after its result is published.

Offline; no key leaves the process (the transport sends nothing)."""

from __future__ import annotations

import gc
import operator
import time
import tracemalloc
from typing import Any, Callable, Optional

from cendat.contracts import Clause, Options, Query, Reply, Target, Variables
from cendat.contracts.transport import UNTHROTTLED
from cendat.engine import Credential
from cendat.engine.replies import decode_reply
from cendat.testing import ACS5_2023, COUNTY, TRACT, Case, ReferenceEngine, Scenario, TEST_KEY, TableUniverse, set_columns

JSON = (("Content-Type", "application/json;charset=utf-8"),)


class BodyTransport:
    """Answers every data request with one body, through the decoder (and
    a product's metadata request as the scenario's transport does)."""

    def __init__(self, make: Optional[Callable[[Any], bytes]] = None, answer: Optional[Callable] = None) -> None:
        self.body = b""
        self.sends = 0
        #: Makes the body for a request (by default, :attr:`body`).
        self.make = make
        #: Turns ``(request, body, context)`` into the reply (by default,
        #: the engine's decoder).
        self.answer = answer

    def send(self, request: Any, context: Any) -> Any:
        if request.endpoint != "data":  # a product's metadata, as the scenario's transport answers it
            return Reply(outcome="document", status=200, document={"fips": []})
        self.sends += 1
        body = self.make(request) if self.make is not None else self.body
        if self.answer is not None:
            return self.answer(request, body, context)
        return decode_reply(status=200, headers=JSON, body=body, expects="table", credentials=context.credentials)

    def on_throttle(self, callback: Any) -> Any:
        return lambda: None

    def throttle(self, host: str) -> Any:
        return UNTHROTTLED

    def close(self) -> None:
        pass


def _case(level: Any, measures: tuple, scope: dict, names: bool) -> Case:
    target = Target(product=ACS5_2023, level=level, measures=Variables(names=measures))
    query = Query(targets=(target,), scope=(Clause(where=scope),), options=Options(names=names))
    columns = set_columns(level, measures, names=names)
    universe = TableUniverse(tuple(measures) + (("NAME",) if names else ()) + tuple(level.hierarchy), [])
    return Case(query, columns=(columns,), levels=((),), universes=(universe,), name="big")


def _write(header: list, row: Callable[[int], list], size: Optional[int], count: Optional[int] = None) -> tuple:
    """A body of rows written one a line, as the service writes them, of
    about ``size`` bytes, or of ``count`` rows: ``(body, rows)``."""
    out = ['[["' + '","'.join(header) + '"]']
    total = len(out[0]) + 2
    n = 0
    while (n < count) if count is not None else (total < size):
        line = ',\n["' + '","'.join(row(n)) + '"]'
        out.append(line)
        total += len(line)
        n += 1
    out.append("]")
    return "".join(out).encode("utf-8"), n


def shape(name: str) -> tuple:
    """``(case, write)`` for a shape: ``tract`` (a name, two numbers as
    text, three codes), ``wide`` (fifty columns of numbers: 47 measures and
    three codes), ``chunked`` (sixty measures and three codes, asked for in
    two chunks of columns) or ``short`` (three short cells: a number and two
    codes). ``write(header, size, rows=None)`` gives ``(body, rows)`` for a
    request's header: about ``size`` bytes, or ``rows`` rows, the ``n``-th
    row the same whatever the header (its cells for the header's columns)."""
    if name == "tract":
        case = _case(TRACT, ("B01001_001E", "B01001_002E"), {"state": "06", "county": "001"}, True)

        def row(n: int) -> list:
            return [str((n * 7919) % 100000), str((n * 104729) % 100000),
                    f"Census Tract {n % 9999}.{n % 97:02d}; Some County; Some State", "06", "001", f"{n:07d}"]
    elif name == "wide":
        measures = tuple(f"B{k:05d}_001E" for k in range(47))
        case = _case(TRACT, measures, {"state": "06", "county": "001"}, False)

        def row(n: int) -> list:
            return [str((n * 7919 + k * 104729) % 100000) for k in range(47)] + ["06", "001", f"{n:07d}"]
    elif name == "chunked":  # sixty measures: asked for in two chunks of columns and joined
        measures = tuple(f"B{k:05d}_001E" for k in range(60))
        case = _case(TRACT, measures, {"state": "06", "county": "001"}, False)

        def row(n: int) -> list:
            return [str((n * 7919 + k * 104729) % 100000) for k in range(60)] + ["06", "001", f"{n:07d}"]
    elif name == "short":
        case = _case(COUNTY, ("B01001_001E",), {"state": "01"}, False)

        def row(n: int) -> list:
            return [str(n % 9973), "01", f"{n:07d}"]
    else:
        raise ValueError(name)

    names = [c.name for c in case.columns[0]]  # the order ``row`` writes its cells in

    def write(header: list, size: Optional[int] = None, rows: Optional[int] = None) -> tuple:
        pick = operator.itemgetter(*[names.index(h) for h in header])
        return _write(header, lambda n: pick(row(n)), size, rows)

    return case, write


def header_of(request: Any) -> list:
    """The columns a reply to a data request is written with."""
    return list(request.get) + [n for n, _ in request.in_] + [request.for_[0]]


def run(name: str, size: int, *, traced: bool = True) -> dict:
    """Run the shape's query against a body of about ``size`` bytes: the
    body's bytes and rows, the run's state and rows, the peak traced while
    it ran (from before the run starts until its result is published), the
    bytes the result retains, what was still traced once it was closed, and
    the seconds it took."""
    case, write = shape(name)
    transport = BodyTransport()
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), transport=transport)
    try:
        plan = engine.plan(case.query)
        (request,) = [w.request for w in plan.work if w.kind == "data"]
        transport.body, n = write(header_of(request), size)
        gc.collect()
        if traced:
            tracemalloc.start()
            base = tracemalloc.get_traced_memory()[0]
        started = time.perf_counter()
        handle = engine.start(plan)
        result = handle.result(timeout=600)
        seconds = time.perf_counter() - started
        peak = held = 0
        if traced:
            current, top = tracemalloc.get_traced_memory()
            peak, held = top - base, current - base
        out = dict(body=len(transport.body), rows=n, state=getattr(handle.state, "name", str(handle.state)), result_rows=result[0].n_rows,
                   peak=peak, held=held, retained=result.retained_bytes, seconds=seconds, sends=transport.sends)
        result.close()
        if traced:
            tracemalloc.stop()
        return out
    finally:
        engine.close()


def free(measured: dict) -> int:
    """What the run held at its peak beyond what its result retains (the
    body was made before tracing began)."""
    return measured["peak"] - measured["retained"]


__all__ = ["BodyTransport", "free", "header_of", "run", "shape"]
