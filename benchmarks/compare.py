"""Compare two benchmark result files: ``python benchmarks/compare.py A.json B.json``.

Prints a plain-text table with one block per case found in either file: the
metric, its value in A ("before") and in B ("after"), and the ratio B / A. For
times, memory, threads and request counts lower is better, so a ratio below 1
means B improved on A. A case that errored shows its error instead of numbers.
"""

import json
import sys
from pathlib import Path

KIND_ORDER = ("catalog", "geography", "groups", "variables", "discovery", "data",
              "tigerweb", "other")


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def metrics(case):
    """Ordered (name, value, unit) for one case result."""
    if case is None or case.get("status") != "ok":
        return []
    rows = [
        ("wall median", case["wall_s"]["median"], "s"),
        ("wall best", case["wall_s"]["best"], "s"),
        ("tracemalloc peak", case.get("tracemalloc_peak_mb"), "MB"),
        ("max RSS", (case.get("rss_mb") or {}).get("peak"), "MB"),
    ]
    if case.get("requests_total") or case.get("peak_threads", 1) > 1:
        rows.append(("peak threads", case.get("peak_threads"), ""))
        rows.append(("threads started", case.get("threads_started"), ""))
    return rows


def requests_rows(a, b):
    kinds = set((a or {}).get("requests", {})) | set((b or {}).get("requests", {}))
    if not kinds:
        return []
    ordered = [k for k in KIND_ORDER if k in kinds] + sorted(kinds - set(KIND_ORDER))
    rows = [("requests total", (a or {}).get("requests_total"),
             (b or {}).get("requests_total"), "")]
    for kind in ordered:
        rows.append((f"  {kind}", ((a or {}).get("requests") or {}).get(kind, 0),
                     ((b or {}).get("requests") or {}).get(kind, 0), ""))
    return rows


def fmt(value, unit):
    if value is None:
        return "-"
    if unit == "s":
        return f"{value * 1000:,.1f} ms" if value < 10 else f"{value:,.2f} s"
    if unit == "MB":
        return f"{value:,.1f} MB"
    return f"{value:,}" if isinstance(value, int) else f"{value:,.2f}"


def ratio(a, b):
    if a is None or b is None or not isinstance(a, (int, float)) or a == 0:
        return "-"
    return f"{b / a:.2f}x"


def status_text(case):
    if case is None:
        return "(absent)"
    if case.get("status") == "ok":
        return "ok"
    err = case.get("error", {})
    return f"ERROR {err.get('type')}: {err.get('message', '')}"[:70]


def describe(report):
    c = report.get("cendat", {})
    p = report.get("packages", {})
    return (f"{report.get('label')}: cendat {c.get('version')} ({c.get('file')}), "
            f"Python {report.get('python')}, polars {p.get('polars')}, "
            f"pandas {p.get('pandas')}, {report.get('created')}")


def main(argv):
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        return 2
    a, b = load(argv[0]), load(argv[1])
    print(f"A = {describe(a)}")
    print(f"B = {describe(b)}")
    index_a = {(c["scenario"], c["case"]): c for c in a.get("cases", [])}
    index_b = {(c["scenario"], c["case"]): c for c in b.get("cases", [])}
    keys = list(index_a) + [k for k in index_b if k not in index_a]
    header = f"{'case / metric':44s} {'A':>16s} {'B':>16s} {'B/A':>8s}"
    print()
    print(header)
    print("-" * len(header))
    for key in keys:
        ca, cb = index_a.get(key), index_b.get(key)
        print(f"{key[0]}/{key[1]}")
        sa, sb = status_text(ca), status_text(cb)
        if sa != "ok" or sb != "ok":
            print(f"  {'status':42s} A: {sa}")
            print(f"  {'':42s} B: {sb}")
        ma, mb = dict((n, (v, u)) for n, v, u in metrics(ca)), \
            dict((n, (v, u)) for n, v, u in metrics(cb))
        names = list(ma) + [n for n in mb if n not in ma]
        for name in names:
            va, unit = ma.get(name, (None, None))
            vb, unit_b = mb.get(name, (None, unit))
            unit = unit or unit_b
            print(f"  {name:42s} {fmt(va, unit):>16s} {fmt(vb, unit):>16s} {ratio(va, vb):>8s}")
        if (ca or {}).get("status") == "ok" or (cb or {}).get("status") == "ok":
            for name, va, vb, unit in requests_rows(
                    ca if (ca or {}).get("status") == "ok" else None,
                    cb if (cb or {}).get("status") == "ok" else None):
                print(f"  {name:42s} {fmt(va, unit):>16s} {fmt(vb, unit):>16s} "
                      f"{ratio(va, vb):>8s}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
