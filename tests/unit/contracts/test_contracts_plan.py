"""Intents, partitions, requests and replies, work, and plans."""

import dataclasses
import json

import pytest
from .contracts_helpers import ACS5, COUNTY, STATE, data_request, query, simple_plan, target

from cendat.contracts import (
    ALL,
    Clause,
    Expansion,
    Expectation,
    FailureInfo,
    FrozenMap,
    Intent,
    Issue,
    Partition,
    Plan,
    PlanEstimates,
    PlanPolicy,
    QueryError,
    QueryFileError,
    Reply,
    Request,
    ScopeError,
    ReplyTable,
    TigerQuery,
    TransportPolicyError,
    Work,
    intents_for,
)
from cendat.contracts import plan as P

REASON = Issue(code="failure.lookup_failed", message="The lookup failed.")


# Intents ---------------------------------------------------------------


def test_intents_from_the_query_alone():
    q = query(target(), target(level=STATE), scope=(Clause(where={"state": "10"}), Clause(where={"state": "44", "county": "*"})))
    assert intents_for(q) == (
        Intent(id="i0001", target=0, clauses=(0, 1), geometry=False),
        Intent(id="i0002", target=1, clauses=(0,), geometry=False),
    )


def test_intents_raise_scope_errors():
    q = query(target(), target(level=STATE), scope=(Clause(where={"state": "10", "county": "003"}),))
    with pytest.raises(ScopeError):
        intents_for(q)


@pytest.mark.parametrize("kwargs", [{"id": "x1"}, {"target": -1}, {"clauses": ()}, {"clauses": (True,)}, {"geometry": 1}])
def test_intent_rules(kwargs):
    fields = dict(id="i0001", target=0, clauses=(0,), geometry=False)
    fields.update(kwargs)
    with pytest.raises(ValueError):
        Intent(**fields)


# Partitions --------------------------------------------------------------


def partition(**kw):
    fields = dict(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=("001", "003"))
    fields.update(kw)
    return Partition(**fields)


def test_partition_normalises_lists():
    p = partition(path=[["state", "10"]], codes=["001"], asserted=[["10", "001"]], clauses=[0])
    assert p.path == (("state", "10"),) and p.codes == ("001",) and p.asserted == (("10", "001"),)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"id": "w000001"},
        {"path": (("state", ALL), ("county", "001"))},  # wildcard not innermost
        {"path": (("state", ALL),), "codes": ("001",)},  # explicit codes under a wildcard
        {"path": (("state", "10"), ("state", "44"))},
        {"path": (("state", 10),)},
        {"codes": ()},
        {"codes": "001"},
        {"asserted": (("10",),)},  # wrong width
        {"asserted": (("44", "001"),)},  # outside the path
        {"asserted": (("10", "999"),)},  # outside the codes
        {"state": "split"},
        {"state": "unresolved"},  # needs a reason
        {"state": "resolved", "reason": REASON},
        {"split_from": "x"},
        {"reason": "text", "state": "unresolved"},
    ],
)
def test_partition_rules(kwargs):
    with pytest.raises(ValueError):
        partition(**kwargs)


def test_partition_states_and_sorting():
    assert partition(state="unresolved", reason=REASON).reason is REASON
    assert partition(state="empty").state == "empty"
    wild = partition(path=(("state", "10"),), codes=ALL, asserted=(("10", "003"),))
    assert wild.asserted == (("10", "003"),)
    a = partition(id="p000002", path=(("state", ALL),), codes=ALL)
    b = partition(id="p000003", path=(("state", "44"),))
    c = partition(id="p000004", path=(("state", "10"),))
    assert [p.id for p in sorted([a, b, c], key=Partition.sort_key)] == ["p000004", "p000003", "p000002"]


# Requests ------------------------------------------------------------------


def test_requests_per_endpoint():
    assert Request(endpoint="catalog").keyed is False
    Request(endpoint="geography", product=ACS5)
    Request(endpoint="variables", product=ACS5)
    Request(endpoint="group", product=ACS5, group="B01001")
    r = Request(endpoint="data", product=ACS5, get=["NAME"], for_=("county", ALL), in_=[("state", ["10"])])
    assert r.keyed and r.get == ("NAME",) and r.in_ == (("state", ("10",)),)
    Request(endpoint="data", product=ACS5, group="B01001", for_=("state", ("10",)))
    Request(endpoint="tiger_services")
    Request(endpoint="tiger_layers", tiger=TigerQuery(service="tigerWMS_ACS2023"))
    t = TigerQuery(service="tigerWMS_ACS2023", layer=82, filters=[("STATE", ["10"])], order_by="GEOID", offset=1000, page_size=1000)
    assert t.filters == (("STATE", ("10",)),)
    Request(endpoint="tiger_query", tiger=t)
    Request(endpoint="tiger_count", tiger=t)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"endpoint": "url", "product": ACS5},
        {"endpoint": "https://api.census.gov/data"},
        {"endpoint": "catalog", "product": ACS5},
        {"endpoint": "geography"},
        {"endpoint": "group", "product": ACS5},
        {"endpoint": "groups", "product": ACS5, "group": "B01001"},
        {"endpoint": "data", "product": "acs/acs5@2023", "get": ("NAME",), "for_": ("state", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",)},
        {"endpoint": "data", "product": ACS5, "for_": ("state", ALL)},
        {"endpoint": "data", "product": ACS5, "get": "NAME", "for_": ("state", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME", "NAME"), "for_": ("state", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME&key=x",), "for_": ("state", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("key", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("KEY", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("state", ALL), "in_": (("key", ("1",)),)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("state&key=1", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("http://evil.example", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("state?x", ALL)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("state", ("10&x=1",))},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("state", ())},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("state",)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("county", ALL), "in_": (("county", ALL),)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("county", ALL), "in_": "state:10"},
        {"endpoint": "variables", "product": ACS5, "get": ("NAME",)},
        {"endpoint": "data", "product": ACS5, "get": ("NAME",), "for_": ("state", ALL), "tiger": TigerQuery(service="s")},
        {"endpoint": "tiger_query"},
        {"endpoint": "tiger_query", "tiger": TigerQuery(service="s")},
        {"endpoint": "tiger_layers", "tiger": TigerQuery()},
        {"endpoint": "tiger_services", "tiger": TigerQuery(service="s")},
        {"endpoint": "tiger_query", "tiger": "where=1"},
        {"endpoint": "data", "product": ACS5, "group": "B01001 x", "for_": ("state", ALL)},
    ],
)
def test_requests_cannot_express_urls_hosts_or_a_key(kwargs):
    with pytest.raises(TransportPolicyError) as info:
        Request(**kwargs)
    assert info.value.codes == ("transport.policy",)


def test_request_has_no_place_for_a_url_host_params_or_key():
    names = {f.name for f in dataclasses.fields(Request)}
    assert names == {"endpoint", "product", "group", "get", "for_", "in_", "tiger"}
    for extra in ("url", "host", "params", "key", "path"):
        with pytest.raises(TypeError):
            Request(endpoint="catalog", **{extra: "x"})


@pytest.mark.parametrize(
    "kwargs",
    [
        {"service": "TIGERweb/tigerWMS"},
        {"service": "https://x"},
        {"layer": -1},
        {"layer": "82"},
        {"filters": "STATE=10"},
        {"filters": (("STATE",),)},
        {"filters": (("key", ("1",)),)},
        {"filters": (("STATE", ("10 OR 1=1)",)),)},
        {"filters": (("STATE", ()),)},
        {"order_by": "GEOID desc"},
        {"offset": -1},
        {"page_size": 0},
    ],
)
def test_tiger_query_rules(kwargs):
    with pytest.raises(TransportPolicyError):
        TigerQuery(**kwargs)


# Replies -------------------------------------------------------------------


def test_replies():
    table = ReplyTable(header=["NAME", "state"], rows=[["Delaware", "10"], [None, "44"]])
    assert table.rows == (("Delaware", "10"), (None, "44"))
    assert Reply(outcome="table", status=200, table=table, bytes=10, seconds=0.5).table is table
    doc = Reply(outcome="document", status=200, document={"b": [1, {"c": None}], "a": "x"})
    assert isinstance(doc.document, FrozenMap)
    assert doc.document["b"][1]["c"] is None and list(doc.document) == ["a", "b"]
    hash(doc)
    Reply(outcome="empty", status=204)
    failed = Reply(outcome="retryable", status=503, failure=FailureInfo(kind="server_error", reason="503", retryable=True), retry_after=2)
    assert failed.failure.retryable and failed.failed


@pytest.mark.parametrize(
    "kwargs",
    [
        {"outcome": "ok"},
        {"outcome": "table"},
        {"outcome": "empty", "table": ReplyTable(header=("a",), rows=())},
        {"outcome": "document"},
        {"outcome": "document", "document": {"x": float("inf")}},
        {"outcome": "document", "document": {1: "x"}},
        {"outcome": "document", "document": {"x": object()}},
        {"outcome": "failed"},
        {"outcome": "retryable"},
        {"outcome": "empty", "failure": FailureInfo(kind="redirect", reason="x")},
        {"outcome": "empty", "bytes": -1},
        {"outcome": "empty", "seconds": float("nan")},
        {"outcome": "empty", "retry_after": -1},
        {"outcome": "empty", "status": "200"},
    ],
)
def test_reply_rules(kwargs):
    with pytest.raises(ValueError):
        Reply(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [{"header": ()}, {"header": (1,)}, {"rows": (("a",),)}, {"rows": ((1, "x"),)}],
)
def test_table_rules(kwargs):
    fields = dict(header=("a", "b"), rows=())
    fields.update(kwargs)
    with pytest.raises(ValueError):
        ReplyTable(**fields)


def test_failure_info_rules():
    with pytest.raises(ValueError):
        FailureInfo(kind="oops", reason="x")
    with pytest.raises(ValueError):
        FailureInfo(kind="redirect", reason=None)
    with pytest.raises(ValueError):
        FailureInfo(kind="redirect", reason="x", retryable="no")


def test_frozen_map():
    m = FrozenMap({"b": 2, "a": 1})
    assert m["a"] == 1 and m.pairs == (("a", 1), ("b", 2)) and len(m) == 2
    assert m == {"a": 1, "b": 2} and hash(m) == hash(FrozenMap([("a", 1), ("b", 2)]))
    assert "FrozenMap(" in repr(m)
    with pytest.raises(KeyError):
        m["c"]
    with pytest.raises(KeyError):
        m[1]
    with pytest.raises(AttributeError):
        m.x = 1
    with pytest.raises(ValueError):
        FrozenMap([("a", 1), ("a", 2)])
    from cendat.contracts._json import freeze_json, thaw_json

    assert thaw_json(freeze_json({"a": [1, {"b": 2.5}]})) == {"a": [1, {"b": 2.5}]}
    with pytest.raises(ValueError):
        freeze_json([[[]]] * 1 if False else _deep(250))


def _deep(n):
    value = []
    for _ in range(n):
        value = [value]
    return value


# Work ----------------------------------------------------------------------


def test_work_rules():
    w = Work(id="w000002", kind="data", partitions=["p000001"], depends_on=["w000001"], request=data_request(), may_expand=[Expansion(kind="confirm", limit=10)])
    assert w.partitions == ("p000001",) and w.may_expand[0].limit == 10
    Work(id="w000003", kind="join", partitions=("p000001",), depends_on=("w000001", "w000002"))
    tiger = Request(endpoint="tiger_count", tiger=TigerQuery(service="s", layer=1))
    Work(id="w000004", kind="geometry_count", partitions=("p000001",), request=tiger)
    bad = [
        dict(id="x", kind="data", partitions=("p000001",), request=data_request()),
        dict(id="w000001", kind="fetch", partitions=("p000001",), request=data_request()),
        dict(id="w000001", kind="data", partitions=(), request=data_request()),
        dict(id="w000001", kind="data", partitions=("p000001",)),
        dict(id="w000001", kind="data", partitions=("p000001",), request=tiger),
        dict(id="w000001", kind="join", partitions=("p000001",), depends_on=("w000002",), request=data_request()),
        dict(id="w000001", kind="join", partitions=("p000001",)),
        dict(id="w000001", kind="data", partitions=("p000001",), request=data_request(), depends_on=("w000001",)),
        dict(id="w000001", kind="data", partitions=("p000001",), request=data_request(), parent="w000001"),
        dict(id="w000001", kind="data", partitions=("p000001",), request=data_request(), expects="x"),
        dict(id="w000001", kind="data", partitions=("p000001",), request=data_request(), may_expand=(Expansion(kind="pages", limit=1),) * 2),
        dict(id="w000001", kind="data", partitions=("p000001",), request=data_request(), may_expand=("pages",)),
    ]
    for kwargs in bad:
        with pytest.raises(ValueError):
            Work(**kwargs)
    with pytest.raises(ValueError):
        Expansion(kind="more", limit=1)
    with pytest.raises(ValueError):
        Expansion(kind="pages", limit=-1)


def test_expectation():
    e = Expectation(columns=["NAME"], level=COUNTY, path=[("state", "10")], codes=ALL, asserted=[("10", "003")])
    assert e.columns == ("NAME",) and e.asserted == (("10", "003"),)
    assert Expectation().codes is None
    with pytest.raises(ValueError):
        Expectation(columns=("",))
    with pytest.raises(ValueError):
        Expectation(level="county")


# Policy and estimates ----------------------------------------------------


def test_plan_policy_defaults_and_ranges():
    p = PlanPolicy()
    assert p.url_budget == 4000 and p.max_columns == 50 and p.page_size == 1000
    assert p.batch_inner_parent == ()
    assert PlanPolicy(batch_inner_parent=[]).batch_inner_parent == ()
    with pytest.raises(QueryError) as info:
        PlanPolicy(max_columns=51, url_budget=10, page_size=0, version=0, batch_inner_parent=(("state",),))
    assert [i.code for i in info.value.issues] == ["settings.out_of_range"] * 5
    assert all(i.field == "settings" for i in info.value.issues)


def test_batching_under_a_list_of_parents_is_not_available():
    with pytest.raises(QueryError) as info:
        PlanPolicy(batch_inner_parent=[["state", "county"]])
    (issue,) = info.value.issues
    assert issue.code == "settings.out_of_range" and "not available" in issue.message
    doc = PlanPolicy().to_json()
    assert doc["batch_inner_parent"] == []
    from cendat.contracts._json import Reader
    from cendat.contracts.plan import _read_policy

    r = Reader()
    with pytest.raises(QueryFileError):
        r.finish(_read_policy(r, {**doc, "batch_inner_parent": [["county", "tract"]]}, ("policy",)))


def test_plan_estimates():
    with pytest.raises(ValueError):
        PlanEstimates(requests_exact=2, requests_estimated=1)
    with pytest.raises(ValueError):
        PlanEstimates(features=-1)
    with pytest.raises(ValueError):
        PlanEstimates(bytes=1.5)


# Plans ---------------------------------------------------------------------


def rich_plan(**kw):
    q = query(target(), target(level=STATE), scope=(Clause(where={"state": ["10", "44"]}),))
    partitions = (
        Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL, asserted=(("10", "003"),)),
        Partition(id="p000002", target=0, clauses=(0,), path=(("state", "44"),), codes=ALL, state="unresolved", reason=REASON),
        Partition(id="p000003", target=1, clauses=(0,), path=(), codes=("10", "44")),
    )
    work = (
        Work(id="w000001", kind="data", partitions=("p000001",), request=data_request(codes=ALL), expects=Expectation(columns=("B01001_001E",), level=COUNTY, path=(("state", "10"),), codes=ALL, asserted=(("10", "003"),)), may_expand=(Expansion(kind="confirm", limit=9),)),
        Work(id="w000002", kind="data", partitions=("p000003",), request=Request(endpoint="data", product=ACS5, get=("B01001_001E",), for_=("state", ("10", "44")))),
        Work(id="w000003", kind="geometry_count", partitions=("p000001",), request=Request(endpoint="tiger_count", tiger=TigerQuery(service="tigerWMS_ACS2023", layer=82, filters=(("STATE", ("10",)),))), may_expand=(Expansion(kind="pages", limit=10), Expansion(kind="refetch", limit=1))),
        Work(id="w000004", kind="geometry_join", partitions=("p000001",), depends_on=("w000001", "w000003")),
    )
    fields = dict(
        query=q,
        query_digest=q.digest(),
        catalog_generation=3,
        capability_version=2,
        intents=intents_for(q),
        columns=(("B01001_001E", "state", "county"), ("B01001_001E", "state")),
        partitions=partitions,
        work=work,
        warnings=(Issue(code="geometry.unsupported", message="No boundaries for this level.", level=COUNTY, product=ACS5),),
        estimates=PlanEstimates(requests_exact=3, requests_estimated=23, features=3, bytes=1000),
        lookups_sent=4,
    )
    fields.update(kw)
    return Plan(**fields)


def test_plan_json_round_trip():
    plan = rich_plan()
    doc = plan.to_json()
    assert json.loads(json.dumps(doc)) == doc
    assert doc["partitions"][0]["codes"] == "*"
    assert doc["partitions"][0]["path"] == [["state", "10"]]
    assert doc["work"][1]["request"]["for"] == ["state", ["10", "44"]]
    back = Plan.from_json(json.dumps(doc))
    assert back == plan
    assert back.digest() == plan.digest()


def test_plan_digest_leaves_out_lookup_history():
    assert rich_plan(lookups_sent=0).digest() == rich_plan(lookups_sent=99).digest()
    assert rich_plan(lookups_sent=0).to_json() != rich_plan(lookups_sent=99).to_json()
    assert rich_plan(catalog_generation=4).digest() != rich_plan().digest()


def test_plan_summary():
    s = rich_plan().summary()
    assert s.requests_by_kind == (("data", 2), ("geometry_count", 1))
    assert s.data_requests == 2 and s.lookups_sent == 4 and s.unplanned_partitions == 1 and s.warnings == 1
    assert s.requests_exact == 3 and s.requests_estimated == 23


def test_plan_cross_references():
    plan = rich_plan()
    p = plan.partitions
    w = plan.work
    bad = [
        dict(query_digest="sha256:" + "0" * 64),
        dict(intents=plan.intents[:1]),
        dict(intents=(plan.intents[0], dataclasses.replace(plan.intents[1], id="i0001"))),
        dict(intents=(plan.intents[0], dataclasses.replace(plan.intents[1], clauses=(5,)))),
        dict(columns=plan.columns[:1]),
        dict(partitions=p + (p[0],)),
        dict(partitions=p + (dataclasses.replace(p[0], id="p000009", target=7),)),
        dict(partitions=p + (dataclasses.replace(p[0], id="p000009", clauses=(3,)),)),
        dict(partitions=p + (dataclasses.replace(p[0], id="p000009", split_from="p000099"),)),
        dict(work=w + (w[0],)),
        dict(work=w + (dataclasses.replace(w[0], id="w000009", partitions=("p000099",)),)),
        dict(work=w + (dataclasses.replace(w[0], id="w000009", depends_on=("w000099",)),)),
        dict(work=w + (dataclasses.replace(w[0], id="w000009", parent="w000099"),)),
        dict(work=(w[3], w[0], w[1], w[2])),  # a join before what it depends on
        dict(warnings=("text",)),
        dict(estimates=None),
        dict(schema=2),
        dict(query="q"),
        dict(policy=None),
        dict(lookups_sent=-1),
    ]
    for kwargs in bad:
        with pytest.raises(ValueError):
            rich_plan(**kwargs)


@pytest.mark.parametrize(
    "mutate, code",
    [
        (lambda d: d.update(extra=1), "file.unknown_field"),
        (lambda d: d.update(schema=2), "file.newer_schema"),
        (lambda d: d["work"][0]["request"].update(url="https://evil.example/"), "file.unknown_field"),
        (lambda d: d["work"][0]["request"]["for"].__setitem__(0, "key"), "transport.policy"),
        (lambda d: d["work"][0]["request"].update(get=["NAME&key=1"]), "transport.policy"),
        (lambda d: d.update(query_digest="sha256:00"), "file.malformed"),
        (lambda d: d["partitions"][0].update(codes=["*", "001"]), "file.malformed"),
        (lambda d: d["partitions"][0].update(path=[["state"]]), "file.malformed"),
        (lambda d: d["work"][2]["request"]["tiger"].update(where="1=1"), "file.unknown_field"),
        (lambda d: d["work"][2]["request"]["tiger"]["filters"].append(["STATE"]), "file.malformed"),
        (lambda d: d["work"][0]["may_expand"][0].update(limit="9"), "file.malformed"),
        (lambda d: d["warnings"][0].update(code="made.up"), "file.malformed"),
        (lambda d: d["warnings"][0].update(path=[1.5]), "file.malformed"),
        (lambda d: d["policy"].update(max_columns=99), "settings.out_of_range"),
        (lambda d: d["query"]["scope"][0]["where"].update(state=[10]), "file.malformed"),
        (lambda d: d["work"][1]["request"].update(**{"for": "state:10"}), "file.malformed"),
    ],
)
def test_plan_from_json_rejects_untrusted_input(mutate, code):
    doc = rich_plan().to_json()
    mutate(doc)
    with pytest.raises(QueryFileError) as info:
        Plan.from_json(doc)
    assert code in [i.code for i in info.value.issues]


def test_plan_from_json_requires_what_it_writes_and_limits_size(monkeypatch):
    doc = simple_plan().to_json()
    assert Plan.from_json(doc) == simple_plan()
    for key in ("policy", "capability_version", "warnings", "estimates", "lookups_sent"):
        short = simple_plan().to_json()
        short.pop(key)
        with pytest.raises(QueryFileError) as info:
            Plan.from_json(short)
        assert info.value.codes == ("file.missing_field",)
    short = simple_plan().to_json()
    short["work"][0].pop("expects")
    with pytest.raises(QueryFileError) as info:
        Plan.from_json(short)
    assert info.value.codes == ("file.missing_field",)
    monkeypatch.setattr(P, "MAX_PLAN_JSON_BYTES", 100)
    with pytest.raises(QueryFileError) as info:
        Plan.from_json(json.dumps(doc))
    assert info.value.codes == ("query.too_large",)


def test_partition_and_expectation_codes_are_sets():
    a = partition(codes=("003", "001"), asserted=(("10", "003"), ("10", "001")))
    b = partition(codes=("001", "003"), asserted=(("10", "001"), ("10", "003")))
    assert a == b and a.codes == ("001", "003") and a.asserted == (("10", "001"), ("10", "003"))
    wild = partition(codes=ALL, asserted=(("10", "005"), ("10", "001")))
    assert wild.asserted == (("10", "001"), ("10", "005"))
    e1 = Expectation(path=(("state", "10"),), codes=("003", "001"), asserted=(("10", "003"), ("10", "001")))
    e2 = Expectation(path=(("state", "10"),), codes=("001", "003"), asserted=(("10", "001"), ("10", "003")))
    assert e1 == e2
