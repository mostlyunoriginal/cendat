"""Benchmark harness for cendat: measure whatever ``cendat`` is importable.

Usage (from the repository root)::

    python benchmarks/run.py --label NAME [--scenario NAME ...] [--repeats N]
        [--sizes 10k,100k,500k] [--live] --out FILE.json
    python benchmarks/run.py --list
    python benchmarks/compare.py before.json after.json

The harness runs against the ``cendat`` that the interpreter running it imports,
and chooses an adapter for it (``benchmarks/harness/api.py``): ``api_0x`` for a
0.x release (no ``cendat.__version__``, no ``cendat.helper``), ``api_1x`` for the
1.0 package. The scenarios are written once against the adapter, so one command
measures either generation, on the same machine, the same day, against the same
fake service::

    <0.8.1 environment>/bin/python benchmarks/run.py --label 0.8.1 --out before.json
    PYTHONPATH=src <1.0 environment>/bin/python benchmarks/run.py --label 1.0 \\
        --out after.json
    python benchmarks/compare.py before.json after.json

The results file records which adapter and which package were measured (version
and the file it was imported from), so a comparison always says what was
compared. Each case runs in a worker process started with the same interpreter
and environment (``PYTHONPATH`` included), so it imports the same package.

Offline scenarios (default: all of them)
----------------------------------------
No request reaches the network. HTTP is intercepted at
``requests.adapters.HTTPAdapter.send``, below the package, and answered from
recorded metadata (``tests/unit/fixtures/recorded/``: catalog, geography.json,
groups.json and groups/<name>.json, variables.json, TIGERweb service listings)
and generated, deterministic lookup and data responses, each a response whose
body is read as a stream. Sockets are blocked during the run. A request the
fake cannot answer fails the case, by name (``UnexpectedRequest``).

The 1.0 client is made with ``reporter=None`` and a made-up key of valid form
(1.0 sends keyed lookups while planning); never a real key, never the
environment's. The made-up key is scrubbed from everything written.

* ``metadata_workflow``: list/set products, groups, describe, variables for one
  product. Headline: fetches per metadata endpoint.
* ``plan_discovery``: plan without fetching for one 60-county state (block
  groups; block groups with geometry; sumlev 070, which looks up two levels).
  0.x: ``get_data(preview_only=True)``; 1.0: ``helper.plan(...)``. Headline:
  lookups, data requests planned, peak threads, time.
* ``execute_many``: a fetch of block groups in 2,000 counties served instantly
  (0.x: 2,000 one-county clauses; 1.0: 25 clauses of 80). Headline: requests,
  rows, time per request and per 1,000 rows, peak threads, peak memory.
* ``convert_destring``: ``to_polars`` / ``to_pandas`` (``concat=True``), typed and
  untyped (0.x ``destring``, 1.0 ``typed``) on rows x 12 variables at each
  ``--sizes``.
* ``tabulate``: unweighted, weighted, stratified and ``where``-filtered
  tabulations of PUMS-shaped records, as many as the largest of ``--sizes``
  (500,000 by default); 0.x on its Polars and pandas backends, 1.0 on its own,
  with formatting the table as text measured as its own case.

Each scenario's docstring in ``benchmarks/harness/scenarios.py`` says what its
headline number means and how 0.x and 1.0 differ; ``benchmarks/harness/pairs.py``
says which 1.0 case ``compare.py`` sets beside which 0.x case, and why;
``benchmarks/harness/measure.py`` defines every metric (wall time best/median,
tracemalloc peak, max RSS, requests by kind, peak threads, load average).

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
default: 5 for metadata_workflow and plan_discovery, 3 for execute_many, for
conversions of up to 100k rows and for formatting a tabulation, 1 for 500k-row
conversions, tabulate and live. With these defaults a full offline run of 0.8.1
took about 19 minutes (16-core x86-64, WSL2), almost all of it in the 500k-row
destring and tabulate cases and their tracemalloc runs; ``--sizes 10k,100k``
(which also tabulates 100,000 records) or ``--scenario`` shortens it. Run-to-run
noise on the sub-second cases is up to about 20%: use ``--repeats 5`` or more
before claiming a speed-up on them, and look at the load average recorded with
each case.

A case that raises (1.0: including ``IncompleteResultError`` from
``strict="all"``), makes an unexpected request, or (0.x only) prints a "❌"
error, is recorded with ``"status": "error"`` and the run continues; the
harness then exits with status 1. ``--fake-refuse KIND`` (``data``,
``discovery``, ``groups``, ...) makes the fake answer no request of that kind, to
see a case fail on purpose.

Results (``benchmarks/results/`` is git-ignored) hold the label, date, adapter,
Python version, platform, the cendat version and file location, the versions of
requests, polars, pandas and geopandas, the options, the load average before and
after the run, and one entry per case (each with its own load average at start
and end).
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

from harness import api, live, scenarios  # noqa: E402
from harness.measure import load_average  # noqa: E402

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
        "adapter": api.load().NAME,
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
            "fake_refuse": args.fake_refuse,
        },
        "loadavg": {"start": load_average(), "end": None},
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
    scenarios.REFUSE_KINDS = tuple(args.fake_refuse or ())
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
        for kind in args.fake_refuse or ():
            command += ["--fake-refuse", kind]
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
    load = result.get("loadavg") or {}
    ones = "->".join(f"{v[0]:.1f}" for v in (load.get("start"), load.get("end")) if v) or "-"
    return (f"{name:58s} ok  median {wall['median'] * 1000:10.1f} ms"
            f"  tracemalloc {result['tracemalloc_peak_mb']:8.1f} MB"
            f"  threads {result['peak_threads']:3d}  load {ones}  requests {req}")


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
                        help="row counts for convert_destring, e.g. 10k,100k,500k; tabulate "
                             "uses the largest")
    parser.add_argument("--live", action="store_true",
                        help="enable live scenarios (needs CENSUS_API_KEY)")
    parser.add_argument("--fake-refuse", action="append", default=None, metavar="KIND",
                        choices=("catalog", "geography", "groups", "variables", "discovery",
                                 "data", "tigerweb"),
                        help="make the offline fake answer no request of this endpoint kind "
                             "(repeatable): the cases that need one fail, to show how a "
                             "failure is recorded")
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
    print(f"cendat {report['cendat']['version']} from {report['cendat']['file']} "
          f"(adapter {report['adapter']})")
    print(f"Python {report['python']}, polars {report['packages']['polars']}, "
          f"pandas {report['packages']['pandas']}, requests {report['packages']['requests']}")
    results = []
    for case in build_cases(names, args.sizes):
        result = run_case(case, args)
        results.append(result)
        print(live.scrub(summary_line(result)), flush=True)
        missing = (result.get("headline") or {}).get("not_measured")
        if missing:
            print(live.scrub(f"    not measured: {missing}"), flush=True)
    report["cases"] = results
    report["loadavg"]["end"] = load_average()
    report["elapsed_s"] = round(time.perf_counter() - started, 1)
    report = live.scrub(report)

    out = Path(args.out)
    if str(out) != os.devnull:
        out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    ok = sum(r["status"] == "ok" for r in results)
    print(f"Done: {len(results)} case(s), {ok} ok, {len(results) - ok} error, "
          f"in {report['elapsed_s']:.0f}s; label '{args.label}' written to {out}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
