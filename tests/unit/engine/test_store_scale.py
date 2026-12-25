"""A result costs what its rows cost, however many replies they came in.

Replies of 20 rows by 53 columns, at two numbers of requests, measured by
counting bytes and calls (never by timing): the memory the result retains,
the size of what is saved, the memory a load takes, and the work of a run,
per request and as the ratio between the two sizes. The large sizes are
the benchmark's (``benchmarks/storage_layouts.py``)."""

import gc
import tracemalloc
from collections import Counter

import pytest

from cendat.contracts import RunSettings
from cendat.engine import archive as A
from cendat.engine import ledger as L
from cendat.engine import load_result
from cendat.engine import store as S
from cendat.engine.store import Segment
from cendat.testing import ReferenceEngine, Scenario, large_case
from cendat.engine import work as reference

SMALL, LARGE = 40, 160
ROWS = 20


def _run(n, key, settings=RunSettings()):
    case = large_case(n * ROWS, n_measures=48, counties=n, name=f"scale{n}")
    e = ReferenceEngine(Scenario(case), key)
    try:
        return e.start(case.query, settings=settings).result(timeout=60)
    finally:
        e.close()


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    from cendat.engine import Credential
    from cendat.testing import TEST_KEY

    key = Credential(TEST_KEY)
    out = {}
    for n in (SMALL, LARGE):
        r = _run(n, key)
        s = r.sets[0]
        assert r.complete and s.n_rows == n * ROWS and len(s.columns) == 53 and len(s.pieces) == n
        one = Segment.from_rows(s.page(0, s.n_rows).rows, range(len(s.columns)))
        writer = A._Writer()
        writer.segment(one)
        folder = tmp_path_factory.mktemp(f"scale{n}") / "a"
        estimate = r.estimate_archive_bytes()
        r.save(folder)
        files = {p.relative_to(folder).as_posix(): p.stat().st_size for p in folder.rglob("*") if p.is_file()}
        gc.collect()
        tracemalloc.start()
        loaded = load_result(folder)
        held, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        page = loaded[0].page(n * ROWS // 2, n * ROWS // 2 + 100).rows
        assert page == s.page(n * ROWS // 2, n * ROWS // 2 + 100).rows
        out[n] = dict(retained=r.retained_bytes, one_segment=one.nbytes, one_segment_file=writer.pos, files=files,
                      estimate=estimate, load_peak=peak, load_held=held, loaded_retained=loaded.retained_bytes)
        loaded.close()
        r.close()
    return out


def test_a_result_retains_about_what_its_rows_cost(measured):
    for n, m in measured.items():
        assert m["retained"] <= 8 * 1024 * n, (n, m["retained"] / n)  # it was 62 KB per request
        assert m["retained"] <= 1.5 * m["one_segment"], (n, m["retained"], m["one_segment"])
        assert m["loaded_retained"] <= 1.5 * m["one_segment"]
    ratio = measured[LARGE]["retained"] / measured[SMALL]["retained"]
    assert 3.5 <= ratio <= 4.5, ratio


def test_the_manifest_does_not_grow_with_the_number_of_requests(measured):
    small, large = (measured[n]["files"]["manifest.json"] for n in (SMALL, LARGE))
    per_request = (large - small) / (LARGE - SMALL)
    # what grows is the query, which names each county (six bytes each)
    assert per_request <= 8, per_request
    assert large + (5000 - LARGE) * per_request < 200 * 1024
    assert large < 64 * 1024


def test_the_saved_files_cost_what_the_rows_cost(measured):
    for n, m in measured.items():
        total = sum(m["files"].values())
        assert total <= 2 * m["one_segment_file"] + 600 * n, (n, total, m["one_segment_file"])
        assert abs(m["estimate"] - total) <= 64, (n, m["estimate"], total)
    small, large = (sum(measured[n]["files"].values()) for n in (SMALL, LARGE))
    assert 3.5 <= large / small <= 4.5


def test_a_load_takes_memory_in_proportion_to_what_the_result_retains(measured):
    for n, m in measured.items():
        # the data file is held (once), the ledger read a record at a time
        assert m["load_peak"] <= 4 * m["retained"] + 1024 * 1024, (n, m["load_peak"], m["retained"])
        assert m["load_held"] <= 3 * m["retained"] + 512 * 1024, (n, m["load_held"], m["retained"])
    ratio = measured[LARGE]["load_peak"] / measured[SMALL]["load_peak"]
    assert ratio <= 4.5, ratio


def _calls(n, key, monkeypatch, settings):
    """How often a run of ``n`` requests calls what stores, totals and
    checks its rows."""
    counts = Counter()

    def counted(owner, name, attr=None):
        real = getattr(owner, name)
        if isinstance(real, property):
            def get(self, _real=real.fget):
                counts[name] += 1
                return _real(self)
            monkeypatch.setattr(owner, name, property(get))
        else:
            def call(*a, _real=real, **kw):
                counts[name] += 1
                return _real(*a, **kw)
            monkeypatch.setattr(owner, name, call)

    counted(S.SegmentBuilder, "commit")
    counted(S.Segment, "nbytes")
    counted(S.Segment, "seal")
    counted(S.Segment, "add")
    counted(S.Segment, "take")
    counted(S, "_encode_blocks")
    counted(S, "held_bytes")
    counted(S.Piece, "cells")
    counted(S.Piece, "type_errors")
    counted(L, "_rows_in_extent")
    counted(L, "_piece_problems")
    counted(reference._WorkState, "finished")  # read to tell whether progress is an estimate
    r = _run(n, key, settings)
    monkeypatch.undo()
    assert r.complete
    r.close()
    return counts


#: Counts that are only looks, a few a request: how many depends on when each
#: reply comes and on how many requests go out beside another, which need not be
#: the same part of the two runs'. So many a request are linear whatever the small
#: run had. (Measured: two to five, and up to nine
#: where threads run without the interpreter lock; a look at every work for each
#: would be 160.)
LOOKS = {"finished": 10, "nbytes": 10}


@pytest.mark.parametrize("width", [1, None], ids=["one at a time", "as many as go"])
def test_the_work_of_a_run_grows_linearly_with_its_requests(key, monkeypatch, width):
    settings = RunSettings() if width is None else RunSettings(max_workers=width)
    small, large = _calls(SMALL, key, monkeypatch, settings), _calls(LARGE, key, monkeypatch, settings)
    assert set(small) >= {"commit", "add", "cells", "_rows_in_extent", "finished"}
    for name in small | large:
        most = max(4.5 * max(small[name], 1), LOOKS.get(name, 0) * LARGE)
        assert large[name] <= most, (name, small[name], large[name])
