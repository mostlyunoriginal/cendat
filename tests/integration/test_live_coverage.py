"""Live coverage of the 2020 Decennial DHC: does a run return every place?

Each case asks the Census data API for ``H9_001N`` at one level (two in the
last case) through :class:`cendat.CenDatHelper`, and checks the result
against the reference lists in ``tests/data``: the result is complete, it
names exactly the places of the list (each once), the run sent exactly the
data requests its plan named, and the table converts with ``H9_001N`` as a
whole-number column. The checks and the lists' readers are in
``tests/unit/reference_geos.py``, which the unit tests also check.

These tests send thousands of live requests and need a Census API key:
``CENSUS_API_KEY`` from the environment, or else from the ``.env`` file at
the repository's root (read with python-dotenv when the module's helper is
first needed, never at import or collection). A missing or empty key, or the
placeholder (any value beginning with ``REPLACE``), is no key: every test
then skips, with a reason that never repeats the value. Only the ``.env`` at
the repository's root is read, never one found further up, so a working
tree inside another checkout cannot pick up that checkout's key.

``pytest.ini`` deselects them by default; run them with
``pytest -m integration tests/integration``. They print only counts and
identifiers, never a request's URL or parameters.
"""

import importlib.util
import os
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
#: The only ``.env`` these tests read.
ENV_FILE = TESTS_DIR.parent / ".env"
KEY_NAME = "CENSUS_API_KEY"
PRODUCT = "dec/dhc@2020"


def _shared():
    """``tests/unit/reference_geos.py``, loaded from its path (the unit
    folder is not on ``sys.path`` when only this folder is collected)."""
    name = "live_coverage_reference_geos"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, TESTS_DIR / "unit" / "reference_geos.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


ref = _shared()


def census_key(environ=None, env_file=ENV_FILE):
    """Return ``(key, None)``, or ``(None, reason)`` when there is no usable key.

    The key is ``CENSUS_API_KEY`` from ``environ`` (the process's environment
    when None) when it is set there, even to nothing; otherwise the same
    name in ``env_file``, when that file exists. A missing or empty value is
    no key, and so is the placeholder (any value starting with ``REPLACE``,
    any case). The value is never part of the reason.
    """
    environ = os.environ if environ is None else environ
    if KEY_NAME in environ:
        value = environ[KEY_NAME]
    elif Path(env_file).is_file():
        from dotenv import dotenv_values

        value = dotenv_values(env_file).get(KEY_NAME)
    else:
        value = None
    value = (value or "").strip()
    if not value:
        return None, f"{KEY_NAME} is not set"
    if value.upper().startswith("REPLACE"):
        return None, f"{KEY_NAME} holds the placeholder value, not a real key"
    return value, None


@pytest.fixture(scope="module")
def helper():
    """A helper on the 2020 DHC with ``H9_001N`` selected; skips without a key."""
    key, reason = census_key()
    if key is None:
        pytest.skip(f"{reason}: these integration tests send thousands of live requests and never run without a key.")
    from cendat import CenDatHelper

    h = CenDatHelper(key=key, reporter=None)
    del key
    try:
        h.set_products(PRODUCT).set_variables([ref.VARIABLE])
    except Exception as exc:
        h.close()
        if hasattr(exc, "issues"):
            pytest.fail(f"Selecting {PRODUCT} and {ref.VARIABLE} raised {ref.describe_error(exc)}", pytrace=False)
        raise
    yield h
    h.close()


@pytest.mark.parametrize("case", ref.CASES, ids=[case.name for case in ref.CASES])
def test_every_place_is_returned(helper, case):
    counts = ref.check_run(helper, case)
    print(f"{case.name}: places {counts['places']}, data requests planned {counts['data_requests']}, "
          f"sent {counts['sent']}, resends {counts['resends']}, frame rows {counts['frame_rows']}")
