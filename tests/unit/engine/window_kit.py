"""What the tests of a run with several requests out share: an engine on one
virtual clock, requests held each at its own gate, a wait until nothing more
will happen by itself, and a result as plain values to compare."""

from __future__ import annotations

import threading

from cendat.contracts import EngineSettings, RunFinished
from cendat.engine import Credential
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY, Auto, Gate, ReferenceEngine, Scenario, Stall, county_case

from .catalog_support import until

WAIT = 15
#: States of the test counties, in the order a plan asks for them.
STATES = ("01", "02", "04", "05", "06", "08", "09", "10", "11", "12", "13", "15", "16", "17", "18", "19", "20", "21", "22",
          "23", "24", "25", "26", "27", "28", "29", "30", "31", "32", "33")


def counties(n, each=1, **kw):
    """``n`` leaves of ``each`` counties: one request a state."""
    return county_case({s: [f"{2 * k + 1:03d}" for k in range(each)] for s in STATES[:n]}, **kw)


def leaves(*codes, **kw):
    """One leaf a state that names its counties: each a list of
    ``(code, exists)``."""
    asked = {s: [c for c, _ in named] for s, named in zip(STATES, codes)}
    there = {s: [c for c, exists in named if exists] for s, named in zip(STATES, codes)}
    return county_case(there, codes=asked, **kw)


class Bench:
    """An engine and a case whose requests are held, each state's at a gate of
    its own; ``others``: more cases the engine answers."""

    def __init__(self, case, *others, clock=None, engine=None, **settings):
        self.case = case
        self.clock = clock if clock is not None else VirtualClock()
        self.engine = engine if engine is not None else ReferenceEngine(Scenario(case, *others), Credential(TEST_KEY), clock=self.clock,
                                                                        settings=EngineSettings(**settings))
        self.gates: dict = {}
        self.events: list = []
        self.mine: list = []  # the runs whose events are heard
        self._heard = threading.Lock()
        self._returned = 0
        send = self.engine.transport.send

        def counted(request, context):
            try:
                return send(request, context)
            finally:
                with self._heard:
                    self._returned += 1

        self.engine.transport.send = counted

    def hold(self, state, then=None, **where):
        """Hold the next data request for ``state``; it answers ``then``."""
        gate = self.gates[state, *sorted(where.items())] = Gate(f"{state} {where}")
        self.case.on("data", Stall(gate, then if then is not None else Auto()), where={"state": state}, **where)
        return gate

    def release(self, *key):
        """Let one held request go, and wait until it has left the wire."""
        before = self._returned
        self.gates[key].release()
        assert until(lambda: self._returned > before, WAIT)

    def start(self, what=None, **settings):
        self.mine.append(self.engine.start(what if what is not None else self.case.query, on_event=self._note, **settings))
        return self.mine[-1]

    def _note(self, event):
        with self._heard:
            self.events.append(event)

    def heard(self, kind):
        with self._heard:
            return [e for e in self.events if isinstance(e, kind)]

    def quiet(self, out):
        """Wait until ``out`` requests are held, each at its gate, and nothing
        else will happen by itself: no other is out, every owner is parked
        with nothing to do, and every event of the runs was heard."""

        def look():
            if sum(g.entered and not g.released for g in self.gates.values()) != out:
                return False
            with self.clock._cond:
                owners = list(self.clock._register)
                still = (bool(owners) and sum(p.out for p in owners) == out == self.engine.transport.wire.in_flight()
                        and all(p.state == "parked" and not p.stirred() for p in owners))
            return still and all(self._delivered(run._core.dispatcher) for run in self.mine)

        assert until(look, WAIT), (f"{self.engine.transport.wire.in_flight()} on the wire, not {out}: {self.clock.held_back()}; "
                                   f"sent {self.sent()}")

    @staticmethod
    def _delivered(dispatcher):
        with dispatcher._cond:
            return dispatcher._waiting == 0 and dispatcher._held is None and dispatcher.delivered == dispatcher._seq

    def sent(self, run=None):
        """The states asked for, in the order sent (data requests only)."""
        return [dict(s.path)["state"] for s in list(self.engine.sent) if s.path and (run is None or s.run_id == run.id)]

    def ended(self, run):
        assert run.wait(WAIT), self.clock.held_back()
        assert until(lambda: any(e.run_id == run.id for e in self.heard(RunFinished)) or run not in self.mine, WAIT)
        return run.result()

    def close(self):
        for gate in self.gates.values():
            gate.release()
        left = self.engine.close(WAIT)
        assert left == (), left
        assert until(lambda: not self.clock._register, WAIT), self.clock.held_back()


def works(result, kinds=("data", "confirm", "join")):
    """Each work's state and its attempts' outcomes, by id."""
    return {w.work.id: (w.state, [a.outcome for a in w.attempts]) for w in result.coverage.work if w.work.kind in kinds}


def answer(result):
    """Everything a result promises whatever order its replies came in: work,
    ledger, notices, rows, pieces and their order. Not when, nor how much
    memory it holds, nor in what form."""
    c = result.coverage
    return {
        "work": [(w.work.id, w.work.kind, w.work.parent, w.work.partitions, w.work.depends_on, w.state, w.rows, w.children,
                  [(a.n, a.outcome, a.status, a.kind, a.rows, a.bytes, a.wait_before_next) for a in w.attempts],
                  w.failure and (w.failure.kind, w.failure.reason, w.failure.cause, w.failure.limit)) for w in c.work],
        "partitions": [(p.id, p.partition.codes, p.data, p.geometry, p.rows, p.reason, p.work) for p in c.partitions],
        "notices": [(n.code, n.message, n.path, n.value) for n in result.notices],
        "failures": [(f.kind, f.reason, f.work_id) for f in result.failures],
        "rows": [s.page(0, max(1, s.n_rows)).rows for s in result.sets],
        "pieces": [[(p.partition, p.work, p.n_rows) for p in s.pieces] for s in result.sets],
        "complete": result.complete,
    }
