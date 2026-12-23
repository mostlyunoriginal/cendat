"""Suite-wide pytest configuration for cendat.

* Marks every test under ``tests/unit`` as ``unit`` and every test under
  ``tests/integration`` as ``integration``, so no test needs a decorator for it.
  ``pytest.ini`` deselects ``integration`` unless ``-m integration`` is given.
* Adds ``--update-snapshots``, which makes the snapshot tests of the helper's
  plans (``tests/unit/helper/snapshots/``) rewrite their stored snapshots
  instead of comparing against them. The option lives here because pytest
  only accepts command-line options from conftest files it loads at start-up.
"""

from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).parent
MARKER_BY_DIRECTORY = {"unit": "unit", "integration": "integration"}


def pytest_addoption(parser):
    parser.addoption(
        "--update-snapshots",
        action="store_true",
        default=False,
        help="Rewrite the stored snapshots instead of comparing with them: the plans of the helper "
        "(tests/unit/helper/snapshots/).",
    )


def pytest_collection_modifyitems(config, items):
    """Add the marker named after each test's top-level test directory."""
    for item in items:
        try:
            top = item.path.relative_to(TESTS_DIR).parts[0]
        except ValueError:
            continue
        marker = MARKER_BY_DIRECTORY.get(top)
        if marker and item.get_closest_marker(marker) is None:
            item.add_marker(marker)
