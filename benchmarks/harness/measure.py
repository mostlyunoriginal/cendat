"""Measuring one benchmark case.

A case is measured in its own interpreter (``run.py`` starts a worker process per
case) so that the process-wide high-water mark of resident memory belongs to that
case alone. Within the worker:

1. ``prepare()`` once: generate inputs (not measured). Max RSS is read afterwards.
2. Optionally one warm-up run (fills the fake transport's response cache and pays
   one-time import costs), not recorded.
3. ``repeats`` timed runs. Each run calls ``setup()`` (not timed; requests made
   there are reported as ``setup_requests``), then ``run()``, timed with
   ``time.perf_counter``, then the case's ``teardown`` if it has one (not timed:
   it closes the helpers and results a 1.0 run made). Live threads are sampled
   every millisecond.
4. One more run under ``tracemalloc`` for the peak of Python-level allocations.
   It is separate because tracemalloc slows allocation-heavy Python code by a
   large and implementation-dependent factor; timing it would favour code that
   allocates in native libraries.

Metrics:

* ``wall_s.best`` / ``wall_s.median``: over the timed runs.
* ``tracemalloc_peak_mb``: peak of memory allocated through Python's allocator
  during ``run()``. Buffers allocated natively (Arrow / Polars, NumPy data) are
  not seen, which is why RSS is reported too.
* ``rss_mb.after_prepare`` / ``rss_mb.peak``: ``getrusage`` max RSS of the worker
  (a high-water mark, so ``peak - after_prepare`` is a lower bound on what the
  runs added). ``null`` where ``resource`` is unavailable (Windows).
* ``requests``: HTTP requests by endpoint kind during one ``run()``.
* ``peak_threads``: most live Python threads seen (sampled every millisecond)
  during any timed run, including the main thread and excluding the sampler.
* ``threads_started``: exact number of ``Thread.start()`` calls during one timed
  run (counts the short-lived threads that sampling can miss).
* ``loadavg``: ``os.getloadavg()`` (1, 5 and 15 minutes) when the case started
  and when it ended, so that a number measured on a busy machine is
  recognisable as such (``null`` where unavailable).
* ``status`` / ``error``: a run that raises (1.0's ``IncompleteResultError``
  included: its ``get_data`` is called with ``strict="all"``), or makes a request
  the fake transport cannot answer, is an error; so, for a package that reports
  failures only by printing (0.x, ``case.printed_errors``), is a printed line
  starting with "❌". ``error`` holds the phase, the exception type
  (``UnexpectedRequest`` when the fake refused a request, whatever the client
  then raised; ``PrintedError`` for a printed one) and the first line of the
  message.
"""

import contextlib
import io
import os
import statistics
import sys
import threading
import time
import tracemalloc
from typing import Dict, List, Optional

try:
    import resource
except ImportError:  # Windows
    resource = None


def load_average() -> Optional[List[float]]:
    """``os.getloadavg()`` rounded, or ``None`` where it is unavailable."""
    try:
        return [round(v, 2) for v in os.getloadavg()]
    except (AttributeError, OSError):
        return None


def max_rss_mb() -> Optional[float]:
    """Max resident set size of this process so far, in MiB."""
    if resource is None:
        return None
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports KiB, macOS bytes.
    return round(rss / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


class ThreadSampler:
    """Samples ``threading.active_count()`` in a background thread, and counts
    every ``Thread.start()`` exactly (``started``), since short-lived pool threads
    can come and go between samples."""

    def __init__(self, interval: float = 0.001):
        self.interval = interval
        self.peak = 0
        self.started = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._original_start = threading.Thread.start
        self._thread = threading.Thread(target=self._loop, name="bench-sampler", daemon=True)

    def _loop(self):
        while not self._stop.is_set():
            self.peak = max(self.peak, threading.active_count() - 1)
            self._stop.wait(self.interval)

    def __enter__(self):
        self.peak = threading.active_count()
        sampler, original = self, self._original_start

        def counting_start(thread, *args, **kwargs):
            with sampler._lock:
                sampler.started += 1
            return original(thread, *args, **kwargs)

        original(self._thread)  # the sampler itself is not counted
        threading.Thread.start = counting_start
        return self

    def __exit__(self, *exc):
        threading.Thread.start = self._original_start
        self._stop.set()
        self._thread.join()
        return False


@contextlib.contextmanager
def captured_output():
    """Capture everything printed to stdout / stderr, from any thread."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        yield buffer


def printed_errors(text: str, limit: int = 5) -> List[str]:
    """Distinct lines starting with the package's error marker."""
    seen: List[str] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("❌") and line not in seen:
            seen.append(line[:300])
            if len(seen) >= limit:
                break
    return seen


class CaseError(Exception):
    """A run failed: carries the phase and the original exception summary."""

    def __init__(self, phase: str, exc_type: str, message: str):
        super().__init__(f"{phase}: {exc_type}: {message}")
        self.phase, self.exc_type, self.message = phase, exc_type, message


def first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0][:300] if text else ""


def measure_case(case, transport=None, repeats: int = 3, warmup: bool = False) -> Dict:
    """Measure ``case`` (a ``scenarios.Case``) and return its result dict.

    ``transport`` is a ``FakeCensus`` / ``CountingTransport`` or ``None``; it is
    entered for the whole measurement and its counters are read per run.
    """
    result: Dict = {
        "scenario": case.scenario,
        "case": case.name,
        "description": case.description,
        "params": case.params,
        "status": "ok",
        "repeats": repeats,
        "warmup": warmup,
        "loadavg": {"start": load_average(), "end": None},
    }
    phase = "prepare"
    runs: List[float] = []
    peak_threads = 0
    threads_started = 0
    requests_seen: List[Dict[str, int]] = []
    outputs = []
    try:
        prepared = case.prepare()
        result["rss_mb"] = {"after_prepare": max_rss_mb(), "peak": None}
        with transport if transport is not None else contextlib.nullcontext():

            def one_run(timed: bool, traced: bool):
                nonlocal peak_threads, threads_started
                if transport is not None:
                    transport.reset()
                with captured_output() as out:
                    ctx = case.setup(prepared)
                setup_errors = printed_errors(out.getvalue()) if case.printed_errors else []
                if setup_errors:
                    raise CaseError(phase + "/setup", "PrintedError", setup_errors[0])
                setup_requests = transport.snapshot() if transport is not None else {}
                if transport is not None:
                    transport.reset()
                sampler = ThreadSampler() if timed else contextlib.nullcontext()
                value = None
                try:
                    with captured_output() as out:
                        if traced:
                            tracemalloc.start()
                            tracemalloc.reset_peak()
                        with sampler:
                            start = time.perf_counter()
                            value = case.run(ctx)
                            elapsed = time.perf_counter() - start
                        traced_peak = tracemalloc.get_traced_memory()[1] if traced else None
                        if traced:
                            tracemalloc.stop()
                finally:
                    # Release what the run made even when it raised: a 1.0
                    # helper left open keeps its engine's threads.
                    if case.teardown is not None:
                        with captured_output():
                            case.teardown(ctx, value)
                if timed:
                    peak_threads = max(peak_threads, sampler.peak)
                    threads_started = max(threads_started, sampler.started)
                text = out.getvalue()
                errors = printed_errors(text) if case.printed_errors else []
                if transport is not None and transport.unexpected:
                    raise CaseError(phase, "UnexpectedRequest", transport.unexpected[0])
                if errors:
                    raise CaseError(phase, "PrintedError", errors[0])
                counts = transport.snapshot() if transport is not None else {}
                return value, elapsed, counts, setup_requests, traced_peak, text

            if warmup:
                phase = "warmup"
                one_run(timed=False, traced=False)
            phase = "timed"
            value = None
            for _ in range(repeats):
                value, elapsed, counts, setup_requests, _, text = one_run(True, False)
                runs.append(elapsed)
                requests_seen.append(counts)
                outputs.append(text)
            phase = "tracemalloc"
            _, _, _, _, traced_peak, _ = one_run(False, True)
        result["wall_s"] = {
            "best": min(runs),
            "median": statistics.median(runs),
            "runs": runs,
        }
        result["tracemalloc_peak_mb"] = round(traced_peak / (1024 * 1024), 2)
        result["requests"] = requests_seen[0] if requests_seen else {}
        result["requests_total"] = sum(result["requests"].values())
        result["requests_stable"] = all(r == requests_seen[0] for r in requests_seen)
        result["setup_requests"] = setup_requests
        result["peak_threads"] = peak_threads
        result["threads_started"] = threads_started
        result["headline"] = case.headline(result, value) if case.headline else {}
    except CaseError as exc:
        result["status"] = "error"
        result["error"] = {"phase": exc.phase, "type": exc.exc_type, "message": exc.message}
    except BaseException as exc:  # record everything, including UnexpectedRequest
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        result["status"] = "error"
        if transport is not None and getattr(transport, "unexpected", None):
            # The request the fake refused is the cause, whatever the client
            # made of the refusal (1.0: an incomplete result).
            result["error"] = {
                "phase": phase,
                "type": "UnexpectedRequest",
                "message": transport.unexpected[0][:300],
                "raised": f"{type(exc).__name__}: {first_line(exc)}",
            }
        else:
            result["error"] = {
                "phase": phase,
                "type": type(exc).__name__,
                "message": first_line(exc),
            }
    if runs and "wall_s" not in result:
        result["wall_s"] = {"best": min(runs), "median": statistics.median(runs), "runs": runs}
    result.setdefault("rss_mb", {"after_prepare": None, "peak": None})
    result["rss_mb"]["peak"] = max_rss_mb()
    result["loadavg"]["end"] = load_average()
    return result
