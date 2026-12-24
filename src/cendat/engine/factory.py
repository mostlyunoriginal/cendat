"""An engine over the real Census services, made in one call:
:func:`create_engine`.

The engine it returns is :class:`~cendat.engine.core.CoreEngine` assembled
from the production pieces:

* a real :class:`~cendat.engine.clock.Clock` (unless one is given);
* the HTTP transport (:class:`~cendat.engine.http.HttpTransport`, sized by
  the settings), unless one is given (tests give the test kit's fake);
* **one** register (:class:`~cendat.engine.supervisor.Supervisor`), made
  here and given to both the engine and its catalog, so that the catalog's
  fetches are activities of the engine (``close()`` names and cancels them)
  and the catalog's sends take their place under the same limit on sends in
  flight (``EngineSettings.max_in_flight``) as the runs' sends, and their
  replies count against the same bytes (``EngineSettings.bytes_in_flight``);
* a :class:`~cendat.engine.catalog.MetadataCatalog` over that transport,
  whose key is the engine's key at the moment of each keyed send (so
  :meth:`~cendat.engine.core.CoreEngine.set_credential` takes effect for
  the catalog too, and after ``close()`` it has none), and whose replies
  and callers' texts are searched for every key the engine holds;
* :class:`~cendat.engine.catalog_source.CatalogMetadata` over that catalog,
  the engine's metadata source: every query's facts are read from one
  generation of the catalog, and the engine sends no metadata request of
  its own.

The returned engine owns all of it: ``close(timeout)`` cancels the catalog's
fetches with the runs, reports any still running by name, and closes a
transport made here once nothing is outstanding. ``engine.catalog`` is the
catalog (products, levels, groups, variables, codes and searches).

No boundary service is wired here: a query that asks for boundaries plans
as for a target whose boundaries are unsupported (the plan warns, the rows
are returned, the geometry is unresolved, ``geometry_unsupported``).
"""

from __future__ import annotations

from typing import Any, Optional

from cendat.contracts import EngineSettings, RunSettings

from .catalog import MetadataCatalog
from .catalog_source import CatalogMetadata
from .clock import Clock
from .core import CoreEngine
from .credential import Credential
from .supervisor import Supervisor

__all__ = ["create_engine"]


def create_engine(credential: Optional[Credential] = None, *, settings: EngineSettings = EngineSettings(),
                  transport: Any = None, clock: Optional[Clock] = None, requires_key: bool = True) -> CoreEngine:
    """An engine over the Census services (see the module docstring).

    ``credential``: the key (a :class:`~cendat.engine.Credential`) or None,
    replaced later with ``set_credential``. ``settings``: the engine's
    :class:`~cendat.contracts.EngineSettings` (the shared limit on sends in
    flight, the connection timeout). ``transport``: the transport every
    request goes through; None makes an
    :class:`~cendat.engine.http.HttpTransport` from ``settings``, which the
    engine closes. ``clock``: the clock everything waits on (a real
    :class:`~cendat.engine.clock.Clock` when None). ``requires_key``:
    whether data requests need a key (the Census API answers some without
    one, at a low daily limit)."""
    if credential is not None and not isinstance(credential, Credential):
        raise TypeError("credential is a Credential or None")
    if not isinstance(settings, EngineSettings):
        raise TypeError("settings is an EngineSettings")
    if not isinstance(requires_key, bool):
        raise TypeError("requires_key is True or False")
    clock = clock if clock is not None else Clock()
    closes: tuple = ()
    if transport is None:
        from .http import HttpTransport

        transport = HttpTransport.from_settings(settings, clock=clock)
        closes = (transport.close,)
    supervisor = Supervisor(settings.max_in_flight, settings.bytes_in_flight)
    made: list = []  # the engine, once made: the catalog reads its key and its held keys

    def key_now() -> Optional[Credential]:
        return made[0]._credential_now() if made else credential

    def held_now() -> tuple:
        return made[0].redactor.credentials() if made else ()

    catalog = MetadataCatalog(transport, settings=RunSettings(), supervisor=supervisor, clock=clock, credential=key_now,
                              held=held_now)
    engine = CoreEngine(CatalogMetadata(catalog, requires_key=requires_key), catalog, transport, credential,
                        settings=settings, clock=clock, supervisor=supervisor, closes=closes)
    made.append(engine)
    return engine
