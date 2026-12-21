"""Compare ways of holding a large result in memory.

Usage (from the repository root)::

    uv run --locked python benchmarks/storage_layouts.py
    python benchmarks/storage_layouts.py --rows 200000 --layouts rows,adaptive

A synthetic table of ``--rows`` rows by 50 columns, shaped like an ACS reply
(a ``NAME``, a ``GEO_ID``, 15 estimates, 15 margins with sentinels, 10
annotation columns that are mostly null, 5 one-decimal percentages, and the
state, county and tract codes), is written once as JSON reply bodies of
``--reply-rows`` rows each, to a scratch file under
``~/.cache/cendat-scratch/engine/`` (removed at the end unless ``--keep``).

Each layout then runs in a fresh interpreter, which reads the replies in
turn, as a run receives them, and stores them:

* ``rows``: a tuple of strings per row (the baseline);
* ``columns``: one list per column of interned strings;
* ``bytes``: the reply bodies kept as bytes, with an index of row offsets,
  each row parsed when it is read;
* ``adaptive``: one segment per reply (how ``cendat.engine.store`` first held
  rows), each column encoded on its own as a dictionary, integers or packed
  text, and read through the real result-set reader;
* ``consolidated``: ``cendat.engine.store`` as a run uses it: each reply
  appended to an open segment, sealed (its columns encoded as above) at the
  store's row or size limit, the rows placed by an index of pieces, and read
  through the real result-set reader. With small replies (``--reply-rows
  20``) this is the shape of a result made of many requests.

Reported per layout: load time; peak resident memory while loading and
retained resident memory afterwards (both above the interpreter's resident
memory before loading, Linux and macOS); the mean and 99th-percentile time to
read 100 rows of every column at 1,000 random offsets; and the time to read
one estimate column, typed, over every row. The numbers are resident memory,
so they include allocator slack; they are what the operating system sees.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import random
import re
import resource
import shutil
import statistics
import struct
import subprocess
import sys
import time
from array import array
from pathlib import Path

SCRATCH = Path.home() / ".cache" / "cendat-scratch" / "engine"
LAYOUTS = ("rows", "columns", "bytes", "adaptive", "consolidated")
N_COLUMNS = 50
TYPED_COLUMN = 2  # the first estimate


# --------------------------------------------------------------------------
# The synthetic table
# --------------------------------------------------------------------------


def header() -> list:
    names = ["NAME", "GEO_ID"]
    names += [f"B{i:05d}_001E" for i in range(15)]
    names += [f"B{i:05d}_001M" for i in range(15)]
    names += [f"B{i:05d}_001EA" for i in range(5)] + [f"B{i:05d}_001MA" for i in range(5)]
    names += [f"S{i:04d}_C01_001E" for i in range(5)]
    names += ["state", "county", "tract"]
    assert len(names) == N_COLUMNS
    return names


def make_rows(start: int, count: int, seed: int) -> list:
    rng = random.Random(seed)
    rows = []
    for i in range(start, start + count):
        state = 1 + (i // 20_000) % 56
        county = 1 + 2 * ((i // 250) % 400)
        tract = 100 + (i % 250) * 37
        st, co, tr = f"{state:02d}", f"{county:03d}", f"{tract:06d}"
        row = [f"Census Tract {tract / 100:.2f}; County {county}; State {state}", f"1400000US{st}{co}{tr}"]
        for _ in range(15):
            row.append(None if rng.random() < 0.03 else str(int(rng.lognormvariate(7, 1.6))))
        for _ in range(15):
            r = rng.random()
            row.append("-555555555" if r < 0.02 else None if r < 0.04 else str(int(rng.lognormvariate(4, 1.2))))
        for _ in range(10):
            r = rng.random()
            row.append(None if r < 0.95 else "-" if r < 0.97 else "*****" if r < 0.99 else "(X)")
        for _ in range(5):
            r = rng.random()
            row.append("-888888888" if r < 0.01 else f"{rng.random() * 100:.1f}")
        row += [st, co, tr]
        rows.append(row)
    return rows


def write_data(path: Path, n_rows: int, reply_rows: int) -> None:
    head = header()
    with open(path, "wb") as f:
        for start in range(0, n_rows, reply_rows):
            count = min(reply_rows, n_rows - start)
            body = json.dumps([head] + make_rows(start, count, seed=start), separators=(",", ":")).encode()
            f.write(struct.pack("<Q", len(body)))
            f.write(body)


def replies(path: Path):
    with open(path, "rb") as f:
        while True:
            size = f.read(8)
            if not size:
                return
            (n,) = struct.unpack("<Q", size)
            yield f.read(n)


# --------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------


def rss() -> int:
    """Current resident bytes."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        return peak_rss()


def peak_rss() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


# --------------------------------------------------------------------------
# Layouts
# --------------------------------------------------------------------------


class RowsLayout:
    def __init__(self) -> None:
        self.rows: list = []

    def add(self, body: bytes) -> None:
        data = json.loads(body)
        self.rows.extend(map(tuple, data[1:]))

    def finish(self) -> None:
        pass

    def page(self, start: int, stop: int) -> list:
        return self.rows[start:stop]

    def typed(self, j: int) -> list:
        return [None if r[j] is None else int(r[j]) for r in self.rows]

    @property
    def n_rows(self) -> int:
        return len(self.rows)


def _intern(value):
    return None if value is None else sys.intern(value)


class ColumnsLayout:
    def __init__(self) -> None:
        self.cols = [[] for _ in range(N_COLUMNS)]

    def add(self, body: bytes) -> None:
        data = json.loads(body)
        for j, values in enumerate(zip(*data[1:])):
            self.cols[j].extend(map(_intern, values))

    def finish(self) -> None:
        pass

    def page(self, start: int, stop: int) -> list:
        return list(zip(*(c[start:stop] for c in self.cols)))

    def typed(self, j: int) -> list:
        return [None if c is None else int(c) for c in self.cols[j]]

    @property
    def n_rows(self) -> int:
        return len(self.cols[0])


_ROW_BREAK = re.compile(rb"\],\[")


class BytesLayout:
    """Reply bodies as bytes; each row found by offsets and parsed on read.
    (Finding row breaks by a byte pattern is only safe for this synthetic
    data, whose text never contains ``],[``.)"""

    def __init__(self) -> None:
        self.bodies: list = []
        self.which = array("I")
        self.starts = array("Q")
        self.ends = array("Q")

    def add(self, body: bytes) -> None:
        k = len(self.bodies)
        self.bodies.append(body)
        first = body.index(b"],[") + 3  # skip the header row
        starts = [first] + [m.end() for m in _ROW_BREAK.finditer(body, first)]
        ends = [s - 3 for s in starts[1:]] + [len(body) - 2]
        self.which.extend([k] * len(starts))
        self.starts.extend(starts)
        self.ends.extend(ends)

    def finish(self) -> None:
        pass

    def row(self, i: int) -> tuple:
        body = self.bodies[self.which[i]]
        return tuple(json.loads(b"[" + body[self.starts[i]:self.ends[i]] + b"]"))

    def page(self, start: int, stop: int) -> list:
        return [self.row(i) for i in range(start, min(stop, self.n_rows))]

    def typed(self, j: int) -> list:
        out = []
        for i in range(self.n_rows):
            v = self.row(i)[j]
            out.append(None if v is None else int(v))
        return out

    @property
    def n_rows(self) -> int:
        return len(self.starts)


class AdaptiveLayout:
    def __init__(self) -> None:
        from cendat.contracts import Column, Group, LevelRef, ProductRef, Target

        from cendat.engine.store import Segment, StoredSet

        self._Segment = Segment
        self._StoredSet = StoredSet
        names = header()
        roles = {"NAME": "name", "GEO_ID": "geoid", "state": "geography", "county": "geography", "tract": "geography"}
        self.columns = tuple(
            Column(
                index=i,
                name=n,
                role=roles.get(n, "measure"),
                declared_type="int" if n.endswith(("E", "M")) and roles.get(n) is None and not n.startswith("S") else None,
                effective_type="int" if n.endswith(("E", "M")) and roles.get(n) is None and not n.startswith("S") else "string",
            )
            for i, n in enumerate(names)
        )
        self.target = Target(
            product=ProductRef(dataset="acs/acs5", vintage=2023),
            level=LevelRef(name="tract", sumlev="140", requires=("state", "county")),
            measures=Group(name="B01001"),
        )
        self.segments: list = []
        self.positions = list(range(N_COLUMNS))
        self.set = None

    def add(self, body: bytes) -> None:
        data = json.loads(body)
        k = len(self.segments)
        self.segments.append(self._Segment.from_rows(data[1:], self.positions, partition="p000001", work=f"w{k + 1:06d}"))

    def finish(self) -> None:
        self.set = self._StoredSet(target=self.target, columns=self.columns, segments=self.segments)

    def page(self, start: int, stop: int) -> list:
        return list(self.set.page(start, stop).rows)

    def typed(self, j: int) -> list:
        return list(self.set.column(j, typed=True))

    @property
    def n_rows(self) -> int:
        return self.set.n_rows

    def bytes_held(self) -> int:
        return sum(s.nbytes for s in self.segments)


class ConsolidatedLayout(AdaptiveLayout):
    def __init__(self) -> None:
        super().__init__()
        from cendat.engine.store import SegmentBuilder

        self.builder = SegmentBuilder(N_COLUMNS)

    def add(self, body: bytes) -> None:
        data = json.loads(body)
        k = len(self.segments)
        self.segments.append(self.builder.append(data[1:], self.positions, partition=f"p{k + 1:06d}", work=f"w{k + 1:06d}"))

    def finish(self) -> None:
        self.builder.seal()
        super().finish()

    def bytes_held(self) -> int:
        return self.builder.nbytes


LAYOUT_CLASSES = {"rows": RowsLayout, "columns": ColumnsLayout, "bytes": BytesLayout, "adaptive": AdaptiveLayout,
                  "consolidated": ConsolidatedLayout}


def measure(layout_name: str, data: Path, seed: int) -> dict:
    layout = LAYOUT_CLASSES[layout_name]()
    gc.collect()
    base = rss()
    t0 = time.perf_counter()
    for body in replies(data):
        layout.add(body)
    layout.finish()
    load = time.perf_counter() - t0
    peak = peak_rss() - base
    gc.collect()
    retained = rss() - base
    n = layout.n_rows
    rng = random.Random(seed)
    offsets = [rng.randrange(0, max(1, n - 100)) for _ in range(1000)]
    times = []
    for off in offsets:
        t = time.perf_counter()
        page = layout.page(off, off + 100)
        times.append(time.perf_counter() - t)
        assert len(page) == 100 and len(page[0]) == N_COLUMNS
    t = time.perf_counter()
    typed = layout.typed(TYPED_COLUMN)
    typed_seconds = time.perf_counter() - t
    assert len(typed) == n
    times.sort()
    out = {
        "layout": layout_name,
        "rows": n,
        "load_s": load,
        "peak_mb": peak / 2**20,
        "retained_mb": retained / 2**20,
        "page_mean_ms": statistics.fmean(times) * 1000,
        "page_p99_ms": times[int(len(times) * 0.99) - 1] * 1000,
        "typed_column_s": typed_seconds,
    }
    if hasattr(layout, "bytes_held"):
        out["held_mb"] = layout.bytes_held() / 2**20
    return out


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--reply-rows", type=int, default=10_000)
    parser.add_argument("--layouts", default=",".join(LAYOUTS))
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--keep", action="store_true", help="keep the scratch data file")
    parser.add_argument("--json", action="store_true", help="print the results as JSON too")
    parser.add_argument("--worker", help=argparse.SUPPRESS)
    parser.add_argument("--data", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker:
        print(json.dumps(measure(args.worker, Path(args.data), args.seed)))
        return 0

    layouts = [x for x in args.layouts.split(",") if x]
    for name in layouts:
        if name not in LAYOUT_CLASSES:
            parser.error(f"unknown layout {name!r}; choose from {', '.join(LAYOUTS)}")
    SCRATCH.mkdir(parents=True, exist_ok=True)
    data = SCRATCH / f"storage-layouts-{args.rows}x{N_COLUMNS}-{args.reply_rows}.bin"
    if not data.exists():
        print(f"writing {args.rows:,} rows x {N_COLUMNS} columns to {data} ...", flush=True)
        write_data(data, args.rows, args.reply_rows)
    print(f"data: {data.stat().st_size / 2**20:,.0f} MB of JSON in replies of {args.reply_rows:,} rows", flush=True)
    results = []
    try:
        for name in layouts:
            print(f"measuring {name} ...", flush=True)
            proc = subprocess.run(
                [sys.executable, __file__, "--worker", name, "--data", str(data), "--seed", str(args.seed)],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                print(proc.stderr, file=sys.stderr)
                return proc.returncode
            results.append(json.loads(proc.stdout.strip().splitlines()[-1]))
    finally:
        if not args.keep:
            data.unlink(missing_ok=True)
            if SCRATCH.exists() and not any(SCRATCH.iterdir()):
                shutil.rmtree(SCRATCH, ignore_errors=True)

    cols = ("layout", "load s", "peak MB", "retained MB", "page mean ms", "page p99 ms", "typed column s")
    print()
    print("| " + " | ".join(cols) + " |")
    print("|" + "|".join("---" for _ in cols) + "|")
    for r in results:
        print(
            f"| {r['layout']} | {r['load_s']:.1f} | {r['peak_mb']:,.0f} | {r['retained_mb']:,.0f} | "
            f"{r['page_mean_ms']:.2f} | {r['page_p99_ms']:.2f} | {r['typed_column_s']:.2f} |"
        )
    print(f"\n{results[0]['rows']:,} rows x {N_COLUMNS} columns; pages of 100 rows of every column at 1,000 random offsets.")
    for r in results:
        if "held_mb" in r:
            print(f"{r['layout']}: buffers held by the store, by its own count: {r['held_mb']:,.0f} MB")
    if args.json:
        print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
