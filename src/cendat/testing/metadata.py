"""The reference engine's metadata source, from a scenario.

:class:`ScenarioMetadata` is the engine's metadata source
(:class:`cendat.engine.metadata.MetadataSource`) over a scenario's cases:
what each case says of its query's targets, as
:class:`~cendat.engine.metadata.QueryFacts` (:func:`case_facts`). Nothing
of a case's universes, features or scripts is in the facts.
"""

from __future__ import annotations

from typing import Any

from cendat.engine.metadata import IDENTIFIERS, QueryFacts, TargetFacts, unknown_query

__all__ = ["ScenarioMetadata", "case_facts"]


def case_facts(case: Any) -> QueryFacts:
    """What a :class:`~cendat.testing.Case` says about its query's targets:
    each target's columns, level record (with the parents the case lets stay
    a wildcard), identifier layout, boundary capability (the default layer
    unless the case gives one), the identifiers its universe holds, the
    listings it says cannot be made, whether its columns may be asked for
    in chunks, and, for a universe without ``NAME``, that its parents are
    listed by ``GEO_ID`` (as the catalog chooses). Nothing of its
    universes, features or scripts."""
    targets = []
    unlistable = set(case.unlistable)
    for t in range(len(case.query.targets)):
        universe = case.universes[t]
        record = case.level_record(t)
        listing: tuple = ()
        if universe.position("NAME") is None and universe.position("GEO_ID") is not None:
            listing = tuple((parent, "GEO_ID") for parent in record.level.requires)
        targets.append(
            TargetFacts(
                columns=case.columns[t],
                level=record,
                listing_columns=listing,
                layout=case.layouts[t],
                capability=case.capability(t),
                identifiers=tuple(x for x in IDENTIFIERS if universe.position(x) is not None),
                unlistable=frozenset((level, path) for target, level, path in unlistable if target == t),
                chunking=True if case.chunking is None else bool(case.chunking[t]),
            )
        )
    return QueryFacts(query=case.query, targets=tuple(targets))


class ScenarioMetadata:
    """The metadata source of a :class:`~cendat.testing.Scenario`
    (:class:`cendat.engine.metadata.MetadataSource`): its capability-map
    version, whether it requires a key and its product records, read from
    the scenario when asked, and the facts of each query's case
    (:func:`case_facts`), made when asked."""

    def __init__(self, scenario: Any) -> None:
        self._scenario = scenario

    @property
    def capability_version(self) -> int:
        return self._scenario.capability_version

    @property
    def requires_key(self) -> bool:
        return self._scenario.requires_key

    @property
    def products(self) -> tuple:
        return self._scenario.products

    def facts(self, query: Any, *, cancel: Any = None) -> QueryFacts:
        """The facts of ``query``'s case. ``cancel`` is accepted and
        ignored: a scenario is read from memory and never blocks."""
        case = self._scenario.case_for(query)
        if case is None:
            raise unknown_query(query)
        return case_facts(case)
