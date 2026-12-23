"""Which adapter measures the ``cendat`` this interpreter imports.

The scenarios are written once, against an adapter module that knows how to use
one generation of the package:

* ``api_0x``: cendat 0.x (0.8.1, 0.9.x), whose root module has no
  ``__version__`` and no ``cendat.helper`` module;
* ``api_1x``: cendat 1.0, which has both.

``load()`` chooses by what the interpreter imports, so the same command measures
whichever is installed::

    <0.8.1 environment>/bin/python benchmarks/run.py --label 0.8.1 --out before.json
    <1.0 environment>/bin/python benchmarks/run.py --label 1.0 --out after.json

An adapter module offers:

``NAME``
    ``"0.x"`` or ``"1.0"``, recorded in the results file.
``PRINTS_ERRORS``
    Whether a printed line starting with "❌" means the case failed (0.x).
``FATAL_FAKE``
    How the fake service refuses a request it cannot answer (see
    ``fake_http.FakeCensus``).
``ACS5_2023``, ``PUMS_2022``
    Title patterns that list one product each.
``CONVERT_MODES``, ``TABULATE_BACKENDS``, ``FORMATS_TABULATION``
    Which conversion and tabulation cases exist (they name the cases).
``helper(year, pattern, sumlev, variables, key=None)``
    A client with one product, one level and some variables set.
``metadata_workflow()``
    The list / set / describe chain for one product.
``plan(helper, within, geometry)``, ``plan_numbers(planned)``
    Plan without fetching, and what the plan says it will send.
``fetch(helper, within, geometry=False)``, ``rows(result)``
    Fetch, and count the rows of what was fetched.
``execute_within(states, counties)``, ``pums_within(state)``
    How each generation asks for the same geography.
``convert_input``, ``convert_setup``, ``convert``, ``convert_call``
    Build a result to convert (untimed), and convert it.
``tabulate_input``, ``tabulate_setup``, ``tabulate``
    Build a result to tabulate (untimed), and tabulate it.
``close(value)``
    Release what a run made (helpers, results), outside the timed part.
"""

import importlib
import importlib.util


def generation() -> str:
    """``"1.0"`` when the importable ``cendat`` is the 1.0 package, else ``"0.x"``."""
    import cendat

    if hasattr(cendat, "__version__") and importlib.util.find_spec("cendat.helper") is not None:
        return "1.0"
    return "0.x"


def load():
    """The adapter module for the importable ``cendat``."""
    name = "api_1x" if generation() == "1.0" else "api_0x"
    return importlib.import_module(f"{__package__}.{name}")
