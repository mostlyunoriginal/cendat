"""Compare two benchmark result files: ``python benchmarks/compare.py A.json B.json``.

Prints a plain-text table with one block per comparison: the metric, its value
in A ("before") and in B ("after"), and the ratio B / A. For times, memory,
threads and request counts lower is better, so a ratio below 1 means B improved
on A. A case that errored shows its error instead of numbers.

Cases are matched by scenario and name. Where A and B are different generations
of the package (a 0.x file against a 1.0 file), a case that has another name on
the other side is set beside its partner from the table in
``benchmarks/harness/pairs.py``, and the one line there that says how the work
differs is printed under the comparison (as it is for a shared name whose
counts differ by design). A case present on one side only, with no partner, is
listed as such, never dropped.

Under the metrics come the case's headline numbers (time per 1,000 rows, data
requests planned, lookups sent, ...), with a ratio only for times. Where the two
cases' parameters differ (another row count, another number of clauses) they are
printed too. Each file's load average says whether it was measured on a busy
machine.
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from harness.pairs import SAME_NAME_NOTES, partners  # noqa: E402

KIND_ORDER = ("catalog", "geography", "groups", "variables", "discovery", "data",
              "tigerweb", "other")
#: Headline values with these names or endings are times: they get a ratio
#: (``rows_per_s`` is a rate, not a time, and gets none).
TIME_SUFFIXES = ("_ms", "_us", "median_s")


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


def headline_rows(a, b):
    """(name, A, B, is_time) for every headline value of either case that is a
    number, a list or text (shown, not compared)."""
    ha = (a or {}).get("headline") or {}
    hb = (b or {}).get("headline") or {}
    names = list(ha) + [n for n in hb if n not in ha]
    out = []
    for name in names:
        va, vb = ha.get(name), hb.get(name)
        out.append((name, va, vb, name.endswith(TIME_SUFFIXES)))
    return out


def fmt(value, unit):
    if value is None:
        return "-"
    if unit == "s":
        return f"{value * 1000:,.1f} ms" if value < 10 else f"{value:,.2f} s"
    if unit == "MB":
        return f"{value:,.1f} MB"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    if isinstance(value, (list, tuple)):
        return ",".join(str(v) for v in value) or "[]"
    return str(value)


def ratio(a, b):
    if (a is None or b is None or isinstance(a, bool) or isinstance(b, bool)
            or not isinstance(a, (int, float)) or not isinstance(b, (int, float)) or a == 0):
        return "-"
    return f"{b / a:.2f}x"


def status_text(case):
    if case is None:
        return "(absent)"
    if case.get("status") == "ok":
        return "ok"
    err = case.get("error", {})
    return f"ERROR {err.get('type')}: {err.get('message', '')}"[:70]


def adapter_of(report):
    """The adapter a file was measured with; files written before adapters
    existed measured 0.x."""
    return report.get("adapter") or "0.x"


def describe(report):
    c = report.get("cendat", {})
    p = report.get("packages", {})
    return (f"{report.get('label')}: cendat {c.get('version')} ({c.get('file')}), "
            f"adapter {adapter_of(report)}, Python {report.get('python')}, "
            f"polars {p.get('polars')}, pandas {p.get('pandas')}, {report.get('created')}")


def load_text(report):
    values = [case.get("loadavg", {}).get(edge) for case in report.get("cases", [])
              for edge in ("start", "end")]
    ones = [v[0] for v in values if v]
    if not ones:
        return "not recorded"
    return f"1-minute load average from {min(ones):.2f} to {max(ones):.2f} over its cases"


def print_block(title, ca, cb, notes=()):
    print(title)
    sa, sb = status_text(ca), status_text(cb)
    if sa != "ok" or sb != "ok":
        print(f"  {'status':42s} A: {sa}")
        print(f"  {'':42s} B: {sb}")
    ma = {n: (v, u) for n, v, u in metrics(ca)}
    mb = {n: (v, u) for n, v, u in metrics(cb)}
    for name in list(ma) + [n for n in mb if n not in ma]:
        va, unit = ma.get(name, (None, None))
        vb, unit_b = mb.get(name, (None, unit))
        unit = unit or unit_b
        print(f"  {name:42s} {fmt(va, unit):>16s} {fmt(vb, unit):>16s} {ratio(va, vb):>8s}")
    oka = ca if (ca or {}).get("status") == "ok" else None
    okb = cb if (cb or {}).get("status") == "ok" else None
    if oka or okb:
        for name, va, vb, unit in requests_rows(oka, okb):
            print(f"  {name:42s} {fmt(va, unit):>16s} {fmt(vb, unit):>16s} {ratio(va, vb):>8s}")
        for name, va, vb, is_time in headline_rows(oka, okb):
            shown = ratio(va, vb) if is_time else ""
            print(f"  {'headline ' + name:42s} {fmt(va, ''):>16s} {fmt(vb, ''):>16s} {shown:>8s}")
    pa, pb = (ca or {}).get("params") or {}, (cb or {}).get("params") or {}
    if ca is not None and cb is not None and pa != pb:
        for name in list(pa) + [n for n in pb if n not in pa]:
            if pa.get(name) != pb.get(name):
                print(f"  {'param ' + name:42s} {fmt(pa.get(name), ''):>16s} "
                      f"{fmt(pb.get(name), ''):>16s}")
    for note in notes:
        print(f"  note: {note}")


def main(argv):
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        return 2
    a, b = load(argv[0]), load(argv[1])
    print(f"A = {describe(a)}")
    print(f"    {load_text(a)}")
    print(f"B = {describe(b)}")
    print(f"    {load_text(b)}")
    index_a = {(c["scenario"], c["case"]): c for c in a.get("cases", [])}
    index_b = {(c["scenario"], c["case"]): c for c in b.get("cases", [])}
    header = f"{'case / metric':44s} {'A':>16s} {'B':>16s} {'B/A':>8s}"
    print()
    print(header)
    print("-" * len(header))
    used_b = set()
    only_a, only_b = [], []
    for key in index_a:
        ca = index_a[key]
        if key in index_b:
            used_b.add(key)
            note = SAME_NAME_NOTES.get(key)
            if note and adapter_of(a) == adapter_of(b):
                note = None  # the same generation on both sides: same work
            print_block(f"{key[0]}/{key[1]}", ca, index_b[key], [note] if note else [])
            continue
        paired = [(other, why) for other, why in partners(*key) if (key[0], other) in index_b]
        if not paired:
            only_a.append(key)
            continue
        for other, why in paired:
            used_b.add((key[0], other))
            print_block(f"{key[0]}/{key[1]} (A) beside {other} (B)", ca,
                        index_b[(key[0], other)], [why])
    for key in index_b:
        if key in used_b:
            continue
        paired = [(other, why) for other, why in partners(*key) if (key[0], other) in index_a]
        if paired:
            continue  # already shown beside its partner
        only_b.append(key)
    if only_a or only_b:
        print()
        print("Cases on one side only (no partner in the other file):")
        for key in only_a:
            print(f"  A only: {key[0]}/{key[1]}  [{status_text(index_a[key])}]")
        for key in only_b:
            print(f"  B only: {key[0]}/{key[1]}  [{status_text(index_b[key])}]")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
