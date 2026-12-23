"""One tab's controller: its query, its run and its result. No Qt here.

The controller is the only owner of a tab's engine objects. Widgets ask it
for what to show and call its actions; they never hold a run or a result.

**Threads.** Every public method except :meth:`TabController.post_job_done`
and the reader's ``release`` is called on the window's thread. Engine events
arrive on the engine's delivery thread; the callback given to the engine
does one thing: it puts a small message on a bounded queue and requests
*one* wake-up (``request_wakeup``, made thread-safe by the caller, see
:mod:`cendat_gui.wakeup`). The window's thread then calls :meth:`drain`.

**Events are hints.** Progress messages are coalesced (the newest wins);
droppable messages are dropped when the queue is full and counted; a message
that ends a run is never dropped. Each message carries the controller's
instance, the launch number taken before the engine was called and the
run's id; a message of any other launch, or of another run, is ignored. On
every drain, the controller reads the truth from the run itself
(``Run.state``). A waiter thread per launch waits for the run's terminal
state and posts an end message of its own, so the tab reaches its end state
even when the engine's last event never arrives.

**Off the window's thread.** Given an ``executor`` (the app's job runner),
the controller's jobs run on the app's one pool, and a retry is started
there too: ``Engine.retry`` takes a lease and may look at the result's
scope, so only ``Engine.start`` and ``Run.cancel``, which return at once,
are called on the window's thread. The other events of the current run
(attempts, retries scheduled, throttling, notices) come out of the drain in
:attr:`Update.events`, for the tab's log; they are hints like the rest.

**Results.** A finished run's result is collected exactly once: by the
drain, or, when the tab was closed meanwhile, by the waiter thread, which
then closes it. A retry is a new run whose parent is the current result; the
current result stays current until the retry's result replaces it. Readers
(paging, a map, an archive write, an export) hold a :class:`Reader` on a
result; a result is closed only when it is no longer current **and** has no
readers. :meth:`TabController.release_if_idle` releases the current result
under memory pressure, only when nobody reads it.
"""

from __future__ import annotations

import itertools
import os
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from cendat.contracts import CendatError, EventsDropped, Issue, OperationCancelled, Progress, RunFinished, RunState
from cendat.engine import CancelToken, RetrySelector, RunSettings

from .jobs import WAKE_LIMIT  # the app's one bound for a wake-up's work

#: Droppable messages wait in the queue only while fewer than this many do.
QUEUE_CAPACITY = 256

_tab_numbers = itertools.count(1)


class ControllerError(RuntimeError):
    """An action the controller's state does not allow (start while running,
    read a result that is not there, act on a closed tab)."""


class RunNotStarted(ControllerError):
    """A start or retry was cancelled, or the app closed, before the engine
    was asked: the launch ends cancelled, with nothing to show."""


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Message:
    """What crosses from another thread to the window's thread."""

    tab: int
    launch: int
    run_id: Optional[str]
    kind: str  # "event", "progress", "dropped", "end", "job"
    payload: Any = None


class MessageQueue:
    """A bounded queue that never blocks the producer.

    * ``progress`` messages are coalesced: one slot per launch, newest wins;
    * ``end`` and ``job`` messages are always kept (one end per launch, one
      per job: few by construction);
    * other messages are kept while fewer than ``capacity`` wait, else
      dropped and counted.

    :meth:`put` returns whether the caller should request a wake-up: True
    only for the first message after the last :meth:`take_all`, so many
    messages before a drain make one wake-up request."""

    def __init__(self, capacity: int = QUEUE_CAPACITY) -> None:
        self._lock = threading.Lock()
        self._items: deque = deque()
        self._progress: dict = {}  # launch -> newest progress message
        self._capacity = capacity
        self._wake_pending = False
        self.dropped = 0

    def put(self, message: Message) -> bool:
        with self._lock:
            if message.kind == "progress":
                self._progress[message.launch] = message
            elif message.kind in ("end", "job"):
                self._items.append(message)
            elif len(self._items) < self._capacity:
                self._items.append(message)
            else:
                self.dropped += 1
            if self._wake_pending:
                return False
            self._wake_pending = True
            return True

    def take_all(self) -> tuple:
        """Everything waiting, progress last; clears the pending wake-up."""
        with self._lock:
            items = list(self._items) + list(self._progress.values())
            self._items.clear()
            self._progress.clear()
            dropped, self.dropped = self.dropped, 0
            self._wake_pending = False
        return tuple(items), dropped

    def take(self, limit: int) -> tuple:
        """At most ``limit`` messages, oldest first (an end is never skipped:
        it is taken in its turn), the coalesced progress once nothing else
        waits; and whether more remain. While more remain the pending flag
        stays set: the caller asks for exactly one further wake-up."""
        with self._lock:
            taken = [self._items.popleft() for _ in range(min(limit, len(self._items)))]
            more = bool(self._items)
            if not more:
                taken.extend(self._progress.values())
                self._progress.clear()
            dropped, self.dropped = self.dropped, 0
            self._wake_pending = more
        return tuple(taken), dropped, more

    def __len__(self) -> int:
        with self._lock:
            return len(self._items) + len(self._progress)


# --------------------------------------------------------------------------
# Results and readers
# --------------------------------------------------------------------------


class Held:
    """A published result and its bookkeeping. ``result`` is None once it is
    released (closed); ``revision`` is the query revision it belongs to;
    ``digest`` the digest of the query it was run for (what decides whether
    it is current)."""

    def __init__(self, result: Any, revision: int, state: RunState, launch: int, digest: Optional[str] = None) -> None:
        self.result = result
        self.revision = revision
        self.digest = digest
        self.state = state
        self.launch = launch
        self.readers = 0
        self.current = True

    @property
    def released(self) -> bool:
        return self.result is None


class Reader:
    """A hold on a result: while any reader is held the result stays open.
    :meth:`release` may be called from any thread, more than once."""

    def __init__(self, owner: "TabController", held: Held) -> None:
        self._owner = owner
        self._held = held
        self._released = False

    @property
    def result(self) -> Any:
        return self._held.result

    @property
    def revision(self) -> int:
        return self._held.revision

    def release(self) -> None:
        self._owner._release_reader(self)

    def __enter__(self) -> "Reader":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


# --------------------------------------------------------------------------
# Launches and jobs
# --------------------------------------------------------------------------


@dataclass
class _Launch:
    number: int
    revision: int
    retry_of: Optional[Held] = None
    #: The digest of the query the launch runs.
    digest: Optional[str] = None
    run: Any = None
    run_id: Optional[str] = None
    collected: bool = False
    #: A start made off the window's thread (a retry with an executor) that
    #: the engine refused: the drain ends the launch with this error.
    start_error: Optional[BaseException] = None
    #: Cancel was asked for before the run existed.
    cancel_requested: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


class Job:
    """Work on a worker thread over the current result (a sort, an export,
    an archive write). ``cancel`` returns at once; it never waits."""

    def __init__(self, number: int, name: str, token: CancelToken) -> None:
        self.number = number
        self.name = name
        self.token = token
        self.thread: Optional[threading.Thread] = None
        self.done = threading.Event()
        self.value: Any = None
        self.error: Optional[BaseException] = None

    def cancel(self) -> None:
        self.token.cancel()

    @property
    def cancelled(self) -> bool:
        return self.token.cancelled


@dataclass(frozen=True, slots=True)
class Update:
    """What one drain changed, for the window to redraw."""

    progress: Any = None  # the newest Progress event, or None
    dropped: int = 0  # messages or events dropped since the last drain
    ended: Optional[RunState] = None  # the run ended in this drain
    published: bool = False  # a new result became current
    error: Optional[BaseException] = None  # a FAILED run's error, or a refused start
    jobs: tuple = ()  # the jobs that finished
    ignored: int = 0  # messages from another launch or run
    events: tuple = ()  # the current run's other events, in order (hints for a log)


# --------------------------------------------------------------------------
# The controller
# --------------------------------------------------------------------------


class TabController:
    """One tab's query, run and result. See the module docstring."""

    def __init__(self, engine: Any, request_wakeup: Callable[[], None], *, settings: RunSettings = RunSettings(),
                 queue_capacity: int = QUEUE_CAPACITY,
                 archive_writer: Optional[Callable[[Any, Path], Any]] = None,
                 executor: Optional[Callable[[str, Callable[[], None], Callable[[], None]], None]] = None) -> None:
        self._engine = engine
        #: Runs a function off the caller's thread: ``executor(name, fn,
        #: on_abandon)``; ``on_abandon()`` instead of ``fn()`` if it never
        #: runs.
        #: The app passes its job runner's ``execute``, so the controller's
        #: jobs share the app's one pool, and a retry is started off the
        #: window's thread. None: a thread per job, and retries started on
        #: the caller's thread (tests and scripts).
        self._executor = executor
        self._request_wakeup = request_wakeup
        self._settings = settings
        self._queue = MessageQueue(queue_capacity)
        self._lock = threading.RLock()
        #: Writes a result's archive: ``writer(result, folder)``. The app
        #: passes its store's crash-safe writer; the default, the engine's
        #: own ``Result.save``, refuses to overwrite and is for tests and
        #: scripts.
        self._archive_writer = archive_writer or (lambda result, folder: result.save(folder))
        #: The tab's instance: a message from another controller is ignored.
        self.instance = next(_tab_numbers)
        self._launches = itertools.count(1)
        self._jobs_numbers = itertools.count(1)
        self.query: Any = None
        self.revision = 0
        self._digest: Optional[str] = None
        self._launch: Optional[_Launch] = None
        self._held: Optional[Held] = None
        self._retired: list = []  # results no longer current, still read
        self._jobs: dict = {}
        self.closed = False
        self.progress: Any = None
        self.last_state: Optional[RunState] = None
        self.last_error: Optional[BaseException] = None
        self.dropped_events = 0
        self.cancelling = False

    # -- run settings ----------------------------------------------------------

    @property
    def settings(self) -> RunSettings:
        """The run settings the next start or retry is given."""
        return self._settings

    def use_settings(self, settings: RunSettings) -> None:
        """Give ``settings`` to the runs started or retried from now on. A
        run already going keeps the settings it was started with: they are
        handed to the engine at the start and not read again."""
        if not isinstance(settings, RunSettings):
            raise TypeError("use_settings takes a RunSettings value")
        self._settings = settings

    # -- the query -----------------------------------------------------------

    def edit(self, query: Any) -> int:
        """Replace the tab's query; returns the new revision. Never discards
        the result: it now belongs to an earlier revision
        (:attr:`result_is_stale`)."""
        self._check_open()
        self.query = query
        self._digest = None if query is None else query.digest()
        self.revision += 1
        return self.revision

    @property
    def result_is_stale(self) -> bool:
        """The result on screen was run for another query than the tab's:
        their digests differ, or the tab has no query now. An edit that
        comes back to the result's query makes it current again."""
        held = self._held
        if held is None:
            return False
        if held.digest is None:
            return held.revision != self.revision
        return self._digest != held.digest

    # -- reading state -------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._launch is not None and not self._launch.collected

    @property
    def run(self) -> Any:
        launch = self._launch
        return None if launch is None else launch.run

    @property
    def held(self) -> Optional[Held]:
        return self._held

    @property
    def result(self) -> Any:
        held = self._held
        return None if held is None else held.result

    def readers(self) -> int:
        with self._lock:
            return 0 if self._held is None else self._held.readers

    # -- starting, retrying, cancelling --------------------------------------

    def start(self, query: Any = None) -> None:
        """Start a run of ``query`` (or of the tab's query). Returns at once.
        Refused while a run is active: then the only action is
        :meth:`cancel`. A refusal by the engine (malformed query, no key)
        raises it, and nothing is running."""
        self._check_open()
        if self.running:
            raise ControllerError("A run is active in this tab: cancel it first.")
        if query is not None and query is not self.query:
            self.edit(query)
        if self.query is None:
            raise ControllerError("The tab has no query.")
        launch = _Launch(next(self._launches), self.revision, digest=self._digest)
        query, settings = self.query, self._settings
        call = lambda cb: self._engine.start(query, settings=settings, on_event=cb)  # noqa: E731
        if self._executor is None:
            self._begin(launch, call)
        else:
            self._begin_elsewhere(launch, "start", call)

    def retry(self, which: RetrySelector = RetrySelector()) -> None:
        """Start a run that retries what the current result left unresolved.
        The current result stays current until the retry's result is ready."""
        self._check_open()
        if self.running:
            raise ControllerError("A run is active in this tab: cancel it first.")
        held = self._held
        if held is None or held.released:
            raise ControllerError("There is no result to retry.")
        launch = _Launch(next(self._launches), held.revision, retry_of=held, digest=held.digest)
        settings = self._settings
        if self._executor is None:
            self._begin(launch, lambda cb: self._engine.retry(held.result, which=which, settings=settings,
                                                              on_event=cb))
            return
        reader = self.acquire()  # the result stays open until the engine has its lease
        self._begin_elsewhere(launch, "retry",
                              lambda cb: self._engine.retry(reader.result, which=which, settings=settings,
                                                            on_event=cb), reader)

    @property
    def starting(self) -> bool:
        """A start or retry was asked for and the engine has not handed the
        run over yet (it is being prepared on the executor)."""
        launch = self._launch
        return launch is not None and not launch.collected and launch.run is None and launch.start_error is None

    def _begin_elsewhere(self, launch: _Launch, name: str, call: Callable[[Callable], Any],
                         reader: Optional[Reader] = None) -> None:
        """Start a run on the executor: ``Engine.retry`` takes a lease and
        walks what the earlier result owes, and ``Engine.start`` resolves a
        plan, so neither is called on the window's thread. The tab is
        running (``starting``) from now; a refusal, or a start the app never
        got to make, ends the launch through the queue
        (:attr:`_Launch.start_error`). ``reader`` (a retry's hold on the
        result) is released exactly once in every case."""
        self._launch = launch
        self.cancelling = False
        self.progress = None
        callback = self._callback(launch.number)
        released = threading.Lock()

        def let_go() -> None:
            if reader is not None and released.acquire(blocking=False):
                reader.release()

        def refuse(exc: BaseException) -> None:
            launch.start_error = exc
            self._post(Message(self.instance, launch.number, None, "end", None))

        def body() -> None:
            if self.closed or launch.cancel_requested:
                let_go()
                if not self.closed:
                    refuse(RunNotStarted("Cancelled before the run started."))
                return
            try:
                run = call(callback)
            except BaseException as exc:  # noqa: BLE001 - reported through the drain
                refuse(exc)
                return
            finally:
                let_go()
            with launch.lock:
                launch.run = run
                launch.run_id = run.id
                stop = launch.cancel_requested or self.closed
            if stop:
                run.cancel()
            waiter = threading.Thread(target=self._wait_for_end, args=(launch,), daemon=True,
                                      name=f"cendat-tab{self.instance}-run{launch.number}")
            waiter.start()

        def abandon() -> None:
            let_go()
            refuse(RunNotStarted("The app closed before the run started."))

        try:
            self._executor(name, body, abandon)
        except BaseException:
            let_go()
            launch.collected = True
            self._launch = None
            raise

    def _begin(self, launch: _Launch, call: Callable[[Callable], Any]) -> None:
        self._launch = launch
        self.cancelling = False
        self.progress = None
        callback = self._callback(launch.number)
        try:
            run = call(callback)
        except BaseException:
            launch.collected = True
            self._launch = None
            raise
        launch.run = run
        launch.run_id = run.id
        waiter = threading.Thread(target=self._wait_for_end, args=(launch,), daemon=True,
                                  name=f"cendat-tab{self.instance}-run{launch.number}")
        waiter.start()

    def cancel(self) -> None:
        """Ask the run to stop. Returns at once; the end state arrives
        through :meth:`drain`."""
        launch = self._launch
        if launch is None or launch.collected:
            return
        with launch.lock:
            run = launch.run
            if run is None:
                launch.cancel_requested = True
        self.cancelling = True
        if run is not None:
            run.cancel()

    # -- the callback and the waiter (other threads) -------------------------

    def _callback(self, launch: int) -> Callable[[Any], None]:
        tab = self.instance

        def on_event(event: Any) -> None:
            if isinstance(event, Progress):
                kind = "progress"
            elif isinstance(event, RunFinished):
                kind = "end"
            elif isinstance(event, EventsDropped):
                kind = "dropped"
            else:
                kind = "event"
            self._post(Message(tab, launch, getattr(event, "run_id", None), kind, event))

        return on_event

    def _post(self, message: Message) -> None:
        if self._queue.put(message):
            try:
                self._request_wakeup()
            except Exception:  # noqa: BLE001 - a wake-up that cannot be asked for: the waiter posts again
                pass

    def _wait_for_end(self, launch: _Launch) -> None:
        launch.run.wait()
        if self.closed:
            self._collect(launch, discard=True)
            return
        self._post(Message(self.instance, launch.number, launch.run_id, "end", None))
        if self.closed:  # closed between the check and the post: nobody will drain
            self._collect(launch, discard=True)

    # -- the drain (window's thread) -----------------------------------------

    def drain(self) -> Update:
        """Apply what arrived, then read the truth from the run. Called on the
        window's thread once per wake-up; harmless at any other time."""
        messages, dropped, more = self._queue.take(WAKE_LIMIT)
        ignored = 0
        progress = None
        jobs = []
        events = []
        launch = self._launch
        for m in messages:
            if m.tab != self.instance:
                ignored += 1
                continue
            if m.kind == "job":
                jobs.append(m.payload)
                continue
            if launch is None or m.launch != launch.number or (
                    launch.run_id is not None and m.run_id is not None and m.run_id != launch.run_id):
                ignored += 1
                continue
            if m.kind == "progress":
                progress = m.payload
            elif m.kind == "dropped":
                dropped += m.payload.count
            elif m.kind == "event" and m.payload is not None:
                events.append(m.payload)
        if progress is not None:
            self.progress = progress
        self.dropped_events += dropped
        ended = None
        published = False
        error = None
        if not self.closed and launch is not None and launch.start_error is not None and not launch.collected:
            launch.collected = True
            self.cancelling = False
            if isinstance(launch.start_error, RunNotStarted):
                self.last_state = ended = RunState.CANCELLED
                self.last_error = None
            else:
                self.last_state = ended = RunState.FAILED
                self.last_error = error = launch.start_error
        elif not self.closed and launch is not None and launch.run is not None and launch.run.state.terminal:
            outcome = self._collect(launch, discard=False)
            if outcome is not None:
                ended, published, error = outcome
        if more:  # the rest in the next wake-up, asked for once
            try:
                self._request_wakeup()
            except Exception:  # noqa: BLE001 - the waiter posts again
                pass
        return Update(progress=progress, dropped=dropped, ended=ended, published=published, error=error,
                      jobs=tuple(jobs), ignored=ignored, events=tuple(events))

    def _collect(self, launch: _Launch, *, discard: bool) -> Optional[tuple]:
        """Take the finished run's result, exactly once. ``discard``: the tab
        is closed; the result is closed at once."""
        with launch.lock:
            if launch.collected:
                return None
            launch.collected = True
        run = launch.run
        state = run.state
        result = None
        error = None
        try:
            result = run.result(timeout=0)
        except CendatError as exc:
            error = exc
        except TimeoutError:  # not terminal after all: cannot happen once state is terminal
            with launch.lock:
                launch.collected = False
            return None
        if discard:
            self._dispose(result)
            return None
        self.last_state = state
        self.last_error = error
        self.cancelling = False
        published = False
        if result is not None:
            self._publish(Held(result, launch.revision, state, launch.number, launch.digest))
            published = True
        return state, published, error

    def _publish(self, held: Held) -> None:
        with self._lock:
            old, self._held = self._held, held
            to_close = self._retire(old) if old is not None else None
        self._dispose(to_close)

    def _retire(self, held: Held) -> Any:
        """``held`` is no longer current: it is unpublished here (called with
        the lock held) and returned for closing when nobody reads it, else
        closed when its last reader lets go. The caller disposes of what is
        returned after letting go of the lock (:meth:`_dispose`)."""
        held.current = False
        if held.readers == 0:
            result, held.result = held.result, None
            return result
        self._retired.append(held)
        return None

    def _dispose(self, result: Any) -> None:
        """Close a result nobody reads any more. Its cost grows with the
        result, so with an executor it is closed there, never on the
        caller's thread (the window's) and never under the lock."""
        if result is None:
            return
        if self._executor is None:
            _close_quietly(result)
            return
        try:
            self._executor("dispose", lambda: _close_quietly(result), lambda: _close_quietly(result))
        except Exception:  # noqa: BLE001 - the pool is closed: close here rather than leak
            _close_quietly(result)

    # -- readers -------------------------------------------------------------

    def acquire(self) -> Reader:
        """A reader on the current result (for paging, a map, an archive
        write or an export). Raises when there is none."""
        with self._lock:
            held = self._held
            if self.closed or held is None or held.released:
                raise ControllerError("There is no result to read.")
            held.readers += 1
            return Reader(self, held)

    def _release_reader(self, reader: Reader) -> None:
        to_close = None
        with self._lock:
            if reader._released:
                return
            reader._released = True
            held = reader._held
            held.readers -= 1
            if held.readers == 0 and not held.current and held.result is not None:
                to_close, held.result = held.result, None
                if held in self._retired:
                    self._retired.remove(held)
        self._dispose(to_close)

    def release_if_idle(self) -> bool:
        """Under memory pressure: close the current result if nobody reads
        it. Returns whether it did. The tab keeps its revision and state; the
        app reloads the result from the tab's archive when it is shown."""
        with self._lock:
            held = self._held
            if held is None or held.released or held.readers:
                return False
            result, held.result = held.result, None
        self._dispose(result)
        return True

    def adopt(self, result: Any, revision: Optional[int] = None) -> None:
        """Make a result loaded from an archive the current one (after a
        release, or at session restore)."""
        self._check_open()
        if self.running:
            raise ControllerError("A run is active in this tab.")
        held = self._held
        state = held.state if held is not None else RunState.COMPLETED
        try:
            digest = result.query.digest()
        except Exception:  # noqa: BLE001 - a result without its query: by revision, as before
            digest = None
        self._publish(Held(result, self.revision if revision is None else revision, state, 0, digest))

    # -- jobs (sort, export, archive write) ----------------------------------

    def submit(self, name: str, work: Callable[[Any, CancelToken], Any]) -> Job:
        """Run ``work(result, token)`` on a worker thread while holding a
        reader on the current result. Its end is posted as a ``job`` message
        (see :attr:`Update.jobs`)."""
        reader = self.acquire()
        job = Job(next(self._jobs_numbers), name, CancelToken())
        self._jobs[job.number] = job

        def finish() -> None:
            # Exactly once whatever happened: ran, cancelled before it
            # started, refused by the executor, or abandoned at shutdown.
            reader.release()  # a reader lets go once, however often asked
            job.done.set()
            self.post_job_done(job)

        def body() -> None:
            try:
                if job.token.cancelled:
                    raise OperationCancelled(Issue(code="operation.cancelled", message="Cancelled before it started."))
                job.value = work(reader.result, job.token)
            except BaseException as exc:  # noqa: BLE001 - reported to the window
                job.error = exc
            finally:
                finish()

        def abandon() -> None:
            job.token.cancel()
            job.error = OperationCancelled(Issue(code="operation.cancelled", message="The app closed before it started."))
            finish()

        if self._executor is not None:
            try:
                self._executor(name, body, abandon)
            except BaseException:
                self._jobs.pop(job.number, None)
                reader.release()
                job.done.set()
                raise
            return job
        job.thread = threading.Thread(target=body, daemon=True, name=f"cendat-tab{self.instance}-{name}")
        job.thread.start()
        return job

    def post_job_done(self, job: Job) -> None:
        self._jobs.pop(job.number, None)
        if not self.closed:
            self._post(Message(self.instance, 0, None, "job", job))

    def jobs(self) -> tuple:
        return tuple(self._jobs.values())

    def cancel_jobs(self) -> None:
        for job in list(self._jobs.values()):
            job.cancel()

    def export_csv(self, path: Any, **options: Any) -> Job:
        """Write the current result's table to ``path`` as CSV on a worker."""
        cancel_ok = dict(options)

        def work(result: Any, token: CancelToken) -> Any:
            return result.view().to_csv(path, cancel=token, **cancel_ok)

        return self.submit("export", work)

    def save_archive(self, folder: Any) -> Job:
        """Write the current result as the tab's archive at ``folder``, on a
        worker, through the controller's ``archive_writer``. The controller
        does not replace files itself: the app passes its store's writer,
        which writes beside the old archive, swaps it in only once complete,
        and recovers an interrupted swap at start-up. A failure (a full disk)
        is the job's error; the controller stays usable."""
        target = Path(os.fspath(folder)).absolute()
        writer = self._archive_writer

        def work(result: Any, token: CancelToken) -> Any:
            return writer(result, target)

        return self.submit("archive", work)

    # -- closing -------------------------------------------------------------

    def close(self) -> None:
        """Close the tab: cancel its run and jobs (never waiting for them),
        close the current result once nobody reads it, and the run's result
        when it ends. Safe to repeat."""
        if self.closed:
            return
        self.closed = True
        launch = self._launch
        if launch is not None:
            with launch.lock:
                run = launch.run
                if run is None:
                    launch.cancel_requested = True
            if run is not None:
                run.cancel()
                if run.state.terminal:
                    self._collect(launch, discard=True)
        self.cancel_jobs()
        with self._lock:
            held, self._held = self._held, None
            to_close = self._retire(held) if held is not None else None
        self._dispose(to_close)
        self._queue.take_all()

    def _check_open(self) -> None:
        if self.closed:
            raise ControllerError("The tab is closed.")


def _close_quietly(result: Any) -> None:
    if result is None:
        return
    try:
        result.close()
    except Exception:  # noqa: BLE001 - a result that cannot close is not the tab's problem
        pass
