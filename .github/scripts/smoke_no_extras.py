"""Smoke check for an install of cendat without any optional dependency.

Run it in an environment that holds only the package and its required
dependencies. It confirms that the package imports, that a CenDatHelper can be
constructed, and that the conversion methods degrade gracefully (no exception)
when Polars, pandas and GeoPandas are absent. Network access is blocked for
the duration, so the check is offline by construction.
"""

import importlib.util
import socket
import sys


def _no_network(*_args, **_kwargs):
    raise RuntimeError("smoke check attempted network access")


def main() -> int:
    socket.socket.connect = _no_network  # type: ignore[method-assign]
    socket.create_connection = _no_network  # type: ignore[assignment]

    present = [
        name
        for name in ("polars", "pandas", "geopandas")
        if importlib.util.find_spec(name) is not None
    ]
    if present:
        print(f"smoke: optional libraries are installed: {present}")
        return 1

    import cendat
    from cendat import CenDatHelper, CenDatResponse

    helper = CenDatHelper()
    print(
        f"smoke: imported cendat from {cendat.__file__}; built {type(helper).__name__}"
    )

    response = CenDatResponse([])
    checks = {
        "to_polars": lambda: response.to_polars(),
        "to_pandas": lambda: response.to_pandas(),
        "to_gpd": lambda: response.to_gpd(),
        "tabulate": lambda: response.tabulate("NAME"),
    }
    failures = []
    for name, call in checks.items():
        try:
            result = call()
        except Exception as exc:  # the point is that nothing raises
            failures.append(f"{name} raised {type(exc).__name__}: {exc}")
            continue
        if result:
            failures.append(f"{name} returned a non-empty result: {result!r}")
    if failures:
        for failure in failures:
            print(f"smoke: FAIL {failure}")
        return 1
    print("smoke: passed; conversions degrade gracefully without optional libraries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
