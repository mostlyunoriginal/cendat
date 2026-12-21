"""What a table reply costs while it is decoded, checked and staged does not
grow with the table.

A tract table (a name, two numbers as text, three codes) of about 8 MiB,
then one twice the size, goes through the engine's own path (its decoder,
its checks, its private storage), traced by ``tracemalloc`` from just
before the run starts until the moment the staged rows are committed. At
that moment the run holds the body (made before tracing began, so not
counted), the staged rows (what the store holds for the reply, as
allocated) and, for a product whose rows are one per place, eight bytes a
place (the check that no place comes twice). The peak, less those, is the
working memory of decoding, checking and staging: it stays under a fixed
number of megabytes, the same for both tables. Not a ratio.

What follows the commit (sealing the rows into their encoded columns,
which reads a column whole) is the store's, measured on its own."""

import sys
import tracemalloc

from cendat.engine import store as S

from .big_tables import run

#: The working memory decoding, checking and staging may take, whatever
#: the size of the table.
WORKING = 3 * 1024 * 1024
MiB = 1024 * 1024


def _until_commit(monkeypatch, size):
    seen = {}
    commit = S.SegmentBuilder.commit

    def measured(self, staged, **kw):
        if tracemalloc.is_tracing():
            current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()  # what follows (sealing) is not measured here
            columns = staged.segment.columns
            seen.update(peak=peak, current=current, rows=staged.n_rows,
                        staged=sum(sys.getsizeof(c.blob) + sys.getsizeof(c.ends) for c in columns))
        return commit(self, staged, **kw)

    monkeypatch.setattr(S.SegmentBuilder, "commit", measured)
    out = run("tract", size)
    monkeypatch.undo()
    assert out["state"] == "COMPLETED" and out["result_rows"] == out["rows"] == seen["rows"]
    return seen


def test_decoding_checking_and_staging_a_table_take_memory_that_does_not_grow_with_it(monkeypatch):
    small = _until_commit(monkeypatch, 8 * MiB)
    large = _until_commit(monkeypatch, 16 * MiB)
    assert 1.9 < large["rows"] / small["rows"] < 2.1
    working = {}
    for name, m in (("8 MiB", small), ("16 MiB", large)):
        held = m["staged"] + 8 * m["rows"]
        working[name] = m["peak"] - held
        assert working[name] < WORKING, (name, working[name] / MiB)
        # What the run holds at the commit beyond the staged rows and the
        # places does not grow either.
        assert m["current"] - held < MiB, (name, (m["current"] - held) / MiB)
    assert abs(working["16 MiB"] - working["8 MiB"]) < MiB, {k: v / MiB for k, v in working.items()}
