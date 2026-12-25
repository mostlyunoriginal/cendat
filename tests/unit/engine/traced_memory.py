"""Measuring what a call takes in memory, by ``tracemalloc``, alike whether or
not a tool watches which lines run.

Such a tool (the measuring of coverage) keeps a little for itself when a line
or a branch runs for the first time; so do the interpreter and its garbage
collector, and all of it would be counted with the call's own. So the very call
that is measured is made once before. No bound is wider for it: what a call
takes or leaves behind each time it is made is counted in full, and only what
comes once in a process is not."""

import gc
import tracemalloc
from typing import Any, Callable, Optional


def _made(prepare: Optional[Callable]) -> tuple:
    return () if prepare is None else (prepare(),)


def measured(call: Callable, prepare: Optional[Callable] = None) -> tuple:
    """``(value, peak)``: what ``call()`` returned, and the most memory it held
    at once. ``prepare``: makes the call's argument, anew for each call and
    never counted."""
    call(*_made(prepare))
    given = _made(prepare)
    gc.collect()
    tracemalloc.start()
    try:
        value = call(*given)
        return value, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def left_by(call: Callable, prepare: Optional[Callable] = None) -> tuple:
    """``(value, left)``: what ``call()`` returned, and how much more memory
    is held than before it was made: its value, and whatever else it left
    anywhere. Before means after the same call, its value let go. The argument
    that ``prepare`` makes is counted if it is still held."""
    gc.collect()
    tracemalloc.start()
    try:
        call(*_made(prepare))
        gc.collect()
        before = tracemalloc.get_traced_memory()[0]
        value = call(*_made(prepare))
        gc.collect()
        return value, tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()


def within(figure: int, allowed: int, what: str) -> None:
    """``figure`` bytes are no more than the ``allowed``."""
    assert figure <= allowed, f"{what}: {figure:,} bytes, {allowed:,} allowed"
