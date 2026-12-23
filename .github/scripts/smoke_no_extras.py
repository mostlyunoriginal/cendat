"""Smoke check for an install of cendat without any optional dependency.

Run it with ``python -I`` in an environment that holds only the built
package and its required dependencies. Network access is blocked for the
whole run, so the check is offline by construction. It confirms that:

* ``import cendat`` loads no other module of the package and not ``requests``;
* ``cendat.__version__`` is the installed distribution's version;
* every name in ``cendat.__all__`` resolves;
* a ``CenDatHelper`` can be built, and building it sends nothing;
* a small result is made offline, on the fake Census services that ship in
  the package (``cendat.testing``), and is complete;
* without the optional libraries, ``to_polars``, ``to_pandas`` and
  ``to_geopandas`` raise ``cendat.ConversionError`` (the first two naming the
  extra to install), while ``to_records``, ``to_csv`` and ``tabulate`` work.

It prints one line per check, and "smoke: FAIL ..." and exits 1 on any failure.
"""

import importlib.metadata
import importlib.util
import socket
import sys
import tempfile
from pathlib import Path

ATTEMPTS = []


def _no_network(*args, **_kwargs):
    ATTEMPTS.append(repr(args[1:] or args)[:200])
    raise RuntimeError("smoke check attempted network access")


def _block_network():
    socket.socket.connect = _no_network  # type: ignore[method-assign]
    socket.socket.connect_ex = _no_network  # type: ignore[method-assign]
    socket.create_connection = _no_network  # type: ignore[assignment]
    socket.getaddrinfo = _no_network  # type: ignore[assignment]


class Smoke:
    def __init__(self):
        self.failures = 0

    def check(self, name, ok, detail=""):
        if ok:
            print(f"smoke: ok {name}" + (f" ({detail})" if detail else ""))
        else:
            self.failures += 1
            print(f"smoke: FAIL {name}" + (f": {detail}" if detail else ""))
        return ok

    def raises(self, name, call, error, words=()):
        try:
            call()
        except error as exc:
            text = str(exc)
            missing = [w for w in words if w not in text]
            return self.check(name, not missing, f"{type(exc).__name__}: {text}" if not missing
                              else f"the message does not name {missing}: {text}")
        except Exception as exc:  # noqa: BLE001 - reported as the failure
            return self.check(name, False, f"raised {type(exc).__name__}, not {error.__name__}: {exc}")
        return self.check(name, False, f"did not raise {error.__name__}")


def _synthetic_result(cendat):
    """A small result, made through the helper on the test kit's fake
    services: the states of the synthetic world, one variable."""
    from cendat.engine import create_engine
    from cendat.engine.clock import VirtualClock
    from cendat.testing import TEST_KEY
    from cendat.testing.catalog_kit import MetadataService
    from cendat.testing.transport import FakeTransport
    from cendat.testing.world import ACS5_2023, World

    clock = VirtualClock()
    transport = FakeTransport(MetadataService(World()), clock=clock)
    engine = create_engine(transport=transport, clock=clock)
    try:
        with cendat.CenDatHelper(years=2023, key=TEST_KEY, engine=engine, reporter=None) as h:
            return h.set_products(ACS5_2023).set_geos("040").set_variables("B01001_001E").get_data()
    finally:
        transport.lift_all()
        engine.close(5)


def main() -> int:
    _block_network()
    smoke = Smoke()

    present = [name for name in ("polars", "pandas", "geopandas") if importlib.util.find_spec(name) is not None]
    if present:
        print(f"smoke: FAIL optional libraries are installed: {present}")
        return 1

    import cendat

    loaded = sorted(m for m in sys.modules if m.startswith("cendat."))
    smoke.check("import cendat loads nothing else", not loaded and "requests" not in sys.modules,
                f"from {cendat.__file__}" if not loaded else f"loaded {loaded}, requests={'requests' in sys.modules}")

    installed = importlib.metadata.version("cendat")
    smoke.check("cendat.__version__ is the installed version", cendat.__version__ == installed,
                f"{cendat.__version__!r} and {installed!r}")

    unresolved = []
    for name in cendat.__all__:
        try:
            getattr(cendat, name)
        except Exception as exc:  # noqa: BLE001 - reported as the failure
            unresolved.append(f"{name}: {type(exc).__name__}: {exc}")
    smoke.check("every name in cendat.__all__ resolves", not unresolved, "; ".join(unresolved) or f"{len(cendat.__all__)} names")

    helper = cendat.CenDatHelper(reporter=None)
    helper.close()
    smoke.check("CenDatHelper(reporter=None) builds and sends nothing", not ATTEMPTS, "; ".join(ATTEMPTS))

    try:
        result = _synthetic_result(cendat)
    except Exception as exc:  # noqa: BLE001 - reported as the failure
        smoke.check("a result made offline on the fake services", False, f"{type(exc).__name__}: {exc}")
        return 1
    smoke.check("a result made offline on the fake services is complete",
                isinstance(result, cendat.CenDatResponse) and result.complete, f"{type(result).__name__}")

    smoke.raises("to_polars raises without polars", result.to_polars, cendat.ConversionError, ("cendat[polars]",))
    smoke.raises("to_pandas raises without pandas", result.to_pandas, cendat.ConversionError, ("cendat[pandas]",))
    smoke.raises("to_geopandas raises without geopandas", result.to_geopandas, cendat.ConversionError)

    rows = list(result.to_records())
    smoke.check("to_records gives the rows", bool(rows) and all(isinstance(r, dict) for r in rows), f"{len(rows)} rows")

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "rows.csv"
        result.to_csv(path)
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        smoke.check("to_csv writes the rows", len(lines) == len(rows) + 1, f"{len(lines)} lines")

    table = result.tabulate("state")
    text = str(table)
    smoke.check("tabulate returns a Tabulation with a text form", isinstance(table, cendat.Tabulation) and text.strip() != "",
                f"{len(text.splitlines())} lines")

    result.close()
    smoke.check("nothing was sent over the network", not ATTEMPTS, "; ".join(ATTEMPTS))

    if smoke.failures:
        return 1
    print("smoke: passed; without the optional libraries the conversions that need them raise and the rest work")
    return 0


if __name__ == "__main__":
    sys.exit(main())
