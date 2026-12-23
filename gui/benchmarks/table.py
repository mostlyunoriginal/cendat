"""Measure the table and the tab boundary against their budgets, offscreen.

Data: a synthetic result of 1,000,000 rows by 50 columns (41 integer
measures, NAME, GEO_ID, state, county and tract, and the view's four context
columns), made by the engine of the test kit (no network) and saved once as
an archive under ``--scratch``; every later run loads it.

Each part runs in a process of its own, so that one's memory and threads do
not count in another's. One command runs everything and ends with one table
(target, budget, median, p95, max)::

    QT_QPA_PLATFORM=offscreen PYTHONPATH=gui/src:src python gui/benchmarks/table.py \\
        --scratch <folder holding result-1m> [--only pages,sort,...] [--out results.json]

Parts:

* ``pages``: a page of 128 rows, contiguous and after a sort, at 8, 16 and
  50 columns; and what one engine call "these rows, these columns" would
  have to cost for the scattered page to pass.
* ``sort``: sort and filter of every row on a worker thread; how fast a
  cancel is answered.
* ``memory``: peak memory with the result shown in a table and one index.
* ``click_*``: a click answered on the window's thread (see
  :func:`measure_clicks`) while three tabs run queries: replies at once
  (``click``), at a 1 ms switch interval (``click_switch1ms``), replies
  delivered in bursts after a real 50 ms (``click_net50``,
  ``click_net50_switch1ms``); none running (``click_idle``).
* ``click_model``: no engine: K busy threads doing work shaped like row
  decoding, with no gate, a fair turn-based gate of one or two permits, or
  a raw lock, at switch intervals of 5 and 1 ms: click latency and useful
  work per second in each cell; plus a sort of the million rows and an
  archive save running alongside, with and without busy threads. The
  environment variable ``CENDAT_BENCH_CELLS`` (``k/gate/switch ms/loop``,
  comma-separated, e.g. ``0/none/5/exec,3/permit1/1/poll``) runs only those
  cells.
* ``holds``: the longest stretch each operation keeps the interpreter
  without letting another thread run.
* ``cancel``: cancel to end state of a running tab.
* ``take``: a page of 128 rows at random positions across the whole result,
  at 8, 16 and 50 columns: the engine's one read by position
  (``TableView.take``) against the way without it (runs of ``page()`` and
  ``present()``), for the same 200 sets of positions, timed alternately in
  one process; median and 95th percentile of each and of the difference.
* ``trusted``: a page of 128 consecutive rows by 50 columns, built from
  checked storage without a second check of every cell, against the same
  page through the checking constructor, alternately.
* ``order``: ordering every row by a number and by text: the engine's own
  ordering (``TableView.order``) against the app's (read the column, sort
  here), alternately; the longest hold of the interpreter of each.
* ``pacing``: a save and a load of the result with progress and a cancel
  token: progress calls, and the time from a cancel to the end of the call.
* ``ids``: the identifiers of 100,000 rows of a set, in one call.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import resource
import shutil
import statistics
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

ROWS = 1_000_000
MEASURES = 41  # + NAME, GEO_ID and three geography columns + four context columns = 50
COUNTIES = 50
PAGE = 128
SAMPLES = 300
CLICK_PERIOD = 0.004  # a click scheduled every 4 ms
CLICK_SECONDS = 8.0  # about 2,000 clicks a cell
CLICK_PARTS = ("click_idle", "click", "click_switch1ms", "click_net50", "click_net50_switch1ms")
PARTS = ("pages", "sort", "memory", "holds", *CLICK_PARTS, *(p + "_poll" for p in CLICK_PARTS), "click_model", "cancel",
         "take", "trusted", "order", "pacing", "ids")


def peak_mib() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return usage / 1024.0 if sys.platform != "darwin" else usage / 2**20


def rss_mib() -> float:
    try:
        with open("/proc/self/statm", encoding="ascii") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    except OSError:
        return float("nan")


def big_case(rows: int = ROWS, counties: int = COUNTIES, name: str = "bench"):
    from cendat.testing import large_case

    return large_case(rows, n_measures=MEASURES, counties=counties, name=name)


def engine_for(*cases, **kwargs):
    from cendat.engine import Credential
    from cendat.testing import TEST_KEY, ReferenceEngine, Scenario

    return ReferenceEngine(Scenario(*cases), Credential(TEST_KEY), **kwargs)


def archive(scratch: Path) -> tuple:
    """The 1,000,000-row result's archive: made through the engine once."""
    folder = scratch / "result-1m"
    if (folder / "manifest.json").exists():
        return folder, None
    case = big_case()
    engine = engine_for(case)
    t0 = time.perf_counter()
    result = engine.start(case.query).result(timeout=3600)
    built = time.perf_counter() - t0
    result.save(folder)
    result.close()
    engine.close()
    return folder, built


def load(scratch: Path):
    from cendat.engine import load_result

    folder, _ = archive(scratch)
    return load_result(folder)


def stats(values, digits: int = 3) -> dict:
    """Median, 95th and 99th percentiles and maximum of some measurements."""
    values = sorted(values)

    def pct(p):
        return values[max(0, -(-len(values) * p // 100) - 1)]

    return {"median": round(statistics.median(values), digits), "p95": round(pct(95), digits),
            "p99": round(pct(99), digits), "max": round(values[-1], digits), "n": len(values)}


def timings(fn, samples: int = SAMPLES) -> dict:
    values = []
    for _ in range(samples):
        t = time.perf_counter()
        fn()
        values.append((time.perf_counter() - t) * 1000)
    return stats(values)


# --------------------------------------------------------------------------
# Pages, sort, memory, cancel
# --------------------------------------------------------------------------


def part_pages(scratch: Path) -> dict:
    from cendat_gui.rowindex import RowIndex, SortKey, build_index
    from cendat_gui.table_model import absent_columns, fetch_page, group_rows

    result = load(scratch)
    view = result.view()
    n = view.n_rows
    cols50 = list(range(len(view.columns)))
    widths = (("8", list(range(4, 12))), ("16", list(range(4, 20))), ("50", cols50))
    rng = random.Random(7)
    identity = RowIndex.identity(n)
    absent = absent_columns(view, cols50)
    out: dict = {"rows": n, "columns": len(view.columns)}

    def contiguous(cols):
        a = rng.randrange(0, n - PAGE)
        return fetch_page(view, identity, a, a + PAGE, cols, maybe_absent=absent)

    for label, cols in widths:
        out[f"page_contiguous_{label}_ms"] = timings(lambda c=cols: contiguous(c))
    index = build_index(view, sort=[SortKey(view.columns[5].name)])

    def scattered(cols):
        a = rng.randrange(0, n - PAGE)
        return fetch_page(view, index, a, a + PAGE, cols, maybe_absent=absent)

    for label, cols in widths:
        out[f"page_scattered_{label}_ms"] = timings(lambda c=cols: scattered(c))
    spans = [len(group_rows(index.sources(a, a + PAGE))) for a in (rng.randrange(0, n - PAGE) for _ in range(200))]
    out["scattered_engine_calls_per_page"] = statistics.median(spans)

    # What one engine call "these rows, these columns" would have to cost:
    # the scattered page with the engine's reads replaced by a view that
    # answers instantly from rows prepared in advance. The time left is the
    # app's own work (grouping, putting back in display order); the budget
    # less that is what the one engine call may take.
    class Instant:
        columns = view.columns
        n_rows = n

        def __init__(self, rows_by_span):
            self.rows_by_span = rows_by_span

        def page(self, a, b, *, columns=None, typed=False):
            return self.rows_by_span[(a, b)]

    for label, cols in widths:
        app_only = []
        for _ in range(50):
            a = rng.randrange(0, n - PAGE)
            pages = {(x, y): view.page(x, y, columns=cols) for x, y in group_rows(index.sources(a, a + PAGE))}
            t = time.perf_counter()
            fetch_page(Instant(pages), index, a, a + PAGE, cols, maybe_absent=set())
            app_only.append((time.perf_counter() - t) * 1000)
        app_ms = statistics.median(app_only)
        out[f"scattered_{label}_app_share_ms"] = round(app_ms, 3)
        out[f"required_take_call_{label}_ms"] = round(5.0 - app_ms, 3)
    result.close()
    return out


def _on_worker(fn):
    from cendat_gui.rowindex import IndexCancelled

    box: dict = {}

    def body():
        t = time.perf_counter()
        try:
            box["value"] = fn()
        except IndexCancelled:
            box["cancelled"] = True
        box["seconds"] = time.perf_counter() - t

    thread = threading.Thread(target=body)
    thread.start()
    return thread, box


def part_sort(scratch: Path) -> dict:
    from cendat.engine import CancelToken

    from cendat_gui.rowindex import RowFilter, SortKey, build_index, read_column

    result = load(scratch)
    view = result.view()
    key = view.columns[5].name
    out: dict = {}
    reads = []
    for _ in range(3):
        t = time.perf_counter()
        read_column(view, key)
        reads.append(time.perf_counter() - t)
    out["read_key_column_s"] = stats(reads)
    even = lambda v: v is not None and v % 2 == 0  # noqa: E731
    for label, kwargs in (
        ("sort", {"sort": [SortKey(key)]}),
        ("sort_desc", {"sort": [SortKey(key, descending=True)]}),
        ("filter", {"filters": [RowFilter(key, even)]}),
        ("sort_and_filter", {"sort": [SortKey(key)], "filters": [RowFilter(view.columns[6].name, even)]}),
        ("sort_text", {"sort": [SortKey("NAME")]}),
    ):
        seconds = []
        for _ in range(3):
            thread, box = _on_worker(lambda kw=kwargs: build_index(view, **kw))
            thread.join()
            seconds.append(box["seconds"])
        out[f"{label}_s"] = stats(seconds)
        out[f"{label}_rows"] = len(box["value"])
    answers = []
    for delay in (0.05, 0.2, 0.3, 0.45, 0.6, 0.75, 0.9, 1.05, 1.2, 1.5):
        token = CancelToken()
        thread, box = _on_worker(lambda tok=token: build_index(view, sort=[SortKey(key)], cancel=tok))
        time.sleep(delay)
        t = time.perf_counter()
        token.cancel()
        thread.join()
        answers.append((time.perf_counter() - t) * 1000)
    out["cancel_answer_ms"] = stats(answers, 1)
    result.close()
    return out


def part_memory(scratch: Path) -> dict:
    from PySide6.QtWidgets import QApplication

    from cendat_gui.rowindex import SortKey, build_index
    from cendat_gui.table_model import Table, TableModel

    app = QApplication.instance() or QApplication(["cendat-bench"])
    if QApplication.platformName() != "offscreen":
        raise SystemExit("run with QT_QPA_PLATFORM=offscreen")
    base = peak_mib()
    result = load(scratch)
    loaded = peak_mib()
    view = result.view()
    model = TableModel()
    table = Table()  # tells the model which columns are on screen
    table.setModel(model)
    table.resize(1400, 900)
    table.show()  # offscreen: nothing appears on screen
    model.set_source(view)
    index = build_index(view, sort=[SortKey(view.columns[5].name)])
    model.set_row_index(index)
    rng = random.Random(3)
    for _ in range(40):  # scroll about
        table.scrollTo(model.index(rng.randrange(0, view.n_rows), rng.randrange(0, 50)))
        deadline = time.monotonic() + 1
        while model.pending() and time.monotonic() < deadline:
            app.processEvents()
        app.processEvents()
    out = {
        "peak_mib": round(peak_mib(), 1),
        "interpreter_and_qt_mib": round(base, 1),
        "after_load_peak_mib": round(loaded, 1),
        "rss_now_mib": round(rss_mib(), 1),
        "result_retained_mib": round(result.retained_bytes / 2**20, 1),
        "index_mib": round(index.nbytes / 2**20, 1),
        "cached_pages": len(model.cached_pages()),
    }
    table.close()
    model.close()
    result.close()
    return out


def part_cancel(scratch: Path) -> dict:
    """A tab runs the 1,000,000-row query; after 2, 5 and 10 s it is
    cancelled; time until the tab shows the end state (through the wake-up
    and the drain, as the window sees it)."""
    from PySide6.QtWidgets import QApplication

    from cendat_gui.controller import TabController
    from cendat_gui.wakeup import Wakeup

    app = QApplication.instance() or QApplication(["cendat-bench"])
    seconds, states = [], []
    for after in (2.0, 5.0, 10.0):
        case = big_case(name=f"cancel{after}")
        engine = engine_for(case)
        wake = Wakeup()
        ctl = TabController(engine, wake.request)
        wake.set_drain(ctl.drain)
        ctl.start(case.query)
        t0 = time.monotonic()
        while time.monotonic() - t0 < after:
            app.processEvents()
            time.sleep(0.005)
        t = time.perf_counter()
        ctl.cancel()
        while ctl.last_state is None and time.perf_counter() - t < 60:
            app.processEvents()
            time.sleep(0.001)
        seconds.append(time.perf_counter() - t)
        states.append(None if ctl.last_state is None else ctl.last_state.name)
        ctl.close()
        wake.close()
        engine.close(timeout=10)
    return {"cancel_to_end_s": stats(seconds), "states": states}


# --------------------------------------------------------------------------
# Clicks
# --------------------------------------------------------------------------


def measure_clicks(seconds: float = CLICK_SECONDS, period: float = CLICK_PERIOD, *, loop: str = "exec",
                   on_end=None) -> dict:
    """Clicks answered by the window's thread for ``seconds``.

    A producer thread schedules click k at ``t0 + k * period`` (absolute
    deadlines: a producer that was itself kept waiting does not shift the
    schedule), queues one call of a Python handler on the window's thread
    (what a click on a button comes to once Qt has dispatched it), and
    records when
    it was scheduled and when it was actually posted. The latency of a click
    is the time its handler ran less the time it was **scheduled** for, so a
    stall of the producer is counted, not hidden. A click arriving while
    earlier ones wait is queued behind them, as a real one would be.

    ``loop``: ``exec`` runs Qt's own event loop; ``poll`` pumps it from
    Python (``processEvents`` and a 1 ms sleep), as a test does, to show that
    loop's own share. Either way the trial ends when the producer has
    queued its "finished" signal AND every click it posted has been handled:
    nothing is joined, and no timer cuts the loop, while clicks still wait.
    At the end of its schedule the producer (not the window's thread, which
    may be starved) calls ``on_end`` to stop the load. A watchdog thread
    ends a trial still running ``seconds + 30`` s after it began and marks it
    invalid: its numbers are not reported."""
    from PySide6.QtCore import QObject, Qt, Signal
    from PySide6.QtWidgets import QApplication

    class Input(QObject):
        # No argument crosses the thread: a signal that carries an object,
        # or a Qt event built on another thread, is not safe from a Python
        # thread (the event version corrupted the heap here).
        click = Signal()
        finished = Signal()
        expired = Signal()

    app = QApplication.instance() or QApplication(["cendat-bench"])
    source = Input()
    sent: deque = deque()  # (scheduled, posted), in order
    latencies: list = []
    own_waits: list = []
    posting: list = []
    previous = [0.0]
    counts = {"scheduled": 0, "posted": 0, "handled": 0}
    state = {"producer_done": False, "expired": False, "quit": False}

    def maybe_quit():
        if loop == "exec" and not state["quit"] and (state["expired"] or (state["producer_done"] and not sent)):
            state["quit"] = True
            app.quit()

    def clicked():
        ran = time.perf_counter()
        scheduled, posted = sent.popleft()
        counts["handled"] += 1
        latencies.append((ran - scheduled) * 1000)
        # The wait this click had of its own, not counting the time it
        # queued behind earlier clicks that were themselves late.
        own_waits.append((ran - max(scheduled, previous[0])) * 1000)
        previous[0] = ran
        posting.append((posted - scheduled) * 1000)
        if state["producer_done"] and not sent:
            maybe_quit()

    def finished():
        state["producer_done"] = True
        maybe_quit()

    def expired():
        state["expired"] = True
        maybe_quit()

    source.click.connect(clicked, Qt.ConnectionType.QueuedConnection)
    source.finished.connect(finished, Qt.ConnectionType.QueuedConnection)
    source.expired.connect(expired, Qt.ConnectionType.QueuedConnection)
    start = time.perf_counter()
    end = start + seconds

    def producer():
        k = 0
        while True:
            k += 1
            due = start + k * period
            if due >= end:
                break
            counts["scheduled"] += 1
            wait = due - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            sent.append((due, time.perf_counter()))
            counts["posted"] += 1
            source.click.emit()
        if on_end is not None:
            on_end()
        source.finished.emit()  # queued behind the last click

    def watchdog_fired():
        state["expired"] = True  # read directly by the polling loop
        source.expired.emit()

    watchdog = threading.Timer(seconds + 30.0, watchdog_fired)
    watchdog.daemon = True
    thread = threading.Thread(target=producer, daemon=True)
    watchdog.start()
    thread.start()
    if loop == "exec":
        app.exec()
    else:
        while not state["expired"] and not (state["producer_done"] and not sent):
            app.processEvents()
            time.sleep(0.001)
    returned = time.perf_counter()
    watchdog.cancel()
    thread.join(30)
    source.click.disconnect()
    source.finished.disconnect()
    source.expired.disconnect()
    valid = (not state["expired"] and not thread.is_alive()
             and counts["scheduled"] == counts["posted"] == counts["handled"])
    out: dict = {"valid": valid, "loop": loop, **counts, "loop_ran_past_end_s": round(returned - end, 3)}
    if not valid or not latencies:
        out["valid"] = False
        return out
    out.update(stats(latencies, 2))
    out["over_100ms"] = round(sum(1 for x in latencies if x > 100) / len(latencies), 4)
    out["own_wait_ms"] = stats(own_waits, 2)
    out["own_wait_over_100ms"] = round(sum(1 for x in own_waits if x > 100) / len(own_waits), 4)
    out["answered_per_s"] = round(len(latencies) / max(1e-9, (previous[0] - start)), 1)
    out["posted_late_ms"] = stats(posting, 2)
    return out


class _Gate:
    """A fair, turn-based gate of ``permits``: a thread takes a permit for
    one slice of work, gives it back and queues again at the back."""

    def __init__(self, permits: int) -> None:
        self._cond = threading.Condition()
        self._queue: deque = deque()
        self._permits = permits
        self._held = 0

    def acquire(self) -> None:
        me = object()
        with self._cond:
            self._queue.append(me)
            while not (self._held < self._permits and self._queue[0] is me):
                self._cond.wait()
            self._queue.popleft()
            self._held += 1
            self._cond.notify_all()

    def release(self) -> None:
        with self._cond:
            self._held -= 1
            self._cond.notify_all()


_ROW = tuple(str((i * 7919) % 250_000) if i % 7 else f"Area {i}/{i * 3}" for i in range(50))


def _decode_row() -> int:
    """Work shaped like decoding a reply row: small strings to numbers."""
    out = tuple(int(x) if x.isdigit() else x for x in _ROW)
    return len(out)


def busy_threads(k: int, gate: str, stop: threading.Event, slice_s: float = 0.002) -> tuple:
    """``k`` threads decoding rows until ``stop``; ``gate`` is ``none``,
    ``permit1``, ``permit2`` or ``lock`` (a raw lock, unfair). Returns the
    threads and the list their row counts are added to."""
    counts = [0] * k
    shared = None
    if gate.startswith("permit"):
        shared = _Gate(int(gate[-1]))
    elif gate == "lock":
        shared = threading.Lock()

    def body(i):
        clock = time.perf_counter
        n = 0
        while not stop.is_set():
            if shared is not None:
                shared.acquire()
            try:
                end = clock() + slice_s
                while True:
                    for _ in range(10):
                        _decode_row()
                    n += 10
                    if shared is None or clock() >= end:
                        break
            finally:
                if shared is not None:
                    shared.release()
        counts[i] = n

    threads = [threading.Thread(target=body, args=(i,), daemon=True) for i in range(k)]
    for t in threads:
        t.start()
    return threads, counts


def part_click_model(scratch: Path) -> dict:
    """No engine. Click latency and useful work (rows decoded a second) for
    K busy threads under each gate and switch interval; then the same with
    one sort of the million rows, or one archive save, running beside."""
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication(["cendat-bench"])
    out: dict = {"cells": []}

    def cell(k, gate, switch, extra=None, loop="exec"):
        sys.setswitchinterval(switch)
        stop = threading.Event()
        threads, counts = busy_threads(k, gate, stop) if k else ([], [])
        extra_stop = threading.Event()
        extra_thread = extra(extra_stop) if extra else None
        began = time.perf_counter()
        ended = []

        def on_end():
            ended.append(time.perf_counter())
            stop.set()
            extra_stop.set()

        clicks = measure_clicks(loop=loop, on_end=on_end)
        for t in threads:
            t.join()
        if extra_thread is not None:
            extra_thread.join()
        elapsed = time.perf_counter() - began  # the busy threads ran until they saw the stop
        row = {"k": k, "gate": gate, "switch_ms": switch * 1000, "beside": None if extra is None else extra.__name__,
               "rows_per_s": round(sum(counts) / elapsed), "click": clicks}
        out["cells"].append(row)
        print(json.dumps(row), file=sys.stderr, flush=True)

    chosen = os.environ.get("CENDAT_BENCH_CELLS")
    if chosen:  # "k/gate/switch ms/loop,...": only these cells, nothing beside
        for spec in chosen.split(","):
            k, gate, switch_ms, loop = spec.split("/")
            cell(int(k), gate, float(switch_ms) / 1000, loop=loop)
        return out
    for switch in (0.005, 0.001):
        cell(0, "none", switch)
        for k in (1, 3, 12):
            for gate in ("none", "permit1", "permit2", "lock"):
                cell(k, gate, switch)
    for k, gate in ((0, "none"), (3, "none"), (3, "permit1"), (12, "none"), (12, "permit1")):
        cell(k, gate, 0.005, loop="poll")  # the Python pumping loop's own share

    result = load(scratch)
    view = result.view()
    save_root = scratch / "bench-saves"

    def sorting(stop):
        from cendat_gui.rowindex import SortKey, build_index

        def loop():
            while not stop.is_set():
                build_index(view, sort=[SortKey(view.columns[5].name)])

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return t

    def saving(stop):
        def loop():
            k = 0
            while not stop.is_set():
                k += 1
                folder = save_root / f"s{k}"
                result.save(folder)
                shutil.rmtree(folder, ignore_errors=True)

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return t

    for switch in (0.005, 0.001):
        for extra in (sorting, saving):
            cell(0, "none", switch, extra)
            cell(3, "permit1", switch, extra)
    shutil.rmtree(save_root, ignore_errors=True)
    result.close()
    return out


def delayed_transport(delay: float = 0.05):
    """The test kit's :class:`~cendat.testing.ScenarioTransport` (public),
    with every reply delivered after a real ``delay`` and only at the next
    multiple of ``delay``: several replies arrive together, as on a real
    network. The kit has no option for this; a subclass is the public way."""
    from cendat.testing import ScenarioTransport

    class Burst(ScenarioTransport):
        def send(self, request, context):
            reply = super().send(request, context)
            now = time.monotonic()
            due = (int((now + delay) / delay) + 1) * delay
            time.sleep(max(0.0, due - now))
            return reply

    return Burst()


def part_click(scratch: Path, n_tabs: int = 3, switch: float = 0.005, net: bool = False, loop: str = "exec") -> dict:
    """Clicks (:func:`measure_clicks`) while ``n_tabs`` tabs run queries of
    300,000 rows in 150 requests each. ``net``: replies come in bursts after
    a real 50 ms. Useful work: rows the runs held at the end, a second."""
    from PySide6.QtWidgets import QApplication

    from cendat_gui.controller import TabController
    from cendat_gui.wakeup import Wakeup

    sys.setswitchinterval(switch)
    QApplication.instance() or QApplication(["cendat-bench"])
    cases = [big_case(300_000, 150, name=f"tab{k}") for k in range(n_tabs)]
    engine = None
    if cases:
        engine = engine_for(*cases, transport=delayed_transport()) if net else engine_for(*cases)
    tabs = []
    for case in cases:
        wake = Wakeup()
        ctl = TabController(engine, wake.request)
        wake.set_drain(ctl.drain)
        tabs.append((ctl, wake))
    for (ctl, _), case in zip(tabs, cases):
        ctl.start(case.query)
    runs = [ctl.run for ctl, _ in tabs]
    rows_seen: dict = {}

    began = time.perf_counter()

    def on_end():  # on the producer's thread: the window's may be starved
        rows_seen["elapsed"] = time.perf_counter() - began
        rows_seen["running"] = sum(1 for r in runs if not r.state.terminal)
        for r in runs:
            r.cancel()

    clicks = measure_clicks(loop=loop, on_end=on_end)
    elapsed = rows_seen["elapsed"]
    rows = sum((ctl.progress.rows if ctl.progress is not None else 0) for ctl, _ in tabs)
    running = rows_seen.get("running", 0)
    for ctl, wake in tabs:
        ctl.close()
        wake.close()
    if engine is not None:
        engine.close(timeout=10)
    return {"tabs": n_tabs, "switch_ms": switch * 1000, "net": net, "loop": loop, "click": clicks,
            "rows_per_s": round(rows / elapsed), "tabs_still_running_at_end": running}


# --------------------------------------------------------------------------
# The longest hold of the interpreter
# --------------------------------------------------------------------------


class HoldProbe:
    """A thread that asks for the interpreter every millisecond; the longest
    wait between its turns is the longest stretch something else held it."""

    def __init__(self) -> None:
        self.worst = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        last = time.perf_counter()
        while not self._stop.is_set():
            time.sleep(0.001)
            now = time.perf_counter()
            self.worst = max(self.worst, now - last - 0.001)
            last = now

    def __enter__(self) -> "HoldProbe":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join()


def part_holds(scratch: Path) -> dict:
    """Each operation alone, with the probe running, at the default switch
    interval: the worst wait the probe saw, in ms. A gate cannot pre-empt
    such a hold: only the operation itself can shorten it."""
    from cendat_gui.rowindex import RowIndex, SortKey, build_index, read_column
    from cendat_gui.table_model import fetch_page

    result = load(scratch)
    view = result.view()
    n = view.n_rows
    out: dict = {}

    def held(name, fn, repeat=3):
        worst = []
        for _ in range(repeat):
            with HoldProbe() as probe:
                fn()
            worst.append(probe.worst * 1000)
        out[name] = stats(worst, 1)

    held("idle (the probe alone)", lambda: time.sleep(0.5))
    held("read a key column", lambda: read_column(view, view.columns[5].name))
    held("sort of every row (number)", lambda: build_index(view, sort=[SortKey(view.columns[5].name)]))
    held("sort of every row (text)", lambda: build_index(view, sort=[SortKey("NAME")]))
    index = build_index(view, sort=[SortKey(view.columns[5].name)])
    rng = random.Random(2)
    held("page, 50 columns, contiguous", lambda: [fetch_page(view, RowIndex.identity(n), a, a + PAGE, range(50))
                                                  for a in (rng.randrange(0, n - PAGE) for _ in range(50))])
    held("page, 50 columns, scattered", lambda: [fetch_page(view, index, a, a + PAGE, range(50))
                                                 for a in (rng.randrange(0, n - PAGE) for _ in range(20))])
    folder = scratch / "bench-hold-save"

    def save():
        shutil.rmtree(folder, ignore_errors=True)
        result.save(folder)

    held("save the archive", save, repeat=2)
    shutil.rmtree(folder, ignore_errors=True)
    result.close()

    from cendat.engine import load_result

    held("load the archive", lambda: load_result(archive(scratch)[0]).close(), repeat=2)
    case = big_case(300_000, 150, name="holds")

    def run():
        engine = engine_for(case)
        engine.start(case.query).result(timeout=600).close()
        engine.close()

    held("a run of 300,000 rows (decoding, storing, sealing)", run, repeat=1)
    return out


# --------------------------------------------------------------------------
# The engine's reads for the app, each against the way without it
# --------------------------------------------------------------------------


class _Without:
    """A view without the engine's read by position and ordering: the app
    then reads runs of pages and sorts by itself."""

    def __init__(self, view):
        self._view = view

    def __getattr__(self, name):
        if name in ("take", "order"):
            raise AttributeError(name)
        return getattr(self._view, name)


def interleaved(new, old, inputs) -> dict:
    """``new(x)`` and ``old(x)`` timed alternately for each ``x`` (new, old,
    new, old ...): median and 95th percentile of each and of the paired
    difference (old less new), in ms."""
    a, b = [], []
    for x in inputs:
        t = time.perf_counter()
        new(x)
        a.append((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        old(x)
        b.append((time.perf_counter() - t) * 1000)
    return {"new_ms": stats(a), "old_ms": stats(b), "saved_ms": stats([y - x for x, y in zip(a, b)])}


def part_take(scratch: Path) -> dict:
    from cendat_gui.rowindex import RowIndex
    from cendat_gui.table_model import absent_columns, fetch_page

    result = load(scratch)
    view = result.view()
    n = view.n_rows
    rng = random.Random(17)
    sets = [array_of([rng.randrange(n) for _ in range(PAGE)]) for _ in range(200)]
    out: dict = {"rows": n, "uptime_load": os.getloadavg() if hasattr(os, "getloadavg") else None}
    plain = _Without(view)
    for label, cols in (("8", list(range(4, 12))), ("16", list(range(4, 20))), ("50", list(range(len(view.columns))))):
        absent = absent_columns(view, cols)
        for positions in sets[:5]:  # the same answer both ways
            index = RowIndex(positions, n)
            assert fetch_page(view, index, 0, PAGE, cols, maybe_absent=absent) == fetch_page(
                plain, index, 0, PAGE, cols, maybe_absent=absent)
        out[label] = interleaved(lambda p, c=cols: view.take(p, columns=c),
                                 lambda p, c=cols, a=absent: fetch_page(plain, RowIndex(p, n), 0, PAGE, c, maybe_absent=a),
                                 sets)
    result.close()
    return out


def array_of(values):
    from array import array

    return array("I", values)


def part_trusted(scratch: Path) -> dict:
    from cendat.contracts import Page

    result = load(scratch)
    view = result.view()
    n = view.n_rows
    rng = random.Random(5)
    starts = [rng.randrange(0, n - PAGE) for _ in range(200)]
    trusted = Page.__dict__["_trusted"]

    def checked(cls, start, stop, columns, rows):
        return cls(start=start, stop=stop, columns=columns, rows=rows)

    def new(a):
        view.page(a, a + PAGE)

    def old(a):
        Page._trusted = classmethod(checked)
        try:
            view.page(a, a + PAGE)
        finally:
            Page._trusted = trusted

    out = {"columns": len(view.columns), "consecutive_128": interleaved(new, old, starts)}
    result.close()
    return out


def part_order(scratch: Path) -> dict:
    from cendat_gui.rowindex import SortKey, build_index

    result = load(scratch)
    view = result.view()
    plain = _Without(view)
    out: dict = {}
    for label, key in (("number", view.columns[5].name), ("text", "NAME")):
        assert list(build_index(view, sort=[SortKey(key)]).positions) == list(build_index(plain, sort=[SortKey(key)]).positions)
        out[label] = interleaved(lambda _x, k=key: build_index(view, sort=[SortKey(k)]),
                                 lambda _x, k=key: build_index(plain, sort=[SortKey(k)]), range(3))
        worst = []
        for _ in range(2):
            with HoldProbe() as probe:
                view.order([key])
            worst.append(probe.worst * 1000)
        out[label]["longest_hold_ms"] = round(max(worst), 1)
    result.close()
    return out


def _cancel_after(fn, delay: float) -> tuple:
    """Run ``fn(token)`` on this thread; cancel the token from another
    after ``delay`` s: ``(ms from the cancel to the end, whether it was
    cancelled)``."""
    from cendat.contracts import OperationCancelled
    from cendat.engine import CancelToken

    token = CancelToken()
    at: list = []

    def cancel():
        time.sleep(delay)
        at.append(time.perf_counter())
        token.cancel()

    thread = threading.Thread(target=cancel)
    thread.start()
    try:
        fn(token)
        cancelled = False
    except OperationCancelled:
        cancelled = True
    ended = time.perf_counter()
    thread.join()
    return (round((ended - at[0]) * 1000, 1) if at and cancelled else None), cancelled


def part_pacing(scratch: Path) -> dict:
    from cendat.engine import load_result

    folder, _ = archive(scratch)
    result = load(scratch)
    target = scratch / "bench-pacing-save"
    shutil.rmtree(target, ignore_errors=True)
    out: dict = {}
    calls: list = []
    t = time.perf_counter()
    result.save(target, progress=lambda d, total: calls.append((time.perf_counter(), d, total)))
    out["save_s"] = round(time.perf_counter() - t, 2)
    out["save_progress_calls"] = len(calls)
    out["save_progress_max_per_s"] = _max_rate(calls)
    shutil.rmtree(target, ignore_errors=True)
    calls = []
    t = time.perf_counter()
    load_result(folder, progress=lambda d, total: calls.append((time.perf_counter(), d, total))).close()
    out["load_s"] = round(time.perf_counter() - t, 2)
    out["load_progress_calls"] = len(calls)
    out["load_progress_max_per_s"] = _max_rate(calls)
    save_lat, load_lat = [], []
    for delay in (0.05, 0.2, 0.5, 0.8, 1.0, 1.3):
        ms, done = _cancel_after(lambda tok: result.save(target, cancel=tok), delay)
        assert not target.exists() or not done
        shutil.rmtree(target, ignore_errors=True)
        if ms is not None:
            save_lat.append(ms)
    for delay in (0.05, 0.3, 0.8, 1.5, 2.2, 2.8):
        ms, _done = _cancel_after(lambda tok: load_result(folder, cancel=tok).close(), delay)
        if ms is not None:
            load_lat.append(ms)
    out["save_cancel_to_end_ms"] = stats(save_lat, 1) if save_lat else None
    out["load_cancel_to_end_ms"] = stats(load_lat, 1) if load_lat else None
    result.close()
    return out


def _max_rate(calls: list) -> float:
    """The most progress calls in any one second."""
    times = [c[0] for c in calls]
    best = 0
    for i, t in enumerate(times):
        j = i
        while j < len(times) and times[j] - t < 1.0:
            j += 1
        best = max(best, j - i)
    return best


def part_ids(scratch: Path) -> dict:
    result = load(scratch)
    s = result[0]
    values = []
    for _ in range(20):
        t = time.perf_counter()
        s.geoids(0, 100_000)
        values.append((time.perf_counter() - t) * 1000)
    view = result.view()
    ids = []
    for _ in range(20):
        t = time.perf_counter()
        view.row_ids(0, 100_000)
        ids.append((time.perf_counter() - t) * 1000)
    result.close()
    return {"geoids_100k_ms": stats(values), "row_ids_100k_ms": stats(ids)}


# --------------------------------------------------------------------------
# Running and reporting
# --------------------------------------------------------------------------


def run_part(name: str, scratch: Path) -> dict:
    fn = {
        "pages": part_pages,
        "sort": part_sort,
        "memory": part_memory,
        "holds": part_holds,
        **{name + suffix: (lambda s, kw=kw, loop=loop: part_click(s, loop=loop, **kw))
           for name, kw in (("click_idle", {"n_tabs": 0}), ("click", {}), ("click_switch1ms", {"switch": 0.001}),
                            ("click_net50", {"net": True}), ("click_net50_switch1ms", {"switch": 0.001, "net": True}))
           for suffix, loop in (("", "exec"), ("_poll", "poll"))},
        "click_model": part_click_model,
        "cancel": part_cancel,
        "take": part_take,
        "trusted": part_trusted,
        "order": part_order,
        "pacing": part_pacing,
        "ids": part_ids,
    }[name]
    t = time.perf_counter()
    value = fn(scratch)
    value["part_seconds"] = round(time.perf_counter() - t, 1)
    return value


def summary(report: dict) -> list:
    """(target, budget, median, p95, max) rows of what was measured."""
    rows = []

    def add(target, budget, s, unit=""):
        if s:
            rows.append((target, budget, f"{s['median']}{unit}", f"{s['p95']}{unit}", f"{s['max']}{unit}"))

    pages = report.get("pages", {})
    for kind in ("contiguous", "scattered"):
        for w in ("8", "16", "50"):
            add(f"page 128 rows {kind}, {w} cols", "5 ms", pages.get(f"page_{kind}_{w}_ms"), " ms")
    for w in ("8", "16", "50"):
        if f"required_take_call_{w}_ms" in pages:
            rows.append((f"needed: one take call, {w} cols", "-", f"<= {pages[f'required_take_call_{w}_ms']} ms", "", ""))
    sort = report.get("sort", {})
    for label in ("sort", "sort_desc", "filter", "sort_and_filter", "sort_text"):
        add(f"{label.replace('_', ' ')} 1M rows", "2 s", sort.get(f"{label}_s"), " s")
    add("  of which: read the key column", "-", sort.get("read_key_column_s"), " s")
    add("cancel of a sort answered", "100 ms", sort.get("cancel_answer_ms"), " ms")
    mem = report.get("memory", {})
    if "peak_mib" in mem:
        rows.append(("peak memory, 1M shown + index", "1024 MiB", f"{mem['peak_mib']} MiB", "", ""))
    def counted(c):
        return (f"{c['scheduled']}/{c['posted']}/{c['handled']} sched/posted/handled, "
                f"ran {c['loop_ran_past_end_s']} s past end")

    for part in (*CLICK_PARTS, *(p + "_poll" for p in CLICK_PARTS)):
        r = report.get(part, {})
        if "click" not in r:
            continue
        c = r["click"]
        if not c.get("valid"):
            rows.append((f"{part} INVALID ({counted(c)})", "100 ms", "-", "-", "-"))
            continue
        rows.append((f"{part} ({r['rows_per_s']:,} rows/s, >100 ms: {c['over_100ms']:.1%}, p99 {c['p99']}, "
                     f"{c['answered_per_s']} answered/s, posted late p99 {c['posted_late_ms']['p99']}, {counted(c)})",
                     "100 ms", f"{c['median']} ms", f"{c['p95']} ms", f"{c['max']} ms"))
        w = c["own_wait_ms"]
        rows.append((f"  own wait, not queued (>100 ms: {c['own_wait_over_100ms']:.1%}, p99 {w['p99']})", "100 ms",
                     f"{w['median']} ms", f"{w['p95']} ms", f"{w['max']} ms"))
    for cellrow in report.get("click_model", {}).get("cells", []):
        c = cellrow["click"]
        name = (f"model k={cellrow['k']} {cellrow['gate']} {cellrow['switch_ms']:g}ms {c['loop']}"
                + (f" +{cellrow['beside']}" if cellrow["beside"] else ""))
        if not c.get("valid"):
            rows.append((f"{name} INVALID ({counted(c)})", "100 ms", "-", "-", "-"))
            continue
        name += (f" ({cellrow['rows_per_s']:,} rows/s, >100: {c['over_100ms']:.1%}, p99 {c['p99']}, "
                 f"own wait >100: {c['own_wait_over_100ms']:.1%}, own p99 {c['own_wait_ms']['p99']}, "
                 f"posted late p99 {c['posted_late_ms']['p99']}, {counted(c)})")
        rows.append((name, "100 ms", f"{c['median']} ms", f"{c['p95']} ms", f"{c['max']} ms"))
    for name, s in report.get("holds", {}).items():
        if isinstance(s, dict):
            add(f"hold: {name}", "-", s, " ms")
    add("cancel to end state", "2 s", report.get("cancel", {}).get("cancel_to_end_s"), " s")
    for w in ("8", "16", "50"):
        r = report.get("take", {}).get(w)
        if r:
            add(f"take 128 random rows, {w} cols", "4.4 ms" if w == "50" else "-", r["new_ms"], " ms")
            add(f"  pages and present, {w} cols", "-", r["old_ms"], " ms")
            add("  saved (paired)", "-", r["saved_ms"], " ms")
    r = report.get("trusted", {}).get("consecutive_128")
    if r:
        add("page 128 consecutive, unchecked", "-", r["new_ms"], " ms")
        add("  checked cell by cell", "-", r["old_ms"], " ms")
        add("  saved (paired)", "-", r["saved_ms"], " ms")
    for label in ("number", "text"):
        r = report.get("order", {}).get(label)
        if r:
            add(f"order 1M by {label}: engine (hold {r['longest_hold_ms']} ms)", "0.87 s", r["new_ms"], " ms")
            add("  the app's own", "1.74 s", r["old_ms"], " ms")
    pacing = report.get("pacing", {})
    for kind in ("save", "load"):
        if f"{kind}_s" in pacing:
            rows.append((f"{kind} 1M with progress: {pacing[f'{kind}_progress_calls']} calls, at most "
                         f"{pacing[f'{kind}_progress_max_per_s']} in a second", "-", f"{pacing[f'{kind}_s']} s", "", ""))
            add(f"  {kind}: cancel to end", "50 ms", pacing.get(f"{kind}_cancel_to_end_ms"), " ms")
    ids = report.get("ids", {})
    add("geoids of 100,000 rows", "50 ms", ids.get("geoids_100k_ms"), " ms")
    add("row ids of 100,000 rows", "-", ids.get("row_ids_100k_ms"), " ms")
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--scratch", type=Path, required=True, help="the folder holding result-1m (made if missing)")
    parser.add_argument("--only", default=",".join(PARTS))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--part", help=argparse.SUPPRESS)  # run one part in this process
    args = parser.parse_args(argv)
    args.scratch.mkdir(parents=True, exist_ok=True)
    if args.part:
        print(json.dumps(run_part(args.part, args.scratch)))
        return 0
    folder, built = archive(args.scratch)
    report: dict = {"archive": folder.as_posix(), "built_through_engine_s": None if built is None else round(built, 1),
                    "load_average": os.getloadavg() if hasattr(os, "getloadavg") else None}
    for name in args.only.split(","):
        proc = subprocess.run([sys.executable, __file__, "--scratch", str(args.scratch), "--part", name],
                              capture_output=True, text=True, env=os.environ.copy())
        if proc.returncode != 0:
            report[name] = {"error": proc.returncode, "stderr": proc.stderr[-2000:]}
        else:
            report[name] = json.loads(proc.stdout.strip().splitlines()[-1])
        print(name, "done" if proc.returncode == 0 else f"FAILED ({proc.returncode})", flush=True)
    if args.out:
        args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    rows = summary(report)
    widths = [max(len(str(r[i])) for r in rows + [("target", "budget", "median", "p95", "max")]) for i in range(5)]
    print()
    print(f"load average at start: {report['load_average']}")
    for r in [("target", "budget", "median", "p95", "max")] + rows:
        print("  ".join(str(v).ljust(w) for v, w in zip(r, widths)).rstrip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
