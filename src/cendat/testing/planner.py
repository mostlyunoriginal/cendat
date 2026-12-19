"""A deliberately simple planner for the reference engine.

One data request per partition (its codes batched under its explicit
path); a target with more requested columns than the policy allows is asked
for in chunks of columns joined on the geography (and ``GEO_ID`` where it
is requested); one boundary request per partition when geometry is owed.
Work is numbered after the work already on record, so the ids of a retry's
work never collide with its parent's. Pure: the same input gives the same
plan.
"""

from __future__ import annotations

from typing import Any, Optional, Sequence

from cendat.contracts import (
    ALL,
    Expansion,
    Expectation,
    Group,
    Partition,
    Plan,
    PlanEstimates,
    Request,
    Target,
    TigerQuery,
    Work,
    is_name,
    work_id,
)

GEOMETRY_SERVICE = "TIGERweb"


def geography_names(target: Target) -> tuple:
    return target.level.hierarchy


def get_names(target: Target, columns: Sequence[str]) -> tuple:
    """The ``get`` items of a target: its columns without the geography."""
    geo = set(geography_names(target))
    return tuple(n for n in columns if n not in geo)


def _predicates(path: tuple) -> tuple:
    return tuple((name, ALL if code is ALL else (code,)) for name, code in path)


def data_request(target: Target, path: tuple, codes: Any, get: Sequence[str]) -> Request:
    """A data request for ``codes`` at the target level under ``path``."""
    in_ = _predicates(path)
    group = target.measures.name if isinstance(target.measures, Group) else None
    return Request(
        endpoint="data",
        product=target.product,
        group=group,
        get=() if group else tuple(get),
        for_=(target.level.name, codes),
        in_=in_,
    )


def expansions(partition: Partition) -> tuple:
    """What a data request for the partition may add at run time, with the
    limit: the codes it asks for, plus eight."""
    if partition.codes is not ALL and len(partition.codes) > 1:
        n = len(partition.codes) + 8
        return (Expansion(kind="confirm", limit=n), Expansion(kind="subdivide", limit=n))
    if partition.codes is ALL and partition.asserted:
        return (Expansion(kind="confirm", limit=len(partition.asserted) + 8),)
    return ()


def chunk_columns(target: Target, columns: Sequence[str], max_columns: int) -> list:
    """The ``get`` items of each chunk, or one list when no chunking is
    needed. Every chunk repeats ``GEO_ID`` when it is requested."""
    get = list(get_names(target, columns))
    if isinstance(target.measures, Group) or len(get) <= max_columns:
        return [get]
    key = ["GEO_ID"] if "GEO_ID" in get else []
    rest = [n for n in get if n not in key]
    size = max_columns - len(key)
    return [key + rest[i:i + size] for i in range(0, len(rest), size)]


def data_work(next_id: int, partition: Partition, target: Target, columns: Sequence[str], max_columns: int, *,
              only: Optional[Sequence[str]] = None, parent: Optional[str] = None, kind: str = "data",
              fragments: Sequence[str] = ()) -> list:
    """The work for one partition's data: one request, or chunks and a join.
    ``only`` limits chunks to those holding these columns, and ``fragments``
    names the kept fragments the join combines with them (a re-join)."""
    geo = geography_names(target)
    chunks = chunk_columns(target, columns, max_columns)
    expects_all = Expectation(columns=tuple(columns), level=target.level, path=partition.path, codes=partition.codes,
                              asserted=partition.asserted)
    if len(chunks) == 1:
        get = chunks[0]
        return [
            Work(
                id=work_id(next_id),
                kind=kind,
                partitions=(partition.id,),
                parent=parent,
                request=data_request(target, partition.path, partition.codes, get),
                expects=expects_all,
                may_expand=expansions(partition) if kind == "data" else (),
            )
        ]
    if only is not None:
        wanted = set(only)
        chunks = [c for c in chunks if wanted & set(c) - {"GEO_ID"}] or chunks
    out = []
    for get in chunks:
        out.append(
            Work(
                id=work_id(next_id + len(out)),
                kind="data",
                partitions=(partition.id,),
                parent=parent,
                request=data_request(target, partition.path, partition.codes, get),
                expects=Expectation(columns=tuple(get) + geo, level=target.level, path=partition.path, codes=partition.codes),
            )
        )
    out.append(
        Work(
            id=work_id(next_id + len(out)),
            kind="join",
            partitions=(partition.id,),
            parent=parent,
            depends_on=tuple(w.id for w in out),
            fragments=tuple(fragments),
            expects=expects_all,
            may_expand=expansions(partition),
        )
    )
    return out


def geometry_work(next_id: int, partition: Partition, target: Target, page_size: int) -> Work:
    filters = tuple((name.upper(), (code,)) for name, code in partition.path if code is not ALL and is_name(name.upper()))
    if partition.codes is not ALL and is_name(target.level.name.upper()):
        filters += ((target.level.name.upper(), tuple(partition.codes)),)
    return Work(
        id=work_id(next_id),
        kind="geometry_page",
        partitions=(partition.id,),
        request=Request(
            endpoint="tiger_query",
            tiger=TigerQuery(service=GEOMETRY_SERVICE, layer=0, filters=filters, order_by="GEOID", page_size=page_size),
        ),
        expects=Expectation(level=target.level, path=partition.path, codes=partition.codes),
    )


def lookup_work(next_id: int, target: Target, path: tuple, parent_level: str, partitions: Sequence[str]) -> Work:
    return Work(
        id=work_id(next_id),
        kind="lookup",
        partitions=tuple(partitions),
        request=Request(endpoint="data", product=target.product, get=("NAME",), for_=(parent_level, ALL), in_=_predicates(path)),
        expects=Expectation(columns=("NAME",) + tuple(n for n, _ in path) + (parent_level,), path=path),
    )


def make_plan(
    *,
    query: Any,
    intents: tuple,
    columns: tuple,
    partitions: tuple,
    policy: Any,
    capability_version: int,
    catalog_generation: int,
    first_work: int,
    data: Sequence[str],
    geometry: Sequence[str] = (),
    rejoin: Optional[dict] = None,
    held_fragments: Any = (),
    lookups_sent: int = 0,
    warnings: tuple = (),
) -> Plan:
    """The plan: data work for the partitions in ``data`` (in ledger order),
    then boundary work for those in ``geometry``. ``rejoin`` maps a
    partition to ``(columns still missing, ids of its kept fragments)``; a
    join naming a fragment not in ``held_fragments`` is a ``ValueError``."""
    rejoin = rejoin or {}
    held = set(held_fragments)
    by_id = {p.id: p for p in partitions}
    work: list = []
    n = first_work
    for pid in data:
        p = by_id[pid]
        target = query.targets[p.target]
        only, kept = rejoin.get(pid, (None, ()))
        unknown = [f for f in kept if f not in held]
        if unknown:
            raise ValueError(f"a join of {pid} names fragments the earlier result does not hold: {', '.join(unknown)}")
        items = data_work(n, p, target, columns[p.target], policy.max_columns, only=only, fragments=kept)
        work.extend(items)
        n += len(items)
    for pid in geometry:
        p = by_id[pid]
        work.append(geometry_work(n, p, query.targets[p.target], policy.page_size))
        n += 1
    exact = sum(1 for w in work if w.request is not None)
    extra = sum(max((x.limit for x in w.may_expand), default=0) for w in work)
    return Plan(
        query=query,
        query_digest=query.digest(),
        catalog_generation=catalog_generation,
        policy=policy,
        capability_version=capability_version,
        intents=intents,
        columns=columns,
        partitions=partitions,
        work=tuple(work),
        warnings=warnings,
        estimates=PlanEstimates(requests_exact=exact, requests_estimated=exact + extra),
        lookups_sent=lookups_sent,
    )
