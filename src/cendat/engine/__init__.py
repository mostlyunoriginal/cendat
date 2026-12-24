"""The engine: what a front end holds while a query runs, and its results.

What a front end needs, and nothing else:

* :class:`Engine`: the interface the engine implements;
  :data:`EventCallback` is the type of its ``on_event``.
* :class:`Run` and :class:`RunState`: the handle of one run and its states.
* :class:`Credential` and :class:`CancelToken`.
* :class:`HttpTransport`: the transport that sends an engine's requests to
  the Census services over HTTP (:mod:`cendat.engine.http`).
* :class:`MetadataCatalog`: the catalog that reads the Census metadata
  through a transport, shares each fetch among everyone who asks, and lists
  and searches it (:mod:`cendat.engine.catalog`); :class:`CatalogScan`, the
  short-lived reader of the same metadata a bulk consumer walks one product
  at a time (``engine.catalog_scan()``), and :class:`ProductBatch`, what it
  reads of one product (:mod:`cendat.engine.catalog_scan`).
* :func:`create_engine`: an engine over the Census services in one call
  (:mod:`cendat.engine.factory`): the HTTP transport, a real clock, the
  catalog, and :class:`CatalogMetadata` (the engine's metadata, read from
  the catalog), sharing one limit on requests in flight; and
  :class:`KeyCheck`, the answer of ``check_credential``.
* :func:`load_result` and :func:`archive_info` for saved results;
  :func:`read_app_files` for a front end's own files kept in one, and
  :func:`app_name_problem`, the rule their names follow.
* The settings and the result interfaces, re-exported from
  :mod:`cendat.contracts`: :class:`EngineSettings`, :class:`RunSettings`,
  :class:`Budgets`, :class:`PlanPolicy`, :class:`RetrySelector`;
  :class:`Result`, :class:`ResultSet`, :class:`TableView`,
  :class:`GeometrySet`, :class:`Fragment`, :class:`Column`, :class:`Page`,
  :class:`Feature`, :class:`FailureRecord`, :class:`ArchiveInfo`; the
  values exports and tabulation return, :class:`ExportInfo` and
  :class:`Tabulation`; reading a saved query, :func:`load_query`; and the
  retry answer, :func:`retry_eligibility` with :class:`RetryEligibility`
  and :class:`PartitionRetry`.

**Internal to engines.** The modules below are for implementing an engine,
not for front ends; they are importable from their own modules, are not
re-exported here, and may change without notice: the engine itself
(:mod:`cendat.engine.core`, with :mod:`cendat.engine.resolve`,
:mod:`cendat.engine.planner`, :mod:`cendat.engine.execute`,
:mod:`cendat.engine.driver` and :mod:`cendat.engine.work`), what it is told
of the metadata (:mod:`cendat.engine.metadata`, provisional), the sends in
flight (:mod:`cendat.engine.inflight`), the permit for work that holds the
interpreter (:mod:`cendat.engine.permit`), the run control
(:mod:`cendat.engine.run`), the event dispatcher
(:mod:`cendat.engine.dispatch`), the clock (:mod:`cendat.engine.clock`),
the ledger operations (:mod:`cendat.engine.ledger`), the reply checks
(:mod:`cendat.engine.checks`), the replies (:mod:`cendat.engine.replies`),
the storage (:mod:`cendat.engine.store`) and the archive's writer
(:mod:`cendat.engine.archive`). The engine itself is offered only through
:func:`create_engine`.

This package imports only the standard library and :mod:`cendat.contracts`,
and, in :mod:`cendat.engine.http` alone, ``requests``.
"""

from __future__ import annotations

from cendat.contracts import (
    ArchiveInfo,
    Budgets,
    Column,
    EngineSettings,
    ExportInfo,
    FailureRecord,
    Feature,
    Fragment,
    GeometrySet,
    OrderKey,
    Page,
    PartitionRetry,
    PositionPage,
    PlanPolicy,
    Result,
    ResultSet,
    RetryEligibility,
    RetrySelector,
    RunSettings,
    RunState,
    TableView,
    Tabulation,
    load_query,
    retry_eligibility,
)

from .archive import app_name_problem, archive_info, load_result, read_app_files
from .base import Engine, EventCallback, KeyCheck
from .catalog import MetadataCatalog
from .catalog_scan import CatalogScan, ProductBatch
from .catalog_source import CatalogMetadata
from .credential import CancelToken, Credential
from .factory import create_engine
from .http import HttpTransport
from .run import Run

__all__ = [
    "ArchiveInfo",
    "Budgets",
    "CancelToken",
    "CatalogMetadata",
    "CatalogScan",
    "Column",
    "Credential",
    "Engine",
    "EngineSettings",
    "EventCallback",
    "ExportInfo",
    "FailureRecord",
    "Feature",
    "Fragment",
    "GeometrySet",
    "HttpTransport",
    "KeyCheck",
    "MetadataCatalog",
    "OrderKey",
    "Page",
    "PartitionRetry",
    "PlanPolicy",
    "PositionPage",
    "ProductBatch",
    "Result",
    "ResultSet",
    "RetryEligibility",
    "RetrySelector",
    "Run",
    "RunSettings",
    "RunState",
    "TableView",
    "Tabulation",
    "app_name_problem",
    "archive_info",
    "create_engine",
    "load_query",
    "load_result",
    "read_app_files",
    "retry_eligibility",
]
