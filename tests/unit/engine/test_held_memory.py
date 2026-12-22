"""Result memory including the ledger, measured after the engine has closed."""

import gc
import json
import tracemalloc
import weakref
from array import array

import pytest

from cendat.contracts import Budgets, Feature, RunSettings
from cendat.engine import Credential, store
from cendat.testing import (
    TEST_KEY,
    Fatal,
    ReferenceEngine,
    Retryable,
    Scenario,
    county_case,
    large_case,
    wide_case,
)

from .big_tables import BodyTransport, header_of, shape


@pytest.mark.parametrize("end,width", [("é", 1), ("ā", 2), ("🙂", 4)])
def test_kept_text_uses_the_width_of_its_widest_character(end, width):
    text = "x" * 550 + end
    column = store.DictColumn((text,), array("B", [0, 0]))
    assert column.nbytes == 2 + store.VALUE_BYTES + len(text) * width
    geometry = (
        '{"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]]],"name":"'
        + text
        + '"}'
    )
    feature = Feature(geoid=text, geojson=geometry)
    assert (
        store.feature_bytes(feature)
        == store.FEATURE_BYTES + (len(text) + len(geometry)) * width
    )


def test_unresolved_work_is_held_even_with_no_retained_rows(key):
    case = county_case({"10": ["001"]})
    case.on("data", Retryable(), Fatal())
    settings = RunSettings(retries=1, budgets=Budgets(retained_bytes=1))
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query, settings=settings).result(timeout=60) as result:
            (work,) = result.coverage.work
            assert len(work.attempts) == 2 and work.failure is not None
            assert len(result.failures) == 1
            assert result.retained_bytes == store.retained_of(result) == 0
            assert result.held_bytes == store.held_bytes(result) > 0
            # The work history, including both attempts, survives even
            # after the current failure report is removed.
            from dataclasses import replace

            expected = result.held_bytes
            failures, coverage = result.failures, result.coverage
            result.failures = ()
            history = result.held_bytes
            result.coverage = replace(coverage, work=(replace(work, attempts=()),))
            assert 0 < result.held_bytes < history < expected
            result.failures, result.coverage = failures, coverage
        assert result.held_bytes == expected


def _case(name, count):
    if name in ("small_replies", "refused"):
        return large_case(count, counties=count, n_measures=2), None
    if name == "fragments":
        case = wide_case(60, {f"{i:02d}": ["001", "003"] for i in range(1, count + 1)})
        case.on("data", *[Fatal()] * count, chunk=2)
        return case, None
    if name == "boundaries":
        return county_case(
            {"10": [f"{i:03d}" for i in range(count)]}, geometry=True
        ), None
    case, write = shape("short" if name in ("retry", "ā", "🙂") else name)

    def body(request):
        header = header_of(request)
        if name in ("ā", "🙂"):
            # Each long value appears twice. One wide character changes
            # the size of the entire value in a dictionary.
            rows = [
                [str(i % 1500) + "x" * 550 + name, "01", str(i)] for i in range(count)
            ]
            return json.dumps([header, *rows], ensure_ascii=False).encode()
        return write(header, rows=count)[0]

    return case, BodyTransport(make=body)


def _check_shape(result, name, count, parent):
    if name == "fragments":
        assert len(result[0].fragments) == count
    elif name == "refused":
        assert len(result.failures) == count
        assert all(f.limit == "retained_bytes" for f in result.failures)
        assert result.retained_bytes == 0
    else:
        assert result.complete and result[0].n_rows == count
        if name == "boundaries":
            assert result[0].geometry.n_features == count
        if parent is not None:
            assert result[0].pieces[0].segment is parent[0].pieces[0].segment


@pytest.mark.parametrize(
    "name,count",
    [
        ("tract", 30_000),
        ("short", 40_000),
        ("wide", 4_000),
        ("chunked", 3_000),
        ("retry", 10_000),
        ("small_replies", 400),
        ("fragments", 30),
        ("boundaries", 900),
        ("refused", 300),
        ("ā", 3_000),
        ("🙂", 3_000),
    ],
)
def test_estimate_covers_memory_released_by_dropping_result(name, count):
    case, transport = _case(name, count)
    limits = {"refused": 1, "ā": 1_800_000, "🙂": 1_800_000}
    budgets = Budgets(retained_bytes=limits[name]) if name in limits else Budgets()
    settings = RunSettings(retries=0, budgets=budgets)
    parent = None
    try:
        with ReferenceEngine(
            Scenario(case), Credential(TEST_KEY), transport=transport
        ) as engine:
            plan = engine.plan(case.query)
            if name == "retry":
                parent = engine.start(plan).result(timeout=60)
            gc.collect()
            tracemalloc.start()
            if parent is None:
                result = engine.start(plan, settings=settings).result(timeout=600)
            else:
                result = engine.retry(parent, settings=settings).result(timeout=600)
        del engine
        with result:
            _check_shape(result, name, count, parent)
            assert result.retained_bytes <= budgets.retained_bytes
            held = store.held_bytes(result)
            reference = weakref.ref(result)
            gc.collect()
            live = tracemalloc.get_traced_memory()[0]
        del result
        gc.collect()
        released = live - tracemalloc.get_traced_memory()[0]
        assert reference() is None
        print(f"{name!a} {count} held={held} released={released}")
        assert released <= 1.25 * held + 64 * 1024
    finally:
        tracemalloc.stop()
        if parent is not None:
            parent.close()


def _measure_drop(result):
    # Measure before releasing any storage. The caller must drop its last
    # reference and collect cycles before sampling again.
    held = result.held_bytes
    ref = weakref.ref(result)
    gc.collect()
    return held, ref, tracemalloc.get_traced_memory()[0]


@pytest.mark.parametrize("shape", ["notices", "parent-index"])
def test_estimate_includes_no_data_notices_and_parent_index(key, shape):
    from cendat.contracts import Clause, Options, Query
    from cendat.engine.clock import VirtualClock
    from cendat.testing import FakeCensusAPI, FakeTransport, World
    from cendat.testing.world import ACS5_2023, COUNTY, SERIES, _target

    if shape == "notices":
        world = World()
        clock = VirtualClock()
        engine = ReferenceEngine.for_world(
            world, key, transport=FakeTransport(FakeCensusAPI(world), clock=clock), clock=clock
        )

        def query(n):
            codes = [f"{i:03d}" for i in range(400, 400 + n)]
            return Query(
                targets=(_target(ACS5_2023, COUNTY, SERIES[:2]),),
                scope=(Clause(where={"state": "44", "county": codes}),),
                options=Options(names=True, geoids=True),
            )

    else:
        case = large_case(160, counties=160, n_measures=2)
        engine = ReferenceEngine(Scenario(case), key)
    try:
        with engine:
            if shape == "notices":
                with engine.start(query(125)).result(timeout=60) as small:
                    assert len(small.notices) == 125
                    before = small.held_bytes
                plan = engine.plan(query(600))
            else:
                plan = engine.plan(case.query)
            tracemalloc.start()
            result = engine.start(plan).result(timeout=60)
            if shape == "notices":
                assert result.complete and result[0].n_rows == 0 and len(result.notices) == 600
                assert result.retained_bytes == 0
            else:
                before, retained = result.held_bytes, result.retained_bytes
                with engine.retry(result).result(timeout=60) as child:
                    assert child.complete and result._segment_index
                del child
                assert result.retained_bytes == retained
        del engine
        held, ref, live = _measure_drop(result)
        result.close()
        assert result._segment_index is None
        del result
        gc.collect()
        released = live - tracemalloc.get_traced_memory()[0]
        assert ref() is None
        print(f"{shape} before={before} held={held} released={released}")
        assert held > before
        assert released <= 1.25 * held + 64 * 1024
    finally:
        tracemalloc.stop()


def test_failure_text_cost_tracks_all_150_reasons():
    from cendat.contracts import FailureRecord

    from .test_store import make_set, result_of

    def size(width):
        with result_of([make_set(segs=[])]) as result:
            result.failures = tuple(
                FailureRecord(stage="data", kind="malformed_reply", reason=str(i).ljust(width))
                for i in range(150)
            )
            return result.held_bytes

    assert size(20_010) - size(10) >= 150 * 20_000


def test_column_metadata_cost_tracks_value_label_text():
    from dataclasses import replace

    from .test_store import COLUMNS, make_set, result_of

    def size(width):
        labels = tuple((str(i), str(i).ljust(width) + "🙂") for i in range(1000))
        table = make_set(segs=[])
        table.columns = (replace(COLUMNS[0], value_labels=labels), *COLUMNS[1:])
        with result_of([table]) as result:
            assert result.retained_bytes == 0
            return result.held_bytes

    assert size(110) - size(10) >= 1000 * 4 * 100


@pytest.mark.parametrize("field", ["value", "message"])
def test_notice_cost_tracks_each_diagnostic_text(field):
    from cendat.contracts import Issue

    from .test_store import make_set, result_of

    def size(width):
        fields = {"message": "Same message", "value": "Same value", field: "🙂" * width}
        with result_of([make_set(segs=[])]) as result:
            result.notices = (Issue(code="plan.too_large", **fields),)
            return result.held_bytes, len(getattr(result.notices[0], field))

    short, before = size(5)
    long, after = size(60)
    assert after > before and long - short >= 4 * (after - before)


def test_partition_cache_counts_every_piece_reference_of_one_leaf():
    from .test_store import make_set, result_of, rows

    def cost(count):
        pieces = [store.Segment.from_rows(rows("10", 1), range(7), partition="p000001", work="w000001")
                  for _ in range(count)]
        with result_of([make_set(segs=pieces)]) as result:
            before = result.held_bytes
            assert len(result.segments_of("p000001")) == count
            return result.held_bytes - before

    assert cost(101) - cost(1) == 100 * 8
