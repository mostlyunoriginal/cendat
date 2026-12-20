"""The catalog interface's shared parts: bounded patterns, matching, what a
listing records, a ``within`` constraint on codes, the identity and order
of codes, cancellation of a long search, and conformance by signature."""

import pytest

from cendat.contracts import (
    ALL,
    Catalog,
    CodeRecord,
    GroupRecord,
    LevelRef,
    OperationCancelled,
    ProductRecord,
    ProductRef,
    QueryError,
    ScopeError,
    VariableRecord,
    signature_problems,
)
from cendat.contracts.catalog import (
    CANCEL_EVERY,
    MAX_PATTERN_LENGTH,
    MAX_PATTERNS,
    check_logic,
    check_match_in,
    check_search_filters,
    code_identity,
    compile_patterns,
    listing_filters,
    normalize_within,
    search_records,
    unique_codes,
    within_admits,
)

ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))


def test_patterns_are_bounded_and_compiled_case_insensitive():
    assert compile_patterns(None) == ()
    (one,) = compile_patterns("^sex", kind="variables")
    assert one.search("SEX BY AGE")
    with pytest.raises(QueryError) as info:
        compile_patterns("x" * (MAX_PATTERN_LENGTH + 1), kind="groups")
    assert info.value.codes == ("query.bad_pattern",) and info.value.issues[0].field == "groups"
    assert info.value.issues[0].path == ("patterns",)
    with pytest.raises(QueryError) as info:
        compile_patterns(["a", "("], kind="products")
    assert info.value.issues[0].path == ("patterns", 1)
    with pytest.raises(QueryError):
        compile_patterns(["a"] * (MAX_PATTERNS + 1))
    for bad in (5, b"x", ["a", 5]):
        with pytest.raises(QueryError):
            compile_patterns(bad)
    with pytest.raises(QueryError) as info:
        compile_patterns("(", kind="codes", name="pattern")
    assert info.value.issues[0].path == ("pattern",) and info.value.issues[0].field == "levels"


def test_logic_and_match_in():
    assert check_logic(all) == "all" and check_logic(any) == "any" and check_logic("any") == "any"
    assert check_match_in("variables", None) == "label" and check_match_in("products", "desc") == "desc"
    for kind, field in (("variables", "title"), ("groups", "label"), ("levels", "desc")):
        with pytest.raises(QueryError):
            check_match_in(kind, field)
    with pytest.raises(QueryError):
        check_logic("both")
    with pytest.raises(QueryError):
        check_match_in("codes", None)


def _variables(n):
    return [VariableRecord(product=ACS5, name=f"V{k:05d}", label=f"Label {k}", concept="SEX" if k % 2 else None) for k in range(n)]


def test_search_matches_the_chosen_field_with_all_or_any():
    records = _variables(10)
    assert len(search_records("variables", records)) == 10
    assert [r.name for r in search_records("variables", records, patterns=["label 1$"])] == ["V00001"]
    assert len(search_records("variables", records, patterns="sex", match_in="concept")) == 5
    assert len(search_records("variables", records, patterns=["label 1$", "label 2$"], logic="any")) == 2
    assert search_records("variables", records, patterns=["label 1$", "label 2$"], logic="all") == ()
    products = [ProductRecord.make(ref=ACS5, title="American Community Survey", description="five years")]
    assert len(search_records("products", products, patterns=r"\(2023/acs/acs5\)")) == 1
    assert len(search_records("products", products, patterns="five", match_in="desc")) == 1
    groups = [GroupRecord(product=ACS5, name="B01001", description="SEX BY AGE")]
    assert len(search_records("groups", groups, patterns="b01", match_in="name")) == 1


class CancelAfter:
    """A token that is cancelled once it has been read ``n`` times."""

    def __init__(self, n):
        self.n = n
        self.reads = 0

    @property
    def cancelled(self):
        self.reads += 1
        return self.reads > self.n


def test_a_long_search_observes_cancellation_between_records():
    records = _variables(CANCEL_EVERY * 10)
    token = CancelAfter(3)
    with pytest.raises(OperationCancelled) as info:
        search_records("variables", records, patterns="label", cancel=token)
    assert info.value.codes == ("operation.cancelled",)
    # checked every CANCEL_EVERY records, so it stopped within the fourth block
    assert token.reads == 4
    assert len(search_records("variables", records, cancel=CancelAfter(10**6))) == len(records)


def test_what_a_listing_records_of_its_filters():
    assert listing_filters() == (("logic", "all"),)
    assert dict(listing_filters(patterns="sex", logic=any, match_in="label", years=[2023, 2022], groups="B01001")) == {
        "logic": "any", "match_in": "label", "patterns": '["sex"]', "years": "[2022, 2023]", "groups": '["B01001"]',
    }
    for kw in ({"years": "2023"}, {"years": [2023.0]}, {"groups": 5}, {"groups": [5]}):
        with pytest.raises(QueryError):
            listing_filters(**kw)


def test_search_filters_belong_to_their_kind():
    assert check_search_filters("products", products=None, years=[2023], groups=None) is None
    assert check_search_filters("variables", products=ACS5, years=None, groups="B01001") == (ACS5,)
    assert check_search_filters("levels", products=[ACS5, ACS5], years=None, groups=None) == (ACS5,)
    for kind, kw in (("levels", {"years": 2023}), ("groups", {"groups": "B01001"}), ("groups", {}), ("variables", {"products": []}),
                     ("variables", {"products": ["acs/acs5@2023"]}), ("codes", {}), ("variables", {"products": "acs"})):
        args = {"products": ACS5, "years": None, "groups": None}
        if kind in ("groups",) and not kw:
            args["products"] = None
        args.update(kw)
        with pytest.raises(QueryError):
            check_search_filters(kind, **args)


def test_a_within_constraint_names_parents_only_and_reads_like_a_clause():
    assert normalize_within(TRACT, None) == () and normalize_within(TRACT, {}) == ()
    assert normalize_within(TRACT, {"county": ["003", "001"], "state": "44"}) == (("state", ("44",)), ("county", ("001", "003")))
    assert normalize_within(COUNTY, {"state": "*"}) == (("state", ALL),)
    with pytest.raises(ScopeError) as info:
        normalize_within(COUNTY, {"county": "001", "tract": "000100"})
    assert info.value.codes == ("scope.key_not_in_hierarchy", "scope.key_not_in_hierarchy")
    assert [i.path for i in info.value.issues] == [("within", "county"), ("within", "tract")]
    for bad, code in (({"state": 10}, "query.bad_code"), ({"state": []}, "query.bad_scope"), ({"state": ["*", "10"]}, "query.bad_scope")):
        with pytest.raises(QueryError) as info:
            normalize_within(COUNTY, bad)
        assert info.value.codes == (code,) and info.value.issues[0].path[0] == "within"
    assert within_admits((("state", ("10",)),), (("state", "10"),))
    assert not within_admits((("state", ("10",)),), (("state", "44"),))
    assert within_admits((("state", ALL),), (("state", "44"),))


def test_a_code_is_identified_by_product_level_parent_path_and_text():
    def code(state, county, name="x"):
        return CodeRecord(product=ACS5, level=COUNTY, code=county, name=name, parents=(("state", state),))

    a, b, again = code("44", "001"), code("10", "001"), code("44", "001", name="other")
    assert code_identity(a) != code_identity(b)
    assert code_identity(a) == code_identity(again)
    listed = unique_codes([a, b, again, code("10", "003")])
    assert [(r.parents[0][1], r.code) for r in listed] == [("10", "001"), ("10", "003"), ("44", "001")]
    assert listed[2].name == "x"  # the first kept


def test_a_catalog_conforms_by_signature():
    class Partial:
        generation = 1

        def products(self, *, cancel=None):
            return ()

        def codes(self, product, level, *, within=None, cancel=None):
            return ()

    problems = signature_problems(Partial(), Catalog)
    assert "levels(): missing" in problems and "refresh(): missing" in problems
    assert any(p.startswith("codes(): declared") for p in problems)
    assert not any(p.startswith("products()") or p.startswith("generation") for p in problems)
    assert "generation: missing" in signature_problems(object(), Catalog)
