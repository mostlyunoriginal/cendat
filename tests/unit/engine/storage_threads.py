"""Eight threads that write to one storage, cut back, keep, and read each
other's rows, as a program (``test_storage_folder.py`` runs it)."""

import random
import sys
import threading
from pathlib import Path

THREADS, REPLIES = 8, 40


def cells_of(k, n=60):
    return [[str(k * 1_000_000 + i) for i in range(n)], [f"place {k} {i} é" for i in range(n)], [f"v{(i + k) % 5}" for i in range(n)]]


def main(root, limit):
    from cendat.engine import store as S
    from cendat.engine.blockcache import BlockCache
    from cendat.engine.storage import RowStorage

    storage = RowStorage(root, cache=BlockCache(limit))
    storage.acquire()
    kept, wrong, start = [], [], threading.Barrier(THREADS)

    def work(t):
        rng = random.Random(t)
        start.wait(60)
        try:
            for r in range(REPLIES):
                with storage.lend() as loan:
                    mine = []
                    for b in range(rng.randrange(1, 4)):
                        k = t * 10_000 + r * 10 + b
                        mine.append((k, loan.write([S.encode_column(c) for c in cells_of(k)], 60)))
                    end = rng.randrange(4)
                    if end:
                        assert loan.commit()
                        kept.extend(mine)
                    elif rng.random() < 0.5:
                        loan.cancel()
                for _ in range(6):
                    if kept:
                        k, block = kept[rng.randrange(len(kept))]
                        with block.reading([0, 1, 2]) as columns:
                            if [c.cells(0, 60) for c in columns] != cells_of(k):
                                wrong.append(f"block {k}")
        except BaseException as exc:  # noqa: BLE001 - every outcome is collected
            wrong.append(repr(exc))

    threads = [threading.Thread(target=work, args=(t,), daemon=True) for t in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(200)
    assert not any(t.is_alive() for t in threads), "threads are left"
    for k, block in kept:
        with block.reading([0, 1, 2]) as columns:
            if [c.cells(0, 60) for c in columns] != cells_of(k):
                wrong.append(f"block {k}, at the end")
    if storage.open_files > THREADS or storage.bytes_above or storage.bytes_kept != sum(b.layout.length for _, b in kept):
        wrong.append(f"files {storage.open_files}, above {storage.bytes_above}")
    storage.release()
    if not storage.closed:
        wrong.append("not closed")
    print("right" if not wrong else wrong[:5])


if __name__ == "__main__":
    main(Path(sys.argv[1]), int(sys.argv[2]))
