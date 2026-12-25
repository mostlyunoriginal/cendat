"""The account of a run's counted limits. Internal to engines.

One :class:`Account` per run (and per planning call) holds, for each
counted quantity, its limit, what is used and what is reserved and not yet
used. Every decision about a counted limit is the account's: resolving,
planning, the admission of a send and the expansion of a leaf ask it, and no
other part of the engine keeps a count of its own for the same thing.

The quantities (:data:`COUNTED`, the limits of
:class:`~cendat.contracts.Budgets`):

==============  ==========================================================
``partitions``  every partition of the run's ledger, parents that were
                split and their children alike (a retry's ledger includes
                the partitions it carries from its parent)
``work``        logical work created for this execution: its planned items
                (joins included) and whatever expansion adds; not lookups,
                and not sends
``attempts``    one charge per send accepted by the transport, including
                metadata, lookups, data, confirmations, boundary pages and
                resends. Entry refusal returns the provisional charge
``rows``        data rows held for publication across every set of the run,
                carried rows included
``features``    for each set, the distinct boundary identifiers held with a
                boundary (carried ones included); a quantity per set
==============  ==========================================================

and the two byte limits tracked by the account. A run may take less of the
engine's memory for replies than its budgets say (:func:`allowance`). The
transport enforces ``reply_bytes`` while reading a reply whole. The engine checks it on planned replies.

===================  =====================================================
``bytes_in_flight``  for each send that is out, the most its reply may be,
                     or the window of one read as it arrives
                     (:data:`READ_WINDOW`);
                     the bodies of table replies held and not yet settled:
                     a data or confirmation reply's until its rows are
                     committed or discarded, and
                     a chunk's (or the rows it was read into, as far as there
                     is room) until its join is settled; and the workspace
                     of sealing a segment of stored rows and of joining a
                     leaf's chunks, reserved before it is used
``retained_bytes``   what the run's result holds, as the store counts it
                     (:func:`cendat.engine.store.retained_of`): its rows and
                     the index that places them, the fragments kept for
                     inspection, the boundary features, and what a retry
                     carries from its parent (in full, from the first
                     moment), used once committed; and, reserved, the
                     private storage a reply's rows are written to, in the
                     form they keep, before every check has passed. The
                     result gives back what it holds when it is closed.
===================  =====================================================

and two that are not settings: ``planned_sends``, the ceiling on the sends
an execution may make that its plan states
(:meth:`cendat.contracts.Plan.sends_ceiling`), so the plan's statement is
true by construction; and ``("expansion", work_id)``, the allowance of
expansion of one planned item, shared by everything descended from it.

**Reservation.** :meth:`Account.reserve` reserves several quantities in one
step, all of them or none: it returns a :class:`Reservation` or, when one
quantity does not fit, a :class:`Refused` naming it (the first that does
not fit, in the order the amounts are given). What is reserved counts
against the limit at once. The holder then :meth:`~Reservation.commit` s
what it used and :meth:`~Reservation.release` s what it did not; leaving a
reservation's ``with`` block releases whatever is left, so nothing stays
reserved after the work that asked for it. :meth:`Account.outstanding` is
what is reserved and not yet settled. The account is safe to use from
several threads: each operation holds its lock for its whole decision.

**A reply's body** is counted before it is sent for: the grant of a send
(:mod:`cendat.engine.scheduler`) reserves ``bytes_in_flight`` for the most
the reply may be (or what is left, when nothing else of the run is out), and
shrinks it to the body when that is in. Whoever holds the body then takes that
reservation over (:meth:`Account.hold_body`): it is never made twice.

**The engine's bytes** are a :class:`Promises`: what the replies of every run,
preview and fetch may take of the process at once
(``EngineSettings.bytes_in_flight``).
"""

from __future__ import annotations

import threading
from typing import Any, Hashable, Mapping, NamedTuple, Optional, Sequence

from cendat.contracts import Issue, PlanLimitError
from cendat.contracts.errors import shown_text

#: The counted limits of :class:`~cendat.contracts.Budgets`, as the account
#: names them.
COUNTED = ("partitions", "work", "attempts", "rows", "features")
#: The limits in bytes the account holds (see the module docstring).
BYTES = ("bytes_in_flight", "retained_bytes")
#: The ceiling on an execution's sends that its plan states.
PLANNED_SENDS = "planned_sends"
#: The family of the allowances of expansion, one per planned item.
EXPANSION = "expansion"
#: Each first send promised to an expansion counts against both ceilings.
_SEND = ("attempts", PLANNED_SENDS)

#: What each limit counts, for the texts that name it.
_WHAT = {
    "partitions": "partitions",
    "work": "work items",
    "attempts": "sends",
    "rows": "rows",
    "features": "boundary features",
    PLANNED_SENDS: "sends its plan states",
    EXPANSION: "work added at run time",
    "retained_bytes": "bytes of retained rows",
    "bytes_in_flight": "bytes in flight",
    "reply_bytes": "bytes of one reply",
}


#: The most bytes of a reply read as it arrives that are not rows yet: what is
#: read ahead, or one row of the longest kind and a piece more, and the
#: decompressor's own. What such a reply counts for among the bytes in flight.
READ_WINDOW = 3 * 1024 * 1024 // 2


class Allowance(NamedTuple):
    """What a run may take of the memory for replies, in effect: ``flight``,
    all of them together, and ``ceiling``, what one of them is reserved for
    (and the most of one that is read whole). The limits of its budgets, or
    less where the engine has not that much; which of them the caller gave is
    the budgets' to say (:meth:`~cendat.contracts.Budgets.given`)."""

    flight: int
    ceiling: int


def allowance(budgets: Any, limit: Optional[int]) -> Allowance:
    """What a run with ``budgets`` gets of an engine whose ``limit`` on the
    bytes of every reply is this. All its replies and one more must fit
    (:class:`cendat.engine.scheduler.Waiter`), so that no run waits for room
    there will never be. A limit nobody gave is lowered until they do; when the
    given ones leave no room, ``PlanLimitError``."""
    flight, ceiling = int(budgets.bytes_in_flight), int(budgets.reply_bytes)
    if limit is None or flight + ceiling <= limit:
        return Allowance(flight, ceiling)
    needed = flight + ceiling
    if budgets.given("reply_bytes"):
        flight = 0 if budgets.given("bytes_in_flight") else limit - ceiling
        if flight >= min(ceiling, READ_WINDOW):
            return Allowance(flight, ceiling)
    elif budgets.given("bytes_in_flight"):
        ceiling = limit - flight
        if ceiling >= READ_WINDOW:
            return Allowance(flight, ceiling)
    else:
        ceiling = min(ceiling, max(limit // 5, min(READ_WINDOW, limit // 2)))
        return Allowance(min(flight, limit - ceiling), ceiling)
    raise engine_refusal(needed, limit)


#: On a send's thread: the grant whose reply's body is there to be held.
_OFFERED = threading.local()
_TAKEN: Any = object()


def offer_body(grant: Any) -> None:
    """On this thread, :meth:`Account.hold_body` takes over what ``grant``
    reserved."""
    _OFFERED.grant = grant


def family(quantity: Hashable) -> str:
    """The name of a quantity's limit: the quantity itself, or the first
    part of a quantity that has parts (``("features", 0)`` is a
    ``features`` quantity)."""
    return quantity[0] if isinstance(quantity, tuple) else quantity  # type: ignore[return-value]


def describe(limit: str) -> str:
    """What a limit counts, in words."""
    return _WHAT.get(limit, limit)


def is_setting(limit: str) -> bool:
    """Whether a limit is one of :class:`~cendat.contracts.Budgets` (a
    setting the caller can raise)."""
    return limit in COUNTED or limit in ("retained_bytes", "bytes_in_flight", "reply_bytes")


class Refused:
    """A reservation that did not fit: ``limit`` names the limit (its
    family, :func:`family`), ``quantity`` the quantity, ``asked`` how much was
    asked for and ``left`` how much was left. ``engines``: the limit is not one
    of the run's budgets, but what the engine's own (``EngineSettings.bytes_in_flight``)
    left it (:func:`allowance`). False in a test."""

    __slots__ = ("limit", "quantity", "asked", "left", "engines")

    def __init__(self, quantity: Hashable, asked: int, left: int, *, engines: bool = False) -> None:
        self.engines = engines
        self.quantity = quantity
        self.limit = family(quantity)
        self.asked = asked
        self.left = left

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"Refused({self.quantity!r}, asked={self.asked}, left={self.left})"


class Reservation:
    """Quantities reserved together (:meth:`Account.reserve`). True in a
    test. Use it in a ``with`` block, or :meth:`close` it: whatever is
    neither committed nor released by then is released."""

    __slots__ = ("_account", "_left")

    def __init__(self, account: "Account", amounts: dict) -> None:
        self._account = account
        self._left = amounts

    def __bool__(self) -> bool:
        return True

    @property
    def left(self) -> dict:
        """What is still reserved and not settled, by quantity."""
        with self._account._lock:
            return {q: n for q, n in self._left.items() if n}

    def add(self, amounts: Mapping[Hashable, int]) -> Optional["Refused"]:
        """Reserve ``amounts`` more under this reservation, all or none:
        None when done, else the :class:`Refused` naming the first that
        does not fit (nothing more is reserved then)."""
        return self._account._add(self, amounts)

    def commit(self, amounts: Optional[Mapping[Hashable, int]] = None) -> None:
        """Count ``amounts`` (by default everything left) as used."""
        self._account._settle(self, amounts, used=True)

    def assign_first_sends(self, work_ids: Sequence[str]) -> None:
        """Pass the expansion's reserved sends to the items that will
        make them. Committing the rest then charges only logical work."""
        with self._account._lock:
            if any(self._left[q] != len(work_ids) for q in _SEND):
                raise ValueError("The expansion built a different number of requests than it reserved")
            promises = self._account._first_sends
            if any(wid in promises for wid in work_ids):
                raise ValueError("A first send is already reserved for this work")
            remaining = {q: n for q, n in self._left.items() if q not in _SEND}
            try:
                promises.update(work_ids)
            except BaseException:
                # A set update may have inserted a prefix before failing.
                # The reservation still owns all the sends in this case.
                for wid in work_ids:
                    promises.discard(wid)
                raise
            self._left = remaining

    def refund_send(self) -> None:
        """Undo a dispatch charge refused on entry. The reservation still
        names the counters it committed, one unit of each."""
        with self._account._lock:
            for q in self._left:
                self._account._used[q] -= 1
            self._left.clear()

    def release(self, amounts: Optional[Mapping[Hashable, int]] = None) -> None:
        """Give back ``amounts`` (by default everything left)."""
        self._account._settle(self, amounts, used=False)

    def close(self) -> None:
        self.release()

    def __enter__(self) -> "Reservation":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class Account:
    """The counted limits of one run (see the module docstring).

    ``limits`` maps a quantity, or a family of quantities, to its limit
    (None: no limit). A quantity with parts (``("features", 2)``) is held to
    its own limit when it has one, else to its family's."""

    def __init__(self, limits: Mapping[Hashable, Optional[int]] = ()) -> None:
        self._lock = threading.Lock()
        self._limits: dict = dict(limits)
        self._used: dict = {}
        self._reserved: dict = {}
        # Each id owns one unit of both send counts in _reserved. The
        # first attempt takes those units and a resend must reserve anew.
        self._first_sends: set[str] = set()
        self._engines: set = set()  # the limits that are the engine's

    @classmethod
    def for_budgets(cls, budgets: Any) -> "Account":
        """An account with the counted limits of ``budgets`` and its
        limits in bytes (:data:`BYTES`)."""
        return cls({name: getattr(budgets, name) for name in COUNTED + BYTES})

    # -- reading -------------------------------------------------------------

    def limit(self, quantity: Hashable) -> Optional[int]:
        with self._lock:
            return self._limit(quantity)

    def used(self, quantity: Hashable) -> int:
        with self._lock:
            return self._used.get(quantity, 0)

    def reserved(self, quantity: Hashable) -> int:
        with self._lock:
            return self._reserved.get(quantity, 0)

    def left(self, quantity: Hashable) -> Optional[int]:
        """What can still be reserved (None: no limit)."""
        with self._lock:
            return self._left(quantity)

    def outstanding(self) -> dict:
        """Every quantity reserved and not yet settled, with its amount."""
        with self._lock:
            return {q: n for q, n in self._reserved.items() if n}

    # -- deciding ------------------------------------------------------------

    def set_limit(self, quantity: Hashable, limit: Optional[int], *, engines: bool = False) -> None:
        """Give ``quantity`` (or a family) its own limit. ``engines``: it is what
        the engine's own limit leaves, and is named so when it refuses."""
        with self._lock:
            self._limits[quantity] = limit
            (self._engines.add if engines else self._engines.discard)(quantity)

    def engines(self, limit: str) -> bool:
        """Whether ``limit`` is the engine's and not one of the run's budgets."""
        return limit in self._engines

    def reduce(self, amounts: Mapping[Hashable, int]) -> None:
        """Count ``amounts`` as no longer used: what was used and has been
        let go (a boundary the conflict rule removed)."""
        with self._lock:
            for q, n in amounts.items():
                self._used[q] = max(0, self._used.get(q, 0) - _amount(n))

    def fits(self, amounts: Mapping[Hashable, int]) -> Optional[Refused]:
        """Whether ``amounts`` could be reserved now: None, or the
        :class:`Refused` that :meth:`reserve` would give. Reserves nothing."""
        with self._lock:
            return self._refusal(amounts)

    def reserve(self, amounts: Mapping[Hashable, int]) -> Any:
        """Reserve every amount, or none: a :class:`Reservation`, or a
        :class:`Refused` naming the first quantity that does not fit."""
        with self._lock:
            return self._reserve(amounts)

    def reserve_up_to(self, quantity: Hashable, n: int) -> "Reservation":
        """Reserve ``n`` of ``quantity``, or what is left when that is
        less."""
        with self._lock:
            left = self._left(quantity)
            return self._reserve({quantity: n if left is None else min(n, left)})

    def hold_body(self, nbytes: int) -> Any:
        """Hold a reply's body of ``nbytes`` (``bytes_in_flight``): what its
        send reserved is taken over, on the send's own thread, once; anywhere
        else it is reserved. What is returned has ``release()``; or the
        :class:`Refused`."""
        grant = getattr(_OFFERED, "grant", None)
        if grant is _TAKEN:
            raise RuntimeError("a reply's body is held once")
        held = grant.adopt(self, nbytes) if grant is not None else None
        if held is None:
            return self.reserve({"bytes_in_flight": nbytes})
        if held:
            _OFFERED.grant = _TAKEN
        return held

    def reserve_expansion(self, amounts: dict, sends: int, retiring: Sequence[str]) -> Any:
        """Reserve logical work and all first sends together. A nested
        division replaces any unsent sibling chunks. Transfer their
        reservations only if the whole replacement fits."""
        with self._lock:
            reuse = self._first_sends.intersection(retiring)
            extra = sends - len(reuse)
            held = self._reserve({**amounts, **{q: extra for q in _SEND}})
            if held and reuse:
                self._first_sends.difference_update(reuse)
                for q in _SEND:
                    held._left[q] = sends
            return held

    def reserve_behind(self, amounts: Mapping[Hashable, int], keep: int) -> Optional[Reservation]:
        """Reserve ``amounts`` if ``keep`` more of each would still be left:
        a repeat for a request that goes out behind another, once everything
        that comes before it is provided for. None when not."""
        with self._lock:
            if self._refusal({q: n + keep for q, n in amounts.items()}) is not None:
                return None
            return self._reserve(amounts)

    def promised_send(self, work_id: str) -> bool:
        """Whether the first send of this item is counted already."""
        with self._lock:
            return work_id in self._first_sends

    @property
    def promised_sends(self) -> int:
        """How many first sends are counted already."""
        with self._lock:
            return len(self._first_sends)

    def reserve_send(self, work_id: Optional[str], amounts: dict) -> Any:
        """Take a first send promised to this item, else reserve as usual."""
        with self._lock:
            if work_id is not None and work_id in self._first_sends:
                self._first_sends.remove(work_id)
                return Reservation(self, {q: 1 for q in _SEND})
            return self._reserve(amounts)

    def release_first_sends(self, work_id: Optional[str] = None) -> None:
        """Return an unused first send, or all outstanding ones at run end."""
        with self._lock:
            before = len(self._first_sends)
            if work_id is None:
                self._first_sends.clear()
            else:
                self._first_sends.discard(work_id)
            released = before - len(self._first_sends)
            if released:
                for q in _SEND:
                    self._reserved[q] -= released

    def charge(self, amounts: Mapping[Hashable, int]) -> Optional[Refused]:
        """Reserve and use ``amounts`` in one step: None when it was done,
        else the :class:`Refused` (nothing is charged)."""
        reservation = self.reserve(amounts)
        if not reservation:
            return reservation
        reservation.commit()
        return None

    # -- inside --------------------------------------------------------------

    def _reserve(self, amounts: Mapping[Hashable, int]) -> Any:
        refused = self._refusal(amounts)
        if refused is not None:
            return refused
        taken = {}
        for q, n in amounts.items():
            n = _amount(n)
            self._reserved[q] = self._reserved.get(q, 0) + n
            taken[q] = taken.get(q, 0) + n
        return Reservation(self, taken)

    def _limit(self, quantity: Hashable) -> Optional[int]:
        if quantity in self._limits:
            return self._limits[quantity]
        return self._limits.get(family(quantity))

    def _left(self, quantity: Hashable) -> Optional[int]:
        limit = self._limit(quantity)
        if limit is None:
            return None
        return max(0, limit - self._used.get(quantity, 0) - self._reserved.get(quantity, 0))

    def _refusal(self, amounts: Mapping[Hashable, int]) -> Optional[Refused]:
        asked: dict = {}
        for q, n in amounts.items():
            asked[q] = asked.get(q, 0) + _amount(n)
        for q, n in asked.items():
            left = self._left(q)
            if left is not None and n > left:
                return Refused(q, n, left, engines=family(q) in self._engines)
        return None

    def _add(self, reservation: Reservation, amounts: Mapping[Hashable, int]) -> Optional[Refused]:
        with self._lock:
            refused = self._refusal(amounts)
            if refused is not None:
                return refused
            for q, n in amounts.items():
                n = _amount(n)
                self._reserved[q] = self._reserved.get(q, 0) + n
                reservation._left[q] = reservation._left.get(q, 0) + n
            return None

    def _settle(self, reservation: Reservation, amounts: Optional[Mapping[Hashable, int]], *, used: bool) -> None:
        with self._lock:
            left = reservation._left
            settle = dict(left) if amounts is None else {q: _amount(n) for q, n in amounts.items()}
            for q, n in settle.items():
                if n > left.get(q, 0):
                    raise ValueError(f"settling more of {q!r} than is reserved")
            for q, n in settle.items():
                if not n:
                    continue
                left[q] -= n
                self._reserved[q] -= n
                if used:
                    self._used[q] = self._used.get(q, 0) + n


def _amount(n: Any) -> int:
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ValueError("an amount is a whole number, 0 or more")
    return n


class Part:
    """What one body, or one send that is out, counts for among
    :class:`Promises`. ``amount``: how much."""

    __slots__ = ("_of", "_group", "amount", "_open", "_lingers")

    def __init__(self, of: "Promises", group: Hashable, amount: int) -> None:
        self._of, self._group, self.amount = of, group, amount
        self._open = True
        self._lingers = False

    def set(self, amount: int) -> None:
        """It counts for ``amount`` from here."""
        self._of._change(self, amount, False)

    def close(self) -> None:
        """It counts for nothing any more. Safe to repeat."""
        self._of._change(self, 0, True)

    def linger(self) -> None:
        """Nobody waits for it any more, and it still takes its room: its
        group goes on without it, inside the same promise."""
        self._of._linger(self)


class Promises:
    """Bytes held, and promised, under one ``limit`` (None: no limit).

    A part belongs to a *group*, or to none. A group is what is kept until
    more of the same group has come (the chunks of one join): its first part
    promises the group's worst case, and the group counts for the larger of
    that and what it holds, until nothing is left of it but parts that linger:
    they count for themselves. So while what
    :meth:`fits` is all that is taken, the :attr:`total` never passes the
    limit, and a group with nothing lingering can always take what it was
    promised. Safe to use from several threads."""

    def __init__(self, limit: Optional[int]) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self._plain = 0
        self._groups: dict = {}  # group -> [promise, held, parts, of them lingering]
        #: The largest total there has been.
        self.peak = 0

    @property
    def total(self) -> int:
        """What is held, and promised beyond that."""
        with self._lock:
            return self._total()

    @property
    def held(self) -> int:
        with self._lock:
            return self._plain + sum(g[1] for g in self._groups.values())

    def _total(self) -> int:
        if not self._groups:
            return self._plain
        return self._plain + sum(max(g[0], g[1]) for g in self._groups.values())

    def promised(self, group: Hashable) -> bool:
        """Whether ``group`` holds a promise."""
        with self._lock:
            record = self._groups.get(group) if group is not None else None
            return record is not None and record[0] > 0

    def fits(self, amount: int, group: Hashable = None, promise: int = 0, *, spare: int = 0) -> bool:
        """Whether ``amount`` can be taken, for ``group`` (whose worst case is
        ``promise``) or for none; with ``spare`` more left free when another
        group is promised."""
        if self.limit is None:
            return True
        with self._lock:
            total = self._total()
            if group is None:
                return total + amount <= self.limit
            before, held = self._groups.get(group, (0, 0))[:2]
            more = max(before or promise, held + amount) - max(before, held)
            others = any(g[0] for key, g in self._groups.items() if key != group)
            return total + more + (spare if others else 0) <= self.limit

    def take(self, amount: int, group: Hashable = None, promise: int = 0) -> Part:
        """Count ``amount``, whether or not it :meth:`fits`."""
        with self._lock:
            if group is None:
                self._plain += amount
            else:
                record = self._groups.setdefault(group, [0, 0, 0, 0])
                record[0] = record[0] or promise
                record[1] += amount
                record[2] += 1
            self.peak = max(self.peak, self._total())
            return Part(self, group, amount)

    def _change(self, part: Part, amount: int, close: bool) -> None:
        with self._lock:
            if not part._open:
                return
            by = amount - part.amount
            part.amount = amount
            if part._group is None:
                self._plain += by
            else:
                record = self._groups[part._group]
                record[1] += by
                if close:
                    record[2] -= 1
                    record[3] -= part._lingers
                    self._settle_group(part._group, record)
            part._open = not close
            if by > 0:
                self.peak = max(self.peak, self._total())

    def _linger(self, part: Part) -> None:
        with self._lock:
            if part._open and not part._lingers:
                part._lingers = True
                if part._group is not None:
                    record = self._groups[part._group]
                    record[3] += 1
                    self._settle_group(part._group, record)

    def _settle_group(self, group: Hashable, record: list) -> None:
        if not record[2]:
            del self._groups[group]
        elif record[2] == record[3]:
            record[0] = 0  # only what lingers is left: nothing more is to come for it to wait for


# --------------------------------------------------------------------------
# What a limit stops
# --------------------------------------------------------------------------


#: Where a limit that is the engine's is set, and its words.
_ENGINES = dict(field="settings", path=("engine", "bytes_in_flight"), value="bytes_in_flight")


def engines_reason() -> str:
    """Why a work ended that what the engine left its run stopped."""
    return "What the engine's limit on memory for replies (EngineSettings.bytes_in_flight) leaves a run was reached."


def limit_issue(limit: str, value: Optional[int] = None, *, engines: bool = False) -> Issue:
    """The issue that names a limit that stopped something: code
    ``plan.too_large``, and ``value`` the limit's name; a limit that is a
    setting has ``field="settings"`` and ``path=("budgets", name)``, so an
    app can say which setting to raise. ``engines``: it is the engine's that
    is named (:class:`Refused`)."""
    if engines:
        return Issue(code="plan.too_large", message=f"{engines_reason()} The work it stopped ended limit_exceeded.", **_ENGINES)
    what = shown_text(describe(limit))
    shown = f" of {value:,}" if isinstance(value, int) else ""
    if is_setting(limit):
        return Issue(code="plan.too_large", field="settings", path=("budgets", limit), value=limit,
                     message=f"The run's limit on {what}{shown} (budgets.{shown_text(limit)}) was reached; "
                             "the work it stopped ended limit_exceeded.")
    return Issue(code="plan.too_large", value=limit,
                 message=f"The limit on {what}{shown} was reached; the work it stopped ended limit_exceeded.")


def plan_refusal(refused: Refused, *, what: str = "The plan") -> PlanLimitError:
    """The error of a plan (or a resolution) a limit cannot afford."""
    limit = refused.limit
    needed = refused.asked
    subject = shown_text(what)
    counted = shown_text(describe(limit))
    if refused.engines:
        issue = Issue(code="plan.too_large", **_ENGINES,
                      message=f"{subject} needs {needed:,} {counted}; the engine's limit (EngineSettings.bytes_in_flight) leaves a run "
                              f"room for {refused.left:,}.")
    elif is_setting(limit):
        issue = Issue(code="plan.too_large", field="settings", path=("budgets", limit), value=limit,
                      message=f"{subject} needs {needed:,} {counted}; budgets.{shown_text(limit)} leaves room for "
                              f"{refused.left:,}.")
    else:
        issue = Issue(code="plan.too_large", value=limit,
                      message=f"{subject} needs {needed:,} {counted}; there is room for {refused.left:,}.")
    return PlanLimitError(issue)


def engine_refusal(needed: int, limit: int, *, what: str = "The run") -> PlanLimitError:
    """The error of what the engine's own limit on bytes in flight could
    never hold, however long it waited."""
    return PlanLimitError(Issue(
        code="plan.too_large", field="settings", path=("engine", "bytes_in_flight"), value="bytes_in_flight",
        message=f"{shown_text(what)} may need {needed:,} bytes for replies at once; the engine's limit for every run together "
                f"(EngineSettings.bytes_in_flight) is {limit:,}. Raise it, or lower budgets.reply_bytes or "
                "budgets.bytes_in_flight."))


def admit_plan(account: Account, plan: Any, retries: int, *, listings: int = 0) -> None:
    """Charge an execution's plan to the run's account before anything of
    it is sent: its partitions (the whole ledger it plans over) and its
    planned work, and check that its first sends fit what is left of
    ``attempts``. Then the plan's ceiling on sends
    (:meth:`~cendat.contracts.Plan.sends_ceiling` with ``retries``) becomes
    the limit ``planned_sends``. Raises :class:`PlanLimitError` naming the
    limit when the plan does not fit; nothing is charged then."""
    sends = plan.estimates.requests_exact
    refused = account.fits({"attempts": sends})
    if refused is None:
        # The walk and the partition ledger are separately bounded. A
        # named place becomes a child partition on a split, so summing
        # the two counts would charge those children a second time.
        cost = listings + sum(1 + len(p.expect) for p in plan.partitions if p.split_from is None)
        refused = account.fits({"partitions": cost})
    if refused is None:
        refused = account.charge({"partitions": len(plan.partitions), "work": len(plan.work)})
    if refused is not None:
        raise plan_refusal(refused)
    account.set_limit(PLANNED_SENDS, plan.sends_ceiling(retries))
