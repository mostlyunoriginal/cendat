"""Catalog reads for the query pane. No Qt here.

What the pane reads from the engine's catalog: the product list as
families (``("products",)``), a product's levels (``("levels", dataset,
vintage)``: LevelRef values) and its variables with its groups, as a
search form (``("variables", dataset, vintage)``: a
:class:`~.suggest.VariableIndex`). Every read is a job on the context's job
runner, never on the window's thread, cancellable, and delivered on the
window's thread to whoever still wants it.

* **Cache.** Values are kept by ``(catalog generation, what)`` in a cache
  bounded by count (least recently used out first). A read that finds a
  new generation drops what was kept of the old one. Nothing more of the
  catalog is kept here than those small forms: the catalog keeps its own
  documents.
* **Who wants what.** A wanter (a tab's compile, a tab's pane) says the
  whole set it wants (:meth:`Reads.want`); a read nobody wants any more is
  cancelled. Arrivals are told to the wanters that still want them.
* **Failures.** A failed read is not remembered as a value; its reason is
  kept for the pane to show, and it is read again on the next need (a want
  with ``retry=True``: an edit or a keystroke), never in a loop.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Any, Callable, Optional

from cendat.contracts import ProductRef

from .suggest import VariableIndex, families

log = logging.getLogger("cendat_gui.draft.reads")

#: How many values the cache keeps.
CACHE_LIMIT = 48


def read_value(catalog: Any, key: tuple, token: Any) -> Any:
    """The value of one read (on a worker)."""
    kind = key[0]
    if kind == "products":
        return families(catalog.products(cancel=token))
    product = ProductRef(dataset=key[1], vintage=key[2])
    if kind == "levels":
        return tuple(r.level for r in catalog.levels(product, cancel=token))
    if kind == "variables":
        variables = catalog.variables(product, cancel=token)
        groups = catalog.groups(product, cancel=token)
        return VariableIndex(variables, groups, cancel=token)
    raise ValueError(f"not a read: {kind!r}")


class Reads:
    """See the module docstring. ``catalog()`` gives the engine's catalog
    (called on a worker only)."""

    def __init__(self, jobs: Any, catalog: Callable[[], Any], *, limit: int = CACHE_LIMIT) -> None:
        self._jobs = jobs
        self._catalog = catalog
        self._limit = limit
        self.generation: Optional[int] = None
        self._cache: OrderedDict = OrderedDict()
        self._inflight: dict = {}  # key -> job handle
        self._wants: dict = {}  # wanter -> (set of keys, on_arrival)
        self.failed: dict = {}  # key -> the reason, until read again
        self.reads_started = 0  # for tests

    # -- the window's side ------------------------------------------------------------

    def get(self, key: tuple) -> Any:
        """The value kept for ``key``, or None."""
        value = self._cache.get(key)
        if value is not None:
            self._cache.move_to_end(key)
        return value

    def pending(self, key: tuple) -> bool:
        return key in self._inflight

    def want(self, wanter: Any, keys: Any, on_arrival: Optional[Callable[[tuple], Any]] = None, *,
             retry: bool = False) -> None:
        """``wanter`` now wants exactly ``keys``: what is not kept is read
        (a key whose last read failed only when ``retry``), and reads nobody
        wants any more are cancelled."""
        keys = set(keys)
        if keys:
            previous = self._wants.get(wanter)
            self._wants[wanter] = (keys, on_arrival if on_arrival is not None else (previous[1] if previous else None))
        else:
            self._wants.pop(wanter, None)
        for key in keys:
            if key in self._cache or key in self._inflight:
                continue
            if key in self.failed and not retry:
                continue
            self._start(key)
        self._cancel_unwanted()

    def retry(self, keys: Any) -> None:
        """Read ``keys`` again (a "Try again"): their failures are dropped
        and those still wanted are read."""
        for key in keys:
            self.failed.pop(key, None)
            if key in self._wanted() and key not in self._cache and key not in self._inflight:
                self._start(key)

    def forget(self, wanter: Any) -> None:
        """``wanter`` wants nothing (its tab closed)."""
        self._wants.pop(wanter, None)
        self._cancel_unwanted()

    def _wanted(self) -> set:
        out: set = set()
        for keys, _ in self._wants.values():
            out |= keys
        return out

    def _cancel_unwanted(self) -> None:
        wanted = self._wanted()
        for key, handle in list(self._inflight.items()):
            if key not in wanted:
                handle.cancel()
                del self._inflight[key]

    def _start(self, key: tuple) -> None:
        self.failed.pop(key, None)
        catalog = self._catalog

        def work(token: Any) -> tuple:
            cat = catalog()
            generation = cat.generation
            return generation, read_value(cat, key, token)

        self.reads_started += 1
        handle = None

        def done(outcome: Any) -> None:
            if self._inflight.get(key) is not handle:
                return  # cancelled or replaced: nobody waits for this one
            del self._inflight[key]
            if outcome.cancelled:
                return
            if outcome.error is not None:
                from ..errors import failure_at_field

                self.failed[key] = failure_at_field(outcome.error)
                log.info("a catalog read failed: %s", self.failed[key])
            else:
                generation, value = outcome.value
                if self.generation is None or generation > self.generation:
                    self._cache.clear()
                    self.generation = generation
                if generation == self.generation:  # an older generation's value is not kept
                    self._cache[key] = value
                    while len(self._cache) > self._limit:
                        self._cache.popitem(last=False)
            for wanter, (keys, on_arrival) in list(self._wants.items()):
                if key in keys and on_arrival is not None:
                    on_arrival(key)

        try:
            handle = self._jobs.submit("catalog read", work, done)
        except RuntimeError:
            return
        self._inflight[key] = handle

    def close(self) -> None:
        for handle in self._inflight.values():
            handle.cancel()
        self._inflight.clear()
        self._wants.clear()
