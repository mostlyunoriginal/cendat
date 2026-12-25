"""The one permit an engine has for work that holds the interpreter: who may
decode, check, join, assemble or sort now. Internal to engines; a front end
borrows it through :meth:`cendat.engine.Engine.turn`.

Python runs one thread of Python code at a time. Left to the interpreter's own
switching, several busy threads share it unevenly, and a window's thread waits
behind all of them. So such work is done in a **turn** (:class:`Turn`) of the
engine's :class:`Permit`, in short **steps**: at a step the permit goes to the
thread that has waited longest.

**The rules.**

* **One holder, one queue.** Whoever gives the permit up names the next holder,
  the first of the queue, in the same step under the permit's lock. The permit
  is never free while somebody waits, so nobody overtakes the queue.
* **A step hands over by time.** Only when somebody waits, and the hold has
  lasted :data:`SLICE`: work with thousands of tiny steps would otherwise get
  one tiny step for every whole step of its neighbours. With nobody waiting a
  step costs one look.
* **What that promises.** Under continuous contention the order of the queue:
  grants follow the order of entry, and between a waiter's entry and its grant
  every other turn holds at most once. The time a waiter waits is then at most
  the number ahead of it, and the holder, times a slice and one step. That
  leaves out a holder the system has put to sleep, the time it takes to notice
  a dead one (:data:`NET`), and a step nothing bounds (one very long row).
* **Nobody waits for anything while holding.** Not for a network, a file, a
  mailbox, a timer, another thread, a place to send, nor another permit; and no
  caller's function runs, and no attempt is posted. What must do so inside a
  turn does it :func:`aside`; and every call of the engine that may wait puts
  its caller's turn aside for its whole length (:func:`put_down`). Only a leaf lock may be taken: one under which no
  thread waits. :func:`crossing` marks those places, and checks them when
  :data:`CHECKED` is set (the engine's tests set it).
* **Nobody waits for the permit under a lock**: no lock is held across a step,
  the beginning of a turn, or an :func:`aside`, whose end takes the permit
  back. At a step the permit may go to a thread that wants that very lock, and
  then neither goes on. So what is built once and kept (an index) is built
  holding no lock, and only published under one. The engine's tests check
  every step (:data:`LOCKS_HELD`). Nor does anybody wait here while its
  participant on a virtual clock's register is parked
  (:mod:`cendat.engine.clock`): a thread that
  waits here can still make something happen, so it holds time back. The permit
  reads no engine clock and arms no timer.

**A cancel** ends a wait at once. A turn of the engine's own then raises
nothing and goes on **without** the permit: whether its work stops for a
cancel is that work's business (a check stops at its next batch, by its
pacer; the commit of rows and the assembly of a cancelled run's result must be
finished), and must not depend on whether somebody else held the permit. A
turn lent to a front end raises ``OperationCancelled``, and looks at its cancel
at every step.

**A turn has one thread.** The current turn is kept by thread, never in a
context, which another thread could run. Inside a turn, a turn of the same
permit joins it; one of another permit puts it aside for its length.

**Nothing leaks.** A turn is a ``with`` block. A holder whose thread ended
without leaving its block (a generator nobody resumed) is found by the first
waiter, which looks every :data:`NET` seconds.

**The permit is never closed.** An engine's close cancels the tokens of its own
waiters; a front end may still be sorting a result of a closed engine.
"""

from __future__ import annotations

import functools
import threading
import time
import weakref
from collections import deque
from typing import Any, Callable, Iterable, Iterator, Optional, TypeVar, cast

from cendat.contracts import Issue, OperationCancelled

__all__ = ["CHECKED", "Decoding", "LOCKS_HELD", "NET", "Permit", "SLICE", "Turn", "aside", "crossing", "decoding", "held", "outside",
           "permit_of", "put_down", "step", "stepped"]

#: How long, in real seconds, a turn holds the permit before a step hands it to
#: a waiter. Zero: every step does.
SLICE = 0.002
#: How long, in real seconds, a waiter waits before it looks again by itself:
#: at a token that cannot call it, and at whether the holder's thread lives.
NET = 0.25
#: Whether :func:`crossing` checks, and every step that no lock is held. For
#: tests.
CHECKED = False
#: What names the locks of the engine that the calling thread holds. For tests,
#: which put one here that knows; asked only while :data:`CHECKED` is set.
LOCKS_HELD: Callable[[], Iterable] = tuple

#: The states of an outermost turn: it holds the permit; it does not and takes
#: it back at its next step (or never, once an engine's own is cancelled);
#: it is inside :func:`aside`; it is over.
HOLDING, OWED, ASIDE, NEW, ENDED = "holding", "owed", "aside", "new", "ended"

#: A function given back with the same signature.
_Call = TypeVar("_Call", bound=Callable[..., Any])

_local = threading.local()  # .turn: the calling thread's current turn


def _current() -> Optional["Turn"]:
    return getattr(_local, "turn", None)


def _holds_no_lock(what: str) -> None:
    held = tuple(LOCKS_HELD())
    if held:
        raise AssertionError(f"{what} is taken while a lock is held: {', '.join(map(str, held))}")


def _is_set(cancel: Any) -> bool:
    return cancel is not None and bool(cancel.cancelled)


def _cancelled() -> OperationCancelled:
    return OperationCancelled(Issue(code="operation.cancelled", message="The operation was cancelled."))


class _Waiter:
    """A place in the queue. ``granted`` changes once, under the permit's
    lock; ``wake`` is set by the grant, or by the waiter's cancel."""

    __slots__ = ("root", "thread", "wake", "granted")

    def __init__(self, root: "Turn") -> None:
        self.root = root
        self.thread = threading.current_thread()
        self.wake = threading.Event()
        self.granted = False


class Permit:
    """See the module docstring. ``_lock`` is a leaf: under it only the fields
    here change."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queue: deque = deque()
        self._holder: Optional["Turn"] = None
        self._thread: Optional[threading.Thread] = None
        self._grants = 0  # how many times it was given to a turn

    def __repr__(self) -> str:
        thread = self._thread
        return f"Permit(held by {thread.name if thread is not None else 'nobody'}, {len(self._queue)} waiting)"

    @property
    def waiting(self) -> int:
        """How many threads wait."""
        return len(self._queue)

    def turn(self, cancel: Any = None, *, lent: bool = False) -> "Turn":
        """A turn, to be entered with ``with``. ``cancel``: an object with
        ``cancelled``, or None. ``lent``: a front end's, which its cancel ends
        by an exception."""
        return Turn(self, cancel, lent)

    # -- under the lock ---------------------------------------------------------

    def _grant(self, root: Optional["Turn"], thread: Optional[threading.Thread]) -> None:
        self._holder, self._thread = root, thread
        if root is not None:
            self._grants += 1

    def _pass_on(self) -> Optional[threading.Event]:
        """The first of the queue holds from here, or nobody does; the event
        to set once the lock is released."""
        if not self._queue:
            self._grant(None, None)
            return None
        waiter = self._queue.popleft()
        waiter.granted = True
        self._grant(waiter.root, waiter.thread)
        return waiter.wake

    # -- taking and giving ---------------------------------------------------------

    def _give(self, root: "Turn") -> None:
        """``root`` holds no more; nothing when it does not."""
        wake = None
        with self._lock:
            if self._holder is root:
                wake = self._pass_on()
        if wake is not None:
            wake.set()

    def _take(self, root: "Turn", cancel: Any) -> bool:
        """Take the permit for ``root``, waiting in the queue; False when
        ``cancel`` ended the wait."""
        waiter = None
        try:
            with self._lock:
                if self._holder is None or self._holder is root:  # its own: an interrupted taking
                    self._grant(root, threading.current_thread())
                else:
                    waiter = _Waiter(root)
                    self._queue.append(waiter)
            return waiter is None or self._wait(waiter, cancel)
        except BaseException:
            self._withdraw(root, waiter)
            raise

    def _hand_over(self, root: "Turn", cancel: Any) -> bool:
        """``root``, which holds, gives to the first of the queue and queues
        again, in one step; nothing when nobody waits any more."""
        waiter = _Waiter(root)
        try:
            with self._lock:
                if not self._queue:
                    return True
                self._queue.append(waiter)
                wake = self._pass_on()
            wake.set()  # type: ignore[union-attr]
            return self._wait(waiter, cancel)
        except BaseException:
            self._withdraw(root, waiter)
            raise

    def _withdraw(self, root: "Turn", waiter: Optional[_Waiter]) -> None:
        """An exception ended the taking: out of the queue, or, if it was
        granted meanwhile, the permit goes on."""
        root._state = OWED
        wake = None
        with self._lock:
            if waiter is not None and not waiter.granted and waiter in self._queue:
                self._queue.remove(waiter)
            elif self._holder is root:
                wake = self._pass_on()
        if wake is not None:
            wake.set()

    def _wait(self, waiter: _Waiter, cancel: Any) -> bool:
        subscribe = getattr(cancel, "on_cancel", None)
        # The event's own ``set``: a token takes that for a mere wake, which
        # may run on a thread that must not block.
        unlink = subscribe(waiter.wake.set) if subscribe is not None else None
        try:
            while True:
                waiter.wake.clear()
                stop = _is_set(cancel)
                with self._lock:
                    if waiter.granted:
                        return True  # a grant wins; a cancelled holder gives it back as any other does
                    if stop:
                        self._queue.remove(waiter)
                        return False
                if not waiter.wake.wait(NET):
                    self._look_at_the_holder()
        finally:
            if unlink is not None:
                try:
                    unlink()
                except Exception:  # noqa: BLE001 - cleanup never replaces the outcome
                    pass

    def _look_at_the_holder(self) -> None:
        """Pass the permit on when the holder's thread has ended. Whether it
        lives is asked outside the lock; under it, only the very hold that was
        looked at is ended."""
        with self._lock:
            holder, thread, grants = self._holder, self._thread, self._grants
        if thread is None or thread.is_alive():
            return
        wake = None
        with self._lock:
            if self._holder is holder and self._grants == grants:
                wake = self._pass_on()
        if wake is not None:
            wake.set()


class Turn:
    """One thread's use of a permit: a ``with`` block, entered once. Not made
    directly: :meth:`cendat.engine.Engine.turn` lends one."""

    __slots__ = ("permit", "cancel", "lent", "_root", "_state", "_since", "_outer", "_ident")

    def __init__(self, permit: Permit, cancel: Any, lent: bool) -> None:
        self.permit = permit
        self.cancel = cancel
        self.lent = lent
        self._root: "Turn" = self  # the turn that holds for this one
        self._state = NEW  # a root's
        self._since = 0.0
        self._outer: Optional["Turn"] = None
        self._ident = 0

    def __repr__(self) -> str:
        return f"Turn({self._root._state if self._state != ENDED else ENDED})"

    # -- the block ------------------------------------------------------------------

    def __enter__(self) -> "Turn":
        if self._state != NEW:
            raise RuntimeError("a turn is entered once")
        if CHECKED:
            _holds_no_lock("a turn")
        self._ident = threading.get_ident()
        self._outer = outer = _current()
        if outer is not None and outer.permit is self.permit:
            self._root = outer._root
        elif outer is not None:
            outer._put_down()  # another engine's: never wait for one permit while holding another
        try:
            if self._root._state != HOLDING:
                self._acquire()
            elif self.lent and _is_set(self.cancel):
                raise _cancelled()
        except BaseException:
            self._state = ENDED
            if self._root is self:
                self.permit._give(self)
                if outer is not None:
                    outer._pick_up()
            raise
        if self._root is not self:
            self._state = OWED  # it never holds for itself
        _local.turn = self
        return self

    def __exit__(self, *exc: Any) -> None:
        mine = threading.get_ident() == self._ident
        self._state = ENDED
        outer, self._outer = self._outer, None
        if mine:
            _local.turn = outer
        if self._root is not self:
            return
        self.permit._give(self)
        if outer is not None and mine:
            outer._pick_up()

    # -- inside it --------------------------------------------------------------------

    def step(self) -> None:
        """Between two short pieces of the work: the permit goes to another
        thread if one waits and this turn has held it for its slice, and comes
        back in turn. Raises ``OperationCancelled`` when the turn's cancel is
        set."""
        self._check_thread()
        if CHECKED:
            _holds_no_lock("a step")
        self._step()

    def aside(self) -> "_Aside":
        """A ``with`` block during which the turn does not hold the permit:
        for reading or writing a file, or any other wait."""
        self._check_thread()
        return _Aside(False)

    def _check_thread(self) -> None:
        if _current() is not self:
            raise RuntimeError("a turn is used on its own thread, inside its own block, and not while it is aside")

    def _step(self) -> None:
        if self.lent and _is_set(self.cancel):
            raise _cancelled()
        root, permit = self._root, self.permit
        if root._state == HOLDING:
            if not permit._queue or time.perf_counter() - root._since < SLICE:
                return
            root._state = OWED
            self._got(permit._hand_over(root, self.cancel))
        elif not _is_set(self.cancel):
            self._acquire()

    def _acquire(self) -> None:
        if self.lent and _is_set(self.cancel):
            raise _cancelled()
        self._root._state = OWED
        self._got(self.permit._take(self._root, self.cancel))

    def _got(self, granted: bool) -> None:
        """After a wait: the turn holds; or, cancelled, it raises or goes on
        without."""
        root = self._root
        if granted:
            root._state = HOLDING
            root._since = time.perf_counter()
        if not self.lent or not _is_set(self.cancel):
            return
        if granted:
            root._state = OWED
            self.permit._give(root)
        raise _cancelled()

    def _put_down(self) -> None:
        root = self._root
        root._state = ASIDE
        self.permit._give(root)

    def _pick_up(self) -> None:
        """Take the permit back. A cancel ends the wait and is never raised
        here (another exception may be on its way): the next step looks."""
        root = self._root
        root._state = OWED
        if not _is_set(self.cancel) and self.permit._take(root, self.cancel):
            root._state = HOLDING
            root._since = time.perf_counter()


class _Aside:
    """See :func:`aside`. The calling thread has no current turn inside."""

    __slots__ = ("lazy", "_turn")

    def __init__(self, lazy: bool) -> None:
        self.lazy = lazy
        self._turn: Optional[Turn] = None

    def __enter__(self) -> None:
        self._turn = turn = _current()
        if turn is not None:
            if CHECKED and not self.lazy:
                _holds_no_lock("a turn aside, which takes the permit back at its end,")
            _local.turn = None
            turn._put_down()

    def __exit__(self, *exc: Any) -> None:
        turn, self._turn = self._turn, None
        if turn is None:
            return
        _local.turn = turn
        if self.lazy:
            turn._root._state = OWED
        else:
            turn._pick_up()


# --------------------------------------------------------------------------
# On the calling thread's current turn
# --------------------------------------------------------------------------


def step() -> None:
    """A step of the calling thread's current turn; nothing without one."""
    if CHECKED:
        _holds_no_lock("a step")
    turn = getattr(_local, "turn", None)
    if turn is not None:
        turn._step()


def aside(*, lazy: bool = False) -> _Aside:
    """A block during which the calling thread holds no permit; nothing
    without a turn. The permit is taken back at its end, in turn: so the block
    is left only outside every lock. ``lazy``: it is taken back at the turn's
    next step instead, and leaving the block never waits: how a call with a
    time limit of its own keeps it."""
    return _Aside(lazy)


def stepped(items: Iterable, every: int = 64) -> Iterator:
    """``items``, with a step after every ``every``-th: for a loop whose
    pieces are short and many."""
    for i, item in enumerate(items, 1):
        yield item
        if not i % every:
            step()


def outside(call: _Call) -> _Call:
    """``call`` (a function that reads or writes files) with the calling
    thread's turn aside for its length."""

    @functools.wraps(call)
    def calling(*args: Any, **kwargs: Any) -> Any:
        with _Aside(False):
            return call(*args, **kwargs)

    return cast(_Call, calling)


def put_down(call: _Call) -> _Call:
    """``call`` (a function that may wait for the engine: for a run, a fetch,
    a close) with the caller's turn, if it is inside one, aside for its whole
    length: what it waits for may need the permit. The turn takes the permit
    back at its next step (``lazy``), so a time limit given to the call is
    kept."""

    @functools.wraps(call)
    def calling(*args: Any, **kwargs: Any) -> Any:
        with _Aside(True):
            return call(*args, **kwargs)

    return cast(_Call, calling)


def held() -> bool:
    """Whether the calling thread holds a permit now."""
    turn = _current()
    return turn is not None and turn._root._state == HOLDING


def crossing(what: str) -> None:
    """``what`` is about to happen, across which no permit is ever held:
    ``AssertionError`` when one is and :data:`CHECKED` is set."""
    if CHECKED and held():
        raise AssertionError(f"the permit is held across {what}")


# --------------------------------------------------------------------------
# An engine's permit, and what a send is given
# --------------------------------------------------------------------------

_permits: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_permits_lock = threading.Lock()


def permit_of(timers: Any) -> Permit:
    """The permit of everything that shares ``timers``, the one queue of timed
    waits an engine has with its catalog
    (:meth:`cendat.engine.supervisor.Supervisor.timers`): made when first asked
    for."""
    with _permits_lock:
        permit = _permits.get(timers)
        if permit is None:
            permit = _permits[timers] = Permit()
        return permit


class Decoding:
    """What a transport is given as ``SendContext.decoding``:
    :meth:`arrived`, told once the reply has been read, and :meth:`turn`, the
    block to decode it in; and :meth:`receive`, for a transport that can give a
    data reply's body as it arrives. ``arrive`` notes the arrival and says whether the
    reply is still wanted; without it, it is wanted until ``cancel`` is set."""

    __slots__ = ("permit", "cancel", "_arrive", "attempt", "grant", "receiving")

    def __init__(self, permit: Permit, cancel: Any, arrive: Optional[Callable[[Optional[int]], bool]] = None, *,
                 attempt: Any = None, grant: Any = None) -> None:
        self.permit = permit
        self.cancel = cancel
        self._arrive = arrive
        #: The attempt it was made for, and what that was granted, for
        #: whoever takes its reply in (``receiving``, a function of what
        #: :meth:`receive` is given and of this).
        self.attempt, self.grant = attempt, grant
        self.receiving: Optional[Callable[..., Any]] = None

    def receive(self, status: int, headers: Any, **facts: Any) -> Any:
        """What takes the reply in as it arrives, or None: it is read whole
        (:class:`~cendat.contracts.transport.SendContext`)."""
        return None if self.receiving is None else self.receiving(self, status, headers, **facts)

    def arrived(self, received: Optional[int] = None) -> bool:
        """The reply has been read to its end, now: ``received`` bytes of
        body. Whether anybody still wants it: if not, it need not be
        decoded. Never waits: it is called before the connection is given
        back."""
        if self._arrive is not None:
            return self._arrive(received)
        return not _is_set(self.cancel)

    def turn(self) -> Turn:
        """A turn to decode in. It raises nothing for a cancel, which ends
        its wait: a transport does not raise."""
        return self.permit.turn(self.cancel)


def decoding(timers: Any, cancel: Any) -> Decoding:
    """What a sender with no attempt of its own (a catalog's fetch, a boundary
    service's page) puts in ``SendContext.decoding``."""
    return Decoding(permit_of(timers), cancel)
