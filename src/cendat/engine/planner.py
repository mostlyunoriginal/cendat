"""The engine's planner: deliberately simple. Internal to engines.

It is a pure function of the resolved query and a
:class:`~cendat.contracts.planning.PlanningInputs` value (the policy, the
key's length, each target's batching, chunking and geometry capability),
which it checks first (:func:`cendat.contracts.planning.check_planning_inputs`).
Every request's size is the exact encoded length of its URL with a key of
the stated length (:func:`cendat.contracts.transport.encoded_length`); a
request that cannot fit the URL budget even with one code is refused with
``plan.request_too_long``.

Each partition's explicit codes are batched under its path, as many to a
request as the URL budget allows and never more than
:data:`MAX_CODES_IN_REQUEST` (one per request where the target's
product is not qualified for batching); before execution the partition is split
into one leaf per batch (:func:`cendat.engine.ledger.split_for_batches`), so
every data item serves exactly one leaf and asks for exactly its pattern. A
target with more requested columns than the policy allows is asked for in
chunks of columns joined on the geography (and ``GEO_ID`` where it is
requested); one boundary request per leaf when geometry is owed. Work is
numbered after the work already on record, so the ids of a retry's work
never collide with its parent's. Pure: the same input gives the same plan.
"""

from __future__ import annotations

from typing import Any, Optional, Sequence

from cendat.contracts import (
    ALL,
    Issue,
    PlanLimitError,
    Expansion,
    Expectation,
    Group,
    Partition,
    Plan,
    PlanEstimates,
    PlanPolicy,
    Request,
    Target,
    TigerQuery,
    Work,
    is_name,
    work_id,
)
from cendat.contracts.errors import clipped, quoted
from cendat.contracts.planning import GeometryCapability, PlanningInputs, TargetInputs, check_planning_inputs
from cendat.contracts.transport import encoded_length

GEOMETRY_SERVICE = "TIGERweb"

#: The most codes one request lists, whatever the URL budget. Measured
#: against the live service on 2026-12-21: a list of more than 1,000 codes,
#: in ``for=`` or in ``in=``, is answered HTTP 200 from its first 999 codes
#: only, the rest dropped without a sign.
MAX_CODES_IN_REQUEST = 1000


def default_capability(target: Target) -> GeometryCapability:
    """The default boundary layer for a target: one layer, filtered by
    each level whose upper-case name is a plain field name, ordered by
    ``GEOID``."""
    hierarchy = tuple(target.level.hierarchy)
    return GeometryCapability(
        service=GEOMETRY_SERVICE,
        layer=0,
        id_prefix=f"{target.level.sumlev}0000US" if target.level.sumlev else "",
        id_parts=hierarchy,
        order_by="GEOID",
        filters=tuple((n, n.upper()) for n in hierarchy if is_name(n.upper()) and n.upper().lower() != "key"),
    )


def default_inputs(query: Any, columns: Sequence[Sequence[str]], policy: Any, *, key_length: int = 0,
                   capability_version: int = 0, chunking: Optional[Sequence[bool]] = None,
                   capabilities: Optional[Sequence[Any]] = None) -> PlanningInputs:
    """Planning inputs as the engine fills them: batching of codes
    qualified for every product, chunking where ``chunking`` says (every
    target by default) with the geography and ``GEO_ID`` (where asked for)
    as the join key, and each target's capability (the default layer unless
    ``capabilities`` gives one, or None for no geometry)."""
    entries = []
    for i, target in enumerate(query.targets):
        geo = tuple(target.level.hierarchy)
        key = geo + (("GEO_ID",) if "GEO_ID" in columns[i] else ())
        capability = default_capability(target) if capabilities is None else capabilities[i]
        entries.append(TargetInputs(target=i, batching=("codes",), chunking=True if chunking is None else bool(chunking[i]),
                                    join_key=key, geometry=capability))
    return PlanningInputs(policy=policy, key_length=key_length, targets=tuple(entries), capability_version=capability_version)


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


def url_length(request: Request, key_length: int = 0) -> int:
    """The exact encoded length of a request's URL with a key of
    ``key_length`` characters."""
    return encoded_length(request, key_length=key_length)


def _too_long(partition: Partition, budget: int) -> PlanLimitError:
    return PlanLimitError(
        Issue(code="plan.request_too_long", field="settings", path=("plan", "url_budget"),
              message=f"A request for one code of {partition.id} is longer than the URL budget of {budget:,} bytes.")
    )


def batches(target: Target, partition: Partition, get: Sequence[str], url_budget: int, *, key_length: int = 0,
            batch_codes: bool = True) -> list:
    """The partition's codes in request batches: sorted, split greedily so
    that every URL, with a key of ``key_length`` characters, stays within
    ``url_budget`` and no batch holds more than :data:`MAX_CODES_IN_REQUEST`
    codes; one code to a batch when ``batch_codes`` is false. A wildcard is
    one batch. A request that cannot fit even with one code is
    ``PlanLimitError`` (``plan.request_too_long``)."""
    def fits(codes: Any) -> bool:
        return url_length(data_request(target, partition.path, codes, get), key_length) <= url_budget

    if partition.codes is ALL:
        if not fits(ALL):
            raise _too_long(partition, url_budget)
        return [ALL]
    out: list = []
    current: list = []
    for code in sorted(partition.codes):
        trial = current + [code]
        if (batch_codes or not current) and len(trial) <= MAX_CODES_IN_REQUEST and fits(tuple(trial)):
            current = trial
            continue
        if not current:
            raise _too_long(partition, url_budget)
        out.append(current)
        current = [code]
        if not fits(tuple(current)):
            raise _too_long(partition, url_budget)
    out.append(current)
    return out


def expansions(partition: Partition, per_request: int = 1) -> tuple:
    """What the data of the partition may add at run time, and its one
    allowance, in work items admitted (shared by every kind it names and by
    everything descended from the planned item), each asked for as
    ``per_request`` work items (one request, or every chunk of columns and
    their join). An explicit partition: room for the codes it asks for plus
    eight (a code missing from the reply is asked for again alone, and an
    over-long request divided). A wildcard partition with expected places:
    room for a check of each place in a batch under its parent and again
    alone, plus eight."""
    if partition.codes is not ALL and len(partition.codes) > 1:
        n = (len(partition.codes) + 8) * per_request
        return (Expansion(kind="confirm", limit=n), Expansion(kind="subdivide", limit=n))
    if partition.codes is ALL and partition.expect:
        return (Expansion(kind="confirm", limit=(2 * len(partition.expect) + 8) * per_request),)
    return ()


def allowance(work: Work, kind: Optional[str] = None) -> int:
    """A planned item's one allowance of expansion, in work items: the
    largest limit it names (0 when it names none, or does not name
    ``kind``)."""
    if kind is not None and all(x.kind != kind for x in work.may_expand):
        return 0
    return max((x.limit for x in work.may_expand), default=0)


def chunk_columns(target: Target, columns: Sequence[str], max_columns: int, key: Optional[Sequence[str]] = None) -> list:
    """The ``get`` items of each chunk, or one list when no chunking is
    needed. Every chunk repeats the join key's columns other than the
    geography (``key``; by default ``GEO_ID`` when it is requested)."""
    get = list(get_names(target, columns))
    if isinstance(target.measures, Group) or len(get) <= max_columns:
        return [get]
    geo = set(geography_names(target))
    key = [k for k in key if k not in geo] if key is not None else (["GEO_ID"] if "GEO_ID" in get else [])
    rest = [n for n in get if n not in key]
    size = max_columns - len(key)
    return [key + rest[i:i + size] for i in range(0, len(rest), size)]


def data_work(next_id: int, partition: Partition, target: Target, columns: Sequence[str], max_columns: int, *,
              parent: Optional[str] = None, kind: str = "data", key: Optional[Sequence[str]] = None) -> list:
    """The work for one partition's data: one request, or every chunk and a
    join (``key`` is the join key). A join combines only the chunks of its
    own run: chunks kept from an earlier result are for inspection and are
    never joined again."""
    geo = geography_names(target)
    chunks = chunk_columns(target, columns, max_columns, key)
    expects_all = Expectation(columns=tuple(columns), level=target.level, path=partition.path, codes=partition.codes,
                              expect=partition.expect)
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
                may_expand=expansions(partition, 1) if kind == "data" else (),
            )
        ]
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
            expects=expects_all,
            may_expand=expansions(partition, len(chunks) + 1),
        )
    )
    return out


def geometry_work(next_id: int, partition: Partition, target: Target, page_size: int, codes: Any = None,
                  capability: Optional[GeometryCapability] = None) -> Work:
    """A boundary request for the partition, from the target's capability
    entry (the default layer when None); ``codes`` narrows it to those
    codes at the target level (a retry asking only for the boundaries still
    missing), else it asks for the partition's own codes."""
    capability = capability or default_capability(target)
    codes = partition.codes if codes is None else codes
    filters = tuple((capability.field_for(name), (code,)) for name, code in partition.path
                    if code is not ALL and capability.field_for(name) is not None)
    level_field = capability.field_for(target.level.name)
    if codes is not ALL and level_field is not None:
        filters += ((level_field, tuple(codes)),)
    return Work(
        id=work_id(next_id),
        kind="geometry_page",
        partitions=(partition.id,),
        request=Request(
            endpoint="tiger_query",
            tiger=TigerQuery(service=capability.service, layer=capability.layer, filters=filters, order_by=capability.order_by,
                             page_size=page_size, out_fields=capability.out_fields),
        ),
        expects=Expectation(level=target.level, path=partition.path, codes=codes),
    )


def lookup_work(next_id: int, target: Target, path: tuple, parent_level: str, column: str = "NAME") -> Work:
    """The listing of ``parent_level`` under the explicit ``path``, asking
    for ``column`` (one the product has: ``NAME`` where it has it): it
    serves a discovery of a walk, no partition."""
    return Work(
        id=work_id(next_id),
        kind="lookup",
        partitions=(),
        request=Request(endpoint="data", product=target.product, get=(column,), for_=(parent_level, ALL), in_=_predicates(path)),
        expects=Expectation(columns=(column,) + tuple(n for n, _ in path) + (parent_level,), path=path),
    )


def make_plan(
    *,
    query: Any,
    intents: tuple,
    columns: tuple,
    partitions: tuple,
    policy: Any = None,
    capability_version: Optional[int] = None,
    catalog_generation: int,
    first_work: int,
    data: Sequence[str],
    geometry: Sequence[str] = (),
    lookups_sent: int = 0,
    resolve_sends: int = 0,
    warnings: tuple = (),
    geometry_codes: Optional[dict] = None,
    inputs: Optional[PlanningInputs] = None,
) -> Plan:
    """The plan: data work for the partitions in ``data`` (in ledger order),
    then boundary work for those in ``geometry`` whose target has a
    capability entry (a target without one gets a ``geometry.unsupported``
    warning and no boundary work). ``inputs`` are the planning inputs
    (made by :func:`default_inputs` from ``policy`` when None); they are
    checked first. ``geometry_codes`` maps a
    partition to the codes its boundary request is narrowed to."""
    from . import ledger as L

    if inputs is None:
        inputs = default_inputs(query, columns, policy if policy is not None else PlanPolicy(),
                                capability_version=capability_version or 0)
    elif policy is not None and policy != inputs.policy:
        raise ValueError("make_plan() was given two different policies")
    policy = inputs.policy
    capability_version = inputs.capability_version if capability_version is None else capability_version
    check_planning_inputs(inputs, query, columns)
    by_id = {p.id: p for p in partitions}
    added: list = []
    leaves_of: dict = {}
    work: list = []
    n = first_work
    for pid in data:
        p = by_id[pid]
        target = query.targets[p.target]
        entry = inputs[p.target]
        chunks = chunk_columns(target, columns[p.target], policy.max_columns, entry.join_key)
        widest = max(chunks, key=lambda c: url_length(data_request(target, p.path, ALL, c), inputs.key_length))
        cut = batches(target, p, widest, policy.url_budget, key_length=inputs.key_length, batch_codes=entry.batches_codes)
        leaves = L.split_for_batches(p, cut)
        if leaves != (p,):
            added.extend(leaves)
        leaves_of[pid] = leaves
        for leaf in leaves:
            items = data_work(n, leaf, target, columns[p.target], policy.max_columns, key=entry.join_key)
            work.extend(items)
            n += len(items)
    narrowed = geometry_codes or {}
    warned: set = set()
    for pid in geometry:
        for leaf in leaves_of.get(pid, (by_id[pid],)):
            capability = inputs[leaf.target].geometry
            if capability is None:
                warned.add(leaf.target)
                continue
            work.append(geometry_work(n, leaf, query.targets[leaf.target], policy.page_size, narrowed.get(leaf.id), capability))
            n += 1
    warnings = tuple(warnings) + unsupported_geometry(query, intents, inputs, warned)
    if added:
        partitions = L.ledger_order(tuple(partitions) + tuple(added))
    # One first send for every planned item that sends; and the most that
    # expansion may add: every item's one allowance, in work items admitted
    # (each sends at most once before its resends), so the sum bounds the
    # first sends it can make.
    exact = sum(1 for w in work if w.request is not None)
    extra = sum(allowance(w) for w in work)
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
        resolve_sends=resolve_sends,
    )


def unsupported_geometry(query: Any, intents: Sequence[Any], inputs: PlanningInputs, also: Any = ()) -> tuple:
    """A ``geometry.unsupported`` warning for each target that owes
    boundaries and has no capability entry."""
    out = []
    for intent in intents:
        t = intent.target
        if (intent.geometry and inputs[t].geometry is None) or t in also:
            target = query.targets[t]
            out.append(Issue(code="geometry.unsupported", field="options", path=("geometry",), product=target.product,
                             level=target.level,
                             message=f"Boundaries of {quoted(target.level.name)} in {clipped(target.product)} are not available; "
                             f"the data of set {t:d} is returned without them."))
    return tuple(dict.fromkeys(out))
