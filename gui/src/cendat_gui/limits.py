"""Run a blocking call with a time limit by abandoning it. No Qt imports.

The call runs on a daemon thread. If it has not finished within the limit,
the caller gets ``TimedOut`` at once; the thread is left to finish on its own,
its result is discarded, and ``on_late_result`` (if given) is called with a
late successful result so the caller can undo it. Nothing here waits for an
abandoned thread, and daemon threads never keep the process alive.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


class TimedOut(Exception):
    """The call did not finish within its time limit."""


def call_with_limit(
    func: Callable[[], T],
    limit: float | None,
    *,
    name: str = "cendat-call",
    on_late_result: Callable[[T], object] | None = None,
) -> T:
    lock = threading.Lock()
    done = threading.Event()
    state: dict[str, object] = {"abandoned": False}

    def target() -> None:
        try:
            outcome = ("ok", func())
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            outcome = ("error", exc)
        with lock:
            late = bool(state["abandoned"])
            if not late:
                state["outcome"] = outcome
        done.set()
        if late and outcome[0] == "ok" and on_late_result is not None:
            try:
                on_late_result(outcome[1])  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001 - best effort, nobody is listening
                pass

    threading.Thread(target=target, name=name, daemon=True).start()
    done.wait(limit)
    with lock:
        if "outcome" not in state:
            state["abandoned"] = True
            raise TimedOut(f"no answer within {limit:g} s")
        kind, value = state["outcome"]  # type: ignore[misc]
    if kind == "error":
        raise value  # type: ignore[misc]
    return value  # type: ignore[return-value]
