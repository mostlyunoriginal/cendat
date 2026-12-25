"""Memory and the width of a run: what completes one request at a time completes
at any width, for the same replies and limits; how it is made so; and the one
case that is not covered."""

import json
import random
import threading

import pytest

from cendat.contracts import Budgets, PlanPolicy, RunSettings, WorkFinished
from cendat.engine import Credential
from cendat.engine import execute as X
from cendat.engine import replies as R
from cendat.engine import store as S
from cendat.engine.budget import Account
from cendat.engine.clock import VirtualClock
from cendat.engine.scheduler import Body
from cendat.engine.store import StagedRows, staged_bound
from cendat.testing import (
    TEST_KEY,
    Auto,
    Drop,
    Gate,
    ReferenceEngine,
    Retryable,
    ReversingScenarioTransport,
    Scenario,
    Stall,
    TableUniverse,
    county_case,
    large_case,
)

from .arrivals import reads_whole
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name
from .test_grants import kit, no_net  # noqa: F401 - the fixtures, by name
from .window_kit import Bench

#: Its runs have the widths they ask for, whatever width the suite is run at.
OWN_WIDTH = True
pytestmark = pytest.mark.usefixtures("delayed_threads")
K, M = 2**10, 2**20


# --------------------------------------------------------------------------
# What it is made of
# --------------------------------------------------------------------------


def test_no_reply_stages_more_than_the_bound_says():
    chance, nearest = random.Random(3), 0.0
    cells = [lambda: "", lambda: None, lambda: "1", lambda: "\u00e9" * chance.randrange(4), lambda: "x" * chance.randrange(300),
             lambda: "\u4e2d\n"]
    for _ in range(300):
        width = chance.choice((1, 2, 3, 8, 50))
        rows = chance.choice((1, 2, 255, 257, 1200)) if width < 8 else chance.choice((1, 3, 260))
        cell = chance.choice(cells)
        body = json.dumps([[f"c{j}" for j in range(width)]] + [[cell() for _ in range(width)] for _ in range(rows)],
                          separators=(",", ":"), ensure_ascii=chance.random() < 0.5).encode()
        table, _ = R._read_table(body)
        staged = StagedRows(width, range(width))
        for batch in table.batches():
            staged.write(staged.prepare(batch))
        assert staged.nbytes <= staged_bound(len(body), width), (width, rows, len(body))
        nearest = max(nearest, staged.nbytes / staged_bound(len(body), width))
    assert nearest > 0.5  # it is a bound that says something
    assert staged_bound(64 * M, 50) < 110 * M


def test_a_body_can_count_as_retained_and_stays_one_charge(kit):
    k = kit(2, room=100)
    account = Account({"bytes_in_flight": 40, "retained_bytes": 25})
    a = k.requester("a", limit=40)

    def held(nbytes):
        want = k.want(ceiling=20)
        want.account = account
        grant = k.g.take(k.g.ask(a, want, threading.Event()))
        grant.shrink(nbytes)
        body = grant.adopt(account, nbytes)
        grant.let_go()
        grant.activity.end()
        assert isinstance(body, Body)
        return body

    one, two = held(15), held(15)
    assert account.outstanding() == {"bytes_in_flight": 30} and k.g.bytes.total == 30
    assert one.count_as("retained_bytes") is True and one.count_as("retained_bytes") is True
    assert account.outstanding() == {"bytes_in_flight": 15, "retained_bytes": 15} and k.g.bytes.total == 30 and a.bytes.total == 15
    assert two.count_as("retained_bytes") is False  # no room: nothing changed
    assert account.outstanding() == {"bytes_in_flight": 15, "retained_bytes": 15}
    assert one.count_as("bytes_in_flight") is True and account.outstanding() == {"bytes_in_flight": 30}
    for body in one, two, one:
        body.release()
    assert account.outstanding() == {} and k.g.bytes.total == a.bytes.total == 0


# --------------------------------------------------------------------------
# Whole runs, around the least that completes one at a time
# --------------------------------------------------------------------------


#: Whether the head's reply is read whole too, as those behind it are: the rules
#: by which bodies make room for one another. (Set by the tests of those.)
WHOLE = [False]


@pytest.fixture
def bodies():
    WHOLE[0] = True
    yield
    WHOLE[0] = False


def _run(case, width, plan=None, **budgets):
    """What a run of ``case`` comes to: complete, its retained bytes, and
    the limits it named. The replies come in reverse, so that as much as may be
    waits behind the head."""
    settings = RunSettings(max_workers=width, retries=0, budgets=Budgets(**budgets), plan=plan or PlanPolicy())
    clock = VirtualClock()
    transport = ReversingScenarioTransport(clock=clock)
    if WHOLE[0]:
        reads_whole(transport)
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=clock, transport=transport) as engine:
        with engine.start(case.query, settings=settings).result(timeout=60) as got:
            assert got._account.outstanding() == {}
            return got.complete, got.retained_bytes, sorted({n.value for n in got.notices if n.code == "plan.too_large"})


def _least(make, name, low, high, step, **kw):
    """The least ``name`` at which the run completes one request at a time."""
    assert _run(make(), 1, **{**kw, name: high})[0]
    while high - low > step:
        middle = (low + high) // 2
        low, high = (low, middle) if _run(make(), 1, **{**kw, name: middle})[0] else (middle, high)
    return high


@pytest.fixture
def cleared(monkeypatch):
    """How often a run made room, staged a head again, and moved a body."""
    seen = {"room": 0, "again": 0, "moved": 0}

    def counting(cls, name, key):
        real = getattr(cls, name)

        def counted(self, *args, **kw):
            seen[key] += 1
            return real(self, *args, **kw)

        monkeypatch.setattr(cls, name, counted)

    counting(X._Execution, "_make_room", "room")
    counting(X._Execution, "_stage_again", "again")
    counting(Body, "count_as", "moved")
    return seen


CASES = {
    "plain leaves": (lambda: large_case(3_600, n_measures=6, counties=12), dict(reply_bytes=48 * K, bytes_in_flight=400 * K), None),
    "leaves of two chunks": (lambda: large_case(3_200, n_measures=6, counties=8),
                             dict(reply_bytes=64 * K, bytes_in_flight=600 * K), PlanPolicy(max_columns=4)),
}


@pytest.mark.parametrize("near", [True, False], ids=["as it is", "with its limit never thought near"])
@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("read", ["whole", "as it arrives"])
def test_a_run_that_completes_one_at_a_time_completes_at_any_width(monkeypatch, cleared, name, near, read):
    """``retained_bytes`` from the least that completes to twice that.
    Without the rule that narrows the window as the limit comes near, plain
    leaves still complete, by clearing the way; chunks need both."""
    WHOLE[0] = read == "whole"
    make, budgets, plan = CASES[name]
    least = _least(make, "retained_bytes", 50 * K, 4 * M, 8 * K, plan=plan, **budgets)
    if not near:
        monkeypatch.setattr(X, "staged_bound", lambda nbytes, width: 0)
    ended = []
    for more in (0, 0.03, 0.1, 0.3, 1.0):
        limit = int(least * (1 + more))
        alone = _run(make(), 1, plan=plan, retained_bytes=limit, **budgets)
        for width in (3, 25):
            ended.append((limit, width, alone, _run(make(), width, plan=plan, retained_bytes=limit, **budgets)))
    if near or name == "plain leaves":
        assert not [e for e in ended if e[2][0] and not e[3][0]], ended
        assert all(got[1] <= alone[1] for _, _, alone, got in ended)
    WHOLE[0] = False
    if not near and read == "whole":
        assert cleared["room"] > 0


@pytest.mark.usefixtures("bodies")
def test_a_segment_sealed_beside_other_requests_takes_no_more_than_one_sealed_alone(monkeypatch, cleared):
    """Its workspace was taken by the requests beside it: it would stay in
    the plain form for good, and the next head no longer fit."""
    for module in S, X:
        monkeypatch.setattr(module, "SEGMENT_ROWS", 4096)  # full segments, of fewer rows
    make = lambda: large_case(5 * 4096, n_measures=1, counties=5)  # noqa: E731
    budgets = dict(reply_bytes=400 * K, bytes_in_flight=4000 * K)
    monkeypatch.setattr(X, "staged_bound", lambda nbytes, width: 0)  # else the run goes one at a time
    alone = _run(make(), 1, retained_bytes=60 * M, **budgets)
    limit = alone[1] + 150 * K
    assert _run(make(), 1, retained_bytes=limit, **budgets) == alone
    assert _run(make(), 25, retained_bytes=limit, **budgets) == alone
    assert cleared["again"] > 0
    monkeypatch.setattr(X._Execution, "_way_is_clear", lambda self, hand: True)
    assert not _run(make(), 25, retained_bytes=limit, **budgets)[0]  # without clearing the way


def test_a_head_refused_its_workspace_waits_for_what_is_out_and_lets_nothing_follow(monkeypatch, cleared):
    """Its rows came while replies of the largest size were still expected. It
    is staged again once they have come, and is as small as alone; a retry that
    falls due meanwhile is not sent before that."""
    for module in S, X:
        monkeypatch.setattr(module, "SEGMENT_ROWS", 4096)
    make = lambda: large_case(8 * 4096, n_measures=1, counties=8)  # noqa: E731
    budgets = dict(reply_bytes=400 * K, bytes_in_flight=2400 * K, retained_bytes=60 * M)
    alone = _run(make(), 1, **budgets)
    b = Bench(make())
    try:
        gates = {c: Gate(c) for c in ("002", "003", "004", "005")}
        for c, gate in gates.items():
            then = Retryable(retry_after=1.0) if c == "003" else Auto()
            b.case.on("data", Stall(gate, then), where={"state": "06", "county": c})
            b.gates[c,] = gate
        run = b.start(settings=RunSettings(max_workers=4, budgets=Budgets(**budgets)))
        b.quiet(4)
        b.release("003")
        b.quiet(3)
        b.release("002")
        b.quiet(2)
        assert len(b.sent()) == 5 and len(b.heard(WorkFinished)) == 1  # it is not committed, and nothing took its place
        b.clock.advance(1.0)
        b.quiet(2)
        assert len(b.sent()) == 5
        b.release("004")
        b.quiet(1)
        assert len(b.sent()) == 5 and len(b.heard(WorkFinished)) == 1
        b.release("005")
        with b.ended(run) as got:
            assert (got.complete, got.retained_bytes) == alone[:2] and cleared["again"] > 0
    finally:
        b.close()


@pytest.mark.usefixtures("bodies")
def test_the_chunks_behind_a_join_leave_it_its_workspace(monkeypatch, cleared):
    budgets = dict(reply_bytes=300 * K, bytes_in_flight=1200 * K, retained_bytes=200 * M)
    make = lambda: large_case(16_384, n_measures=4, counties=4)  # noqa: E731
    alone = _run(make(), 1, plan=PlanPolicy(max_columns=4), **budgets)
    beside = _run(make(), 25, plan=PlanPolicy(max_columns=4), **budgets)
    assert alone[0] and beside[0] and beside[1] <= alone[1]  # with more room its batches are larger, its blocks fewer
    assert cleared["moved"] > 0
    monkeypatch.setattr(X._Execution, "_may_join", lambda self, ws: True)
    assert _run(make(), 25, plan=PlanPolicy(max_columns=4), **budgets)[2] == ["bytes_in_flight"]


def _split_ahead():
    """Three leaves of two chunks: a small one; one whose confirmation brings
    as much again; and, behind it, one whose bodies are three times the text
    they hold."""
    codes = {"01": ["001"], "02": ["001", "003"], "04": ["001"]}
    case = county_case(codes, codes=codes, variables=("B1_001E", "B2_001E"), names=False, geoids=False)
    text = {("02", "001"): "x" * (95 * K), ("02", "003"): "y" * (95 * K), ("04", "001"): "\u00e9" * (16 * K)}
    (universe,) = case.universes
    case.universes = (TableUniverse(universe.names, [tuple(text.get(row[-2:], "1") if k < 2 else v for k, v in enumerate(row))
                                                     for row in universe.rows]),)
    for chunk in 1, 2:
        case.on("data", Drop(("003",)), where={"state": "02"}, codes=("001", "003"), chunk=chunk)
    return case


@pytest.mark.usefixtures("bodies")
def test_the_one_case_that_completes_one_at_a_time_and_not_beside_others():
    """All of it together: a leaf ahead is split after the one behind it was
    sent; the bodies behind are larger than the rows they will keep; and there
    is room for them neither in ``bytes_in_flight``, beside the workspace the
    confirmation's join needs, nor in ``retained_bytes``, beside its rows."""
    plan = PlanPolicy(max_columns=1)
    budgets = dict(reply_bytes=100 * K, bytes_in_flight=5_004_800, retained_bytes=511 * K)
    assert _run(_split_ahead(), 1, plan=plan, **budgets)[0]
    complete, _, named = _run(_split_ahead(), 4, plan=plan, **budgets)
    assert not complete and named == ["retained_bytes"]
    # With any one of these it completes: room for the bodies in either
    # account, or so little that the run goes one at a time.
    for more in dict(bytes_in_flight=5_300_000), dict(retained_bytes=640 * K), dict(retained_bytes=480 * K):
        assert _run(_split_ahead(), 4, plan=plan, **{**budgets, **more})[0], more


def test_a_limit_that_stops_a_run_one_at_a_time_stops_it_at_any_width_and_is_named():
    make, budgets, plan = CASES["plain leaves"]
    least = _least(make, "retained_bytes", 50 * K, 4 * M, 8 * K, **budgets)
    for width in (1, 3, 25):
        assert _run(make(), width, retained_bytes=int(least * 0.7), **budgets)[::2] == (False, ["retained_bytes"])
