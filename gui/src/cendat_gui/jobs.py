"""The app's one job runner. No Qt here.

Everything the app does that can block (a result loaded or saved, the
session restored, a file read, a keychain or engine call other than
``Engine.start``) runs here, never on the window's thread.

* A small, bounded pool of daemon threads takes jobs first come, first
  served. :meth:`JobRunner.submit` returns a :class:`JobHandle` at once.
* Every job gets a :class:`~cendat.engine.CancelToken`; ``work(token)`` is
  expected to look at it between steps. Cancelling never waits.
* A job's outcome (its value, its error, or that it was cancelled) is put on
  a queue, and one wake-up is requested (``request_wakeup``, which the
  window makes thread-safe with a :class:`~cendat_gui.wakeup.Wakeup`). The
  window's thread then calls :meth:`JobRunner.drain`, which calls each
  job's ``on_done`` there. **No Qt signal carries an object from a worker
  thread**: workers only append to the queue and ask for a wake-up.
* Each job may name an :class:`Owner` (a tab, a dialog). Once the owner is
  closed its jobs are cancelled and their ``on_done`` is never called; a
  value they produce anyway is handed to the job's ``on_drop`` (on a worker
  thread), so a result loaded for a tab that has gone is closed, not
  leaked.
* :meth:`JobRunner.execute` runs a function on the pool with no outcome
  (the tab controller's own jobs use it: they report through the
  controller's queue). Its ``on_abandon`` is called instead if the function
  never runs (the runner closed with it still queued), so work that holds
  something (a reader on a result) always lets go of it.
* **Lanes.** The pool has two lanes, each with threads of its own:
  ``general`` (loads, saves, sorts, exports, retries) and ``pages`` (the
  table's page fetches, newest first, so the rows on screen come before
  those scrolled past). Slow work can occupy every general worker and a
  page still loads at once. :meth:`JobRunner.page_executor` is the table
  model's executor: the app has no other pool.
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from concurrent.futures import Future
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

from cendat.engine import CancelToken

log = logging.getLogger("cendat_gui.jobs")

#: Threads in the general lane. Small: the app's own work is a few loads,
#: saves and sorts at a time; a run's requests are the engine's threads.
WORKERS = 4
#: Threads that only fetch pages of a table on screen.
PAGE_WORKERS = 1
#: What one wake-up of the window's thread may spend delivering outcomes:
#: about 8 ms, and at most this many outcomes (the controller's drain uses
#: the same bounds). What is left waits for the next wake-up, asked for once.
WAKE_BUDGET = 0.008
WAKE_LIMIT = 64
GENERAL = "general"
PAGES = "pages"
LANES = (GENERAL, PAGES)


class Owner:
    """Something jobs belong to. :meth:`close` cancels its jobs and makes
    sure none of their ``on_done`` is called afterwards. Safe from any
    thread, more than once."""

    def __init__(self, name: str = "owner") -> None:
        self.name = name
        self._lock = threading.Lock()
        self._closed = False
        self._jobs: set = set()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def _add(self, handle: "JobHandle") -> bool:
        with self._lock:
            if self._closed:
                return False
            self._jobs.add(handle)
            return True

    def _remove(self, handle: "JobHandle") -> None:
        with self._lock:
            self._jobs.discard(handle)

    def handles(self) -> tuple:
        """The jobs of this owner not yet ended."""
        with self._lock:
            return tuple(self._jobs)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            jobs, self._jobs = list(self._jobs), set()
        for handle in jobs:
            handle.cancel()

    def __repr__(self) -> str:
        return f"Owner({self.name!r}, closed={self.closed})"


@dataclass(frozen=True)
class Outcome:
    """How a job ended: ``value``, or ``error``, or ``cancelled``."""

    name: str
    value: Any = None
    error: Optional[BaseException] = None
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and not self.cancelled


class JobHandle:
    """A submitted job. :meth:`cancel` returns at once."""

    def __init__(self, number: int, name: str, owner: Optional[Owner]) -> None:
        self.number = number
        self.name = name
        self.owner = owner
        self.token = CancelToken()
        self.done = threading.Event()
        self.started = threading.Event()
        self.outcome: Optional[Outcome] = None
        self._cleanup: Optional[Callable[[], Any]] = None
        self._cleanup_lock = threading.Lock()

    def run_cleanup(self) -> None:
        """Call the job's ``cleanup`` once (any thread, any number of times)."""
        with self._cleanup_lock:
            cleanup, self._cleanup = self._cleanup, None
        if cleanup is not None:
            try:
                cleanup()
            except Exception:  # noqa: BLE001 - nobody is listening; logged
                log.warning("cleaning up after job %s failed", self.name, exc_info=True)

    def cancel(self) -> None:
        self.token.cancel()

    @property
    def cancelled(self) -> bool:
        return self.token.cancelled

    def __repr__(self) -> str:
        return f"JobHandle({self.number}, {self.name!r}, done={self.done.is_set()})"


_STOP = object()


class PageLane:
    """The table model's executor over the job runner's page lane.

    * ``submit(fn)`` queues ``fn`` (no arguments) and returns a
      :class:`concurrent.futures.Future`. Its ``cancel()`` takes a fetch that
      has not started out of the lane at once; its done-callbacks run in
      every ending: it ran (its result or its error), it was cancelled
      before it started, or the runner closed with it still queued.
      ``submit`` raises ``RuntimeError`` when the runner is closed (a refusal).
    * Calling the lane, ``lane(fn)``, does the same and swallows a refusal:
      the plain-callable executor the table model also accepts.
    """

    def __init__(self, runner: "JobRunner") -> None:
        self._runner = runner

    def submit(self, fn: Callable[[], Any]) -> Future:
        future: Future = Future()

        def body() -> None:
            if not future.set_running_or_notify_cancel():
                return  # cancelled while queued (its callbacks already ran)
            try:
                value = fn()
            except BaseException as exc:  # noqa: BLE001 - handed to the future
                future.set_exception(exc)
            else:
                future.set_result(value)

        def abandoned() -> None:
            future.cancel()  # the runner closed with it queued: its callbacks run

        item = (None, body, abandoned)
        self._runner._queue_page(item)
        runner = self._runner
        future.add_done_callback(lambda f: runner._unqueue_page(item) if f.cancelled() else None)
        return future

    def __call__(self, fn: Callable[[], Any]) -> None:
        try:
            self.submit(fn)
        except RuntimeError:
            pass


class JobRunner:
    """See the module docstring. ``request_wakeup`` may be given later
    (:meth:`set_wakeup`): outcomes that arrive before are kept and announced
    then."""

    def __init__(self, request_wakeup: Optional[Callable[[], None]] = None, *, workers: int = WORKERS,
                 page_workers: int = PAGE_WORKERS, name: str = "cendat-job") -> None:
        if workers < 1 or page_workers < 1:
            raise ValueError("each lane of a job runner needs at least one worker")
        self._request_wakeup = request_wakeup
        self._cond = threading.Condition()
        # lane -> deque of (handle or None, callable, on_abandon or None)
        self._pending: dict = {GENERAL: deque(), PAGES: deque()}
        self._done: deque = deque()  # (handle, on_done, on_drop)
        self._wake_pending = False
        self._numbers = itertools.count(1)
        self._closed = False
        #: How many times a drain left work for the next wake-up (tests), and
        #: a hook called just before it asks (tests hold it at a gate).
        self._rearmed = 0
        self._on_rearm: Optional[Callable[[], Any]] = None
        self._busy = 0
        self._busy_lane = {GENERAL: 0, PAGES: 0}
        self._threads = [threading.Thread(target=self._work, args=(GENERAL,), name=f"{name}-{k + 1}", daemon=True)
                         for k in range(workers)]
        self._threads += [threading.Thread(target=self._work, args=(PAGES,), name=f"{name}-page-{k + 1}", daemon=True)
                          for k in range(page_workers)]
        for thread in self._threads:
            thread.start()
        #: Threads in the pool, for tests that check where work ran.
        self.thread_names = frozenset(t.name for t in self._threads)
        self.page_thread_names = frozenset(t.name for t in self._threads if "-page-" in t.name)

    # ------------------------------------------------------------ wake-ups

    def set_wakeup(self, request_wakeup: Callable[[], None]) -> None:
        with self._cond:
            self._request_wakeup = request_wakeup
            ask = bool(self._done) and not self._wake_pending
            if ask:
                self._wake_pending = True
        if ask:
            self._ask()

    def _ask(self) -> None:
        wake = self._request_wakeup
        if wake is None:
            return
        try:
            wake()
        except Exception:  # noqa: BLE001 - a wake-up that cannot be made: the next one drains this too
            log.debug("wake-up request failed", exc_info=True)

    # ------------------------------------------------------------ submitting

    def submit(self, name: str, work: Callable[[CancelToken], Any], on_done: Optional[Callable[[Outcome], Any]] = None,
               *, owner: Optional[Owner] = None, on_drop: Optional[Callable[[Any], Any]] = None,
               cleanup: Optional[Callable[[], Any]] = None, lane: str = GENERAL) -> JobHandle:
        """Run ``work(token)`` on the pool; ``on_done(outcome)`` is called on
        the window's thread from :meth:`drain`, unless ``owner`` was closed
        meanwhile. Whenever ``on_done`` is not going to be called (the owner
        had gone, at submission or later; the runner closed with the job
        queued, running or finished but not drained), ``on_drop(value)``
        receives a value nobody will see, and ``cleanup()`` is called,
        exactly once: what the job held (a reader on a result) is let go of
        whatever becomes of its widget."""
        handle = JobHandle(next(self._numbers), name, owner)
        handle._cleanup = cleanup
        if owner is not None and not owner._add(handle):
            handle.cancel()
            handle.outcome = Outcome(name, cancelled=True)
            handle.done.set()
            self._drop(handle, on_drop)
            return handle

        def body() -> None:
            handle.started.set()
            if handle.token.cancelled:
                outcome = Outcome(name, cancelled=True)
            else:
                try:
                    value = work(handle.token)
                except BaseException as exc:  # noqa: BLE001 - delivered to on_done
                    outcome = Outcome(name, error=exc, cancelled=handle.token.cancelled)
                else:
                    outcome = Outcome(name, value=value, cancelled=False)
            handle.outcome = outcome
            if owner is not None:
                owner._remove(handle)
            self._finished(handle, on_done, on_drop)
            handle.done.set()

        with self._cond:
            closed = self._closed
            if not closed:
                self._pending[lane].append((handle, body, on_drop))
                self._cond.notify_all()
        if closed:
            handle.outcome = Outcome(name, cancelled=True)
            if owner is not None:
                owner._remove(handle)
            handle.done.set()
            self._drop(handle, on_drop)
        return handle

    def execute(self, name: str, fn: Callable[[], Any], on_abandon: Optional[Callable[[], Any]] = None, *,
                lane: str = GENERAL) -> None:
        """Run ``fn()`` on the pool and report nothing (the caller reports
        through its own queue). ``on_abandon()`` is called instead when the
        runner closes before ``fn`` started. Raises ``RuntimeError`` once
        closed (the caller cleans up itself)."""
        with self._cond:
            if self._closed:
                raise RuntimeError("the job runner is closed")
            self._pending[lane].append((None, fn, on_abandon))
            self._cond.notify_all()

    def page_executor(self) -> "PageLane":
        """The table model's executor: the page lane, newest first (see
        :class:`PageLane`)."""
        return PageLane(self)

    def _queue_page(self, item: tuple) -> None:
        with self._cond:
            if self._closed:
                raise RuntimeError("the job runner is closed")
            self._pending[PAGES].append(item)
            self._cond.notify_all()

    def _unqueue_page(self, item: tuple) -> bool:
        """Take a fetch that has not started out of the lane."""
        with self._cond:
            try:
                self._pending[PAGES].remove(item)
            except ValueError:
                return False
            return True

    def watch(self, name: str, future: Any, on_done: Callable[[Outcome], Any], *, owner: Optional[Owner] = None,
              on_drop: Optional[Callable[[Any], Any]] = None) -> JobHandle:
        """Deliver a :class:`concurrent.futures.Future`'s end like a job's,
        without holding a worker while it is pending (the key provider's
        operations are futures on its own thread)."""
        handle = JobHandle(next(self._numbers), name, owner)
        if owner is not None and not owner._add(handle):
            handle.cancel()
            handle.outcome = Outcome(name, cancelled=True)
            handle.done.set()
            return handle

        def finished(f: Any) -> None:
            if f.cancelled():
                outcome = Outcome(name, cancelled=True)
            else:
                error = f.exception()
                outcome = Outcome(name, error=error) if error is not None else Outcome(name, value=f.result())
            handle.outcome = outcome
            if owner is not None:
                owner._remove(handle)
            self._finished(handle, on_done, on_drop)
            handle.done.set()

        future.add_done_callback(finished)
        return handle

    def _finished(self, handle: JobHandle, on_done: Any, on_drop: Any) -> None:
        with self._cond:
            if self._closed:
                gone = True
            else:
                gone = False
                self._done.append((handle, on_done, on_drop))
                ask = not self._wake_pending and self._request_wakeup is not None
                if ask:
                    self._wake_pending = True
        if gone:
            self._drop(handle, on_drop)
            return
        if ask:
            self._ask()

    @staticmethod
    def _drop(handle: JobHandle, on_drop: Any) -> None:
        """``on_done`` will not be called: hand the value to ``on_drop`` and
        run the job's ``cleanup``."""
        outcome = handle.outcome
        try:
            if on_drop is not None and outcome is not None and outcome.error is None and outcome.value is not None:
                try:
                    on_drop(outcome.value)
                except Exception:  # noqa: BLE001 - nobody is listening; logged
                    log.warning("cleaning up after job %s failed", handle.name, exc_info=True)
        finally:
            handle.run_cleanup()

    # ------------------------------------------------------------ the pool

    def _work(self, lane: str) -> None:
        queue = self._pending[lane]
        while True:
            with self._cond:
                while not queue and not self._closed:
                    self._cond.wait()
                if not queue:
                    return
                # Pages newest first; everything else in order.
                _handle, fn, _abandon = queue.pop() if lane == PAGES else queue.popleft()
                self._busy += 1
                self._busy_lane[lane] += 1
            try:
                fn()
            except BaseException:  # noqa: BLE001 - an execute() whose function raised: logged, the pool goes on
                log.exception("a pool function raised")
            finally:
                # Let go before waiting (and outside the lock: this may free
                # a lot): these names would otherwise keep the last job, and
                # what it read, for as long as this worker is idle.
                _handle = fn = _abandon = None
                with self._cond:
                    self._busy -= 1
                    self._busy_lane[lane] -= 1
                    self._cond.notify_all()

    def busy(self, lane: str = GENERAL) -> int:
        """Workers of ``lane`` running something now."""
        with self._cond:
            return self._busy_lane[lane]

    # ------------------------------------------------------------ the window's side

    def drain(self, budget: float = WAKE_BUDGET, limit: int = WAKE_LIMIT) -> int:
        """Call ``on_done`` for jobs that ended (window's thread), in order,
        for at most ``budget`` seconds and ``limit`` outcomes; if any are
        left, exactly one further wake-up is asked for. An outcome reached is
        handled in full (its clean-up included); none is dropped. Returns
        how many were delivered.

        The wake-up flag stays set for the whole drain, so an outcome that
        arrives meanwhile asks for nothing: it is either reached by this
        drain or seen by the check at its end, which (under the lock)
        either clears the flag or keeps it and asks once."""
        started = time.monotonic()
        delivered = handled = 0
        while True:
            with self._cond:
                if not self._done:
                    self._wake_pending = False
                    return delivered
                if handled >= limit or time.monotonic() - started >= budget:
                    self._wake_pending = True  # stays set: later arrivals ask for nothing more
                    again = True
                else:
                    again = False
                    handle, on_done, on_drop = self._done.popleft()
            if again:
                self._rearmed += 1
                if self._on_rearm is not None:
                    self._on_rearm()
                self._ask()
                return delivered
            handled += 1
            owner = handle.owner
            if owner is not None and owner.closed:
                self.execute_quietly(handle, on_drop)
                continue
            if on_done is not None:
                delivered += 1
                on_done(handle.outcome)

    def execute_quietly(self, handle: JobHandle, on_drop: Any) -> None:
        if on_drop is None and handle._cleanup is None:
            return
        try:
            self.execute(f"drop-{handle.name}", lambda: self._drop(handle, on_drop))
        except RuntimeError:
            self._drop(handle, on_drop)

    @property
    def idle(self) -> bool:
        """No job waiting or running, and no outcome waiting to be drained."""
        with self._cond:
            return not any(self._pending.values()) and not self._busy and not self._done

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """Wait until no job is waiting or running (not for the drain)."""
        with self._cond:
            return self._cond.wait_for(lambda: not any(self._pending.values()) and not self._busy, timeout)

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    def close(self, timeout: float = 0.0) -> bool:
        """Stop taking jobs, cancel those not started, and let the workers
        end; waits up to ``timeout`` for jobs in progress (daemon threads:
        one that does not return never keeps the process alive). Whether
        every worker ended. Safe to call twice."""
        with self._cond:
            self._closed = True
            waiting = [item for lane in LANES for item in self._pending[lane]]
            for lane in LANES:
                self._pending[lane].clear()
            done = list(self._done)
            self._done.clear()
            self._cond.notify_all()
        for handle, _fn, abandon in waiting:
            if handle is not None:
                handle.cancel()
                handle.outcome = Outcome(handle.name, cancelled=True)
                if handle.owner is not None:
                    handle.owner._remove(handle)
                handle.done.set()
                self._drop(handle, abandon)  # for a job, the third member is its on_drop
            elif abandon is not None:
                try:
                    abandon()
                except Exception:  # noqa: BLE001 - closing goes on
                    log.warning("abandoning a queued function failed", exc_info=True)
        for handle, _on_done, on_drop in done:
            self._drop(handle, on_drop)
        for thread in self._threads:
            thread.join(timeout / max(1, len(self._threads)) if timeout else 0)
        return not any(t.is_alive() for t in self._threads)
