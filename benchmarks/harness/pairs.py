"""Which 1.0 case stands beside which 0.x case, and why the work differs.

``compare.py`` matches cases by scenario and name. Where 0.x and 1.0 do the same
work the case has the same name on both sides and needs no entry here (the
metadata chain, the three plans). Where they cannot, the 1.0 case has its own
name, and ``PAIRS`` sets it beside the 0.x case it is compared with, with one
line saying how the work differs; ``compare.py`` prints that line under the
comparison. ``SAME_NAME_NOTES`` adds such a line to a case whose name is shared
but whose counts differ by design.

Each entry: ``(scenario, 0.x case, 1.0 case, why)``. A 0.x case may stand beside
several 1.0 cases and the other way round (each 1.0 tabulation is compared with
both of 0.x's backends). The conversion cases are paired by a rule rather than
listed, at whatever sizes were run: ``<method>_destring_<size>`` beside
``<method>_typed_<size>``, ``<method>_raw_<size>`` beside ``<method>_text_<size>``.
"""

PLAN_COUNTS = ("1.0 plans requests of another shape (wildcards, batched codes), "
               "reports its lookups itself and reads groups.json and groups/<name>.json "
               "while planning; the counts differ by design, neither is a regression or "
               "a gain")

SAME_NAME_NOTES = {
    ("metadata_workflow", "acs5_2023_b01001"):
        "same chain; 1.0's describe_groups returns the description instead of "
        "printing it",
    ("plan_discovery", "block_groups_state"): PLAN_COUNTS,
    ("plan_discovery", "block_groups_state_geometry"):
        "1.0 plans no boundaries yet (no boundary service is wired into its engine; "
        "plan warning geometry.unsupported): it plans the data only, 0.8.1 also looks "
        "counties up for TIGERweb; not comparable",
    ("plan_discovery", "place_remainder_state"): PLAN_COUNTS,
}

_CONVERT = ("0.x destrings cell by cell; 1.0 types each column as a whole from "
            "metadata (codes with leading zeros stay text) and converts a Result "
            "fetched by a run, not a response built from a list")
_CONVERT_TEXT = ("both give text columns; 1.0 converts a Result fetched by a run "
                 "(with its context columns), 0.x a response built from a list")
_TABULATE = ("1.0 tabulates without a data-frame library and returns a Tabulation; "
             "0.x printed the table: add 1.0's format_{kind} case to compare like "
             "with like")
_FORMAT = ("formatting 1.0's table as text, the part of 0.x's time that printing "
           "took; add it to 1.0's {kind} case")

PAIRS = [
    ("execute_many", "block_groups_2000_calls", "block_groups_2000_counties",
     "same 2,000 counties; 0.x as 2,000 one-county clauses, 1.0 as 25 clauses of 80 "
     "(1.0 takes at most 1,000 clauses): compare time per 1,000 rows"),
]
for _kind in ("unweighted", "weighted", "stratified", "where"):
    for _backend in ("polars", "pandas"):
        PAIRS.append(("tabulate", f"{_backend}_{_kind}", _kind,
                      _TABULATE.format(kind=_kind)))
        PAIRS.append(("tabulate", f"{_backend}_{_kind}", f"format_{_kind}",
                      _FORMAT.format(kind=_kind)))


#: ``convert_destring`` pairs, at every size: 0.x mode -> (1.0 mode, why).
CONVERT_MODES = {"destring": ("typed", _CONVERT), "raw": ("text", _CONVERT_TEXT)}


def _convert_partners(case: str):
    """``to_polars_destring_10k`` <-> ``to_polars_typed_10k``, and so on."""
    parts = case.split("_")
    if len(parts) != 4 or parts[0] != "to":
        return []
    method, mode, size = f"to_{parts[1]}", parts[2], parts[3]
    for old, (new, why) in CONVERT_MODES.items():
        if mode == old:
            return [(f"{method}_{new}_{size}", why)]
        if mode == new:
            return [(f"{method}_{old}_{size}", why)]
    return []


def partners(scenario: str, case: str):
    """``(other case, why)`` for every case paired with ``case``, on either side."""
    if scenario == "convert_destring":
        return _convert_partners(case)
    out = []
    for s, old, new, why in PAIRS:
        if s != scenario:
            continue
        if case == old:
            out.append((new, why))
        elif case == new:
            out.append((old, why))
    return out
