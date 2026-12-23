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

and the two byte limits tracked by the account. The transport enforces
``reply_bytes`` while reading. The engine checks it on planned replies.

===================  =====================================================
``bytes_in_flight``  the bodies of table replies held and not yet settled:
                     a data or confirmation reply's from the moment it
                     arrives until its rows are committed or discarded, and
                     a chunk's until its join is settled; and the workspace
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
"""

from __future__ import annotations

import threading
from typing import Any, Hashable, Mapping, Optional, Sequence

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
    asked for and ``left`` how much was left. False in a test."""

    __slots__ = ("limit", "quantity", "asked", "left")

    def __init__(self, quantity: Hashable, asked: int, left: int) -> None:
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

    def set_limit(self, quantity: Hashable, limit: Optional[int]) -> None:
        """Give ``quantity`` (or a family) its own limit."""
        with self._lock:
            self._limits[quantity] = limit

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
                return Refused(q, n, left)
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


# --------------------------------------------------------------------------
# What a limit stops
# --------------------------------------------------------------------------


def limit_issue(limit: str, value: Optional[int] = None) -> Issue:
    """The issue that names a limit that stopped something: code
    ``plan.too_large``, and ``value`` the limit's name; a limit that is a
    setting has ``field="settings"`` and ``path=("budgets", name)``, so an
    app can say which setting to raise."""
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
    if is_setting(limit):
        issue = Issue(code="plan.too_large", field="settings", path=("budgets", limit), value=limit,
                      message=f"{subject} needs {needed:,} {counted}; budgets.{shown_text(limit)} leaves room for "
                              f"{refused.left:,}.")
    else:
        issue = Issue(code="plan.too_large", value=limit,
                      message=f"{subject} needs {needed:,} {counted}; there is room for {refused.left:,}.")
    return PlanLimitError(issue)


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
