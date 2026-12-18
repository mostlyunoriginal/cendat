"""Benchmark harness for cendat: measure whatever ``cendat`` is importable.

Usage (from the repository root)::

    uv run --locked python benchmarks/run.py --label worktree \\
        --out benchmarks/results/worktree.json
    python benchmarks/run.py --label NAME [--scenario NAME ...] [--repeats N]
        [--sizes 10k,100k,500k] [--live] --out FILE.json
    python benchmarks/run.py --list
    python benchmarks/compare.py before.json after.json

The harness runs against the ``cendat`` that the interpreter running it imports:
this repository's working tree under ``uv run``, a published release in another
virtual environment (``/path/to/venv/bin/python benchmarks/run.py ...``), or the
future 1.0 engine. The results file records which one (version and file location),
so a comparison always says what was compared.

Offline scenarios (default: all of them)
----------------------------------------
No request reaches the network. HTTP is intercepted at
``requests.adapters.HTTPAdapter.send``, below the package, and answered from
recorded metadata (``tests/unit/fixtures/recorded/``: catalog, geography.json,
groups.json, variables.json, TIGERweb service listings) and generated,
deterministic discovery and data responses. Sockets are blocked during the run.
A request the fake cannot answer raises ``UnexpectedRequest`` and fails the case.

* ``metadata_workflow``: list/set products, groups, variables for one product.
  Headline: fetches per metadata endpoint.
* ``plan_discovery``: ``get_data(preview_only=True)`` for one 60-county state
  (block groups; block groups with geometry; sumlev 070, which discovers two
  levels). Headline: discovery requests, peak threads, time.
* ``execute_many``: ``get_data`` of 2,000 data calls served instantly. Headline:
  time per call, peak threads, peak memory.
* ``convert_destring``: ``to_polars`` / ``to_pandas`` (``concat=True``) with and
  without ``destring`` on generated rows x 12 variables at each ``--sizes``.
* ``tabulate``: unweighted, weighted, stratified and ``where``-filtered
  tabulations of 500,000 PUMS-shaped records on the Polars and pandas backends.

Each scenario's docstring in ``benchmarks/harness/scenarios.py`` says what its
headline number means; ``benchmarks/harness/measure.py`` defines every metric
(wall time best/median, tracemalloc peak, max RSS, requests by kind, peak threads).

Live scenarios (``--live``, opt-in)
-----------------------------------
``live_tracts`` (tracts in five states, ACS5 2023), ``live_pums`` (ACS1 PUMS 2022,
Delaware, four variables) and ``live_geometry`` (Delaware counties with geometry).
They need a real key in the ``CENSUS_API_KEY`` environment variable and refuse to
run without one (unset, empty, or a ``REPLACE...`` placeholder). The harness never
reads ``.env``; export the variable yourself. The key is scrubbed from everything
the harness prints or writes. ``--live`` alone runs the live scenarios only;
``--scenario`` can mix live and offline ones.

Repeats
-------
Each case runs in its own worker process: optional warm-up, ``N`` timed runs,
then one run under ``tracemalloc``. Without ``--repeats`` each case uses its own
default: 5 for metadata_workflow and plan_discovery, 3 for execute_many and for
conversions of up to 100k rows, 1 for 500k-row conversions, tabulate and live.
With these defaults a full offline run of 0.8.x takes about 19 minutes (16-core
x86-64, WSL2), almost all of it in the 500k-row destring and tabulate cases and
their tracemalloc runs; ``--sizes 10k,100k`` or ``--scenario`` shortens it.
Run-to-run noise on the sub-second cases is up to about 20%: use ``--repeats 5``
or more before claiming a speed-up on them.

A scenario that raises, prints a "❌" error, or makes an unexpected request is
recorded with ``"status": "error"`` and the run continues.

Results (``benchmarks/results/`` is git-ignored) hold the label, date, Python
version, platform, the cendat version and file location, the versions of
requests, polars, pandas and geopandas, the options, and one entry per case.
"""

import argparse
import datetime as dt
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness import live, scenarios  # noqa: E402

ALL_SCENARIOS = {**scenarios.SCENARIOS, **live.LIVE_SCENARIOS}
WORKER_TIMEOUT_S = 3600


def parse_sizes(text: str):
    sizes = []
    for part in text.split(","):
        part = part.strip().lower()
        if part:
            sizes.append(int(float(part[:-1]) * 1000) if part.endswith("k") else int(part))
    return tuple(sizes)


def package_info(name: str):
    """Version of an installed distribution, or ``None``."""
    from importlib import metadata

    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def cendat_info():
    """What ``import cendat`` resolves to in this interpreter."""
    from importlib import metadata

    import cendat

    info = {
        "version": getattr(cendat, "__version__", None) or package_info("cendat"),
        "file": str(Path(cendat.__file__).resolve()),
        "distribution_version": package_info("cendat"),
        "editable_install": None,
    }
    try:
        direct = metadata.distribution("cendat").read_text("direct_url.json")
        if direct:
            info["editable_install"] = bool(
                json.loads(direct).get("dir_info", {}).get("editable", False)
            )
            info["direct_url"] = json.loads(direct).get("url")
        else:
            info["editable_install"] = False
    except metadata.PackageNotFoundError:
        pass
    return info


def environment(label, args):
    return {
        "label": label,
        "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "cendat": cendat_info(),
        "packages": {
            name: package_info(name) for name in ("requests", "polars", "pandas", "geopandas")
        },
        "options": {
            "scenarios": args.scenario,
            "repeats": args.repeats,
            "sizes": list(args.sizes),
            "live": args.live,
        },
    }


def build_cases(names, sizes):
    cases = []
    for name in names:
        cases.extend(ALL_SCENARIOS[name](sizes=sizes))
    return cases


# --- Worker: one case per process ---------------------------------------------------


def worker(args):
    """Measure one case and write its result JSON to ``args.result``."""
    from harness.measure import measure_case

    case = next(
        c for c in build_cases([args.worker[0]], args.sizes) if c.name == args.worker[1]
    )
    repeats = args.repeats or case.default_repeats
    transport = case.transport() if case.transport else None
    result = measure_case(case, transport=transport, repeats=repeats, warmup=case.warmup)
    result = live.scrub(result)
    Path(args.result).write_text(json.dumps(result, indent=1), encoding="utf-8")


def run_case(case, args):
    with tempfile.TemporaryDirectory() as tmp:
        result_path = Path(tmp) / "result.json"
        command = [sys.executable, str(Path(__file__).resolve()),
                   "--worker", case.scenario, case.name,
                   "--sizes", ",".join(str(s) for s in args.sizes),
                   "--result", str(result_path)]
        if args.repeats:
            command += ["--repeats", str(args.repeats)]
        try:
            proc = subprocess.run(command, capture_output=True, text=True,
                                  timeout=WORKER_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return failed(case, "TimeoutExpired", f"worker exceeded {WORKER_TIMEOUT_S}s")
        if proc.returncode != 0 or not result_path.exists():
            tail = live.scrub((proc.stderr or proc.stdout or "").strip().splitlines()[-1:])
            return failed(case, "WorkerCrashed",
                          f"exit {proc.returncode}: {tail[0] if tail else ''}")
        return json.loads(result_path.read_text(encoding="utf-8"))


def failed(case, exc_type, message):
    return {"scenario": case.scenario, "case": case.name, "description": case.description,
            "params": case.params, "status": "error",
            "error": {"phase": "worker", "type": exc_type, "message": message}}


def summary_line(result):
    name = f"{result['scenario']}/{result['case']}"
    if result["status"] != "ok":
        err = result["error"]
        return f"{name:58s} ERROR  {err['type']}: {err['message'][:90]}"
    wall = result["wall_s"]
    req = ",".join(f"{k}={v}" for k, v in sorted(result["requests"].items())) or "-"
    return (f"{name:58s} ok  median {wall['median'] * 1000:10.1f} ms"
            f"  tracemalloc {result['tracemalloc_peak_mb']:8.1f} MB"
            f"  threads {result['peak_threads']:3d}  requests {req}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="cendat benchmark harness (see the module docstring for details)")
    parser.add_argument("--label", help="name for this result set, e.g. worktree or 0.8.1")
    parser.add_argument("--scenario", action="append", default=None,
                        help="scenario to run (repeatable or comma-separated); default all "
                             "offline scenarios, or all live ones with --live")
    parser.add_argument("--repeats", type=int, default=None,
                        help="timed runs per case (default: per-case, see docstring)")
    parser.add_argument("--sizes", type=parse_sizes, default=scenarios.DEFAULT_SIZES,
                        help="row counts for convert_destring, e.g. 10k,100k,500k")
    parser.add_argument("--live", action="store_true",
                        help="enable live scenarios (needs CENSUS_API_KEY)")
    parser.add_argument("--out", help="results JSON file to write")
    parser.add_argument("--list", action="store_true", help="list scenarios and cases")
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    parser.add_argument("--result", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker:
        worker(args)
        return 0

    names = [n.strip() for item in (args.scenario or []) for n in item.split(",") if n.strip()]
    if args.list:
        for case in build_cases(list(ALL_SCENARIOS), args.sizes):
            print(f"{case.scenario:20s} {case.name:32s} {case.description}")
        return 0
    if not args.label or not args.out:
        parser.error("--label and --out are required")
    unknown = [n for n in names if n not in ALL_SCENARIOS]
    if unknown:
        parser.error(f"unknown scenario(s): {', '.join(unknown)}; "
                     f"choose from {', '.join(ALL_SCENARIOS)}")
    if not names:
        names = list(live.LIVE_SCENARIOS) if args.live else list(scenarios.SCENARIOS)
    wants_live = [n for n in names if n in live.LIVE_SCENARIOS]
    if wants_live and not args.live:
        parser.error(f"{', '.join(wants_live)} make live API calls; add --live to allow them")
    if wants_live:
        problem = live.key_problem()
        if problem:
            print(f"Refusing to run live scenarios: {problem}. Export a real Census API key "
                  f"as {live.KEY_ENV} (the harness does not read .env).", file=sys.stderr)
            return 2
    args.scenario = names

    started = time.perf_counter()
    report = environment(args.label, args)
    print(f"cendat {report['cendat']['version']} from {report['cendat']['file']}")
    print(f"Python {report['python']}, polars {report['packages']['polars']}, "
          f"pandas {report['packages']['pandas']}, requests {report['packages']['requests']}")
    results = []
    for case in build_cases(names, args.sizes):
        result = run_case(case, args)
        results.append(result)
        print(live.scrub(summary_line(result)), flush=True)
    report["cases"] = results
    report["elapsed_s"] = round(time.perf_counter() - started, 1)
    report = live.scrub(report)

    out = Path(args.out)
    if str(out) != os.devnull:
        out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    ok = sum(r["status"] == "ok" for r in results)
    print(f"Done: {len(results)} case(s), {ok} ok, {len(results) - ok} error, "
          f"in {report['elapsed_s']:.0f}s; label '{args.label}' written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
