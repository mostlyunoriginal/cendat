"""The cache of what was read from blocks (:mod:`cendat.engine.blocks`).
Internal to engines.

A value is kept under ``(token, number)``: for a section, the token of its
block (:attr:`~cendat.engine.blocks.SealedBlock.token`) and its column's number.
A token is never used again; an ``id()`` would be, once the first object is
gone. When what a block was read from is closed, or collected, its values go
too (:meth:`BlockCache.let_go`): nobody can ask for them any more.

Values are immutable and are shared: a value that is let go stays valid for
whoever holds it. What pinning adds is the count: a value in use is still in
memory, so while anybody has it pinned it is neither let go nor left out of
:attr:`BlockCache.held`."""

from __future__ import annotations

import threading
from collections import OrderedDict, deque
from typing import Any, Hashable, Iterable


class _Entry:
    __slots__ = ("value", "size", "pins", "forgotten")

    def __init__(self, value: Any, size: int) -> None:
        self.value = value
        self.size = size
        self.pins = 0
        self.forgotten = False


#: A table that held this many entries, and now holds less than a quarter of
#: what it did, is made anew: Python keeps a table at its largest size.
_LARGE_TABLE = 256


class BlockCache:
    """Values by key, of at most ``limit`` bytes, the least recently used let
    go first. Every value is pinned when it is handed out, and unpinned once by
    whoever got it (:meth:`unpin`). A value's size, which its reader gives, is
    everything that would be free without the cache: a value that shares
    memory with something else is kept without that part, or counted with it,
    for the cache may be the last to hold it.

    The limit is what is kept for later, not a refusal: values that are pinned
    may pass it together, for they are in use whatever is counted, and what is
    too much goes as soon as it is unpinned. So nobody ever waits here, and a
    limit of 0 keeps nothing.

    **What the limit bounds** is the sizes given for the values that are not in
    use. A size is to take in what an entry costs in the cache's own tables: about
    a hundred bytes, up to four times that after a wide read. Beside the limit
    are those tables while they are small (under 48 KiB for both, whatever is in
    them: :data:`_LARGE_TABLE`), what is pinned, and what readers made of a value
    and still hold.

    One lock, taken for a few steps and for nothing that can wait."""

    def __init__(self, limit: int) -> None:
        if limit < 0:
            raise ValueError("a cache's limit is at least 0 bytes")
        self.limit = limit
        self._lock = threading.Lock()
        self._idle: OrderedDict = OrderedDict()  # not pinned, the least recently used first
        self._pinned: dict = {}
        self._held = 0
        self._most_idle = self._most_pinned = 0  # entries at once, since each table was made
        self._gone: deque = deque()  # tokens let go of, their values still here

    @property
    def held(self) -> int:
        """The bytes of every value held, the pinned ones included."""
        with self._lock:
            self._sweep()
            return self._held

    def __len__(self) -> int:
        with self._lock:
            self._sweep()
            return len(self._idle) + len(self._pinned)

    def pin(self, key: Hashable) -> Any:
        """The value kept under ``key``, pinned; None when there is none (and
        nothing is to be unpinned)."""
        with self._lock:
            self._sweep()
            entry = self._pinned.get(key) or self._idle.pop(key, None)
            if entry is None:
                return None
            self._pinned[key] = entry
            self._most_pinned = max(self._most_pinned, len(self._pinned))
            entry.pins += 1
            return entry.value

    def add(self, key: Hashable, value: Any, size: int) -> Any:
        """Keep ``value``, of ``size`` bytes, and pin it. The value to use:
        this one, or the one another reader put there meanwhile."""
        with self._lock:
            self._sweep()
            entry = self._pinned.get(key) or self._idle.pop(key, None)
            if entry is None:
                entry = _Entry(value, size)
                self._held += size
            self._pinned[key] = entry
            self._most_pinned = max(self._most_pinned, len(self._pinned))
            entry.pins += 1
            self._shrink()
            return entry.value

    def unpin(self, key: Hashable) -> None:
        """One use of ``key`` is over."""
        with self._lock:
            entry = self._pinned[key]
            entry.pins -= 1
            if entry.pins:
                return
            del self._pinned[key]
            if entry.forgotten:
                self._held -= entry.size
            else:
                self._idle[key] = entry
                self._most_idle = max(self._most_idle, len(self._idle))
                self._shrink()
            self._renew()

    def forget(self, keys: Iterable) -> None:
        """Let go of the values of ``keys``: now, or when their last use ends."""
        with self._lock:
            for key in keys:
                entry = self._idle.pop(key, None)
                if entry is not None:
                    self._held -= entry.size
                elif key in self._pinned:
                    self._pinned[key].forgotten = True
            self._renew()

    def let_go(self, tokens: Iterable) -> None:
        """Every value kept under these tokens is to go: at the next use of the
        cache, or :meth:`sweep`. It takes no lock and calls nothing, for it is
        called when an object is collected, at any point of any thread's work:
        inside this very cache too."""
        self._gone.extend(tokens)

    def sweep(self) -> None:
        """Let the values go now whose tokens were let go of."""
        with self._lock:
            self._sweep()

    def _sweep(self) -> None:
        """Called with the lock held."""
        if not self._gone:
            return
        tokens = set()
        while self._gone:  # only this thread takes from it: it has the lock
            tokens.add(self._gone.popleft())
        for key in [k for k in self._idle if k[0] in tokens]:
            self._held -= self._idle.pop(key).size
        for key, entry in self._pinned.items():
            if key[0] in tokens:
                entry.forgotten = True
        self._renew()

    def _renew(self) -> None:
        """Called with the lock held: a table far larger than what is in it is
        made anew. It takes as many steps as are left in it, at most a third of
        those that emptied it."""
        if self._most_pinned >= _LARGE_TABLE and 4 * len(self._pinned) < self._most_pinned:
            self._pinned = dict(self._pinned)
            self._most_pinned = len(self._pinned)
        if self._most_idle >= _LARGE_TABLE and 4 * len(self._idle) < self._most_idle:
            self._idle = OrderedDict(self._idle)
            self._most_idle = len(self._idle)

    def _shrink(self) -> None:
        """Called with the lock held."""
        while self._held > self.limit and self._idle:
            _, entry = self._idle.popitem(last=False)
            self._held -= entry.size
