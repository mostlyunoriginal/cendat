"""Fake metadata services for testing a catalog that reads the Census
metadata (:class:`cendat.engine.catalog.MetadataCatalog`).

:class:`MetadataService` is the fake Census services
(:class:`~cendat.testing.fake_api.FakeCensusAPI`) with three additions a
catalog's tests need, each keyed by the path of a request (``/data.json``,
``/data/2023/acs/acs5/variables.json``, ``/data/2023/acs/acs5`` for a data
request):

* :meth:`MetadataService.serve`: answer a path with a fixed response from
  now on (a recorded document, a document of another product, a 404);
* :meth:`MetadataService.script`: answer the next requests to a path with
  the given responses, one each in the order the requests arrive (not the
  order a hold releases them), then as before;
* :meth:`MetadataService.hold`: hold every request to a path at a
  :class:`~cendat.testing.scenario.Gate` until it is released (with the
  gate's safety net, so a test that forgets cannot hang).

It counts the requests to each path (:meth:`MetadataService.count`), and
keeps them in order (:meth:`MetadataService.requests`). It is a
:class:`~cendat.testing.fake_api.FakeCensusAPI`, so it goes behind a
:class:`~cendat.testing.transport.FakeTransport`, or, as the function it
also is, behind the real HTTP transport
(:func:`cendat.testing.http.http_transport`).

Not a stable API.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Optional
from urllib.parse import parse_qsl, urlsplit

from .fake_api import FakeCensusAPI, HttpRequest, HttpResponse
from .scenario import Gate
from .world import World

__all__ = ["MetadataService", "document", "not_found", "status"]


def document(body: Any, status_code: int = 200) -> HttpResponse:
    """A JSON response holding ``body``."""
    return HttpResponse(status_code, (("Content-Type", "application/json;charset=utf-8"),),
                        json.dumps(body, ensure_ascii=False).encode("utf-8"))


def not_found() -> HttpResponse:
    """The service's 404 page for a missing dataset, vintage or group."""
    return HttpResponse(404, (("Content-Type", "text/html;charset=utf-8"),),
                        b"<!doctype html><html><head><title>HTTP Status 404 - Not Found</title></head></html>")


def status(code: int, *, retry_after: Optional[str] = None) -> HttpResponse:
    """An empty response with ``code`` (and a ``Retry-After``)."""
    headers = (("Retry-After", retry_after),) if retry_after is not None else ()
    return HttpResponse(code, headers, b"")


class MetadataService(FakeCensusAPI):
    """The fake services over ``world``, with fixed answers, scripts and
    holds by path (see the module docstring). Safe from any thread."""

    def __init__(self, world: Optional[World] = None, **options: Any) -> None:
        super().__init__(world or World(), **options)
        self._lock = threading.Lock()
        self._served: dict = {}
        self._scripts: dict = {}
        self._holds: dict = {}
        self._requests: list = []

    # -- what a test sets ------------------------------------------------------

    def serve(self, path: str, response: Optional[HttpResponse], params: Optional[dict] = None) -> None:
        """Answer every request to ``path`` with ``response`` from now on
        (None: answer it truthfully again). With ``params``, only a request
        whose query parameters, the key left out, are exactly these."""
        key = path if params is None else (path, frozenset(params.items()))
        with self._lock:
            if response is None:
                self._served.pop(key, None)
            else:
                self._served[key] = response

    def script(self, path: str, *responses: HttpResponse) -> None:
        """Answer the next requests to ``path`` with ``responses``, one
        each in the order the requests arrive, then as before."""
        with self._lock:
            self._scripts.setdefault(path, []).extend(responses)

    def hold(self, path: str, *, safety_net: bool = True) -> Gate:
        """Hold every request to ``path`` until the returned gate is
        released. A held request's answer (scripted or served) is chosen
        when it arrives, before it waits."""
        gate = Gate(f"hold:{path}", safety_net=safety_net)
        with self._lock:
            self._holds[path] = gate
        return gate

    # -- what a test reads -----------------------------------------------------

    def count(self, path: Optional[str] = None) -> int:
        """How many requests reached ``path`` (every path when None)."""
        with self._lock:
            return sum(1 for p, _ in self._requests if path is None or p == path)

    def requests(self) -> tuple:
        """Every request so far, as ``(path, url)`` in the order received."""
        with self._lock:
            return tuple(self._requests)

    # -- answering --------------------------------------------------------------

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not isinstance(request, HttpRequest):
            raise TypeError("the fake API answers an HttpRequest")
        parts = urlsplit(request.url)
        path = parts.path
        params = frozenset((n, v) for n, v in parse_qsl(parts.query, keep_blank_values=True) if n != "key")
        # What answers a request is decided when it arrives, in the order
        # requests arrive: a scripted response goes to the request that
        # arrived first, however the requests are then released from a hold.
        with self._lock:
            self._requests.append((path, request.url))
            gate = self._holds.get(path)
            queue = self._scripts.get(path)
            scripted = queue.pop(0) if queue else None
            fixed = self._served.get((path, params), self._served.get(path))
        if gate is not None:
            gate.enter(None)
        if scripted is not None:
            return scripted
        if fixed is not None:
            return fixed
        return super().__call__(request)
