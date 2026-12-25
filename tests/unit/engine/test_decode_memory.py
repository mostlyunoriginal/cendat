"""What a table reply costs while it is decoded, checked, staged and sealed
does not grow with the table.

A tract table (a name, two numbers as text, three codes) of about 8 MiB,
then one twice the size, goes through the engine's own path (its decoder,
its checks, its private storage, the sealing of its rows), traced by
``tracemalloc`` from just before the run starts until its result is
published. The body was made before tracing began, so it is not counted.

At the commit of the staged rows the run holds the staged rows (as the
store counts them) and, for a product whose rows are one per place, eight
bytes a place (the check that no place comes twice); the peak until then,
less those, is the working memory of decoding, checking, staging and
sealing each full segment as the next starts. After it, until publication,
the peak less what the published result holds is what the store takes
beyond its result. Both stay under a fixed number of megabytes, the same
for both tables. Not a ratio.

The ledger's own check of the published rows against its record
(``rows_problems``, which holds every place of a leaf as it reads them) is
not the store's: its peak is left out."""

import gc
import struct
import sys
import time
import tracemalloc

from cendat.engine import Credential
from cendat.engine import ledger as L
from cendat.engine import store as S
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario

from .big_tables import BodyTransport, header_of, shape


def _in_objects(nbytes):
    """``nbytes`` of memory that is mostly small texts, as this Python holds
    them: just that where an object begins with two words, as it does unless
    the interpreter was built to run without its lock. Where that beginning is
    longer, more, as much as a small text is larger."""
    text = sys.getsizeof("ab")
    longer = sys.getsizeof(object()) - 2 * struct.calcsize("P")
    return nbytes * text // (text - longer)


#: The working memory decoding, checking, staging and sealing may take
#: until the commit, whatever the size of the table.
WORKING = _in_objects(3 * 1024 * 1024)
#: What the run may hold at the commit beyond the staged rows and the places.
LEFT = _in_objects(1024 * 1024)
#: What storing may take beyond the published result, from the start to
#: publication, whatever the size of the table.
BEYOND = 6 * 1024 * 1024
MiB = 1024 * 1024


def _measure(monkeypatch, size):
    case, write = shape("tract")
    transport = BodyTransport()
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), transport=transport)
    seen = {"peaks": []}
    commit, rows_problems = S.SegmentBuilder.commit, L.rows_problems

    def at_commit(self, staged, **kw):
        if tracemalloc.is_tracing() and "rows" not in seen:
            current, peak = tracemalloc.get_traced_memory()
            seen.update(peak=peak, current=current, rows=staged.n_rows, staged=staged.nbytes)
        return commit(self, staged, **kw)

    def unmeasured(result):
        seen["peaks"].append(tracemalloc.get_traced_memory()[1])
        out = rows_problems(result)
        tracemalloc.reset_peak()
        return out

    monkeypatch.setattr(S.SegmentBuilder, "commit", at_commit)
    monkeypatch.setattr(L, "rows_problems", unmeasured)
    try:
        plan = engine.plan(case.query)
        (request,) = [w.request for w in plan.work if w.kind == "data"]
        transport.body, n = write(header_of(request), size)
        gc.collect()
        tracemalloc.start()
        base = tracemalloc.get_traced_memory()[0]
        started = time.perf_counter()
        result = engine.start(plan).result(timeout=600)
        seen["seconds"] = time.perf_counter() - started
        seen["peaks"].append(tracemalloc.get_traced_memory()[1])
        tracemalloc.stop()
        assert result.complete and result[0].n_rows == n == seen["rows"]
        seen.update(base=base, held=result.retained_bytes, top=max(seen["peaks"]))
        result.close()
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        monkeypatch.undo()
        engine.close()
    return seen


def test_decoding_checking_staging_and_sealing_a_table_take_memory_that_does_not_grow_with_it(monkeypatch):
    small = _measure(monkeypatch, 8 * MiB)
    large = _measure(monkeypatch, 16 * MiB)
    assert 1.9 < large["rows"] / small["rows"] < 2.1 and 1.8 < large["held"] / small["held"] < 2.2
    working, beyond = {}, {}
    for name, m in (("8 MiB", small), ("16 MiB", large)):
        held = m["staged"] + 8 * m["rows"]
        working[name] = m["peak"] - m["base"] - held
        assert working[name] < WORKING, (name, working[name] / MiB)
        # What the run holds at the commit beyond the staged rows and the
        # places does not grow either.
        assert m["current"] - m["base"] - held < LEFT, (name, (m["current"] - m["base"] - held) / MiB)
        # From the start to publication, beyond what the result holds at
        # the end (and the places the checks keep until the reply is settled).
        beyond[name] = m["top"] - m["base"] - m["held"] - 8 * m["rows"]
        assert beyond[name] < BEYOND, (name, beyond[name] / MiB)
    assert abs(working["16 MiB"] - working["8 MiB"]) < MiB, {k: v / MiB for k, v in working.items()}
    assert abs(beyond["16 MiB"] - beyond["8 MiB"]) < MiB, {k: v / MiB for k, v in beyond.items()}
