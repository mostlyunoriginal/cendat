"""Eight threads that read one block through one small cache, as a program: a
build without the interpreter's lock may end the process where the engine is
wrong, so there it is run in a process of its own
(``test_block_cache.py``)."""

import random
import sys
import threading
import time

from cendat.engine import blocks as K
from cendat.engine import store as S
from cendat.engine.blockcache import BlockCache

THREADS, READS = 8, 400
WAIT = 120


def read_at_once(limit):
    """Every outcome of every read, as ``(right, wrong, exceptions)``."""
    n = 1200
    columns = []
    for j in range(12):
        form = [lambda i, j=j: f"v{(i + j) % 40:03d}", lambda i, j=j: str(i * j - 5), lambda i, j=j: f"{i}é{j}",
                lambda i, j=j: None if (i + j) % 3 else f"{i}."][j % 4]
        columns.append([form(i) for i in range(n)])
    parts, layout = K.encode_block(map(S.encode_column, columns), n)
    cache = BlockCache(limit)
    block = K.SealedBlock.written(K.MemorySource((b"".join(parts),)), 0, layout, cache=cache)
    start = threading.Barrier(THREADS)
    outcomes = [[] for _ in range(THREADS)]

    def read(t):
        rng = random.Random(t)
        start.wait(30)
        for k in range(READS):
            some = [rng.randrange(12) for _ in range(3)]
            a = rng.randrange(n - 50)
            want = [columns[j][a:a + 50] for j in some]
            try:
                if k % 20 == 19:
                    block.forget()
                if k % 3:
                    with block.reading(some) as got:
                        cells = [c.cells(a, a + 50) for c in got]
                else:
                    kept = [block.column(j) for j in some]
                    cells = [c.cells(a, a + 50) for c in kept]
                outcomes[t].append(cells == want)
            except BaseException as exc:  # noqa: BLE001 - every outcome is collected
                outcomes[t].append(exc)

    threads = [threading.Thread(target=read, args=(t,), daemon=True) for t in range(THREADS)]
    for thread in threads:
        thread.start()
    end = time.monotonic() + WAIT
    for thread in threads:
        thread.join(max(0.0, end - time.monotonic()))
    late = sum(thread.is_alive() for thread in threads)
    assert not late, f"{late} of {THREADS} readers had not ended after {WAIT} seconds"
    every = [x for one in outcomes for x in one]
    assert cache.held <= limit
    return every.count(True), every.count(False), [repr(x) for x in every if isinstance(x, BaseException)]


if __name__ == "__main__":
    print(read_at_once(int(sys.argv[1])))
