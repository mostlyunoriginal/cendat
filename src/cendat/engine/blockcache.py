"""The cache of what was read from blocks (:mod:`cendat.engine.blocks`).
Internal to engines.

A value is kept under a key that lives as long as what it was read from: for a
section, its block's token and its column's number. Never an ``id()``, which
Python gives to another object once the first is gone.

Values are immutable and are shared: a value that is let go stays valid for
whoever holds it. What pinning adds is the count: a value in use is still in
memory, so while anybody has it pinned it is neither let go nor left out of
:attr:`BlockCache.held`."""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Hashable, Iterable


class _Entry:
    __slots__ = ("value", "size", "pins", "forgotten")

    def __init__(self, value: Any, size: int) -> None:
        self.value = value
        self.size = size
        self.pins = 0
        self.forgotten = False


#: A table that held this many entries and is empty is replaced: emptied, it
#: would keep the memory of its largest size.
_LARGE_TABLE = 1024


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

    @property
    def held(self) -> int:
        """The bytes of every value held, the pinned ones included."""
        with self._lock:
            return self._held

    def __len__(self) -> int:
        with self._lock:
            return len(self._idle) + len(self._pinned)

    def pin(self, key: Hashable) -> Any:
        """The value kept under ``key``, pinned; None when there is none (and
        nothing is to be unpinned)."""
        with self._lock:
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

    def _renew(self) -> None:
        """Called with the lock held: a large table that is empty is let go."""
        if not self._pinned and self._most_pinned >= _LARGE_TABLE:
            self._pinned, self._most_pinned = {}, 0
        if not self._idle and self._most_idle >= _LARGE_TABLE:
            self._idle, self._most_idle = OrderedDict(), 0

    def _shrink(self) -> None:
        """Called with the lock held."""
        while self._held > self.limit and self._idle:
            _, entry = self._idle.popitem(last=False)
            self._held -= entry.size
