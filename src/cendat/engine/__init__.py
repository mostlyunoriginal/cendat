"""The engine: what front ends hold while a query runs, and its results.

* :class:`Engine`: the interface every engine implements (the reference
  engine in :mod:`cendat.testing`, and the production engine).
* :class:`Run`: the handle of one run, with its state machine;
  :class:`RunControl` is the engine's side of it.
* :class:`EventDispatcher`: delivers a run's events to its callback.
* :class:`Credential` and :class:`CancelToken`.
* :mod:`cendat.engine.ledger`: operations on the ledger of partitions.
* :class:`StoredResult` and its readers; :func:`load_result` and
  :func:`archive_info` for saved results.

This package imports only the standard library and :mod:`cendat.contracts`.
"""

from __future__ import annotations

from . import ledger
from .archive import archive_info, estimate_archive_bytes, load_result, save_result
from .base import Engine, EventCallback
from .clock import Clock, VirtualClock
from .credential import CancelToken, Credential
from .dispatch import EventDispatcher
from .run import Run, RunControl, legal_transition
from .store import (
    Segment,
    StoredFragment,
    StoredGeometry,
    StoredResult,
    StoredSet,
    StoredView,
    effective_columns,
    encode_column,
)

__all__ = [
    "CancelToken",
    "Clock",
    "Credential",
    "Engine",
    "EventCallback",
    "EventDispatcher",
    "Run",
    "RunControl",
    "Segment",
    "StoredFragment",
    "StoredGeometry",
    "StoredResult",
    "StoredSet",
    "StoredView",
    "VirtualClock",
    "archive_info",
    "effective_columns",
    "encode_column",
    "estimate_archive_bytes",
    "ledger",
    "legal_transition",
    "load_result",
    "save_result",
]
