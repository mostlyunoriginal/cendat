"""A key typed where a name belongs never travels, and nothing published or
stored holds a key, in any text field at any depth.

First line: ``plan()``, ``start()`` and ``retry()`` refuse a query in which
a key the engine holds occurs. Second line: every issue, notice, failure
(those in the coverage included) and event passes through one helper,
:func:`cendat.engine.credential.redact_record`, where it is published or
stored."""

import dataclasses
import threading

import pytest

from cendat import contracts as c
from cendat.contracts import (
    ALL,
    Attempt,
    FailureRecord,
    Issue,
    LevelRef,
    ProductRef,
    QueryError,
    RunState,
    Variables,
)
from cendat.engine import Credential
from cendat.engine import credential as K
from cendat.engine.clock import VirtualClock
from cendat.engine.credential import Redactor, redact_record
from cendat.engine.dispatch import EventDispatcher
from cendat.engine.run import RunControl
from cendat.testing import (
    TEST_KEY,
    Fatal,
    Gate,
    ReferenceEngine,
    Scenario,
    Stall,
    county_case,
)

OTHER_KEY = "fedcba9876543210fedcba9876543210"
SHAPES = {
    "plain": lambda k: k,
    "upper": lambda k: k.upper(),
    "percent": lambda k: "".join(f"%{ord(ch):02X}" for ch in k),
}


def holds(value, key=TEST_KEY) -> bool:
    text = repr(value)
    return key.lower() in text.lower() or Credential(key).occurs_in(text)


def redactor(*keys):
    r = Redactor()
    for k in keys or (TEST_KEY,):
        r.hold(Credential(k))
    return r


# --------------------------------------------------------------------------
# First line: the query
# --------------------------------------------------------------------------


def _with_measures(query, names):
    t = query.targets[0]
    return dataclasses.replace(query, targets=(dataclasses.replace(t, measures=Variables(names=tuple(names))),))


def _keyed_queries(key):
    base = county_case({"10": ["001"]}).query
    t = base.targets[0]
    yield "variable", _with_measures(base, ("B01001_001E", key))
    yield "variable-upper", _with_measures(base, (key.upper(),))
    yield "variable-in-text", _with_measures(base, (f"X_{key}_Y",))
    yield "group", dataclasses.replace(base, targets=(dataclasses.replace(t, measures=c.Group(name="G" + key)),))
    yield "product", dataclasses.replace(base, targets=(dataclasses.replace(t, product=ProductRef(dataset="acs/" + key, vintage=2023)),))
    level = LevelRef(name="county " + "".join(f"%{ord(ch):02X}" for ch in key), sumlev="050", requires=("state",))
    yield "level-percent-encoded", dataclasses.replace(base, targets=(dataclasses.replace(t, level=level),))


@pytest.mark.parametrize("label, query", list(_keyed_queries(TEST_KEY)), ids=[x for x, _ in _keyed_queries(TEST_KEY)])
def test_a_query_that_holds_the_key_is_refused_by_plan_and_start_before_anything_is_sent(label, query):
    e = ReferenceEngine(Scenario(county_case({"10": ["001"]})), Credential(TEST_KEY))
    try:
        for call in (lambda: e.plan(query), lambda: e.start(query)):
            with pytest.raises(QueryError) as info:
                call()
            assert info.value.codes == ("query.contains_key",)
            assert "API key" in info.value.issues[0].message
            assert not holds(info.value.issues) and not holds(str(info.value))
        assert e.sent == [] and e.runs() == ()
    finally:
        e.close()


def test_a_plan_or_a_result_whose_query_holds_a_key_set_since_is_refused():
    case = county_case({"10": ["001"]})
    case.query = _with_measures(case.query, ("B01001_001E", OTHER_KEY))
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        plan = e.plan(case.query)
        case.on("data", Fatal())
        result = e.start(case.query).result(timeout=30)
        assert not result.complete
        e.set_credential(Credential(OTHER_KEY))
        sent = len(e.sent)
        for call in (lambda: e.start(plan), lambda: e.retry(result), lambda: e.start(case.query)):
            with pytest.raises(QueryError) as info:
                call()
            assert info.value.codes == ("query.contains_key",) and not holds(info.value.issues, OTHER_KEY)
        assert len(e.sent) == sent
    finally:
        e.close()


def test_a_query_without_a_key_and_an_engine_without_one_are_not_refused():
    case = county_case({"10": ["001"]})
    e = ReferenceEngine(Scenario(case, requires_key=False), None)
    try:
        assert e.start(_with_measures(case.query, case.query.targets[0].measures.names)).result(timeout=30).complete
    finally:
        e.close()


# --------------------------------------------------------------------------
# Second line: one helper, every text field
# --------------------------------------------------------------------------


def _text_fields(value):
    return [f for f in dataclasses.fields(value) if f.init and isinstance(getattr(value, f.name), (str, type(None), tuple))]


def _variants(base, make_text):
    """``base`` rebuilt with the key put into each text field in turn (a
    field that cannot hold it is skipped), and once into all at once."""
    out = []
    every = {}
    for f in _text_fields(base):
        old = getattr(base, f.name)
        if isinstance(old, tuple):
            if old and all(isinstance(p, tuple) and len(p) == 2 for p in old):
                new = tuple((make_text(k), make_text(v)) for k, v in old)
            elif all(isinstance(p, str) for p in old):
                new = old + (make_text("part"),)
            else:
                continue
        else:
            new = make_text(old or "x")
        try:
            out.append(dataclasses.replace(base, **{f.name: new}))
            every[f.name] = new
        except (ValueError, TypeError, c.CendatError):
            continue
    try:
        out.append(dataclasses.replace(base, **every))
    except (ValueError, TypeError, c.CendatError):
        pass
    return out


def _issue(key):
    return Issue(code="scope.code_returned_nothing", message=f"Code {key} returned nothing.", field="within",
                 path=("within", "county", key, 3), value=key, product=ProductRef(dataset="acs/" + TEST_KEY.lower(), vintage=2023),
                 level=LevelRef(name="county " + key, sumlev="050", requires=("state",)))


def _failure(key):
    return FailureRecord(stage="data", kind="malformed_reply", reason=f"bad {key}", url=f"https://api.census.gov/data/{key}",
                         params=(("get", f"NAME,{key}"), (f"x{key}", "1")), product=ProductRef(dataset="acs/" + TEST_KEY.lower(), vintage=2023),
                         level=LevelRef(name="county " + key, sumlev="050", requires=("state",)), work_id="w000001")


def _events(key):
    from cendat.contracts import (
        AttemptFinished,
        Notice,
        PhaseChanged,
        PlanReady,
        Progress,
        RetryScheduled,
        RunFinished,
        RunStarted,
        ThrottleChanged,
        WorkAdded,
        WorkFinished,
    )

    run = "r-" + "0" * 16
    base = dict(run_id=run, seq=1, at=0.0)
    candidates = [
        RunStarted(**base, query_digest="sha256:" + key),
        PhaseChanged(**base, phase="resolving"),
        PlanReady(**base, intents=1, work=1, requests_exact=1, requests_estimated=1, warnings=(_issue(key),)),
        WorkAdded(**base, parent="w000001", work=("w000002",)),
        AttemptFinished(**base, work_id="w000001", attempt=1, outcome="ok"),
        RetryScheduled(**base, work_id="w000001", attempt=1, delay=1.0, reason=f"server_error {key}"),
        WorkFinished(**base, work_id="w000001", state="answered"),
        ThrottleChanged(**base, host="api.census.gov", limit=1, reason=f"429 {key}"),
        Progress(**base, done=0, total=1, estimated=False),
        Notice(**base, issue=_issue(key)),
        RunFinished(**base, state=RunState.FAILED, complete=False, issues=(_issue(key),)),
    ]
    out = []
    for event in candidates:
        out.extend(_variants(event, lambda old: f"{old} {key}") or [event])
        out.append(event)
    return out


@pytest.mark.parametrize("shape", list(SHAPES))
def test_every_record_type_with_the_key_in_every_text_field_is_published_without_it(shape):
    key = SHAPES[shape](TEST_KEY)
    r = redactor()
    records = [_issue(key), _failure(key)]
    records += _variants(_issue("x"), lambda old: f"{old} {key}") + _variants(_failure("x"), lambda old: f"{old} {key}")
    records += _events(key)
    work = c.WorkRecord(work=_plain_work(), state="failed", attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="fatal"),),
                        failure=_failure(key))
    records.append(work)
    assert all(holds(x) for x in records[:2])
    for record in records:
        out = redact_record(record, r.redact)
        assert type(out) is type(record) and not holds(out), record
        assert redact_record(out, r.redact) == out  # nothing left to change
    clean = Issue(code="engine.internal", message="nothing secret")
    assert redact_record(clean, r.redact) is clean and r.redact_issue(clean) is clean


def _plain_work():
    product = ProductRef(dataset="acs/acs5", vintage=2023)
    return c.Work(id="w000001", kind="data", partitions=("p000001",),
                  request=c.Request(endpoint="data", product=product, get=("NAME",), for_=("county", ALL), in_=(("state", ("10",)),)))


def test_a_part_that_cannot_be_rebuilt_without_the_key_is_dropped_by_its_holder():
    r = redactor()
    issue = _issue(TEST_KEY)
    out = r.redact_issue(issue)
    assert out.product is None and out.level is not None and not holds(out)
    assert out.code == issue.code and out.field == issue.field
    nested = {"a": [issue, (TEST_KEY, 1)], TEST_KEY: None}
    assert not holds(redact_record(nested, r.redact))
    with pytest.raises(ValueError):
        redact_record(ProductRef(dataset="acs/" + TEST_KEY, vintage=2023), r.redact)


def test_every_event_a_dispatcher_delivers_is_redacted():
    r = redactor()
    got = []
    done = threading.Event()

    def callback(event):
        got.append(event)
        if type(event).__name__ == "RunFinished":
            done.set()

    d = EventDispatcher("r-" + "0" * 16, callback, redact=r.redact)
    try:
        events = [e for e in _events(TEST_KEY) if type(e).__name__ != "RunFinished"]
        finished = [e for e in _events(TEST_KEY) if type(e).__name__ == "RunFinished"]
        for event in events:
            d.emit(event)
        d.emit(finished[-1])
        assert done.wait(10) and d.join(10)
    finally:
        d.close()
        d.join(10)
    assert got and not any(holds(e) for e in got)


def test_a_failed_runs_issues_and_attributes_are_redacted():
    r = redactor()
    control = RunControl("r-" + "0" * 16, county_case({"10": ["001"]}).query, clock=VirtualClock(), retry=lambda *a, **k: None,
                         redact=r.redact)
    error = QueryError(_issue(TEST_KEY))
    error.extra = f"note {TEST_KEY}"
    control.finish(RunState.FAILED, error=error)
    with pytest.raises(QueryError) as info:
        control.run.result(timeout=5)
    assert not holds(info.value.issues) and not holds(info.value.extra)
    control.dispatcher.join(5)


def test_the_helper_is_the_one_every_publisher_uses(monkeypatch):
    """Replacing the helper changes what every publication point does: the
    dispatcher, the run's error and the reference engine's records."""
    calls = []
    real = K.redact_record

    def spy(value, redact):
        calls.append(type(value).__name__)
        return real(value, redact)

    monkeypatch.setattr(K, "redact_record", spy)
    e = ReferenceEngine(Scenario(_failing_case()), Credential(TEST_KEY))
    try:
        e.start(_failing_case().query).result(timeout=30)
    finally:
        e.close()
    assert {"RunStarted", "PlanReady", "FailureRecord", "RunFinished"} <= set(calls)


def _failing_case():
    case = county_case({"10": ["001"]})
    case.on("data", Fatal())
    return case


# --------------------------------------------------------------------------
# The engine: a key set while a run is alive
# --------------------------------------------------------------------------


def test_a_key_set_during_a_run_never_reaches_its_failures_coverage_events_or_notices():
    """A variable named like the key the engine is given while the run
    waits: the reply then repeats a held key and is refused, and the
    failure's parameters, in the published list and in the coverage, the
    events and the notices hold no key."""
    gate = Gate()
    case = county_case({"10": ["001", "003"], "44": ["001"]})
    case.query = _with_measures(case.query, ("B01001_001E", OTHER_KEY))
    columns = list(case.columns[0])
    columns[1] = dataclasses.replace(columns[1], name=OTHER_KEY)
    case.columns = (tuple(columns),)
    case.on("data", Stall(gate), where={"state": "10"})
    events = []
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        run = e.start(case.query, on_event=events.append)
        assert gate.wait_entered(10)
        e.set_credential(Credential(OTHER_KEY))
        gate.release()
        result = run.result(timeout=30)
        assert run.wait(10) and run._core.dispatcher.join(10)
        failures = [dict(f) for f in result.failures]
        assert failures and {f["kind"] for f in failures} == {"credential_echo"}
        assert not holds(failures, OTHER_KEY)
        assert not holds([w.failure for w in result.coverage.work if w.failure is not None], OTHER_KEY)
        assert not holds([pc.reason for pc in result.coverage.partitions], OTHER_KEY)
        assert not holds(result.notices, OTHER_KEY)
        assert not holds(events, OTHER_KEY)
    finally:
        gate.release()
        e.close()


def test_a_plan_warning_naming_a_product_that_holds_a_key_set_meanwhile_is_redacted():
    gate = Gate()
    case = county_case({"10": ["001"]}, geometry=True)
    t = case.query.targets[0]
    product = ProductRef(dataset="acs/" + OTHER_KEY, vintage=2023)
    case.query = dataclasses.replace(case.query, targets=(dataclasses.replace(t, product=product),))
    case.capabilities = (None,)  # no boundaries for this product: the plan warns, naming it
    case.on("metadata", Stall(gate))
    events = []
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        run = e.start(case.query, on_event=events.append)
        assert gate.wait_entered(10)
        e.set_credential(Credential(OTHER_KEY))
        gate.release()
        result = run.result(timeout=30)
        assert run.wait(10) and run._core.dispatcher.join(10)
        ready = [x for x in events if type(x).__name__ == "PlanReady"]
        assert ready and ready[0].warnings and not holds(ready[0].warnings, OTHER_KEY)
        plan = run.plan()
        assert plan.warnings and not holds(plan.warnings, OTHER_KEY)
        assert result.plan_digest == plan.digest()  # one plan, redacted where it was made
        assert not holds(result.notices, OTHER_KEY) and not holds([dict(f) for f in result.failures], OTHER_KEY)
    finally:
        gate.release()
        e.close()


def test_the_plan_that_plan_returns_has_its_warnings_redacted():
    gate = Gate()
    case = county_case({"10": ["001"]}, geometry=True)
    t = case.query.targets[0]
    case.query = dataclasses.replace(case.query, targets=(dataclasses.replace(t, product=ProductRef(dataset="acs/" + OTHER_KEY, vintage=2023)),))
    case.capabilities = (None,)
    case.on("metadata", Stall(gate))
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    made = []
    try:
        worker = threading.Thread(target=lambda: made.append(e.plan(case.query)))
        worker.start()
        assert gate.wait_entered(10)
        e.set_credential(Credential(OTHER_KEY))
        gate.release()
        worker.join(30)
        assert not worker.is_alive()
        (plan,) = made
        assert plan.warnings and not holds(plan.warnings, OTHER_KEY)
        assert [w.code for w in plan.warnings] == ["geometry.unsupported"]
    finally:
        gate.release()
        e.close()


def test_a_run_id_that_holds_a_key_is_refused_so_every_event_can_be_redacted():
    """The only checked text of an event that a key could fill is its run
    id: one that holds a key is refused when the run is made (an engine's
    own run ids are 16 hexadecimal digits, shorter than any key)."""
    r = redactor()
    with pytest.raises(ValueError) as info:
        EventDispatcher("r-" + TEST_KEY, None, redact=r.redact, start=False)
    assert not holds(str(info.value))
    assert len(c.new_run_id()) - 2 < K.MIN_KEY_LENGTH
    case = county_case({"10": ["001"]})
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY), run_ids=lambda: "r-" + TEST_KEY)
    try:
        with pytest.raises(ValueError):
            e.start(case.query)
        assert e.runs() == ()
    finally:
        e.close()


def test_retry_after_a_refused_key_in_a_new_engine_sends_once_more(tmp_path):
    """An engine that cannot know whether the key changed (a new process,
    or the run forgotten) lets the retry send; a second refusal ends it as
    before, with nothing keyed sent after it."""
    from cendat.engine import load_result

    case = county_case({"10": ["001"], "44": ["001"]})
    case.on("data", Fatal(kind="invalid_key", status=302), Fatal(kind="invalid_key", status=302), where={"state": "44"})
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        first = e.start(case.query).result(timeout=30)
        assert "invalid_key" in repr([dict(f) for f in first.failures])
        first.save(tmp_path / "first")
    finally:
        e.close()
    fresh = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        loaded = load_result(tmp_path / "first")
        before = len(fresh.sent)
        second = fresh.retry(loaded).result(timeout=30)
        sent = fresh.sent[before:]
        assert len(sent) == 1  # it sends once more with the same key
        assert not second.complete and "invalid_key" in repr([dict(f) for f in second.failures])
        third = fresh.retry(second).result(timeout=30)  # this engine knows now: nothing is sent
        assert len(fresh.sent) == before + 1 and not third.complete
        loaded.close()
    finally:
        fresh.close()


# --------------------------------------------------------------------------
# One recogniser: every form the echo check finds is redacted
# --------------------------------------------------------------------------


def _json_unescape(text):
    import re as _re

    simple = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
    return _re.sub(r'\\(?:u([0-9A-Fa-f]{4})|(["\\/bfnrt]))',
                   lambda m: chr(int(m.group(1), 16)) if m.group(1) else simple[m.group(2)], text)


def _decodings(text, depth=6):
    """``text`` and everything reached from it by undoing percent-encoding,
    HTML references or JSON escapes, one at a time, up to ``depth`` times:
    the test's own decoders, independent of the module's."""
    import html as _html
    import urllib.parse as _parse

    seen = {text}
    frontier = [text]
    for _ in range(depth):
        nxt = []
        for t in frontier:
            for undo in (_parse.unquote, _html.unescape, _json_unescape):
                try:
                    new = undo(t)
                except ValueError:
                    continue
                if new not in seen:
                    seen.add(new)
                    nxt.append(new)
        frontier = nxt
    return seen


def _all_texts(value, depth=0):
    """Every text in a published value: dataclass fields, sequences,
    mappings (keys included), and the text of anything else."""
    if isinstance(value, str):
        yield value
    elif depth > 200 or value is None or isinstance(value, (bool, int, float)):
        return
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for f in dataclasses.fields(value):
            yield from _all_texts(getattr(value, f.name), depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _all_texts(item, depth + 1)
    elif hasattr(value, "items"):
        for k, v in value.items():
            yield from _all_texts(k, depth + 1)
            yield from _all_texts(v, depth + 1)


def recoverable(value, key) -> bool:
    """Whether the key can be read back from anything in ``value`` by
    undoing encodings, as a reader of the published text could."""
    k = key.lower()
    return any(k in d.lower() for t in _all_texts(value) for d in _decodings(t))


def _echo_representations():
    """The representations the echo tests use: fixed forms of TEST_KEY,
    then generated ones (a mixed layer under up to two whole layers, with
    hostile neighbours), each ``(key, text)``."""
    from .test_echo_alternatives import representations

    pct = lambda t: "".join(f"%{ord(ch):02X}" for ch in t)  # noqa: E731
    dec = lambda t: "".join(f"&#{ord(ch)};" for ch in t)  # noqa: E731
    hx = lambda t: "".join(f"&#x{ord(ch):x};" for ch in t)  # noqa: E731
    js = lambda t: "".join(f"\\u{ord(ch):04x}" for ch in t)  # noqa: E731
    k = TEST_KEY
    fixed = [k, k.upper(), pct(k), pct(pct(k)), dec(k), hx(k), js(js(k)), dec(pct(k)), pct(hx(k)), js(pct(dec(k))),
             "100%" + k[:4] + dec(k[4:]), "%" + k[:6] + pct(k[6:])]
    out = [(TEST_KEY, f) for f in fixed]
    out += [(key, text) for key, text, _ in representations(seed=20261221, cases=60)]
    return out


def _places(key_text):
    """The key's representation in an issue, a notice, a failure record
    inside a coverage's work record, a plan warning and an event."""
    from cendat.contracts import Notice, PlanReady, RetryScheduled

    issue = Issue(code="engine.internal", message=f"Something said {key_text} here.")
    base = dict(run_id="r-" + "0" * 16, seq=1, at=0.0)
    failure = FailureRecord(stage="data", kind="malformed_reply", reason=f"bad {key_text}", url="https://api.census.gov/data/x",
                            params=(("get", f"NAME,{key_text}"),), work_id="w000001")
    work = c.WorkRecord(work=_plain_work(), state="failed", attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="fatal"),),
                        failure=failure)
    return {
        "issue": issue,
        "notice": Notice(**base, issue=issue),
        "failure-in-coverage": work,
        "plan-warning": PlanReady(**base, intents=1, work=1, requests_exact=1, requests_estimated=1, warnings=(issue,)),
        "event": RetryScheduled(**base, work_id="w000001", attempt=1, delay=1.0, reason=f"server_error {key_text}"),
    }


def test_every_representation_the_echo_check_finds_is_redacted_in_every_place():
    leaks, seen = [], 0
    for key, text in _echo_representations():
        r = redactor(key)
        for place, record in _places(text).items():
            if not recoverable(record, key):
                continue  # this checker cannot read the key back even unredacted
            seen += 1
            out = redact_record(record, r.redact)
            if recoverable(out, key) or r.occurs_in(repr(out)):
                leaks.append((place, text[:60]))
    assert seen >= 200, seen
    assert not leaks, leaks[:5]


def test_a_text_holding_a_key_found_only_after_decoding_is_withheld_whole():
    r = redactor()
    dec = "".join(f"&#{ord(ch)};" for ch in TEST_KEY)
    twice = "".join(f"%25{ord(ch):02X}" for ch in TEST_KEY)
    assert r.redact(f"plain {TEST_KEY} kept") == "plain [redacted] kept"
    assert r.redact(f"single {dec} layer") == "single [redacted] layer"
    out = r.redact(f"twice {twice} encoded")
    assert out == K.WITHHELD and not recoverable(out, TEST_KEY)


def test_a_plan_warning_holding_an_encoded_key_is_redacted():
    from cendat.engine.run import redacted_plan

    from .helpers import simple_plan

    twice = "".join(f"%25{ord(ch):02X}" for ch in TEST_KEY)
    plan = dataclasses.replace(simple_plan(), warnings=(Issue(code="geometry.unsupported", message=f"No boundaries for {twice}."),))
    out = redacted_plan(plan, redactor().redact)
    assert not recoverable(out.warnings, TEST_KEY) and out.warnings[0].code == "geometry.unsupported"


def test_a_callback_exception_holding_an_encoded_key_is_logged_without_it(caplog):
    import logging

    r = redactor()
    for text in (TEST_KEY, "".join(f"&#{ord(ch)};" for ch in TEST_KEY), "".join(f"%25{ord(ch):02X}" for ch in TEST_KEY),
                 "100%" + TEST_KEY[:4] + "".join(f"&#{ord(ch)};" for ch in TEST_KEY[4:])):
        caplog.clear()

        def callback(event, text=text):
            raise RuntimeError(f"the callback saw {text}")

        d = EventDispatcher("r-" + "0" * 16, callback, redact=r.redact)
        try:
            from cendat.contracts import RunFinished

            with caplog.at_level(logging.ERROR):
                d.emit(RunFinished(run_id="r-" + "0" * 16, seq=1, at=0.0, state=RunState.COMPLETED, complete=True))
                assert d.join(10)
        finally:
            d.close()
            d.join(10)
        logged = [rec.getMessage() for rec in caplog.records]
        assert logged and not recoverable(logged, TEST_KEY), text[:40]


def test_a_value_nested_deeper_than_the_limit_is_withheld_not_passed_through():
    r = redactor()
    for text in (TEST_KEY, "".join(f"%25{ord(ch):02X}" for ch in TEST_KEY), "harmless"):
        value = [text]
        for _ in range(70):
            value = [value]
        out = redact_record(value, r.redact)
        assert not recoverable(out, TEST_KEY)
        depth, inner = 0, out
        while isinstance(inner, list):
            inner, depth = inner[0], depth + 1
        assert inner in (K.WITHHELD, "harmless") and depth <= 70
    deep = {"a": None}
    node = deep
    for _ in range(70):
        node["a"] = {"a": None}
        node = node["a"]
    node["a"] = f"x {TEST_KEY}"
    assert not recoverable(redact_record(deep, r.redact), TEST_KEY)


def test_bytes_and_bytearray_values_are_redacted_like_text_and_keep_their_type():
    r = redactor()
    twice = "".join(f"%25{ord(ch):02X}" for ch in TEST_KEY)
    for kind in (bytes, bytearray):
        plain = kind(f"x {TEST_KEY} y".encode())
        out = redact_record({"a": [plain]}, r.redact)["a"][0]
        assert type(out) is kind and out == kind(b"x [redacted] y")
        withheld = redact_record((kind(twice.encode()), kind(b"\xff" + TEST_KEY.encode())), r.redact)
        assert [type(x) for x in withheld] == [kind, kind]
        assert not recoverable([x.decode("utf-8", "replace") for x in withheld], TEST_KEY)
        clean = kind(b"nothing \xff secret")
        assert redact_record(clean, r.redact) is clean
    assert "pass" in redact_record.__doc__ and "through" in redact_record.__doc__
