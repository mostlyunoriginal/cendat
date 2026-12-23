"""The reference list of place names, as the pane looks them up. No Qt here.

The names come from :mod:`.place_names` (generated from the names one
product publishes). A code the list lacks is still a code: other vintages
and products have other counties, and the run is what checks a place.
"""

from __future__ import annotations

from typing import Optional

from . import place_names as P

#: State code -> (name, postal abbreviation).
STATES = {code: (name, postal) for code, name, postal in P.STATES}
#: Five-digit county code -> name ("Autauga County").
COUNTIES = dict(P.COUNTIES)
#: State code -> its counties' three-digit codes, in code order.
COUNTIES_OF: dict = {}
for _code in COUNTIES:
    COUNTIES_OF.setdefault(_code[:2], []).append(_code[2:])
COUNTIES_OF = {k: tuple(v) for k, v in COUNTIES_OF.items()}
#: Where the names are from, for the pane to say ("the 2023 names of acs/acs5").
SOURCE = P.SOURCE
SOURCE_VINTAGE = P.SOURCE_VINTAGE


def state_name(code: str) -> Optional[str]:
    entry = STATES.get(code)
    return entry[0] if entry else None


def state_label(code: str) -> str:
    """The state's name, or "state 99" for a code the list lacks."""
    return state_name(code) or f"state {code}"


def postal(code: str) -> str:
    entry = STATES.get(code)
    return entry[1] if entry else ""


def county_name(state: str, county: str) -> Optional[str]:
    return COUNTIES.get(state + county)


def county_label(state: str, county: str) -> str:
    return county_name(state, county) or f"county {county}"


def county_count(state: str) -> Optional[int]:
    """How many counties the list has for the state (None: it has none)."""
    found = COUNTIES_OF.get(state)
    return len(found) if found else None


def counties_of(state: str) -> tuple:
    return COUNTIES_OF.get(state, ())


def source_text() -> str:
    """Which year the names are from, as the pane says it under a county
    list."""
    return f"Names as {SOURCE} {SOURCE_VINTAGE} publishes them; other years may differ."
