"""cendat: the U.S. Census Bureau's data API, from Python.

Set what you want (by name, or from what the helper lists), get it, and
convert the result. The population of Delaware's counties, from the ACS
5-year detailed tables::

    from cendat import CenDatHelper

    with CenDatHelper(years=2023, key=my_key) as h:
        h.set_products("acs/acs5").set_geos("050").set_variables("B01001_001E")
        result = h.get_data(within={"state": "10"})
    frame = result.to_polars(concat=True)

The names in ``__all__`` are imported from the modules that define them
the first time they are used, so ``import cendat`` alone is quick and loads
no other part of the package.
"""

from __future__ import annotations

import importlib
import threading
from typing import TYPE_CHECKING, Any

__version__ = "1.0.0.dev0"

#: Each export, and the module that defines it (with the name it has there,
#: when that differs).
_EXPORTS = {
    # the helper
    "CenDatHelper": ("cendat.helper", "CenDatHelper"),
    "STRICT_MODES": ("cendat.helper", "STRICT_MODES"),
    # results
    "Result": ("cendat.contracts.result", "Result"),
    "ResultSet": ("cendat.contracts.result", "ResultSet"),
    "CenDatResponse": ("cendat.contracts.result", "Result"),
    "Tabulation": ("cendat.contracts.convert", "Tabulation"),
    "load_result": ("cendat.engine.archive", "load_result"),
    "archive_info": ("cendat.engine.archive", "archive_info"),
    # queries
    "Query": ("cendat.contracts.query", "Query"),
    "Clause": ("cendat.contracts.query", "Clause"),
    "Options": ("cendat.contracts.query", "Options"),
    "Listing": ("cendat.contracts.records", "Listing"),
    "Plan": ("cendat.contracts.plan", "Plan"),
    "ProductRef": ("cendat.contracts.ids", "ProductRef"),
    "LevelRef": ("cendat.contracts.ids", "LevelRef"),
    "load_query": ("cendat.contracts.queryfile", "load_query"),
    # running
    "Run": ("cendat.engine.run", "Run"),
    "RunSettings": ("cendat.contracts.settings", "RunSettings"),
    "RetrySelector": ("cendat.contracts.settings", "RetrySelector"),
    "Credential": ("cendat.engine.credential", "Credential"),
    # reporting
    "Reporter": ("cendat.report", "Reporter"),
    "ConsoleReporter": ("cendat.report", "ConsoleReporter"),
    "GroupDescription": ("cendat.describe", "GroupDescription"),
    # exceptions
    "CendatError": ("cendat.contracts.errors", "CendatError"),
    "QueryError": ("cendat.contracts.errors", "QueryError"),
    "QueryFileError": ("cendat.contracts.errors", "QueryFileError"),
    "SelectionError": ("cendat.contracts.errors", "SelectionError"),
    "ScopeError": ("cendat.contracts.errors", "ScopeError"),
    "MetadataUnavailableError": ("cendat.contracts.errors", "MetadataUnavailableError"),
    "CredentialError": ("cendat.contracts.errors", "CredentialError"),
    "PlanLimitError": ("cendat.contracts.errors", "PlanLimitError"),
    "IncompleteResultError": ("cendat.contracts.errors", "IncompleteResultError"),
    "ConversionError": ("cendat.contracts.errors", "ConversionError"),
    "OperationCancelled": ("cendat.contracts.errors", "OperationCancelled"),
    "RunStateError": ("cendat.contracts.errors", "RunStateError"),
}

__all__ = [*_EXPORTS, "__version__"]

_IMPORTING = threading.RLock()

if TYPE_CHECKING:
    from cendat.contracts.convert import Tabulation
    from cendat.contracts.errors import (
        CendatError,
        ConversionError,
        CredentialError,
        IncompleteResultError,
        MetadataUnavailableError,
        OperationCancelled,
        PlanLimitError,
        QueryError,
        QueryFileError,
        RunStateError,
        ScopeError,
        SelectionError,
    )
    from cendat.contracts.ids import LevelRef, ProductRef
    from cendat.contracts.plan import Plan
    from cendat.contracts.query import Clause, Options, Query
    from cendat.contracts.queryfile import load_query
    from cendat.contracts.records import Listing
    from cendat.contracts.result import Result, ResultSet
    from cendat.contracts.result import Result as CenDatResponse
    from cendat.contracts.settings import RetrySelector, RunSettings
    from cendat.describe import GroupDescription
    from cendat.engine.archive import archive_info, load_result
    from cendat.engine.credential import Credential
    from cendat.engine.run import Run
    from cendat.helper import STRICT_MODES, CenDatHelper
    from cendat.report import ConsoleReporter, Reporter


def __getattr__(name: str) -> Any:
    try:
        module, attribute = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    # One first import at a time: two threads importing different modules
    # of one package that import each other can each be handed the other's
    # module half made. Reentrant, for an import that touches the root again.
    with _IMPORTING:
        value = getattr(importlib.import_module(module), attribute)
        globals()[name] = value
    return value


def __dir__() -> list:
    return sorted(set(globals()) | set(__all__))
