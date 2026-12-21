"""What a result costs, by the shape of its replies: run, publication, save
and reload of the reference engine over a scripted API.

Usage (from the repository root)::

    uv run --locked python benchmarks/result_shapes.py
    python benchmarks/result_shapes.py --shapes many --requests 5000,50000
    python benchmarks/result_shapes.py --shapes few,wide --json

Three shapes, each in a fresh interpreter:

* ``many``: ``--requests`` requests (default 5,000) of 20 rows by 53 columns
  (48 integer measures, ``NAME``, ``GEO_ID`` and three geography codes),
  tracts of one county per request;
* ``few``: 20 requests of ``--few-rows`` rows (default 50,000) by the same
  53 columns;
* ``wide``: a wide partial result: ``--wide-states`` states (default 20) of
  100 counties, 80 measures (so each request is two chunks of columns, then
  joined), one state's second chunk failing for good; then a retry, without
  the fault, of the partial result.

Reported per shape: the time and the peak resident memory of each phase
(run, of which publication: the result assembled, its rows checked against
its ledger and published; save; reload; for ``wide`` the retry and its
save), the bytes the result retains by its own count before and after the
reload, the files' sizes (manifest, ledger, data, geometry), and the mean
and 99th-percentile time to read 100 rows of every column at 1,000 random
offsets of the reloaded result. Peak memory is the operating system's
high-water mark for the phase (reset before it on Linux; elsewhere the
process's peak so far), above the interpreter's resident memory before the
run. Scratch archives go under ``~/.cache/cendat-scratch/engine/`` and are
removed.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import resource
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

SCRATCH = Path.home() / ".cache" / "cendat-scratch" / "engine"
SHAPES = ("many", "few", "wide")
ROWS_PER_REQUEST = 20
MEASURES = 48
MAX_CODES = 9_999  # county codes in one clause: a clause holds at most 10,000 codes, the state included


# --------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------


def rss() -> int:
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        return high_water()


def high_water() -> int:
    """The resident high-water mark since the last :func:`reset`."""
    try:
        with open("/proc/self/status") as f:
            return int(re.search(r"VmHWM:\s+(\d+)", f.read()).group(1)) * 1024
    except (OSError, AttributeError):
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak if sys.platform == "darwin" else peak * 1024


def reset() -> None:
    try:
        with open("/proc/self/clear_refs", "w") as f:
            f.write("5")
    except OSError:
        pass


class Phases:
    """Time and peak memory of each phase, above a base."""

    def __init__(self) -> None:
        self.base = rss()
        self.out: dict = {}

    def run(self, name: str, fn):
        reset()
        t0 = time.perf_counter()
        value = fn()
        self.out[name] = {"s": time.perf_counter() - t0, "peak_mib": (high_water() - self.base) / 2**20}
        return value


# --------------------------------------------------------------------------
# Cases
# --------------------------------------------------------------------------


def many_case(requests: int, rows: int):
    """Tracts of ``requests`` counties of one state, ``rows`` each: one
    request per county. As ``cendat.testing.large_case`` builds it, but with
    the counties in clauses of at most 10,000 codes (a query's limit)."""
    from cendat.contracts import Clause, Options, ProductRef, Query, Target, Variables
    from cendat.engine.checks import IdentifierLayout
    from cendat.testing import TRACT, Case, SyntheticUniverse, set_columns

    measures = tuple(f"B{k:05d}_001E" for k in range(MEASURES))
    target = Target(product=ProductRef(dataset="acs/acs5", vintage=2023), level=TRACT, measures=Variables(names=measures))
    universe = SyntheticUniverse(
        ("state", "county", "tract"),
        (1, requests, rows),
        measures,
        value=lambda i, m: None if (i + len(m)) % 97 == 0 else str((i * 31 + 2023 + len(m) * 7) % 250_000),
        geoid_prefix="1400000US",
        top=("06",),
    )
    codes = [universe.code(1, k) for k in range(requests)]
    scope = tuple(Clause(where={"state": "06", "county": codes[i:i + MAX_CODES]}) for i in range(0, len(codes), MAX_CODES))
    query = Query(targets=(target,), scope=scope, options=Options(names=True, geoids=True))
    return Case(query, columns=(set_columns(TRACT, measures, names=True, geoids=True),), levels=(("county",),),
                universes=(universe,), layouts=(IdentifierLayout("1400000US", ("state", "county", "tract")),),
                name=f"many{requests}x{rows}")


def wide_cases(states: int, fault: bool):
    from cendat.testing import Fatal, wide_case

    counties = [f"{c:03d}" for c in range(1, 101)]
    case = wide_case(80, {f"{s:02d}": counties for s in range(1, states + 1)}, name="wide")
    if fault:
        case.on("data", Fatal(), where={"state": "01"}, chunk=2)
    return case


# --------------------------------------------------------------------------
# One shape
# --------------------------------------------------------------------------


def _sizes(folder: Path) -> dict:
    out = {"manifest": 0, "ledger": 0, "data": 0, "geometry": 0}
    for p in folder.rglob("*"):
        if p.is_file():
            key = "manifest" if p.name == "manifest.json" else "ledger" if p.name == "ledger.jsonl" else p.parent.name
            out["data" if key == "sets" else key] += p.stat().st_size
    return out


def _pages(result, seed: int) -> dict:
    view = result.view()
    n = view.n_rows
    rng = random.Random(seed)
    times = []
    for _ in range(1000):
        off = rng.randrange(0, max(1, n - 100))
        t = time.perf_counter()
        page = view.page(off, off + 100)
        times.append(time.perf_counter() - t)
        assert len(page) == min(100, n)
    times.sort()
    return {"page_mean_ms": statistics.fmean(times) * 1000, "page_p99_ms": times[int(len(times) * 0.99) - 1] * 1000}


def _publication_timer():
    """Time spent assembling, checking and publishing results."""
    from cendat.testing import engine as reference

    spent = [0.0]
    assemble = reference._Execution.assemble

    def timed(self, *a, **kw):
        t0 = time.perf_counter()
        try:
            return assemble(self, *a, **kw)
        finally:
            spent[0] += time.perf_counter() - t0

    reference._Execution.assemble = timed
    return spent


def measure(shape: str, args: argparse.Namespace, size: int) -> dict:
    from cendat.engine import Credential, load_result
    from cendat.engine.archive import save_result
    from cendat.testing import TEST_KEY, ReferenceEngine, Scenario

    published = _publication_timer()
    folder = SCRATCH / f"result-shapes-{shape}-{size}-{os.getpid()}"
    shutil.rmtree(folder, ignore_errors=True)
    if shape == "many":
        case = many_case(size, ROWS_PER_REQUEST)
    elif shape == "few":
        case = many_case(20, size)
    else:
        case = wide_cases(size, fault=True)
    phases = Phases()
    out: dict = {"shape": shape, "size": size}
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        result = phases.run("run", lambda: engine.start(case.query).result(timeout=3600))
        phases.out["run"]["publication_s"] = published[0]
        out.update(rows=sum(s.n_rows for s in result.sets), requests=sum(1 for w in result.coverage.work if w.work.kind == "data"),
                   complete=result.complete, retained_mib=result.retained_bytes / 2**20,
                   segments=len({id(p.segment) for s in result.sets for p in s.pieces}))
        if shape == "wide":
            retry_engine = ReferenceEngine(Scenario(wide_cases(size, fault=False)), Credential(TEST_KEY))
            try:
                child = phases.run("retry", lambda: retry_engine.retry(result).result(timeout=3600))
                out.update(retry_complete=child.complete, retry_rows=sum(s.n_rows for s in child.sets),
                           retry_retained_mib=child.retained_bytes / 2**20,
                           shared_segments=len({id(p.segment) for p in child.sets[0].pieces} & {id(p.segment) for p in result.sets[0].pieces}))
                phases.run("retry_save", lambda: save_result(child, folder.with_name(folder.name + "-retry")))
                out["retry_files"] = _sizes(folder.with_name(folder.name + "-retry"))
                child.close()
            finally:
                retry_engine.close()
                shutil.rmtree(folder.with_name(folder.name + "-retry"), ignore_errors=True)
        out["estimate_bytes"] = result.estimate_archive_bytes()
        phases.run("save", lambda: save_result(result, folder))
        result.close()
    finally:
        engine.close()
    try:
        out["files"] = _sizes(folder)
        loaded = phases.run("reload", lambda: load_result(folder))
        try:
            out["reload_retained_mib"] = loaded.retained_bytes / 2**20
            out.update(_pages(loaded, args.seed))
        finally:
            loaded.close()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    out["phases"] = phases.out
    return out


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------


def _row(r: dict) -> str:
    p = r["phases"]
    files = r["files"]
    cells = [
        f"{r['shape']} {r['size']:,}", f"{r['requests']:,}", f"{r['rows']:,}",
        f"{p['run']['s']:.1f} / {p['run']['peak_mib']:,.0f}", f"{p['run']['publication_s']:.1f}",
        f"{p['save']['s']:.1f} / {p['save']['peak_mib']:,.0f}", f"{p['reload']['s']:.1f} / {p['reload']['peak_mib']:,.0f}",
        f"{r['retained_mib']:,.1f} / {r['reload_retained_mib']:,.1f}",
        f"{files['manifest'] / 1024:,.1f}", f"{files['ledger'] / 2**20:,.2f}", f"{files['data'] / 2**20:,.1f}",
        f"{r['page_mean_ms']:.2f} / {r['page_p99_ms']:.2f}",
    ]
    return "| " + " | ".join(cells) + " |"


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--shapes", default=",".join(SHAPES))
    parser.add_argument("--requests", default="5000", help="numbers of requests of the many shape, comma-separated")
    parser.add_argument("--few-rows", type=int, default=50_000)
    parser.add_argument("--wide-states", type=int, default=20)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--json", action="store_true", help="print the results as JSON too")
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker:
        print(json.dumps(measure(args.worker[0], args, int(args.worker[1]))))
        return 0

    runs = []
    for shape in [s for s in args.shapes.split(",") if s]:
        if shape not in SHAPES:
            parser.error(f"unknown shape {shape!r}; choose from {', '.join(SHAPES)}")
        sizes = [int(x) for x in args.requests.split(",")] if shape == "many" else [args.few_rows] if shape == "few" else [args.wide_states]
        runs += [(shape, n) for n in sizes]
    SCRATCH.mkdir(parents=True, exist_ok=True)
    results = []
    try:
        for shape, n in runs:
            print(f"measuring {shape} {n:,} ...", flush=True)
            proc = subprocess.run([sys.executable, __file__, "--worker", shape, str(n), "--seed", str(args.seed)],
                                  capture_output=True, text=True)
            if proc.returncode != 0:
                print(proc.stderr[-4000:], file=sys.stderr)
                print(f"{shape} {n:,}: the worker ended with {proc.returncode}", file=sys.stderr)
                continue
            results.append(json.loads(proc.stdout.strip().splitlines()[-1]))
    finally:
        if SCRATCH.exists() and not any(SCRATCH.iterdir()):
            shutil.rmtree(SCRATCH, ignore_errors=True)
    cols = ("shape", "requests", "rows", "run s / peak MiB", "of which publication s", "save s / peak MiB",
            "reload s / peak MiB", "retained MiB / after reload", "manifest KiB", "ledger MiB", "data MiB",
            "100-row page ms mean / p99")
    print()
    print("| " + " | ".join(cols) + " |")
    print("|" + "|".join("---" for _ in cols) + "|")
    for r in results:
        print(_row(r))
    for r in results:
        if r["shape"] == "wide":
            p = r["phases"]
            print(f"\nwide: complete={r['complete']}; retry {p['retry']['s']:.1f} s / {p['retry']['peak_mib']:,.0f} MiB, "
                  f"complete={r['retry_complete']}, {r['retry_rows']:,} rows, {r['shared_segments']} segment(s) shared with "
                  f"its parent; retry saved in {p['retry_save']['s']:.1f} s, files {r['retry_files']}")
    if args.json:
        print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
