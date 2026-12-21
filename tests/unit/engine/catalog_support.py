"""What the tests of the metadata catalog share: the recorded metadata
replies, catalogs over the fake services (in memory, or through the real
HTTP transport), and bounded waits."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from cendat.contracts import ProductRef, RunSettings
from cendat.engine import Credential
from cendat.engine.catalog import MetadataCatalog
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService, document
from cendat.testing.http import http_transport
from cendat.testing.transport import FakeTransport

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "recorded"
#: Every bounded wait of these tests, in seconds.
WAIT = 10.0

DHC_2020 = ProductRef(dataset="dec/dhc", vintage=2020)
PUMS_2022 = ProductRef(dataset="acs/acs1/pums", vintage=2022)
ACS5_2022 = ProductRef(dataset="acs/acs5", vintage=2022)
ACS5_2023 = ProductRef(dataset="acs/acs5", vintage=2023)
RECORDED_PRODUCTS = (DHC_2020, PUMS_2022, ACS5_2022, ACS5_2023)


def recorded_replies() -> dict:
    """Every recorded reply of the data API: ``{(path, params): (status,
    body)}``, the path as requested (``/data.json``, ``/data/2023/acs/acs5``)
    and the parameters as a sorted tuple."""
    out = {}
    for f in sorted(RECORDED.glob("api_data*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        path = d["url"][len("https://api.census.gov"):]
        out[(path, tuple(sorted(d.get("params", {}).items())))] = (d["status"], d["body"])
    return out


def recorded_document(path: str):
    """The body of the recorded metadata reply at ``path``."""
    return recorded_replies()[(path, ())][1]


def recorded_metadata_paths() -> tuple:
    """The paths of every recorded metadata document (``data.json`` and
    each product's ``.json`` documents)."""
    return tuple(p for (p, params) in recorded_replies() if not params and p.endswith(".json") and "missing_key" not in p)


def serve_recorded(service: MetadataService) -> MetadataService:
    """Make ``service`` answer every recorded request as recorded."""
    for (path, params), (status, body) in recorded_replies().items():
        if status != 200 or not isinstance(body, (dict, list)):
            continue
        service.serve(path, document(body, status), params=dict(params) if params else None)
    return service


def catalog(service=None, *, retries: int = 3, http: bool = False, key: bool = True, **options):
    """``(catalog, service, transport)``: a catalog over ``service`` (the
    fake services by default) through the fake transport, or through the
    real HTTP transport when ``http``; on a virtual clock (retries wait
    nothing)."""
    service = service if service is not None else MetadataService()
    clock = options.pop("clock", None) or VirtualClock()
    transport = http_transport(service)[0] if http else FakeTransport(service, clock=clock)
    credential = Credential(TEST_KEY) if key else None
    cat = MetadataCatalog(transport, settings=RunSettings(retries=retries), clock=clock, credential=credential, **options)
    return cat, service, transport


def path_of(product: ProductRef, endpoint: str = "") -> str:
    base = f"/data/{product.vintage}/{product.dataset}"
    return f"{base}/{endpoint}" if endpoint else base


def until(predicate, timeout: float = WAIT) -> bool:
    """Wait, at most ``timeout`` seconds, for ``predicate()``."""
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            return False
        time.sleep(0.005)
    return True


def waiters(cat, name_part: str) -> int:
    return sum(n for name, n in cat.pending() if name_part in name)


class Caller(threading.Thread):
    """A call on a thread of its own: its value or its exception."""

    def __init__(self, call, *args, **kwargs):
        super().__init__(daemon=True)
        self.call, self.args, self.kwargs = call, args, kwargs
        self.value = self.error = None

    def run(self):
        try:
            self.value = self.call(*self.args, **self.kwargs)
        except BaseException as exc:  # noqa: BLE001 - kept for the test to read
            self.error = exc

    def outcome(self, timeout: float = WAIT):
        self.join(timeout)
        assert not self.is_alive(), "the call did not return in time"
        return self.value, self.error
