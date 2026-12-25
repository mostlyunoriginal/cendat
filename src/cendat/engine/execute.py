"""The work of a run after its plan is fixed, and its result. Internal to
engines.

:class:`_Execution` does the work, several requests at a time, and commits it
in plan order: data and confirmation tables settle into stored rows (a batch missing some
codes is split and each missing code confirmed on its own; a named place a
wildcard leaf expects that its reply did not show, an empty reply included,
is checked by a request of its own for the same leaf; a leaf whose request
is too long is divided), column chunks are joined
(:func:`_join_tables`), and boundaries are fetched and reconciled after the
data.

A table reply is read a batch of rows at a time (:class:`_Intake`): each
batch is checked (:class:`cendat.engine.checks.TableCheck`) and, for a
reply that settles a leaf, written to private storage
(:class:`cendat.engine.store.StagedRows`) that no ledger, result, fragment
or export can see; only when the last check has passed are the rows
committed, in one step, as the leaf's pieces. A check that fails, a cancel,
a limit or an exception discards them. The first work's reply goes through all
of that while it arrives (:class:`_Arriving`), and has no body; one of a work
behind it once its body is in. Chunks of columns wait for their
join as their replies' bodies (:class:`_Chunk`) or, when they were read as they
arrived, as their staged rows (:class:`_StagedChunk`), and are joined a batch at
a time (:func:`_join_tables`), of either kind, in the order of the first. What is held is reserved in the run's
account before it is held and given back when it goes: a reply's body
(``bytes_in_flight``) until its rows are committed or discarded, or the window
of one read as it arrives; a chunk's, or the rows it was read into,
until its join is settled; the workspace of sealing and joining
(``bytes_in_flight``) while it is used, and the private storage
(``retained_bytes`` and ``rows``) before each batch is written, in the
form the rows keep, so committing and publishing them never needs more.
Fragments and boundary features are retained too; at publication the
account holds exactly the result's retained storage
(:func:`cendat.engine.store.retained_of`).

Every counted limit is decided by the run's account
(:class:`cendat.engine.budget.Account`). Expansion is made whole or not at
all. A split or division reserves its partitions, its work (joins included),
its first sends and its share of the planned item's allowance in one step
before building the replacement. If anything does not fit, nothing is
created, the item ends ``limit_exceeded`` naming the limit, and chunks that
arrived for the leaf are kept for inspection only. It then assembles
the result (:meth:`_Execution.assemble`): the coverage is built only by
:func:`cendat.engine.ledger.derive_coverage` and checked against what the
query owes and against the rows held before it is published. Assembly
reads the execution's whole state (its work, partitions, rows, fragments,
boundaries and notices), so it stays a part of :class:`_Execution`.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
from array import array
import logging
import operator
import threading
from collections import deque
from dataclasses import dataclass, replace
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Optional, Sequence

from cendat.contracts import (
    ALL,
    Attempt,
    Column,
    Expectation,
    FAILURE_KINDS,
    FailureRecord,
    Issue,
    Notice,
    Partition,
    Plan,
    PlanLimitError,
    PlanPolicy,
    Progress,
    ReplyTable,
    Resolution,
    RunState,
    Work,
    WorkAdded,
    WorkFinished,
    column_problems,
    failure_code,
    obligations,
    partition_id,
    work_id,
)
from contextlib import ExitStack, nullcontext

from cendat.contracts.errors import quoted, shown_text
from cendat.contracts.ids import code_sort_key
from cendat.contracts.plan import REPLY_BATCH_ROWS
from cendat.contracts.coverage import UNRESOLVED_WORK_STATES, failure_records
from cendat.contracts.ledger_rules import check_addresses, is_primary

from . import attempts as A
from . import budget as B
from . import checks as C
from . import ledger as L
from . import planner as P
from . import replies as R
from .store import (
    SEAL_SCRATCH,
    SEGMENT_BLOCKS,
    SEGMENT_BYTES,
    SEGMENT_ROWS,
    ProvisionalStore,
    SegmentBuilder,
    SegmentRun,
    StagedRows,
    StoredFragment,
    StoredResult,
    StoredSet,
    _text_bytes,
    effective_columns,
    feature_bytes,
    geography_problems,
    held_bytes,
    open_segment_problems,
    segment_rows,
    staged_bound,
)
from .permit import NET, aside, crossing, permit_of, stepped
from .resolve import _evidence
from .work import _Cancelled, _Failure, _Internal, _WorkState, _failure, _issue, _redacted

if TYPE_CHECKING:
    from .driver import _Driver

logger = logging.getLogger("cendat.engine")

MAX_SUBDIVIDE_DEPTH = 3


@dataclass(frozen=True)
class _Provenance:
    """What a result records of the plan it was made under: the plan's
    digest (None when no plan was fixed), its policy, the capability-map
    version and the catalog generation. Taken from the plan itself, so a
    plan started later (after a catalog refresh, or under other default
    settings) keeps them."""

    plan_digest: Optional[str]
    policy: PlanPolicy
    capability_version: int
    catalog_generation: int

    @classmethod
    def of_plan(cls, plan: Plan) -> "_Provenance":
        return cls(plan.digest(), plan.policy, plan.capability_version, plan.catalog_generation)

    @classmethod
    def of_result(cls, result: Any) -> "_Provenance":
        policy = getattr(result, "policy", None)
        if not isinstance(policy, PlanPolicy):
            policy = PlanPolicy(version=result.policy_version)
        return cls(result.plan_digest, policy, result.capability_version, result.catalog_generation)


#: How many boundary features are read between two steps of the pacer (one of
#: some hundreds of points takes about a millisecond).
PACE_FEATURES = 4
#: How many rows a join reads, or makes, between two steps of the permit.
JOIN_STEP = 128


def _boundary_pairs(document: Any, capability: Any) -> Optional[list]:
    """A boundary reply's features as ``(GEO_ID, geometry text)`` pairs: the
    identifier is the capability's prefix and the feature's identifier
    field, the geometry its GeoJSON text (``"null"`` when it has none); an
    identifier that is not text is passed on for the checks to refuse. None
    when the document is not a collection of features."""
    if not isinstance(document, Mapping):
        return None
    features = document.get("features")
    if not isinstance(features, (tuple, list)):
        return None
    prefix = capability.id_prefix if capability is not None else ""
    id_field = capability.id_field if capability is not None else "GEOID"
    pairs = []
    for feature in C.paced(features, PACE_FEATURES, skip=PACE_FEATURES):
        if not isinstance(feature, Mapping):
            continue
        props = feature.get("properties")
        own = props.get(id_field) if isinstance(props, Mapping) else None
        geoid = prefix + own if isinstance(own, str) else own
        try:
            text = json.dumps(_geojson_order(feature.get("geometry")), separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            text = "null"
        pairs.append((geoid, text))
    return pairs


def _geojson_order(value: Any) -> Any:
    """A parsed JSON value as plain lists and dicts, each object's members
    in GeoJSON's usual order: ``type``, then ``coordinates``, then the rest
    by name. A geometry's text is thereby the same however the reply's
    parser kept the members."""
    if isinstance(value, Mapping):
        keys = [k for k in ("type", "coordinates") if k in value] + sorted(k for k in value if k not in ("type", "coordinates"))
        return {k: _geojson_order(value[k]) for k in keys}
    if isinstance(value, (list, tuple)):
        return [_geojson_order(v) for v in value]
    return value


@dataclass(frozen=True)
class _Over:
    """What a reply's check gives in place of its rows when a limit refused
    to hold its body: the limit's name."""

    limit: str
    nbytes: int
    status: Optional[int]
    #: The check never read it, so it says nothing of the key it was sent with.
    validated = False


class _Workspace:
    """What a reply's own seals ask for their workspace, in place of the
    run's account: the same answer, noting each amount refused."""

    __slots__ = ("account", "refused")

    def __init__(self, account: Any) -> None:
        self.account = account
        self.refused: list = []

    def reserve(self, amounts: Mapping) -> Any:
        given = self.account.reserve(amounts)
        if not given:
            self.refused.append(sum(amounts.values()))
        return given


#: What ends a work that the key's refusal kept from being asked for again.
_KEY_REFUSED = _Failure("invalid_key", None, False, "The request failed: invalid_key.")


def _seal_workspace(nbytes: int, n_rows: int) -> int:
    """What sealing a segment of that size asks
    (:meth:`~cendat.engine.store.Segment.seal_workspace`)."""
    return 3 * nbytes + 10 * n_rows + SEAL_SCRATCH


#: What sealing two full segments' worth of blocks asks, the last batch of each
#: past its bound: more than any segment of an ordinary set comes to.
LARGEST_SEAL = _seal_workspace(2 * SEGMENT_BYTES + 65536, SEGMENT_ROWS + REPLY_BATCH_ROWS)


class _Standing:
    """Who of a run's works holds staged rows, and what happens when its first
    work, whose reply is read as it arrives, finds no room for more.

    That reply may be any length, so nobody could set aside what it needs. The
    works behind it are bodies: their rows are staged only once they are all in,
    and can be staged again from them. So they give theirs up, **each by the hand
    that owns it**: the coordinator those that arrived, and a send's thread that
    is staging one, at its next batch (:meth:`yields`). Then the first tries once
    more. Its wait depends on no connection: a body still on its way holds no
    rows, and takes none while this stands."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holders: dict = {}  # id -> the intakes behind the first that hold rows
        self._asker: Optional[threading.Event] = None
        #: Set while the first work needs all the room there is.
        self.tight = False
        #: Hands a request to the coordinator, whatever it waits for
        #: (:meth:`~cendat.engine.inflight.Mailbox.call_owner`).
        self.call: Any = None

    def ask(self, cancel: Any) -> None:
        """The first work's send thread, in no turn: wait until nobody behind it
        holds rows, or it is cancelled."""
        crossing("a wait for room")
        done = threading.Event()
        with self._lock:
            self.tight, self._asker = True, done
        subscribe = getattr(cancel, "on_cancel", None)
        leave = subscribe(done.set) if subscribe is not None else None
        try:
            self.call(self)
            while not done.wait(NET) and not (cancel is not None and cancel.cancelled):
                pass
        finally:
            if leave is not None:
                leave()
        with self._lock:
            if self._asker is done:
                self._asker = None

    def yields(self, intake: Any) -> bool:
        """Whether ``intake``, about to stage rows, must not; else it holds
        some from here."""
        with self._lock:
            if self.tight:
                return True
            self._holders[id(intake)] = intake
            return False

    def left(self, intake: Any) -> None:
        """``intake`` holds no rows any more. Safe to repeat."""
        with self._lock:
            self._holders.pop(id(intake), None)
        self.look()

    def look(self) -> None:
        """Whoever asked goes on once nobody holds rows."""
        with self._lock:
            asker = self._asker if not self._holders else None
        if asker is not None:
            asker.set()

    def over(self) -> None:
        """The first work is done with, or begins anew."""
        if self.tight:  # set by its own send's thread, which has ended
            with self._lock:
                self.tight = False


class _Intake:
    """One table's rows on their way to the store, read a batch at a time
    (a reply's from its body, a join's from the rows it made).

    Each batch is given to the reply's checks
    (:class:`~cendat.engine.checks.TableCheck`, none for a join), and, for
    rows that settle a leaf, to the decisions of settling as they pass (the
    explicit codes asked for and the expected places that came back are
    noted, which are bounded by the request's own lists), and written to
    private storage
    (:class:`~cendat.engine.store.StagedRows`) that nothing else can see:
    each batch's rows and storage are reserved in the run's account
    (``rows``, ``retained_bytes``) before it is written. When a limit
    refuses a batch, the storage is let go and given back, the refusal is
    kept for the verdict, and the batches that follow are still checked
    (a check's problem comes before a limit, as it always has).

    The body of a reply is reserved (``bytes_in_flight``) by :meth:`hold`
    when it arrives, and given back by :meth:`close`, which also lets go of
    whatever was not committed. :meth:`close` is safe to repeat; every path
    that takes an intake closes it, an exception's included."""

    __slots__ = ("account", "check", "staged", "storage", "committed", "body", "refused", "kept", "nbytes", "n_rows",
                 "workspace", "given_up", "_wanted", "returned", "_expect", "_key", "hit", "_level", "standing", "store")

    def __init__(self, account: Any, *, header: Sequence, p: Partition, level: str, check: Optional[C.TableCheck],
                 positions: Optional[Sequence], width: int, nbytes: Optional[int], codes: Any = ALL,
                 expect: Sequence = (), standing: Optional[_Standing] = None) -> None:
        self.account = account
        #: Whom it tells that it holds rows, while its work is behind another
        #: (:class:`_Standing`); None: nobody.
        self.standing = standing
        self.store: Any = None  # of a reply read as it arrives (:class:`_Arriving`)
        self.check = check
        self.nbytes = nbytes
        self.n_rows = 0
        self.kept = 0
        self.refused: Optional[str] = None
        self.body: Any = None
        self.storage: Any = None
        self.committed = False
        self.workspace = _Workspace(account)
        self.staged = StagedRows(width, positions, self.workspace) if positions is not None else None
        #: Whether its rows were let go to make room, to be staged again.
        self.given_up = False
        self.returned: set = set()
        self.hit: set = set()
        self._wanted = self._expect = self._key = self._level = None
        if self.staged is not None:
            self._notes(header, p, level, codes, expect)

    def _notes(self, header: Sequence, p: Partition, level: str, codes: Any, expect: Sequence) -> None:
        """What is noted of rows that settle a leaf as they pass."""
        names = tuple(p.names) + (level,)
        if not all(n in header for n in names):
            return  # the checks will refuse the header
        header = list(header)
        key = operator.itemgetter(*[header.index(n) for n in names])
        single = len(names) == 1
        self._level = header.index(level)
        if codes is not ALL:
            self._wanted = set(codes)
        elif expect:
            self._expect = frozenset(tuple(a) for a in expect)
            self._key = (lambda r: (key(r),)) if single else key

    def hold(self, nbytes: int) -> Optional[str]:
        """Reserve a reply's body as it arrives: None, or the name of the
        limit that refused it."""
        held = self.account.hold_body(nbytes)
        if not held:
            return held.limit
        self.body = held
        return None

    @property
    def decided(self) -> bool:
        """Whether the checks have already found a problem that no later row
        can change."""
        return self.check is not None and self.check.decided

    def feed(self, rows: Sequence) -> None:
        """One batch of the table's rows, in order."""
        self.n_rows += len(rows)
        if self.check is not None:
            self.check.feed(rows)
            if self.check.decided:
                self._let_go()
                return
        if self.staged is not None:
            self.stage(rows)

    def stage(self, rows: Sequence) -> None:
        """The settling half of :meth:`feed`: note what came back, and write
        the rows to the private storage, reserved first. Every row is kept:
        none is dropped because another leaf would own it."""
        self.note(rows)
        if self.refused is not None or self.given_up:
            return
        if self.standing is not None and self.standing.yields(self):
            self.give_up_rows()  # the first work needs the room: the body stays
            return
        if self.storage is None:
            self.storage = self.account.reserve({})
        refused = self.storage.add({"rows": len(rows)})
        if refused is None:
            batch = self.staged.prepare(rows)
            refused = self.storage.add({"retained_bytes": batch.nbytes})
            if refused is None:
                # What sealing a full segment gave back is no longer held.
                freed = self.staged.write(batch)
                if freed:
                    self.storage.release({"retained_bytes": freed})
                return
        self.refused = refused.limit
        self._let_go()

    def note(self, rows: Sequence) -> None:
        """Count the rows, and note the codes and places that came back."""
        self.kept += len(rows)
        if self._level is not None:
            k = self._level
            if self._wanted is not None:
                wanted = self._wanted
                self.returned.update(c for c in (r[k] for r in rows) if c in wanted)
            elif self._expect is not None:
                expect, key = self._expect, self._key
                self.hit.update(a for a in (tuple(key(r)) for r in rows) if a in expect)

    def owed(self, room: int) -> int:
        """The largest workspace a seal of its rows was refused that a run
        doing one thing at a time, with ``room`` free, would have had."""
        return max((n for n in self.workspace.refused if n <= room), default=0)

    def give_up_rows(self) -> None:
        """Let the staged rows go; the body stays, to stage them again."""
        self._let_go()
        self.given_up = True

    def again(self, batches: Any) -> None:
        """Stage the rows from the start, ``batches`` of them read from the
        body: new storage, and nothing of what was refused before. They were
        checked already."""
        self._let_go()
        self.standing = None  # it is the first now: its rows are nobody's to ask for
        self.workspace = _Workspace(self.account)
        self.staged = StagedRows(self.staged.width, self.staged.positions, self.workspace)
        self.storage = self.refused = None
        self.kept, self.given_up = 0, False
        for rows in batches:
            self.stage(rows)

    def verdict(self) -> Optional[C.ReplyProblem]:
        """The checks' verdict over every row fed (None for a join)."""
        return self.check.verdict() if self.check is not None else None

    def storage_refusal(self) -> Optional[str]:
        """The limit that refused the rows' storage, as the store decided it
        when it took all the rows at once: ``rows`` when every row kept
        does not fit, else ``retained_bytes``. None when they were all
        written."""
        if self.refused is None:
            return None
        if self.refused != "rows" and self.account.fits({"rows": self.kept}) is not None:
            return "rows"
        return self.refused

    def staged_bytes(self) -> int:
        """The private storage reserved for the rows written."""
        return self.storage.left.get("retained_bytes", 0) if self.storage is not None else 0

    def _let_go(self) -> None:
        """Let the private storage go and give back what it reserved."""
        if self.staged is not None:
            self.staged.discard()
        if self.storage is not None:
            self.storage.release()
        if self.standing is not None:
            self.standing.left(self)

    def close(self) -> None:
        """Give back everything still reserved (the body, the storage) and
        let go of the rows not committed."""
        self._let_go()
        if self.body is not None:
            self.body.release()


class _Arriving(_Intake):
    """The intake of a reply read as it arrives, on its send's thread: its
    batches are checked and written to a provisional store
    (:class:`~cendat.engine.store.ProvisionalStore`) one by one, by whoever takes
    the reply in (:class:`cendat.engine.attempts.Arrival`). There is no body.

    :meth:`take` checks and counts a batch, once, and offers it to the
    store; when that has no room (it returns what refused), :meth:`put` offers the
    same batch again, and :meth:`refuse` makes the refusal final: the rows go,
    and those that follow are only checked."""

    __slots__ = ("settles", "_rows")

    def __init__(self, account: Any, *, header: Sequence, p: Partition, level: str, expectation: Any, positions: Sequence,
                 settles: bool, codes: Any, expect: Sequence, beside: Any, standing: Optional[_Standing]) -> None:
        columns = list(positions)
        #: The store, for the check to read the rows again from: of its own, for
        #: an intake that its check held would be left to the cyclic collector.
        self._rows = rows = [None]
        check = C.TableCheck(header, expectation, reread=lambda: _rows_again(rows[0], len(header), columns))
        super().__init__(account, header=header, p=p, level=level, check=check, positions=None, width=0, nbytes=None)
        self.settles = settles
        if settles:
            self._notes(header, p, level, codes, expect)
        self.standing = standing
        if not check.decided:
            self.store = self._rows[0] = ProvisionalStore(len(columns), positions, account, workspace=self.workspace, counted=settles,
                                          beside=None if settles else beside)
            self.staged, self.storage = self.store.staged, self.store.storage

    def take(self, rows: Sequence) -> Any:
        """A batch, the next in order: None, or what had no room for it."""
        self.n_rows += len(rows)
        self.check.feed(rows)
        if self.check.decided:
            self._let_go()
            return None
        if self.settles:
            self.note(rows)
        return self.put(rows)

    def put(self, rows: Sequence) -> Any:
        """Offer a batch that was taken to the store."""
        return self.store.add(rows) if self.store is not None else None

    def refuse(self, refused: Any) -> None:
        if refused is not None:
            self.refused = refused.limit
            self._let_go()

    def ask_for_room(self, cancel: Any) -> None:
        if self.standing is not None:
            self.standing.ask(cancel)

    def hand_over(self) -> Any:
        """Its store, which is the caller's from here (a chunk of columns)."""
        store, self.store, self._rows[0] = self.store, None, None
        self.staged = self.storage = None
        return store

    def _let_go(self) -> None:
        store, self.store, self._rows[0] = self.store, None, None
        if store is not None:
            store.discard()


def _rows_again(store: Any, width: int, columns: Sequence) -> Any:
    """The rows of a store again, for the check of a place that seems to come
    twice: as long as the reply's, with the columns there are."""
    batches = store.batches() if store is not None else iter(())
    while True:
        with aside():  # a store may read a file
            rows = next(batches, None)
        if rows is None:
            return
        out = []
        for r in rows:
            whole: list = [None] * width
            for k, cell in zip(columns, r):
                if k is not None:
                    whole[k] = cell
            out.append(whole)
        yield out


class _Chunk:
    """A chunk of columns waiting for its join: its header and the table
    its reply holds (backed by the reply's body; None for HTTP 204), and the
    reservation of that body (``bytes_in_flight``), given back by
    :meth:`release` when its join is settled or the chunk is dropped."""

    __slots__ = ("header", "table", "held", "_largest")

    def __init__(self, header: Sequence, table: Any = None, held: Any = None) -> None:
        self.header = list(header)
        self.table = table
        self.held = held
        self._largest = None

    def largest_row(self) -> int:
        """The largest encoded data row, measured once without decoding it."""
        if self._largest is None:
            body = R._join_body(self.table) if self.table is not None else None
            self._largest = 0 if body is None else max((b - a for a, b in stepped(R._row_spans(body), 1024)), default=0)
        return self._largest

    @classmethod
    def of_rows(cls, header: Sequence, rows: Sequence) -> "_Chunk":
        """A chunk holding ``rows`` themselves."""
        return cls(header, ReplyTable(header=tuple(header), rows=tuple(rows)) if rows else None)

    @property
    def n_rows(self) -> int:
        return self.table.n_rows if self.table is not None else 0

    @property
    def in_flight(self) -> int:
        """What it counts for among the run's bytes in flight."""
        return self.table.body_bytes if self.table is not None and self.table.body_backed else 0

    @property
    def bound(self) -> int:
        """The most its rows take once they are staged."""
        return staged_bound(self.in_flight, len(self.header))

    def let_go_batches(self) -> Any:
        """:meth:`batches`, for whoever reads it last."""
        return self.batches()

    def batches(self) -> Any:
        """The chunk's rows, a batch at a time (none for HTTP 204)."""
        return self.table.batches() if self.table is not None else iter(())

    def rows(self) -> list:
        """Every row of the chunk as one list (for tests; the engine reads
        a chunk by :meth:`batches`)."""
        return [row for batch in self.batches() for row in batch]

    def release(self) -> None:
        if self.held is not None:
            self.held.release()
            self.held = None


class _StagedChunk(_Chunk):
    """A chunk whose reply was read as it arrived: its rows are staged already,
    every column of the reply's header, in a provisional store that is its own
    until its join is settled."""

    __slots__ = ("store",)

    def __init__(self, header: Sequence, store: ProvisionalStore) -> None:
        super().__init__(header)
        self.store = store

    @property
    def n_rows(self) -> int:
        return self.store.n_rows if self.store is not None else 0

    @property
    def in_flight(self) -> int:
        return self.store.in_flight if self.store is not None else 0

    @property
    def bound(self) -> int:
        return self.store.nbytes if self.store is not None else 0

    def largest_row(self) -> int:
        """The most one of its rows would take in a reply."""
        return self.store.widest + 3 * len(self.header) + 2 if self.store is not None else 0

    def batches(self) -> Any:
        return map(tuple, self.store.batches()) if self.store is not None else iter(())

    def let_go_batches(self) -> Any:
        """A segment is let go as soon as it was read."""
        while self.store is not None and self.store.staged.segments:
            segment = self.store.staged.segments[0]
            yield from map(tuple, segment_rows(segment))
            self.store.drop_first()

    def release(self) -> None:
        store, self.store = self.store, None
        if store is not None:
            store.discard()


class _Step:
    """What the run held as its last head became one (:class:`_Execution`),
    kept until the next does. Only the head changes the lists measured here:
    a work behind it holds what is its own, and reservations.

    A step appends to one builder and may add a tail of new partitions
    and work. Fragments and boundary maps are replaced, never edited in
    place. Keep only lengths and references, including the open segment's
    original blocks, so an assembly failure can still recover earlier work.
    """

    def __init__(self, run: "_Execution", ws: _WorkState) -> None:
        self.ws = ws
        self.pid = ws.work.partitions[0]
        self.rows = run.rows_total
        self.work = len(run.order)
        self.partitions = len(run.partitions)
        self.notices = len(run.notices)
        self.pieces = len(run.segments.get(self.pid, ()))
        self.fragments = run.fragments.get(self.pid)
        self.features = run.features.get(ws.target)
        builder = run.builders.get(ws.target)
        self.layout = builder._checkpoint() if builder is not None else None

    def restore(self, run: "_Execution") -> None:
        ws = self.ws
        for wid in run.order[self.work:]:
            run.states.pop(wid, None)
            run.join_of.pop(wid, None)
        del run.order[self.work:]
        del run.notices[self.notices:]
        while len(run.partitions) > self.partitions:
            pid = run.partitions.pop().id
            run.by_id.pop(pid, None)
            run.segments.pop(pid, None)
            run.fragments.pop(pid, None)
        if self.pieces:
            del run.segments[self.pid][self.pieces:]
        else:
            run.segments.pop(self.pid, None)
        if self.layout is None:
            run.builders.pop(ws.target, None)
        else:
            run.builders[ws.target]._restore(self.layout)
        if self.fragments is None:
            run.fragments.pop(self.pid, None)
        else:
            run.fragments[self.pid] = self.fragments
        if self.features is None:
            run.features.pop(ws.target, None)
        else:
            run.features[ws.target] = self.features
        # A seal or a replacement may already have returned bytes. The
        # original layout fitted before this step, including on a retry.
        restored = {"retained_bytes": run.held(), "rows": self.rows,
                    ("features", ws.target): len(self.features or ())}
        delta = {q: n - run.account.used(q) for q, n in restored.items()}
        run.account.reduce({q: -n for q, n in delta.items() if n < 0})
        if run.account.charge({q: n for q, n in delta.items() if n > 0}) is not None:
            raise _Internal("cannot restore the earlier storage charge")
        ws.children = []
        ws.rows = None
        ws.state = "failed"
        ws.failure = _failure(ws, "exception", "An internal error prevented publication of this work.",
                              redact=run.ctx.redact)


def _drop_checked(made: Any) -> None:
    """Give back what a data reply's check made (:func:`_data_check`): the
    intake's body, its reserved rows and its staged storage."""
    if isinstance(made, tuple) and made[1] is not None:
        made[1].close()


class _DataCheck:
    """The check of a data reply, for the send's thread. It is given plain
    values, and never the run: what else it uses is private to the reply, or
    locked (the ``account``, the :class:`_Standing`). ``stores``: the rows settle
    ``p`` (else they are only checked, or kept as a chunk's). ``no_content``: the
    header an HTTP 204 is written with, the request's, for the bookkeeping of
    chunks.

    Called with a reply that is here whole, it returns ``(header, intake,
    reply)``, the intake its caller's to close (None for an HTTP 204); an
    :class:`_Over`; or a :class:`~cendat.engine.checks.ReplyProblem`. When it
    raises, or returns either of the last two, nothing is held. For a reply read
    as it arrives, :meth:`open` gives what its batches go to, and :meth:`arrived`
    returns the same of it at the end; there the intake stays with whoever brought
    it, unless it is returned.

    ``beside``: of a chunk read as it arrives, how many of its bytes may count
    as bytes in flight (:class:`~cendat.engine.store.ProvisionalStore`); set by
    the coordinator before its request is granted."""

    __slots__ = ("account", "columns", "level", "expectation", "p", "work", "stores", "no_content", "standing", "beside")

    def __init__(self, *, account: Any, columns: Sequence, level: str, expectation: Any, p: Partition, work: Work,
                 stores: bool, no_content: list, standing: Optional[_Standing] = None) -> None:
        self.account, self.columns, self.level, self.expectation = account, columns, level, expectation
        self.p, self.work, self.stores, self.no_content, self.standing = p, work, stores, no_content, standing
        self.beside: Any = lambda n_rows, more: False

    def __call__(self, reply: Any) -> Any:
        if reply.outcome == "empty":
            return self.no_content, None, reply  # no content: no header to check
        if reply.outcome != "table":
            return C.ReplyProblem("malformed_reply", "The reply is not a table.")
        # Every table is checked, a header with no rows included, before
        # anything settles: only then is it an empty answer. Its rows are
        # read a batch at a time, checked, and (for a reply that settles
        # a leaf) written to private storage, committed only once every
        # check has passed (_settle_rows). The pacer steps before each batch,
        # and as the rows are read again to tell two places apart.
        header, table = reply.table.header, reply.table
        intake = _new_intake(self.account, self.columns, self.level, self.p, header,
                             C.TableCheck(header, self.expectation, reread=lambda: C.paced(table.batches())),
                             store=self.stores, nbytes=reply.bytes, work=self.work, standing=self.standing)
        try:
            over = intake.hold(reply.bytes)
            if over is not None:
                intake.close()
                return _Over(over, reply.bytes, reply.status)
            for batch in C.paced(table.batches()):
                intake.feed(batch)
                if intake.decided:
                    break
            problem = intake.verdict()
        except BaseException:
            intake.close()
            raise
        if problem is not None:
            intake.close()
            return problem
        return list(header), intake, reply

    def open(self, header: Sequence[str], received: int = 0) -> _Arriving:
        """The header of a reply that is arriving is known: what its rows go
        to."""
        positions = _positions(self.columns, header) if self.stores else range(len(header))
        codes, expect = _asked_of(self.work, self.p)
        return _Arriving(self.account, header=header, p=self.p, level=self.level, expectation=self.expectation,
                         positions=positions, settles=self.stores, codes=codes, expect=expect, beside=self.beside,
                         standing=self.standing)

    def arrived(self, reply: Any, intake: Optional[_Arriving], over: Optional[str]) -> Any:
        """The reply is in, whole and a table: what it came to. ``over``: the
        limit that had no room for its bytes."""
        if over is not None or intake is None:
            return _Over(over or "bytes_in_flight", reply.bytes, reply.status)
        problem = intake.verdict()
        return problem if problem is not None else (list(reply.table.header), intake, reply)


def _asked_of(work: Work, p: Partition) -> tuple:
    """The codes a work asked for, and, for the primary request of a wildcard
    leaf, the places the leaf expects."""
    codes = work.expects.codes if work.expects.codes is not None else ALL
    return codes, p.expect if p.codes is ALL and _asks_whole(work, p) else ()


def _positions(columns: Sequence, header: Sequence[str]) -> list:
    """Where each of a set's ``columns`` is in a reply's ``header``."""
    index: dict = {}
    seen: dict = {}
    for i, h in enumerate(header):
        seen[h] = seen.get(h, 0) + 1
        index[(h, seen[h])] = i
    return [index.get((c.name, c.occurrence)) for c in columns]


def _new_intake(account: Any, columns: Sequence, level: str, p: Partition, header: Sequence[str],
                check: Optional[C.TableCheck], *, store: bool, nbytes: Optional[int], work: Work,
                standing: Optional[_Standing] = None) -> _Intake:
    """An intake for a table's rows (:class:`_Intake`), of a set of
    ``columns`` at ``level``; ``store``: the rows settle ``p`` (else they are
    only checked: a chunk). ``work`` is the item whose rows they are: the
    codes it asked for are noted, and, for the primary request of a wildcard
    leaf, the places the leaf expects."""
    positions = _positions(columns, header) if store else None
    codes, expect = _asked_of(work, p)
    return _Intake(account, header=header, p=p, level=level, check=check, positions=positions,
                   width=len(columns) if store else 0, nbytes=nbytes, codes=codes, expect=expect,
                   standing=standing if store else None)


class _InHand:
    """A work item in hand: its steps (a generator that yields each send it
    needs, a :class:`~cendat.engine.attempts.Sending`, and is resumed with it
    once it has its result), the send it waits for, and the exception to
    raise where it waits, if its attempt ended so. What a reply was checked
    into is the send's until the steps take it; steps stopped before that
    (an exception raised at their wait, or :meth:`_Execution._put_down`
    closing them) give it back.

    ``state``: ``asked`` (its place is asked for), ``put off`` (it wants one,
    and another work asks), ``out``, ``waiting`` (for the time of its next
    attempt), ``held`` or ``cut`` (its next attempt waits until it is the
    head's) or ``arrived`` (its steps can go on). ``shared``: whether another
    work was ever in hand with it. ``last``: its last failure that was to be
    tried again. ``facts``: what an answer that no attempt records yet was."""

    __slots__ = ("ws", "steps", "sending", "failure", "state", "shared", "last", "facts")

    def __init__(self, ws: _WorkState, steps: Any) -> None:
        self.ws = ws
        self.steps = steps
        self.sending: Optional[A.Sending] = None
        self.failure: Optional[BaseException] = None
        self.state = "asked"
        self.shared = False
        self.last: Any = None
        self.facts: Optional[tuple] = None

    @property
    def arrived(self) -> bool:
        return self.state == "arrived"

    @property
    def answer(self) -> Any:
        """What its steps will take, ``(status, value)``, or ``(None, None)``."""
        result = self.sending.result if self.sending is not None and self.failure is None else None
        return result[:2] if result is not None else (None, None)

    @property
    def intake(self) -> Optional[_Intake]:
        """What a data reply was checked into (None: nothing, or no rows)."""
        status, value = self.answer
        return value[1] if status == "ok" and isinstance(value, tuple) and len(value) == 3 else None

    def go_on(self) -> A.Sending:
        """Run the steps to the next send they need (``StopIteration`` at
        their end). An exception of the attempt is raised where they wait, as
        if they had made it themselves. Nothing here keeps the send's result
        or the exception while they run."""
        if self.failure is not None:
            return self.steps.throw(self._failed())
        return self.steps.send(self.sending)

    def _failed(self) -> BaseException:
        failure, self.failure = self.failure, None
        return failure


class _Execution:
    """The work of one run after its plan is fixed, and the assembly of its
    result.

    **The run's thread is a coordinator.** It has up to :attr:`width` requests
    out. Each work runs its own steps until it needs a send; the coordinator
    begins it and turns to whatever its mailbox hands over next
    (:mod:`cendat.engine.inflight`): an attempt no longer out, its reply checked
    and its rows staged on its send's thread (:mod:`cendat.engine.attempts`),
    which it settles, or a wait that is over, whose next attempt it begins. It
    never blocks on a send, a place or a backoff. It alone writes the run: the
    bytes received, the attempt records, the ledger, the storage and every
    event, in one order, with times that never go back.

    **The line** (``queue``) is the plan's order, and a work stays in it until it
    is committed. The first unfinished work is the *head*. Only the head is
    *committed*: taken from the line, its steps run on, whatever they add put at
    the front. So children stand before every later root, and work ids, the
    ledger, the notices, the pieces of rows and their order are what they are
    with one request at a time. A work behind the head that has its answer waits,
    *arrived*, checked and staged; only its steps wait. Its failed attempts, its
    retries, a deadline, a pause, a refused key and a cancel act at once. An
    exception that belongs to one work is raised in its turn.

    **How a reply is read** is fixed as its request goes out
    (:mod:`cendat.engine.attempts`). The head's is read as it arrives, however
    long it is. One that goes out behind it is read whole, up to
    :attr:`_Context.allowed`'s ceiling. When nobody gave that limit
    (``budgets.reply_bytes``), a longer one is *cut*: recorded, dropped, and asked
    for again once its work is the head. So such a request goes out behind the
    head only when one more attempt can be reserved for it
    (:meth:`_provided`), a resend of its own, after every first send not made yet
    and all that the head may still want; without resends (``retries=0``) a run
    whose replies nobody limited has one request out at a time.

    **What goes behind the head** (:meth:`_choose`): the next work of the line
    that needs a request, while fewer than :attr:`width` works want one and fewer
    than twice :meth:`_fitting` are behind the head. The chunks of a leaf go one
    after another, and boundaries one at a time. Then its memory must fit:

    * ``bytes_in_flight``: beside what every leaf in hand may take, the worst
      case of each leaf before it;
    * ``retained_bytes``: beside the most that the rows of every leaf in hand can
      take (:func:`~cendat.engine.store.staged_bound`), its own bodies. As that
      limit comes near, the run goes one at a time.

    **Leaves in parts, when nobody limited one reply**: their first part may be
    any length, and what their join needs goes by its rows. So nothing goes
    behind a first part until it is in, whether it is the head's, still behind,
    cut or tried again (:meth:`_choose`); and then only what leaves room, by the
    rows it has and the bytes its parts hold, for its next part, a seal and its
    join (:meth:`_joins_fit`). A leaf beside which there is no such room goes
    alone.

    **When the head finds no room for more rows** while its reply arrives, the
    works behind it give theirs up and keep their bodies (:class:`_Standing`);
    what is refused then is final.

    At most one work asks for a place at once, and the head's is asked before
    any other's.

    **The window is a promise.** Bodies kept behind the head are held until the
    head's next grants, so every send of a run that has several out belongs to one
    group of the queue for places (:mod:`cendat.engine.scheduler`), promised the
    run's whole worst case. The head's send opens it, when that is granted at
    once; otherwise that work goes alone, and the next tries.

    **The first keyed send goes alone**, a retry's and a remembered plan's
    included, until a reply to one was accepted (:attr:`gate`): a wrong key costs
    one request.

    **A run that completes one at a time completes at any width**, for the same
    replies and limits. A head whose rows, seals or join were refused memory that
    the run doing one thing at a time would have had is not committed yet
    (:meth:`_way_is_clear`): the run waits until nothing else is out; what stands
    behind gives up its staged rows, and as many of its bodies as must be count
    as ``retained_bytes``; the head's rows are staged again; and what is refused
    then is final. One case is not covered, and ends ``limit_exceeded`` naming the
    limit. It takes all of this together: a leaf is split, divided or confirmed
    after works behind it were sent; the bodies behind it are larger than the
    rows they will keep; and ``bytes_in_flight`` has no room for them beside what
    the follow-up needs, nor ``retained_bytes``.

    **What a run with several requests out may do otherwise** than one with one
    out, and only when it does not end complete: which work a limit refuses;
    requests on their way when the key is refused; and what an earlier work
    still had to ask when a later one was refused the key."""

    def __init__(self, driver: _Driver, *, plan: Optional[Plan], intents: tuple, columns: tuple, partitions: list,
                 prior: list, segments: dict, fragments: dict, features: dict, notices: list,
                 holders: tuple = (), provenance: Optional[_Provenance] = None, resolution: Optional[Resolution] = None,
                 discoveries: tuple = ()) -> None:
        self.driver = driver
        #: The listings of the walks the ledger was made from; a listing the
        #: rows held contradict is marked ``conflict`` when the result is
        #: built.
        self.discoveries = tuple(discoveries)
        #: The resolution evidence the result keeps.
        self.resolution = resolution if resolution is not None else _evidence(driver.ctx.facts, finished=False,
                                                                                         products=driver.engine._metadata)
        self.ctx = driver.ctx
        self.control = driver.control
        self.lease = driver.lease
        self.prior_chunks = {f.partition for f in self.lease.fragments()} if self.lease is not None else set()
        #: The works in hand, by id, in the order started.
        self.hand: dict = {}
        self.current: Optional[_WorkState] = None  # the work in hand whose steps or attempt run now
        #: The works not committed yet, in plan order, and what makes a work's
        #: steps: those of the phase under way.
        self.line: deque = deque()
        self.steps: Any = self._do
        self.window = False  # the run's sends are one promised group
        self.standing = _Standing()
        self.clearing = False  # nothing more goes out until the head is committed
        self.previous: Optional[_Step] = None
        self.interrupted = False
        self.quiet = False  # set when an event cannot be emitted while interrupted
        self.settings = driver.settings
        self.plan = plan
        if provenance is None:
            if plan is not None:
                provenance = _Provenance.of_plan(plan)
            else:
                generation = driver.ctx.generation if driver.ctx is not None else None
                provenance = _Provenance(None, driver.settings.plan, driver.engine._metadata.capability_version,
                                         generation if generation is not None else driver.engine.catalog.generation)
        self.provenance = provenance
        #: How requests are shaped: the plan's policy, not the run settings'.
        self.policy = provenance.policy
        self.query = driver.query
        self.intents = intents
        self.columns = columns
        self.partitions = partitions
        self.by_id = {p.id: p for p in partitions}
        self.prior = list(prior)
        self.states: dict = {}
        self.order: list = []
        #: Where each leaf's rows are: its pieces, in the order they arrived
        #: including pieces of unresolved leaves retained across retries.
        self.segments = {k: list(v) for k, v in segments.items()}
        #: Where this run appends rows, one per target.
        self.builders: dict = {}
        self.fragments = {k: list(v) for k, v in fragments.items()}
        self.features = {k: dict(v) for k, v in features.items()}
        #: Identifiers given no boundary in this run, by target, and why: an
        #: identifier refused once stays refused (see the reply checks).
        self.refused_features: dict = {}
        self.notices = list(notices)
        self.holders = tuple(holders)
        self.chunks: dict = {}
        self.queue: deque = deque()
        self.geometry_queue: deque = deque()
        self.cancelled = False
        self.rows_total = sum(s.n_rows for v in self.segments.values() for s in v)
        self.failures = 0
        self.done = 0
        self.join_of: dict = {}
        #: The run's account of its counted limits (shared with resolving).
        self.account = driver.ctx.account
        #: The limits that stopped work in this run, each named once in a
        #: notice.
        self.limits_reached: set = set()
        #: The leaves whose chunks were not kept for want of room, each named
        #: once in a notice.
        self.fragments_left_out: set = set()
        #: Unfinished work that may add work: whether the progress is an
        #: estimate, kept as a running count.
        self.expandable = 0
        self.next_work = 1 + max([int(r.work.id[1:]) for r in self.prior] + [int(w.id[1:]) for w in (plan.work if plan else ())] + [0])
        if plan is not None:
            for w in plan.work:
                ws = self._add(w)
                (self.geometry_queue if w.kind.startswith("geometry") else self.queue).append(ws)

    # -- bookkeeping ---------------------------------------------------------

    @property
    def bytes_total(self) -> int:
        """Bytes of every reply body this run received, of every kind
        (metadata and lookups while resolving included) and outcome, counted
        once as each arrived (:func:`cendat.engine.attempts.attempt`). Rows the engine makes
        itself (a join) are not replies, and are not counted."""
        return self.ctx.received_bytes if self.ctx is not None else 0

    def _target(self, w: Work) -> int:
        return self.by_id[w.partitions[0]].target

    def _add(self, w: Work) -> _WorkState:
        ws = _WorkState(w, self._target(w), self.ctx.run_id)
        if w.may_expand:
            self.expandable += 1
        self.states[w.id] = ws
        self.order.append(w.id)
        if w.kind == "join":
            for d in w.depends_on:
                self.join_of[d] = ws
        return ws

    def _new_id(self) -> str:
        wid = work_id(self.next_work)
        self.next_work += 1
        return wid

    def _total(self) -> int:
        return len(self.states)

    def _emit(self, cls: type, **fields: Any) -> None:
        """Emit an event. While the run is being wound up after an internal
        error, an event that cannot be emitted is skipped, and so are the
        rest."""
        if self.quiet:
            return
        try:
            self.control.emit(cls, **fields)
        except BaseException:
            if not self.interrupted:
                raise
            self.quiet = True

    def _progress(self) -> None:
        estimated = self.expandable > 0
        self._emit(Progress, done=min(self.done, self._total()), total=self._total(), estimated=estimated,
                   rows=self.rows_total, bytes=self.bytes_total, failures=self.failures)

    def _end(self, ws: _WorkState, state: str, *, kind: Optional[str] = None, reason: str = "", rows: Optional[int] = None,
             retryable: bool = False, cause: Optional[str] = None, retired: bool = False) -> None:
        """End a work item. ``retired``: work made unnecessary by the
        division of its leaf (it is ``not_attempted``, not a failure)."""
        if ws.state is None and ws.work.may_expand:
            self.expandable -= 1
        if ws.work.parent is not None and not ws.attempts:
            self.account.release_first_sends(ws.work.id)
        ws.state = state
        if rows is not None:
            ws.rows = rows
        if state in UNRESOLVED_WORK_STATES:
            ws.failure = _failure(ws, kind or state, reason or f"The work ended {state}.", retryable=retryable,
                                  redact=self.ctx.redact, cause=cause if cause in FAILURE_KINDS else None,
                                  limit=ws.limit if state == "limit_exceeded" else None)
            if not retired:
                self.failures += 1
        self.done += 1
        self._emit(WorkFinished, work_id=ws.work.id, state=state, rows=ws.rows,
                   limit=ws.limit if state == "limit_exceeded" else None)
        self._progress()

    def _notice(self, issue: Issue) -> None:
        issue = _redacted(issue, self.ctx.redact)
        self.notices.append(issue)
        self._emit(Notice, issue=issue)

    def _limited(self, ws: _WorkState, refused: Any) -> None:
        """End ``ws`` ``limit_exceeded``, its failure's reason naming the
        limit (``refused``: a :class:`~cendat.engine.budget.Refused`, or a
        limit's name), and name the limit once in a ``plan.too_large``
        notice of the run (its ``path`` ``("budgets", name)`` for a setting,
        its ``value`` the name), so an app can say which setting to raise."""
        limit = refused if isinstance(refused, str) else refused.limit
        ws.limit = limit
        # Nobody's budget, when the engine had less than the run's defaults.
        engines = self.account.engines(limit) if isinstance(refused, str) else refused.engines or self.account.engines(limit)
        if engines:
            reason = B.engines_reason()
        elif B.is_setting(limit):
            reason = f"The run's limit on {B.describe(limit)} (budgets.{limit}) was reached."
        elif limit == B.EXPANSION:
            reason = "The allowance of work added at run time for this planned item was reached."
        else:
            reason = f"The limit on {B.describe(limit)} was reached."
        self._end(ws, "limit_exceeded", reason=reason)
        if limit not in self.limits_reached:
            self.limits_reached.add(limit)
            value = getattr(self.settings.budgets, limit, None) if B.is_setting(limit) else None
            self._notice(B.limit_issue(limit, value, engines=engines))

    def _root(self, ws: _WorkState) -> str:
        """The planned item whose allowance of expansion ``ws`` draws on:
        up its expansion parents, and from a chunk of columns to its join
        (the item that decides the leaf)."""
        wid = ws.work.id
        seen: set = set()
        while wid not in seen:
            seen.add(wid)
            w = self.states[wid].work
            if w.parent is not None and w.parent in self.states:
                wid = w.parent
                continue
            join = self.join_of.get(wid)
            if join is not None:
                wid = join.work.id
                continue
            break
        return wid

    def _reserve_expansion(self, ws: _WorkState, kind: str, leaves: int, retiring: Sequence[str] = ()) -> Any:
        """Count first, then reserve before constructing any replacement.
        Each new leaf sends every chunk and needs a join if there is more
        than one. A split to confirm missing codes also keeps the returned
        rows in a partition that needs no work."""
        target = self.query.targets[ws.target]
        names = [c.name for c in self.columns[ws.target]]
        chunks = len(P.chunk_columns(target, names, self.policy.max_columns))
        sends = leaves * chunks
        work = sends + (leaves if chunks > 1 else 0)
        partitions = leaves + (1 if kind == "confirm" else 0)
        root = self.states[self._root(ws)].work
        allowance = (B.EXPANSION, root.id)
        if self.account.limit(allowance) is None:
            self.account.set_limit(allowance, P.allowance(root))
        if not P.allowance(root, kind):
            return B.Refused(allowance, work, 0)
        return self.account.reserve_expansion({"partitions": partitions, "work": work, allowance: work}, sends, retiring)

    def _admit_expansion(self, ws: _WorkState, partitions: Sequence[Partition], items: Sequence[Work],
                         reservation: Any, intake: Optional[_Intake] = None, *, expand: bool = True) -> tuple:
        """Stage the replacement in the run's private ledger before storing
        the rows of a split. Until the parent has children, undo any partial
        additions on refusal or interruption. Only the new tail can change.
        Once published, even an event failure leaves a whole expansion.
        ``expand`` false: the items are checks of ``ws``'s leaf, which
        ``ws`` does not hand its outcome to (it keeps no children)."""
        children = [item.id for item in items]
        following = max(self.next_work, 1 + max(int(wid[1:]) for wid in children))
        part_count, work_count, expandable = len(self.partitions), len(self.order), self.expandable
        ready = False
        try:
            self._add_partitions(partitions)
            added = [self._add(item) for item in items]
            reservation.assign_first_sends([item.id for item in items if item.request is not None])
            if intake is not None:
                refused = self._store(partitions[0].id, ws.work.id, ws.target, intake)
                if refused is not None:
                    return [], refused
            ready = True
        finally:
            if ready or (intake is not None and intake.committed):
                # Even an interruption returning from the store must leave
                # committed rows reachable through their new leaf.
                if intake is not None:
                    ws.rows = intake.kept
                if expand:
                    ws.children = children
                self.next_work = following
                reservation.commit()
            else:
                for item in items:
                    self.states.pop(item.id, None)
                    self.join_of.pop(item.id, None)
                    self.account.release_first_sends(item.id)
                del self.order[work_count:]
                self.expandable = expandable
                while len(self.partitions) > part_count:
                    self.by_id.pop(self.partitions.pop().id, None)
        self._emit(WorkAdded, parent=ws.work.id, work=tuple(children))
        return added, None

    # -- the loop ------------------------------------------------------------

    def run(self) -> None:
        """Do the work in plan order. A cancel ends what is unfinished as
        cancelled; any other exception at all is an internal error
        (:meth:`interrupt`)."""
        try:
            self._run()
        finally:
            # Nothing the run held stays reserved after it.
            self.account.release_first_sends()
            self._drop_chunks()
        self._note_conflicts()

    def _run(self) -> None:
        try:
            self.standing.call = self.ctx.mailbox.call_owner
            self._work(self.queue, self._do)
            if self.geometry_queue:
                self.control.phase("reconciling")
            self._work(self.geometry_queue, self._ask_geometry)
        except _Cancelled:
            self.cancelled = True
            try:
                self._commit_arrived()
            except BaseException as exc:  # noqa: BLE001 - as below
                self.interrupt(exc)
                return
            self._keep_arrived_chunks()
            for ws in self.states.values():
                if not ws.finished:
                    self._end(ws, "cancelled", reason="The run was cancelled before this work finished.")
        except BaseException as exc:  # noqa: BLE001 - keep what arrived
            self.interrupt(exc)

    def _work(self, line: deque, steps: Any) -> None:
        """Do the works of ``line`` in its order, the ones added to it
        meanwhile included. ``steps(ws)`` gives a work's steps (None: there
        is nothing more to do)."""
        self.line, self.steps = line, steps
        while True:
            while self.hand and self.ctx.mailbox.has_posted:
                self._take()
            head = self._head()
            if head is None:
                return
            hand = self.hand.get(head.work.id)
            if hand is not None:
                self.ctx.mailbox.head = hand.sending
                self._as_head(hand)
            if hand is None:
                if head.work.kind != "join" or self._may_join(head):
                    self._open(head)
                    continue
            elif hand.arrived:
                if self._way_is_clear(hand):
                    self._commit(hand)
                    continue
            elif hand.state in ("put off", "held", "cut") and self.ctx.mailbox.yields:
                self._go_on(hand)
                continue
            if not self.clearing:
                self._go_alone(hand)
                self._send_more()
                if hand.arrived:
                    continue
            self._take()

    def _head(self) -> Optional[_WorkState]:
        """The first work of the line that is not finished (a division ends
        the rest of its leaf), noted as the head as it becomes it."""
        while self.line and self.line[0].finished:
            self.line.popleft()
        if not self.line:
            return None
        ws = self.line[0]
        if self.previous is None or self.previous.ws is not ws:
            self.previous = _Step(self, ws)
        return ws

    def _take(self) -> None:
        """Take what the mailbox hands over next, and act on it. A cancelled
        attempt stops the run now, out of turn."""
        hand = self._hear()
        if hand is not None and isinstance(hand.failure, _Cancelled):
            self._resume(hand)
        self.current = None

    def _hear(self) -> Optional[_InHand]:
        """Park for the next thing that happens and deal with it: the work
        whose steps can go on, or None."""
        what, sending, *told = self.ctx.mailbox.next()
        if what == "room":
            self._make_way()
            return None
        hand = self.hand[sending.ws.work.id]
        self.current = hand.ws
        if what == "sent":
            hand.state = "out"
            return None
        if what == "due" and not self._provided(hand.ws, hand):
            hand.state = "held"
            return None
        return hand if self._attempted(hand, A.begin if what == "due" else A.settle, *told) else None

    def _open(self, ws: _WorkState, *, behind: bool = False, repeat: Any = None) -> None:
        """Take a work in hand and run its steps to the send they need, which
        is begun. The head may end without one: it is committed then.
        ``repeat``: a further attempt reserved for it (:meth:`_provided`)."""
        hand = _InHand(ws, None)
        self.current = ws
        if not behind:
            self.line.popleft()
        try:
            hand.steps = self.steps(ws)
            if hand.steps is not None:
                hand.sending = hand.go_on()
        except StopIteration:
            hand.steps = None
        except BaseException as exc:  # noqa: BLE001 - raised in its turn
            if not behind:
                raise
            hand.failure, hand.state = exc, "arrived"
        if hand.sending is not None:
            hand.sending.repeat = repeat
        elif repeat is not None:
            repeat.close()
        if hand.steps is None:
            self.current = None
            return
        if not behind:
            self.line.appendleft(ws)
        self.hand[ws.work.id] = hand
        if len(self.hand) > 1:
            for each in self.hand.values():
                each.shared = True
        if hand.failure is None:
            self._join_window(hand, behind)
            self._begin(hand)
        self.current = None

    def _begin(self, hand: _InHand, half: Any = None) -> None:
        """Begin its attempt, or ask again for the place it was put off from.
        A cancel stops the run now."""
        box = self.ctx.mailbox
        box.one_entry = True
        if hand.ws is self.line[0]:
            box.head = hand.sending
            self._as_head(hand)
        self.current = hand.ws
        self._attempted(hand, half if half is not None else A.begin)
        if isinstance(hand.failure, _Cancelled):
            self._resume(hand)

    def _as_head(self, hand: _InHand) -> None:
        """The head's next request, if it is still to go, brings a reply that is
        read as it arrives: say where a chunk's rows may count."""
        sending = hand.sending
        if hand.state != "out" and not hand.arrived and sending is not None and sending.data and not sending.check.stores:
            sending.check.beside = self._beside(hand.ws)

    def _go_on(self, hand: _InHand) -> None:
        self._begin(hand, A.resume if hand.state == "put off" else None)
        self.current = None

    def _commit(self, hand: _InHand) -> None:
        """The head has what it waited for: its steps run to their end."""
        self.current = hand.ws
        self.line.popleft()
        self._go_wide()
        self._resume(hand)
        self.current = None

    def _go_wide(self) -> None:
        """Requests may go behind the head again."""
        self.clearing = self.ctx.mailbox.frozen = False
        self.standing.over()

    def _resume(self, hand: _InHand) -> None:
        """Run a work's steps on from where they wait. It stays in hand when
        they raise."""
        try:
            hand.sending = hand.go_on()
        except StopIteration:
            del self.hand[hand.ws.work.id]
            return
        self.line.appendleft(hand.ws)  # they need another send
        self._begin(hand)

    def _attempted(self, hand: _InHand, half: Any, *told: Any) -> bool:
        """Do one half of an attempt (:func:`~cendat.engine.attempts.begin` or
        :func:`~cendat.engine.attempts.settle`) of the send ``hand`` waits
        for: whether its steps can go on. They cannot while the attempt is
        out, or while another waits for its time."""
        sending = hand.sending
        facts = sending.facts
        try:
            outcome = half(self.ctx, sending, *told)
            if outcome is None:
                hand.state = "asked"
                for each in self.hand.values():  # the head may have taken another's entry
                    if each.state in ("asked", "put off"):
                        each.state = self.ctx.mailbox.standing(each.sending)
                return False
            if outcome.status in ("retry", "cut"):
                if hand.ws is self.line[0]:
                    self._go_wide()  # it begins anew: nothing of it needs the room now
                if outcome.status == "cut":
                    hand.state = "cut"
                    return False
                sending.free_repeat()
                self.ctx.mailbox.later(sending, outcome.wait)
                hand.state, hand.last = "waiting", outcome.value
                return False
            sending.result = outcome.status, outcome.value, outcome.started
            hand.facts = facts if outcome.status == "ok" else None
        except BaseException as exc:  # noqa: BLE001 - raised where the steps wait
            hand.failure = exc
        sending.free_repeat()
        hand.state = "arrived"
        if self.standing.tight:
            self._give_way(hand)
        if hand.failure is None and outcome.status == "failed" and outcome.value.kind == "invalid_key":
            self._stop_keyed()
        return True

    # -- what goes behind the head -------------------------------------------

    @property
    def width(self) -> int:
        """How many works may want a request at once."""
        return self.settings.max_workers

    @property
    def gate(self) -> str:
        """Whether keyed requests may go beside one another: ``open`` once a
        reply to one was accepted; before that ``proving``, while one is in
        hand, or ``closed``; ``refused`` once the key was."""
        if self.ctx.key_refused:
            return "refused"
        if self.ctx.key_accepted:
            return "open"
        return "proving" if any(h.ws.work.request.keyed for h in self.hand.values()) else "closed"

    def _fitting(self) -> int:
        """How many of the largest replies the run may have out at once."""
        most = self.ctx.allowed
        return max(1, min(self.width, self.ctx.engine.sends_limit, most.flight // most.ceiling))

    def _leaf(self, ws: _WorkState) -> tuple:
        """The leaf a work settles, as the work that does (its join, for a
        chunk), and how many replies it takes."""
        join = self.join_of.get(ws.work.id)
        return (ws.work.id, 1) if join is None else (join.work.id, len(join.work.depends_on))

    def _worst(self, replies: int) -> int:
        """The most of ``bytes_in_flight`` a leaf of so many replies may need."""
        flight, ceiling = self.ctx.allowed
        return ceiling if replies == 1 else min(replies * ceiling, flight)

    def _claims(self) -> dict:
        """For each leaf in hand, or with a chunk held: what it counts for in
        ``bytes_in_flight``, and the most its rows can take of
        ``retained_bytes``. A reply counts for its largest size until the
        coordinator has taken it, so what it did not need is free while its
        rows are staged."""
        ceiling = self.ctx.allowed.ceiling
        out: dict = {}
        for ws in [hand.ws for hand in self.hand.values()] + [self.states[wid] for wid in self.chunks]:
            leaf, replies = self._leaf(ws)
            if leaf in out or leaf not in self.states:
                continue
            width = len(self.columns[ws.target] or ())
            hand = self.hand.get(ws.work.id)
            if replies == 1 and hand is not None and hand.arrived:
                intake = hand.intake
                nbytes = (intake.nbytes or 0) if intake is not None else 0
                out[leaf] = nbytes, (intake.staged_bytes() if isinstance(intake, _Arriving) else staged_bound(nbytes, width))
            else:
                out[leaf] = self._worst(replies), replies * staged_bound(ceiling, width)
        return out

    def _choose(self) -> Optional[_WorkState]:
        """The next work to go behind the head, or None (the class's
        docstring says when). Changes nothing."""
        box = self.ctx.mailbox
        if self.clearing or self.gate != "open" or self.ctx.cancel.cancelled or box.asks or box.has_posted:
            return None
        if any(hand.failure is not None for hand in self.hand.values()):
            return None  # it will stop the run: nothing behind it would be used
        wanting = sum(not hand.arrived for hand in self.hand.values())
        room = self.window and wanting < self.width and len(self.hand) - 1 < 2 * self._fitting()
        claims: Optional[dict] = None
        ahead, busy = 0, set()
        for ws in self.line:
            work = ws.work
            if ws.finished or work.kind == "join":
                continue
            if not work.request.keyed:
                return None  # boundaries go one at a time
            leaf, replies = self._leaf(ws)
            hand = self.hand.get(work.id)
            if hand is not None and hand.state == "put off":
                return ws  # it counts already
            # Until a leaf's first part is in, nobody knows how many rows its join
            # will have, and so what it needs: nothing goes behind that part.
            last = replies > 1 and not self.given and not self._first_part_in(leaf)
            if hand is None and leaf not in busy:
                if not room:
                    if not any(h.state == "put off" for h in self.hand.values()):
                        return None
                    continue
                if claims is None:
                    claims = self._claims()
                return ws if self._fits(leaf, replies, claims, ahead) and self._joins_fit(ws, claims) else None
            if hand is None or not hand.arrived or hand.answer[0] == "toolong":
                busy.add(leaf)
            if claims is None and room:
                claims = self._claims()
            if hand is None or not hand.arrived or replies > 1 or self._asks_more(hand):
                ahead = max(ahead, self._worst(replies) - (claims or {}).get(leaf, (0, 0))[0])
            if last:
                return None
        return None

    @property
    def given(self) -> bool:
        """Whether the caller limited one reply: then no reply is longer than
        what is reserved for it."""
        return self.settings.budgets.given("reply_bytes")

    def _first_part_in(self, leaf: str) -> bool:
        """Whether the first of the chunks that the join ``leaf`` waits for has
        its answer, whatever that is: its rows are counted then."""
        first = self.states[self.states[leaf].work.depends_on[0]]
        hand = self.hand.get(first.work.id)
        return first.finished or (hand is not None and hand.arrived and hand.answer[0] != "toolong")

    def _part_rows(self, leaf: str) -> int:
        """The rows of the first part of a leaf that has one with rows: what its
        join indexes."""
        most = 0
        for wid in self.states[leaf].work.depends_on:
            chunk, hand = self.chunks.get(wid), self.hand.get(wid)
            intake = hand.intake if hand is not None and hand.arrived else None
            most = max(most, chunk.n_rows if chunk is not None else 0, intake.n_rows if intake is not None else 0)
        return most

    def _part_bytes(self, leaf: str) -> tuple:
        """Of a leaf in parts: what those that are in count for among the bytes
        in flight, how many are on their way (or want to be), and how many are
        not in yet."""
        held = out = left = 0
        for wid in self.states[leaf].work.depends_on:
            chunk, hand = self.chunks.get(wid), self.hand.get(wid)
            if chunk is not None:
                held += chunk.in_flight
            elif self.states[wid].finished:
                continue
            elif hand is not None and hand.arrived:
                intake = hand.intake
                store = intake.store if intake is not None else None
                held += store.in_flight if store is not None else (intake.nbytes or 0) if intake is not None else 0
            else:
                left += 1
                out += hand is not None
        return held, out, left

    def _join_needs(self, leaf: str, rows: int) -> int:
        """What the join of a leaf with so many rows takes beside its parts, by
        the most its rules allow it (:func:`_join_layout`), and a seal."""
        parts = len(self.states[leaf].work.depends_on)
        return (JOIN_ROW_BYTES + JOIN_CHUNK_ROW_BYTES * (parts - 1)) * rows + JOIN_WINDOW_BYTES + LARGEST_SEAL

    def _joins_fit(self, ws: _WorkState, claims: dict) -> bool:
        """Whether, with ``ws`` out as well, every leaf in parts before it still
        has room for its next part and then its join, by the rows it really has
        and the bytes its parts really hold. (With a limit on one reply that was
        given, the rules for bodies are enough.)"""
        if self.given:
            return True
        flight, ceiling = self.ctx.allowed
        total, ahead, seen = ceiling, 0, set()
        for other in self.line:
            if other.finished or other.work.kind == "join":
                continue
            if other is ws:
                break
            leaf, replies = self._leaf(other)
            if leaf in seen or (leaf not in claims):
                continue
            seen.add(leaf)
            if replies == 1:
                total += claims[leaf][0]
                continue
            held, out, left = self._part_bytes(leaf)
            total += held + out * ceiling
            ahead = max(ahead, (ceiling if left and not out else 0) + self._join_needs(leaf, self._part_rows(leaf)))
        return not ahead or total + ahead <= flight

    def _beside(self, ws: _WorkState) -> Any:
        """Of a chunk of the head that is read as it arrives, how many bytes may
        count as bytes in flight, as its body would: ``(rows so far, bytes) ->
        bool``. No more than a body may have, and never so many that what this
        one still holds of its bytes, the next part, a seal and the join would lack
        room; the rest is retained."""
        leaf, replies = self._leaf(ws)
        flight, ceiling = self.ctx.allowed
        held, _, left = self._part_bytes(leaf)
        others = sum(c[0] for key, c in self._claims().items() if key != leaf)
        room = flight - others - held - min(B.READ_WINDOW, ceiling) - (ceiling if left > 1 else 0)
        fixed = self._join_needs(leaf, 0)
        each = self._join_needs(leaf, 1) - fixed
        # A join and a seal can do with less than they usually take: under a
        # small limit a chunk's rows still count where its body did.
        fixed = min(fixed, flight // 4)

        def fits(n_rows: int, nbytes: int) -> bool:  # on the send's thread: numbers, not the run
            return nbytes <= ceiling and nbytes + fixed + each * n_rows <= room

        return fits

    def _provided(self, ws: _WorkState, hand: Optional[_InHand] = None) -> Any:
        """Whether ``ws`` may send its next request now. The head may. Behind it
        a reply is read as a body, up to what is reserved for it; when nobody
        gave that limit, a longer one must be asked for again. So a further
        attempt is reserved first: one of the request's own, and only when the
        run's counts still have every first send not made yet, and all that the
        head may want. It gives the reservation, True when none is needed, or
        None."""
        if self.given or ws.work.request is None or not ws.work.request.keyed or (hand is not None and (
                ws is self.line[0] or hand.sending.repeat is not None)):
            return True
        retries = self.settings.retries
        if (hand.sending.n if hand is not None else 0) + 1 > retries:
            return None
        own = int(hand is not None or not self.account.promised_send(ws.work.id))
        amounts = self.ctx.send_quantities()
        # Counting takes a look at every work left, and this is asked for each of
        # them: not when what they could want at most is there.
        repeat = self.account.reserve_behind(amounts, self._most_owed() + own)
        if repeat is None:
            repeat = self.account.reserve_behind(amounts, self._sends_owed(ws) + own)
        if repeat is not None and hand is not None:
            hand.sending.repeat = repeat
        return repeat

    def _most_owed(self) -> int:
        """No less than :meth:`_sends_owed`, without a look at each work: every
        one left but those whose first send is counted already."""
        left = len(self.line) + (len(self.geometry_queue) if self.line is not self.geometry_queue else 0)
        head = self._leaf(self.line[0])[1] if self.line else 0
        return max(0, left - self.account.promised_sends) + head * self.settings.retries

    def _sends_owed(self, but: _WorkState) -> int:
        """The first sends not made yet, those of boundaries included, and what
        the head's leaf may still want beyond them."""
        account, retries = self.account, self.settings.retries
        head = self._leaf(self.line[0])[0] if self.line else None
        owed = 0
        for ws in itertools.chain(self.line, self.geometry_queue if self.line is not self.geometry_queue else ()):
            if ws.finished or ws.work.request is None:
                continue
            hand = self.hand.get(ws.work.id)
            if hand is None and ws is not but and not account.promised_send(ws.work.id):
                owed += 1
            if self._leaf(ws)[0] == head:
                owed += retries - max(0, (hand.sending.n if hand is not None and hand.sending is not None else 0) - 1)
        return owed

    def _asks_more(self, hand: _InHand) -> bool:
        """Whether committing what has arrived for a plain leaf will ask for
        more: codes or places it did not show, or its division."""
        status, value = hand.answer
        if status == "toolong":
            return True
        if status != "ok" or isinstance(value, _Over):
            return False
        ws, intake = hand.ws, hand.intake
        p = self.by_id[ws.work.partitions[0]]
        if _asks_whole(ws, p) and p.codes is ALL:
            return any(a not in (intake.hit if intake is not None else ()) for a in p.expect)
        asked = p.codes if _asks_whole(ws, p) else [a[-1] for a in check_addresses(ws)]
        return intake is not None and intake.n_rows > 0 and any(c not in intake.returned for c in asked)

    def _fits(self, leaf: str, replies: int, claims: dict, ahead: int) -> bool:
        """Whether a leaf's next request may go behind what is in hand: the
        two rules of memory. ``ahead``: the most any leaf before it may need
        beyond its claim."""
        flight, ceiling = self.ctx.allowed
        new = 0 if leaf in claims else self._worst(replies)
        if sum(c[0] for c in claims.values()) + new + ahead > flight:
            return False
        kept = sum(c[1] for key, c in claims.items() if key != leaf)
        return self.account.used("retained_bytes") + kept + replies * ceiling <= self.settings.budgets.retained_bytes

    def _send_more(self) -> None:
        """Let as many go behind the head as may."""
        while True:
            ws = self._choose()
            if ws is None:
                return
            hand = self.hand.get(ws.work.id)
            if hand is None:
                repeat = self._provided(ws)
                if not repeat:
                    return  # it waits until it is the head
                self._open(ws, behind=True, repeat=None if repeat is True else repeat)
            else:
                self._go_on(hand)

    def _join_window(self, hand: _InHand, behind: bool) -> None:
        """Say whose bodies its reply's is kept with: the window's, while the
        run has one. The head opens it when another could go beside it."""
        if not hand.sending.request.keyed:
            return
        if len(self.hand) == 1 and not self.chunks:
            self.window = self.width > 1 and self.gate == "open" and self._another_fits(hand)
        if self.window:
            flight, ceiling = self.ctx.allowed
            hand.sending.keep = "window", -(-flight // ceiling) + 1

    def _another_fits(self, hand: _InHand) -> bool:
        """Whether a request of another leaf could go beside ``hand``, the
        only one in hand."""
        mine, replies = self._leaf(hand.ws)
        claims = self._claims()
        for ws in self.line:
            if not ws.finished and ws.work.kind != "join":
                leaf, other = self._leaf(ws)
                if leaf != mine:
                    return ws.work.request.keyed and self._fits(leaf, other, claims, self._worst(replies) - claims[mine][0])
        return False

    def _go_alone(self, hand: Optional[_InHand]) -> None:
        """The head waits for a window that was not promised at once: it asks
        as if there were none, where it stands."""
        if hand is None or hand.state != "asked" or hand.sending.keep is None or hand.sending.keep[0] != "window":
            return
        box = self.ctx.mailbox
        if box.requester.grants.bytes.promised((self.ctx.run_id, "window")):
            return
        leaf, replies = self._leaf(hand.ws)
        keep = None if replies == 1 else (leaf, replies)
        if box.ask_as(hand.sending, None if keep is None else ((self.ctx.run_id, leaf), replies)):
            hand.sending.keep = keep
            self.window = False

    def _stop_keyed(self) -> None:
        """The key was refused: nothing keyed goes out any more. What is out
        goes on; a work that only wanted a request has its answer, which its
        steps get in their turn."""
        self.ctx.key_refused = True
        for hand in self.hand.values():
            if hand.arrived or hand.state == "out" or not hand.sending.request.keyed:
                continue
            self.ctx.mailbox.forget(hand.sending)
            hand.sending.let_go()
            hand.sending.free_repeat()
            last = hand.last if hand.last is not None else _KEY_REFUSED
            hand.sending.result = ("failed" if hand.ws.attempts else "unsent"), last, hand.sending.started
            hand.state = "arrived"

    # -- the last word on memory ---------------------------------------------

    def _alone(self) -> bool:
        """Whether no request of the run is out. If one is, none follows it
        until the head is committed; whoever waits for a place is put off."""
        if not self.clearing:
            self.clearing = self.ctx.mailbox.frozen = True
            self.ctx.mailbox.hold_back()
            for hand in self.hand.values():
                if hand.state == "asked":
                    hand.state = "put off"
        return not any(hand.state == "out" for hand in self.hand.values())

    def _make_way(self) -> None:
        """The head, whose reply is read as it arrives, has no room for more
        rows (:class:`_Standing`): nothing more is sent until it is over, and
        what arrived behind it gives its rows up."""
        self._alone()
        for hand in list(self.hand.values()):
            self._give_way(hand)
        self.standing.look()

    def _give_way(self, hand: _InHand) -> None:
        intake = hand.intake if hand.arrived and hand.ws is not self.line[0] else None
        if intake is not None and not isinstance(intake, _Arriving) and intake.staged is not None and not intake.given_up:
            intake.give_up_rows()

    def _stream_is_clear(self, hand: _InHand, intake: "_Arriving") -> bool:
        """:meth:`_way_is_clear` of a reply that was read as it arrived. What
        refused its rows is final, for it had asked for all the room there is.
        But a segment of it that found no workspace is still open, and is sealed
        by the commit, once that finds as much as with nothing else in hand."""
        store = intake.store
        if intake.refused is not None or store is None:
            return True
        owed = max((s.seal_workspace() for s in store.staged.unsealed_ones()), default=0)
        needed = max(owed, self._commit_workspace(hand.ws.target, intake))
        if self.account.left("bytes_in_flight") < needed <= (self.account.limit("bytes_in_flight") or 0):
            if not self._alone():
                return False
            self._make_room(needed, 0, 0, hand)
        return True

    def _way_is_clear(self, hand: _InHand) -> bool:
        """Whether the head, which has its answer, may be committed now. Not
        while memory was refused to it, or its commit would find too little to
        seal a segment, that it would have had with nothing else in hand:
        first everything out must have come, and make room (the class's
        docstring). False: not yet."""
        intake = hand.intake
        if intake is None or intake.staged is None or not hand.shared:
            return True
        if isinstance(intake, _Arriving):
            return self._stream_is_clear(hand, intake)
        table = hand.answer[1][2].table
        if intake.given_up:
            self._stage_again(intake, table)
        room = (self.account.limit("bytes_in_flight") or 0) - (intake.nbytes or 0)
        for _ in range(3):
            owed, needed = intake.owed(room), self._commit_workspace(hand.ws.target, intake)
            tight = needed if self.account.left("bytes_in_flight") < needed <= room else 0
            if intake.refused is None and not owed and not tight:
                break
            if not self._alone():
                return False
            self._make_room(max(owed, tight), 0, staged_bound(intake.nbytes or 0, intake.staged.width), hand)
            if intake.refused is not None or owed:
                self._stage_again(intake, table)
        return True

    def _may_join(self, ws: _WorkState) -> bool:
        """The same of a join, which is the head: whether its index, its
        window, one seal and its rows have their room."""
        chunks = [(d, self.chunks[d]) for d in ws.work.depends_on if d in self.chunks]
        if not self.hand or len(chunks) < len(ws.work.depends_on):
            return True
        body = sum(c.in_flight for _, c in chunks)
        with self._turn():
            indexes, overhead, row = _join_layout(chunks)
        block = 2 * REPLY_BATCH_ROWS * sum(c.largest_row() for _, c in chunks)
        least = indexes + overhead + row
        needed = max(least, indexes + JOIN_WINDOW_BYTES) + _seal_workspace(2 * SEGMENT_BYTES + block, SEGMENT_ROWS)
        needed = min(needed, (self.account.limit("bytes_in_flight") or 0) - body)
        kept = sum(c.bound for _, c in chunks)
        if self.account.left("bytes_in_flight") < needed or self.account.left("retained_bytes") < kept:
            if not self._alone():
                return False
            self._make_room(needed, least, kept)
        self.clearing = self.ctx.mailbox.frozen = False
        return True

    def _commit_workspace(self, target: int, intake: _Intake) -> int:
        """The workspace that committing ``intake`` takes, should it fill a
        segment."""
        builder = self.builders.get(target)
        parts = [s for s in (builder.open if builder is not None else None, intake.staged.segment) if s is not None and not s.sealed]
        nbytes, rows, blocks = sum(s.nbytes for s in parts), sum(s.n_rows for s in parts), sum(len(s.blocks) for s in parts)
        full = nbytes >= SEGMENT_BYTES or rows >= SEGMENT_ROWS or blocks >= SEGMENT_BLOCKS
        return _seal_workspace(nbytes, rows) if full else 0

    def _make_room(self, needed: int, least: int, kept: int, head: Optional[_InHand] = None) -> None:
        """What has arrived behind the head keeps its bodies and nothing
        else, and of those as many as must be, and no more, the last in the line first, count
        as ``retained_bytes``, until ``needed`` bytes of ``bytes_in_flight`` are
        free. Beyond the ``least`` it cannot do without, only as long as that
        leaves ``kept`` bytes for the head's own rows."""
        behind = [hand.intake for hand in (self.hand.get(ws.work.id) for ws in self.line) if hand is not None and hand is not head]
        behind = [intake for intake in behind if intake is not None]
        for intake in behind:
            if intake.staged is not None and not intake.given_up:
                intake.give_up_rows()
        bodies = [(intake.body, intake.nbytes or 0) for intake in behind if hasattr(intake.body, "count_as")]
        for body, _ in bodies:
            body.count_as("bytes_in_flight")  # one moved for an earlier head
        for body, nbytes in reversed(bodies):
            free = self.account.left("bytes_in_flight")
            if free >= needed or (free >= least and self.account.left("retained_bytes") - nbytes < kept):
                return
            body.count_as("retained_bytes")

    def _stage_again(self, intake: _Intake, table: Any) -> None:
        with self._turn():
            intake.again(stepped(table.batches()))

    # -- stopping ------------------------------------------------------------

    def _put_down(self, *, spare: Sequence = ()) -> dict:
        """The run stops: every attempt still out is decided and accounted
        for, and recorded ``cancelled``, but for those of the works in
        ``spare``; every wait is dropped, and what a finding nobody settled
        holds is given back. Works that have their answer stay in hand, but for
        ``spare``. What the service had sent for each of these, ``(status,
        bytes)`` by the work's id, where no attempt recorded says it."""
        self.current = None
        A.unwind(self.ctx, cancelled=True, spare=spare)
        sent = {}
        for hand in list(self.hand.values()):
            mine = any(ws is hand.ws for ws in spare)
            if hand.arrived and not mine:
                continue
            del self.hand[hand.ws.work.id]
            if hand.steps is not None:
                hand.steps.close()
            facts = A.give_up(self.ctx, hand.sending) if hand.sending is not None else None
            if facts is not None and mine:
                sent[hand.ws.work.id] = facts
        return sent

    def _commit_arrived(self) -> None:
        """The run was cancelled: what had arrived and was checked is
        committed, in plan order, and nothing is sent for it. The works a commit
        adds, and those that had no answer yet, are left to be ended."""
        self._put_down(spare=[self.current] if self.current is not None else [])
        while self.line:
            ws = self.line[0]
            hand = self.hand.get(ws.work.id)
            join = ws.work.kind == "join" and not ws.finished and all(
                self.states[d].state in ("answered", "empty") for d in ws.work.depends_on)
            if hand is None and not join:
                self.line.popleft()
                continue
            self._head()
            if join:
                self._may_join(ws)
                self._open(ws)
            elif hand.failure is not None:
                self.line.popleft()
                del self.hand[ws.work.id]
                self._failed_alone(hand)
            else:
                self._way_is_clear(hand)
                self._commit(hand)

    def _failed_alone(self, hand: _InHand) -> None:
        """A work's own error, met after the run was cancelled: it stops
        nothing any more."""
        exc = hand._failed()
        if not isinstance(exc, _Internal):
            self.ctx.engine._log_internal(f"cendat: run {self.control.run_id}: an internal error of a cancelled run", exc)
        facts = A.give_up(self.ctx, hand.sending) if hand.sending is not None else None
        self._record_exception(hand.ws, exc, facts)

    def _record_exception(self, ws: _WorkState, exc: BaseException, facts: Optional[tuple]) -> None:
        status, nbytes = facts if facts is not None else (None, None)
        ws.attempts.append(
            Attempt(n=len(ws.attempts) + 1, at=self.control.elapsed(), seconds=0.0, outcome="fatal", kind="exception",
                    status=status, bytes=nbytes)
        )
        self._end(ws, "failed", kind="exception", reason=f"An internal error interrupted this work: {_describe(exc)}.")

    def _discard_arrived(self) -> None:
        """After an internal error nothing more is committed: what had arrived
        is given back, its attempt recorded ``cancelled`` with what the service
        sent."""
        hands, self.hand = list(self.hand.values()), {}
        for hand in hands:
            facts = hand.facts if hand.failure is None else None
            hand.failure = None
            if hand.steps is not None:
                hand.steps.close()
            given = A.give_up(self.ctx, hand.sending) if hand.sending is not None else None
            facts = facts if facts is not None else given
            if facts is not None:
                self.ctx.attempt(hand.ws, "cancelled", status=facts[0], nbytes=facts[1], started=hand.sending.started,
                                 ended=hand.sending.ended)

    def _note_conflicts(self) -> None:
        """One ``geometry.conflicting_feature`` notice per target whose
        boundaries the conflict rule removed in this run, with the count."""
        for target in sorted(self.refused_features):
            n = sum(1 for reason in self.refused_features[target].values() if reason == C.CONFLICTING_SHAPES)
            if n:
                self._notice(_issue("geometry.conflicting_feature",
                                    f"{n:d} identifier(s) of set {target:d} arrived with two different shapes; "
                                    "their rows have no boundary.", value=str(n)))

    def interrupt(self, exc: BaseException) -> None:
        """Wind the work up after an internal error: the work whose steps or
        attempt raised it fails with kind ``exception`` (when none was
        running, the head does), and so does every other that has an attempt on
        record; what else was not finished is ``not_attempted``, and everything
        that was committed is kept. The attempt
        recorded for the failure says what the service had sent for it, when
        nothing else does."""
        self.interrupted = True
        if not isinstance(exc, _Internal):
            self.ctx.engine._log_internal(f"cendat: run {self.control.run_id} interrupted by an internal error", exc)
        if self.current is not None:
            stopped = [self.current]
        else:
            stopped = [ws for ws in itertools.islice(self.line, 1) if ws.work.id in self.hand]
        sent = self._put_down(spare=stopped)
        self._discard_arrived()
        for ws in stopped:
            if ws.children and not ws.finished:
                # All children were published before the interruption. They
                # will be ended below as work that was never attempted.
                self._end(ws, "expanded")
        # The interrupted join is still eligible to keep its arrived
        # chunks until it is marked failed below.
        try:
            self._keep_arrived_chunks()
        except BaseException:  # noqa: BLE001 - winding up never fails for want of a fragment
            pass
        for ws in stopped:
            if not ws.finished:
                self._record_exception(ws, exc, sent.get(ws.work.id))
        for ws in self.states.values():
            if ws.finished:
                continue
            if ws.attempts:
                self._end(ws, "failed", kind="exception", reason="An internal error stopped the run before this work was settled.")
            else:
                self._end(ws, "not_attempted", reason="Not attempted: an internal error stopped the run.")
        self._drop_chunks()

    def _do(self, ws: _WorkState) -> Any:
        """The steps of a data work: a generator (see :class:`_InHand`)."""
        w = ws.work
        if w.kind == "join":
            self._join(ws)
            return
        if self.ctx.key_refused and w.request is not None and w.request.keyed:
            self._end(ws, "not_attempted", reason="Not attempted: the API refused the key.", cause="invalid_key")
            return
        p = self.by_id[w.partitions[0]]
        join = self.join_of.get(w.id)
        siblings = [join] if join is not None else []
        chunk = join.work.depends_on.index(w.id) + 1 if join is not None else None
        kind = "confirm" if w.kind == "confirm" else "data"
        # The check runs on the send's thread: it is given values, not the run.
        check = _DataCheck(account=self.account, columns=self.columns[p.target],
                           level=self.query.targets[p.target].level.name, expectation=self._expectation(w, p), p=p, work=w,
                           stores=not siblings, no_content=self._request_header(w, p), standing=self.standing)
        sending = self.ctx.send(ws, kind, p.target, p.path, w.expects.codes, chunk, request=w.request, check=check,
                                url_budget=self.policy.url_budget, drop=_drop_checked)
        if join is not None:  # its body is kept until the join's other chunks have come
            sending.keep = join.work.id, len(join.work.depends_on)
        try:
            yield sending
        except BaseException:
            # Stopped where it waits. A reply already checked and not taken
            # is still these steps' to give back.
            sending.give_back()
            raise
        status, outcome, started = sending.take()
        if status == "unsent":
            self._end(ws, "not_attempted", reason="Not attempted: the API refused the key.", cause="invalid_key")
            return
        if status == "limit":
            self._limited(ws, outcome)
            return
        if status == "failed":
            fkind = outcome.kind
            if fkind == "invalid_key":
                self.ctx.key_refused = True
            if w.kind == "confirm" and fkind != "credential_echo":
                fkind = "code_unconfirmed"
            self._end(ws, "failed", kind=fkind, reason=outcome.reason, retryable=outcome.retryable, cause=outcome.kind)
            return
        if status == "toolong":
            if not is_primary(ws, p) and len(check_addresses(ws)) > 1 and join is None:
                # A batch of checks too long to send: each place is asked
                # for alone.
                self._recheck(ws, p, check_addresses(ws), state="expanded")
                return
            self._divide(ws, p)
            return
        if isinstance(outcome, _Over):
            # The reply arrived (and was counted); a limit refused to hold it.
            self.ctx.attempt(ws, "ok", status=outcome.status, nbytes=outcome.nbytes or None, started=started,
                             ended=sending.ended)
            self._limited(ws, outcome.limit)
            return
        header, intake, reply = outcome
        kept = False
        try:
            n = intake.n_rows if intake is not None else 0
            nbytes = reply.bytes
            if not n:
                self.ctx.attempt(ws, "empty", status=reply.status, rows=0, nbytes=nbytes, started=started,
                                 ended=sending.ended)
                if siblings:
                    self._end(ws, "empty", rows=0)
                    self.chunks[w.id] = _Chunk(header)
                    return
                self._settled_empty(ws, p)
                return
            self.ctx.attempt(ws, "ok", status=reply.status, rows=n, nbytes=nbytes, started=started, ended=sending.ended)
            if siblings and isinstance(intake, _Arriving):
                refused = intake.refused
                if refused is not None:
                    self._limited(ws, refused)
                    return
                # Its rows are staged: they wait for the join in its own store.
                self.chunks[w.id] = _StagedChunk(header, intake.hand_over())
                kept = True
                self._end(ws, "answered", rows=n)
                return
            if siblings:
                # The chunk waits for its join as its reply's body, still
                # reserved.
                self.chunks[w.id] = _Chunk(header, reply.table, intake.body)
                intake.body = None
                kept = True
                self._end(ws, "answered", rows=n)
                return
            self._settle_rows(ws, p, header, intake)
        finally:
            if intake is not None and not kept:
                intake.close()

    def _expectation(self, w: Work, p: Partition) -> C.ReplyExpectation:
        """What a reply to ``w`` must hold (see :mod:`cendat.engine.checks`)."""
        target = self.query.targets[p.target]
        req = w.request
        return C.ReplyExpectation(
            columns=tuple(w.expects.columns),
            level=target.level.name,
            parents=tuple(target.level.requires),
            asked=tuple(req.in_) + (req.for_,),
            sumlev=target.level.sumlev,
            layout=self.ctx.facts.targets[p.target].layout,
            one_per_place=self._one_per_place(p.target),
        )

    def _one_per_place(self, target: int) -> bool:
        """Whether the target's rows are one per place, by the resolution
        evidence (a product not described there is taken as aggregate)."""
        unique = self.resolution.unique_rows
        return bool(unique[target]) if unique and 0 <= target < len(unique) else True

    def _request_header(self, w: Work, p: Partition) -> list:
        """The columns a reply to ``w``'s request is written with: its
        ``get`` (a group's members), the parents it names, its level."""
        req = w.request
        target = self.query.targets[p.target]
        header = list(req.get if req.group is None else P.get_names(target, [c.name for c in self.columns[p.target]]))
        return header + [n for n, _ in req.in_] + [req.for_[0]]

    # -- settling rows -------------------------------------------------------

    def _intake(self, p: Partition, header: Sequence[str], check: Optional[C.TableCheck], *, store: bool,
                nbytes: Optional[int], work: Work) -> _Intake:
        """An intake for the rows a join makes (:func:`_new_intake`)."""
        return _new_intake(self.account, self.columns[p.target], self.query.targets[p.target].level.name, p, header, check,
                           store=store, nbytes=nbytes, work=work)

    def _store(self, pid: str, wid: str, target: int, intake: _Intake) -> Optional[str]:
        """Commit the rows an intake staged as ``pid``'s piece, in one step:
        None, or the name of the limit that refused them (nothing is stored
        then, and the caller closes the intake). The limits in the order
        they have always been decided: ``reply_bytes`` (the size of the
        reply the rows came in; a join's rows are no reply), ``rows`` and
        ``retained_bytes`` (decided as the rows were staged, and
        ``retained_bytes`` again for the store as it is after the commit,
        as the store counts it)."""
        budgets = self.settings.budgets
        if intake.nbytes is not None and intake.nbytes > budgets.reply_bytes:
            return "reply_bytes"
        refused = intake.storage_refusal()
        if refused is not None:
            return refused
        builder = self.builders.get(target)
        if builder is None:
            builder = self.builders[target] = SegmentBuilder(len(self.columns[target]), self.account)
        # The rows were reserved in the form they keep as they were staged
        # (with the pieces they will be): committing them never needs more
        # (:meth:`SegmentBuilder.growth`), and sealing a segment only ever
        # gives memory back.
        before = builder.nbytes
        if intake.store is not None:
            intake.store.settled()  # nothing set aside is left beside its rows
        reserved = intake.staged_bytes()
        total = self.rows_total + intake.kept
        ws = self.states[wid]
        whole = pid == ws.work.partitions[0]
        expandable = self.expandable - 1 if whole and ws.work.may_expand else self.expandable

        def publish(pieces: tuple) -> None:
            # Until the charge succeeds the builder can still restore a
            # shared segment. Keep its piece index in step with it.
            dest = self.segments.setdefault(pid, [])
            start = len(dest)
            try:
                dest.extend(pieces)
                intake.storage.commit()
            except BaseException:
                del dest[start:]
                if not dest:
                    self.segments.pop(pid, None)
                raise
            # Publish the answer with its rows, before accounting for
            # compression or reporting progress. A split publishes through
            # its parent's children in _admit_expansion instead.
            self.rows_total = total
            intake.committed = True
            if whole:
                ws.rows = intake.kept
                ws.state = "answered"
                self.expandable = expandable

        with self._turn():
            builder.commit(intake.staged, partition=pid, work=wid, publish=publish)
        self._held_changed(builder.nbytes - before - reserved)
        return None

    def _held_changed(self, delta: int) -> None:
        """Count ``delta`` more bytes (or fewer) as held, after the fact: only
        ever fewer (storage sealed smaller, or let go), as every growth is
        reserved before it is made."""
        if delta > 0:
            raise ValueError("Cannot commit unreserved storage")
        if delta < 0:
            self.account.reduce({"retained_bytes": -delta})

    def held(self) -> int:
        """What the execution holds for its result now (:func:`held_bytes`):
        the pieces of every leaf (carried ones included) and their
        segments, the fragments and the boundary features."""
        return held_bytes(self.segments, self.fragments, self.features)

    def _settle_rows(self, ws: _WorkState, p: Partition, header: Sequence[str], intake: _Intake,
                     replies: Optional[list] = None) -> None:
        """Commit the rows ``intake`` staged for ``p`` (a reply's, checked
        whole, or a join of ``replies``, the chunks it joined), splitting
        ``p`` first when some codes it asked for did not come back (or, for
        a wildcard leaf and its checks, :meth:`_settle_checked`). Every
        decision is made from what the intake noted as the rows passed (the
        explicit codes and the expected places that came back), never from
        a list of rows. The split is made whole or not at all
        (:meth:`_reserve_expansion`); when it, or the rows, do not fit, the
        item ends ``limit_exceeded`` and the chunks are kept for inspection
        only. The caller closes the intake: what was not committed is let go
        and given back."""
        w = ws.work
        # The work that decides a leaf covers every column it owes: a
        # leaf decided by work without one is a failure of the leaf, never
        # rows with nulls in its place.
        lacking = [c.name for c in self.columns[p.target] if c.name not in header]
        if lacking:
            if replies:
                self._keep_fragments(p, replies)
            self._end(ws, "failed", kind="chunk_join_failed" if w.kind == "join" else "schema_mismatch",
                      reason=f"The work deciding this partition does not hold every column it owes (without "
                             f"{', '.join(shown_text(n) for n in sorted(lacking)[:5])}).")
            return
        # Other checks on this leaf may still own inspectable fragments.
        if replies:
            self._drop_fragments(p.id, replies)
        target = self.query.targets[p.target]
        # An earlier partial batch still owns its pieces. Keep checks on
        # that same leaf so a short replacement can be rejected as a unit.
        replacing = self.lease is not None and (self.lease.segments_of(p.id) or p.id in self.prior_chunks)
        if p.codes is ALL or not _asks_whole(w, p) or replacing:
            self._settle_checked(ws, p, intake, replies)
            return
        missing = len(p.codes) - len(intake.returned)
        reservation: Any = None
        if missing:
            reservation = self._reserve_expansion(ws, "confirm", missing)
            if not reservation:
                follow = [a for a in p.expect if a[-1] not in intake.returned]
                self._checks_refused(ws, p, intake, replies, follow, reservation)
                return
        n = intake.kept
        with reservation if reservation is not None else nullcontext():
            if missing:
                returned = intake.returned
                kids = L.split_explicit(p, [sorted(returned)] + [[c] for c in p.codes if c not in returned])
                items = self._confirmations(w, target, p.target, kids[1:])
                added, refused = self._admit_expansion(ws, kids, items, reservation, intake)
            else:
                refused = self._store(p.id, w.id, p.target, intake)
            if refused is not None:
                if replies:
                    self._keep_fragments(p, replies)
                self._limited(ws, refused)
                return
            if not missing:
                if w.kind == "confirm" and p.codes is not ALL:
                    self._notice(_issue("scope.code_recovered", f"Code {', '.join(shown_text(c) for c in p.codes)} was missing from a batched reply but returned rows when asked alone.",
                                        field="within", value=",".join(p.codes)))
                self._end(ws, "answered", rows=n)
                return
        self._end(ws, "expanded", rows=n)
        for cws in reversed(added):
            self.queue.appendleft(cws)

    # -- checks of a wildcard leaf -------------------------------------------

    def _settle_checked(self, ws: _WorkState, p: Partition, intake: _Intake, replies: Optional[list]) -> None:
        """Commit the rows of a wildcard or replacement reply, or of one of
        its checks, as the leaf's rows from that work; then check, each by a
        request of its own for the same leaf, the expected places the
        primary reply did not show, or ask again alone for the places a
        batch of checks did not show. If their reservation fails, retain
        the primary rows when they fit and record the refusal on the leaf."""
        w = ws.work
        if _asks_whole(w, p):
            if p.codes is ALL:
                follow = [a for a in p.expect if a not in intake.hit]
            else:
                follow = [a for a in p.expect if a[-1] not in intake.returned]
        else:
            asked = check_addresses(ws)
            follow = [a for a in asked if a[-1] not in intake.returned] if len(asked) > 1 else []
        reservation: Any = None
        items: list = []
        if follow:
            batches, reservation = self._reserve_checks(ws, p, follow, single=p.codes is not ALL or not _asks_whole(w, p))
            if not reservation:
                self._checks_refused(ws, p, intake, replies, follow, reservation)
                return
        with reservation if reservation is not None else nullcontext():
            if follow:
                items = self._check_items(ws, p, batches)
            refused = self._store(p.id, w.id, p.target, intake)
            if refused is not None:
                if replies:
                    self._keep_fragments(p, replies)
                self._limited(ws, refused)
                return
            self._end(ws, "answered", rows=intake.kept)
            if items:
                added, _ = self._admit_expansion(ws, [], items, reservation, expand=False)
        if items:
            for cws in reversed(added):
                self.queue.appendleft(cws)

    def _checks_refused(self, ws: _WorkState, p: Partition, intake: _Intake, replies: Optional[list], follow: Sequence,
                        refused: Any) -> None:
        """The checks a reply calls for do not fit a limit: the reply's rows,
        paid for and checked, are kept as the leaf's (an unresolved leaf
        keeps what arrived), and one check records the refusal, never sent,
        ``limit_exceeded`` naming the limit, so the leaf is unresolved for
        it and a retry fetches it whole. When the rows themselves do not
        fit, the work ends ``limit_exceeded`` instead and keeps nothing."""
        stored = self._store(p.id, ws.work.id, p.target, intake)
        if stored is not None:
            if replies:
                self._keep_fragments(p, replies)
            self._limited(ws, stored)
            return
        self._end(ws, "answered", rows=intake.kept)
        self._record_refusal(ws, p, follow, refused)

    def _record_refusal(self, ws: _WorkState, p: Partition, places: Sequence, refused: Any) -> None:
        """Record one unsent check. For a partial batch it identifies every
        missing code in that batch, so none can be attributed to its rows.
        On a primary the other parents' checks remain unattempted."""
        target = self.query.targets[p.target]
        names = tuple(c.name for c in self.columns[p.target])
        prefix = places[0][:-1]
        codes = tuple(a[-1] for a in places if a[:-1] == prefix)
        path = tuple((n, v) for (n, _), v in zip(p.path, prefix))
        item = Work(id=self._new_id(), kind="confirm", partitions=(p.id,), parent=ws.work.id,
                    request=P.data_request(target, path, codes, P.get_names(target, names)),
                    expects=Expectation(columns=names, level=target.level, path=path, codes=codes))
        self._limited(self._add(item), refused)

    def _settled_empty(self, ws: _WorkState, p: Partition) -> None:
        """A reply (or a join) with no rows for ``p``: the work ends
        ``empty``. A named code an explicit request or a check asked for is
        noted as returning nothing; the primary reply of a wildcard leaf
        that came back empty settles none of the places the leaf expects:
        each is checked by a request of its own."""
        w = ws.work
        if p.codes is ALL and _asks_whole(w, p) and p.expect:
            self._recheck(ws, p, p.expect, state="empty")
            return
        self._end(ws, "empty", rows=0)
        if not _asks_whole(w, p):
            codes = [a[-1] for a in check_addresses(ws)]
        else:
            codes = list(p.codes) if p.codes is not ALL else []
        for code in codes:
            self._notice(_issue("scope.code_returned_nothing",
                                f"Code {quoted(code)} returned nothing; a code typed without its leading zeros is the usual cause.",
                                field="within", value=code))

    def _recheck(self, ws: _WorkState, p: Partition, places: Sequence, *, state: str) -> None:
        """End ``ws`` (``state``: ``empty`` for an empty primary reply,
        ``expanded`` for a batch of checks too long to send) and check each
        of ``places`` (in batches under their parents after a primary
        reply, alone after a batch)."""
        batches, reservation = self._reserve_checks(ws, p, places, single=state == "expanded")
        if not reservation:
            if state == "empty":
                self._end(ws, "empty", rows=0)
                self._record_refusal(ws, p, places, reservation)
                return
            self._limited(ws, reservation)
            return
        with reservation:
            items = self._check_items(ws, p, batches)
            added, _ = self._admit_expansion(ws, [], items, reservation, expand=state == "expanded")
        self._end(ws, state, rows=0 if state == "empty" else None)
        for cws in reversed(added):
            self.queue.appendleft(cws)

    def _reserve_checks(self, ws: _WorkState, p: Partition, places: Sequence, *, single: bool) -> tuple:
        """Batch using the widest actual chunk. Reserve the expansion
        before constructing any work, including the chunks and joins."""
        target = self.query.targets[p.target]
        names = [c.name for c in self.columns[p.target]]
        chunks = P.chunk_columns(target, names, self.policy.max_columns)
        key_length = self.ctx.credential.length if self.ctx.credential is not None else 0
        widest = max(chunks, key=lambda c: P.url_length(P.data_request(target, p.path, ALL, c), key_length))
        parents = tuple(n for n, _ in p.path)
        by_parent: dict = {}
        for a in places:
            by_parent.setdefault(tuple(a[:-1]), []).append(a[-1])
        root = self.states[self._root(ws)].work
        allowance = (B.EXPANSION, root.id)
        if self.account.limit(allowance) is None:
            self.account.set_limit(allowance, P.allowance(root))
        per_batch = len(chunks) + int(len(chunks) > 1)
        minimum = (len(places) if single else len(by_parent)) * per_batch
        refused = self.account.fits({"work": minimum, allowance: minimum})
        if refused is not None:
            return (), refused
        batches = []
        for values in sorted(by_parent, key=lambda v: tuple(code_sort_key(c) for c in v)):
            path = tuple(zip(parents, values))
            codes = tuple(sorted(set(by_parent[values])))
            shape = Partition(id=p.id, target=p.target, clauses=p.clauses, path=path, codes=codes)
            groups = None
            if not single:
                try:
                    groups = P.batches(target, shape, widest, self.policy.url_budget, key_length=key_length)
                except PlanLimitError:
                    pass
            for group in groups or ((c,) for c in codes):
                batches.append(dataclasses.replace(shape, codes=tuple(group)))
        count = len(batches) * per_batch
        if not P.allowance(root, "confirm"):
            return (), B.Refused(allowance, count, 0)
        return batches, self.account.reserve_expansion({"work": count, allowance: count}, len(batches) * len(chunks), ())

    def _check_items(self, ws: _WorkState, p: Partition, batches: Sequence) -> list:
        """Build the reserved checks. Each batch belongs to the same leaf."""
        target = self.query.targets[p.target]
        names = [c.name for c in self.columns[p.target]]
        items: list = []
        for shape in batches:
            more = P.data_work(self.next_work + len(items), shape, target, names, self.policy.max_columns,
                               parent=ws.work.id, kind="confirm")
            items.extend(dataclasses.replace(x, may_expand=()) for x in more)
        return items

    def _confirmations(self, w: Work, target: Any, t: int, children: Sequence[Partition]) -> list:
        """The work that asks for each child of a split again: one
        confirmation, or every chunk of columns and their join. Numbered
        from the next work id; nothing is added."""
        names = [c.name for c in self.columns[t]]
        n = self.next_work
        items: list = []
        single = len(P.chunk_columns(target, names, self.policy.max_columns)) == 1
        for child in children:
            if single:
                items.append(Work(
                    id=work_id(n),
                    kind="confirm",
                    partitions=(child.id,),
                    parent=w.id,
                    request=P.data_request(target, child.path, child.codes, P.get_names(target, names)),
                    expects=replace(w.expects, path=child.path, codes=child.codes, expect=child.expect, columns=tuple(names)),
                ))
                n += 1
            else:  # a code missing from joined chunks is asked for again, in chunks
                more = P.data_work(n, child, target, names, self.policy.max_columns, parent=w.id)
                items.extend(more)
                n += len(more)
        return items

    def _add_partitions(self, parts: Sequence[Partition]) -> None:
        for p in parts:
            if p.id not in self.by_id:
                self.partitions.append(p)
                self.by_id[p.id] = p

    def _divide(self, ws: _WorkState, p: Partition) -> None:
        """A request too long for the service (or, with the key in use, for
        the URL budget): the leaf is divided. Its codes are halved into two
        child partitions, each planned again as a new leaf with its whole
        column set (one request, or every chunk and a join, by the planner's
        own :func:`~cendat.engine.planner.data_work`); the leaf's join and
        its other chunks, sent or not, are retired. The whole replacement is
        reserved first; if it does not fit, nothing is made and the item
        ends ``limit_exceeded``."""
        w = ws.work
        depth = p.id.count(".")
        if p.codes is ALL or len(p.codes) < 2 or depth >= MAX_SUBDIVIDE_DEPTH:
            self._end(ws, "failed", kind="http_error", reason="The request was too long and cannot be divided further.")
            return
        join = self.join_of.get(w.id)
        retiring = join.work.depends_on if join is not None else (w.id,)
        reservation = self._reserve_expansion(ws, "subdivide", 2, retiring)
        if not reservation:
            # The leaf stays as it is: its join (if any) finds this chunk
            # unfinished and keeps what arrived for inspection.
            self._limited(ws, reservation)
            return
        with reservation:
            target = self.query.targets[p.target]
            names = [c.name for c in self.columns[p.target]]
            half = len(p.codes) // 2
            kids = L.split_explicit(p, [p.codes[:half], p.codes[half:]])
            items: list = []
            n = self.next_work
            for kid in kids:
                more = P.data_work(n, kid, target, names, self.policy.max_columns, parent=w.id)
                items.extend(more)
                n += len(more)
            added, _ = self._admit_expansion(ws, kids, items, reservation)
        self._end(ws, "expanded")
        if join is not None:
            # The old join and the leaf's other chunks are retired: the new
            # leaves are asked for whole. What arrived for them is dropped.
            for d in join.work.depends_on:
                self._drop_chunk(d)
                sibling = self.states[d]
                if not sibling.finished:
                    self._end(sibling, "not_attempted", reason="Retired: its leaf was divided and asked for again whole.",
                              retired=True)
            if not join.finished:
                self._end(join, "not_attempted", reason="Retired: its leaf was divided and asked for again whole.",
                          retired=True)
        for cws in reversed(added):
            self.queue.appendleft(cws)

    # -- joins ---------------------------------------------------------------

    def _join(self, ws: _WorkState) -> None:
        """Join a leaf's chunks and settle the leaf. The chunks waited as
        their replies' bodies; their rows are read from them a batch at a
        time (:func:`_join_tables`), the joined rows are staged as a reply's
        are, and the chunks are dropped, and their bodies given back, once
        the join is settled, whatever it came to (when something stops the
        run in the middle, they stay for the run's ending, which keeps them
        as fragments or drops them)."""
        self._join_chunks(ws)
        for d in ws.work.depends_on:
            self._drop_chunk(d)

    def _join_chunks(self, ws: _WorkState) -> None:
        w = ws.work
        p = self.by_id[w.partitions[0]]
        target = self.query.targets[p.target]
        deps = [self.states[d] for d in w.depends_on]
        chunks = [(d.work.id, self.chunks[d.work.id]) for d in deps
                  if d.state in ("answered", "empty") and d.work.id in self.chunks]
        failed = [d for d in deps if d.state not in ("answered", "empty")]
        if failed:
            self._keep_fragments(p, chunks)
            self._end(ws, "cancelled" if any(d.state == "cancelled" for d in failed) else "not_attempted",
                      reason="Not joined: a chunk of columns did not arrive.")
            return
        if all(not chunk.n_rows for _, chunk in chunks):
            self._drop_fragments(p.id, chunks)
            self._settled_empty(ws, p)
            return
        intakes = []

        def restart() -> None:
            # Two places with one hash: what was staged is let go, and the
            # join is made again by the exact rule, from the start.
            intakes[-1].close()
            intakes.append(self._intake(p, header, None, store=True, nbytes=None, work=w))

        with self._turn():
            grant = _join_workspace(chunks, self.account.left("bytes_in_flight"))
        workspace = self.account.reserve({"bytes_in_flight": grant})
        if not workspace:
            self._keep_fragments(p, chunks)
            self._limited(ws, workspace)
            return
        try:
            with workspace:
                header = _joined_header(chunks)
                # Joined rows have no single reply size. They are staged
                # and committed the same way as a reply's rows.
                intakes.append(self._intake(p, header, None, store=True, nbytes=None, work=w))
                with self._turn():
                    problem = _join_tables(chunks, target, lambda rows: intakes[-1].feed(rows), restart=restart,
                                           workspace_bytes=grant)
            intake = intakes[-1]
            if isinstance(problem, B.Refused):
                self._keep_fragments(p, chunks)
                self._limited(ws, problem)
                return
            if problem is not None:
                self._keep_fragments(p, chunks)
                self._end(ws, "failed", kind="chunk_join_failed", reason=problem)
                return
            lacking = set(w.expects.columns) - set(header)
            if lacking:
                # A join stands for the whole reply only when every expected
                # column arrived in a validated chunk or a kept fragment.
                self._keep_fragments(p, chunks)
                self._end(ws, "failed", kind="chunk_join_failed",
                          reason=f"The chunks do not hold every column asked for (without {', '.join(sorted(lacking)[:5])}).")
                return
            self._settle_rows(ws, p, header, intake, chunks)
        finally:
            for intake in intakes:
                intake.close()

    def _drop_chunk(self, wid: str) -> None:
        """Drop a chunk waiting for its join, and give back its body."""
        chunk = self.chunks.pop(wid, None)
        if chunk is not None:
            chunk.release()

    def _drop_chunks(self) -> None:
        """Drop every chunk still waiting (the run has ended)."""
        for wid in list(self.chunks):
            self._drop_chunk(wid)

    def _keep_arrived_chunks(self) -> None:
        """When the run stops before a join: the chunks that arrived for it
        are kept as fragments, for inspection only (the partition names the
        columns still missing; a retry fetches the whole partition again)."""
        for ws in list(self.states.values()):
            w = ws.work
            if ws.finished or w.kind != "join":
                continue
            p = self.by_id[w.partitions[0]]
            chunks = [(d, self.chunks[d]) for d in w.depends_on
                      if d in self.chunks and self.states[d].state in ("answered", "empty")]
            if chunks:
                self._keep_fragments(p, chunks)

    def _keep_fragments(self, p: Partition, chunks: list) -> None:
        """Keep the chunks that arrived for ``p`` as its fragments, for
        inspection: each written from its chunk's batches to storage in the
        plain form, reserved as retained before it is written. A fragment
        that does not fit is not kept (nor any after it), and the result
        says so: one ``plan.too_large`` notice for the leaf, naming
        ``retained_bytes`` and the chunks not kept."""
        self._drop_fragments(p.id, chunks)
        frags = []
        left_out: list = []
        names = {c.name: c for c in self.columns[p.target]}
        geo = set(self.query.targets[p.target].level.hierarchy)
        for wid, chunk in chunks:
            if not chunk.n_rows:
                # A chunk that came back without rows holds nothing to
                # inspect (and a saved result cannot hold an empty column).
                continue
            header = self.states[wid].work.expects.columns
            cols = tuple(
                Column(index=i, name=h, role="geography" if h in geo else names[h].role if h in names else "measure")
                for i, h in enumerate(header)
            )
            fragment = self._fragment(p, wid, cols, chunk) if not left_out else None
            if fragment is None:
                left_out.append(wid)
                continue
            frags.append(fragment)
        if frags:
            self.fragments[p.id] = self.fragments.get(p.id, []) + frags
        if left_out and p.id not in self.fragments_left_out:
            self.fragments_left_out.add(p.id)
            limit = self.settings.budgets.retained_bytes
            self._notice(_issue("plan.too_large",
                                f"Partition {p.id}: the chunks of columns that arrived for it ({', '.join(left_out)}) were "
                                f"not kept for inspection: the run's limit on bytes of retained rows of {limit:,} "
                                "(budgets.retained_bytes) has no room for them.",
                                field="settings", path=("budgets", "retained_bytes"), value="retained_bytes"))

    def _fragment(self, p: Partition, wid: str, cols: tuple, chunk: "_Chunk") -> Optional[StoredFragment]:
        """One chunk as a fragment, its storage charged as retained; None
        (and nothing held) when it does not fit."""
        with self._turn():
            return self._staged_fragment(p, wid, cols, chunk)

    def _staged_fragment(self, p: Partition, wid: str, cols: tuple, chunk: "_Chunk") -> Optional[StoredFragment]:
        # The check allowed permutations and agreeing repeats. Project each
        # batch into the work's order before measuring or writing it.
        positions = {name: i for i, name in enumerate(chunk.header)}
        staged = StagedRows(len(cols), [positions[c.name] for c in cols], later=True)
        held = self.account.reserve({})
        try:
            for batch in chunk.let_go_batches():
                ready = staged.prepare(batch)
                if held.add({"retained_bytes": ready.nbytes}) is not None:
                    staged.discard()
                    return None
                staged.write(ready)
            segments = staged.segments or []
            for segment in segments:
                segment.seal_plain()
            fragment = StoredFragment(wid, p.id, cols, SegmentRun.of(segments, p.id, wid))
            more = held_bytes(fragment) - staged.nbytes
            if more > 0 and held.add({"retained_bytes": more}) is not None:
                return None
            held.commit()
            self._held_changed(-max(0, -more))
            return fragment
        finally:
            held.release()

    def _drop_fragments(self, pid: str, chunks: Sequence) -> None:
        """Release only the chunks of this producer, never another check."""
        if pid in self.fragments:
            replaced = {wid for wid, _ in chunks}
            old = self.fragments[pid]
            keep = [f for f in old if f.work_id not in replaced]
            if len(keep) != len(old):
                self._held_changed(held_bytes(keep) - held_bytes(old))
                if keep:
                    self.fragments[pid] = keep
                else:
                    del self.fragments[pid]

    def _turn(self) -> Any:
        """A turn of the engine's permit for the run's own long work. That
        work must be finished once begun (rows half committed, the result of
        a cancelled run), so a cancel ends a wait for the permit and nothing
        else. No send is asked for, and no event emitted, inside one."""
        return permit_of(self.driver.engine._timers).turn(self.control.cancel_token)

    # -- geometry ------------------------------------------------------------

    def _ask_geometry(self, ws: _WorkState) -> Any:
        """The steps of a boundary work: a generator (see
        :class:`_InHand`)."""
        w = ws.work
        p = self.by_id[w.partitions[0]]
        # The codes the request names: the partition's, or fewer for a retry
        # asking only for the boundaries still missing.
        codes = w.expects.codes
        capability = self.ctx.facts.targets[p.target].capability

        def check(reply: Any) -> Any:
            # On the send's thread. What the run holds is not its business:
            # _geometry reconciles the pairs with it.
            if reply.outcome == "empty":
                return [], reply
            pairs = _boundary_pairs(reply.document, capability)
            if pairs is None:
                return C.ReplyProblem("malformed_reply", "The boundary reply is not a collection of features.")
            return pairs, reply

        sent = yield self.ctx.send(ws, "geometry", p.target, p.path, codes, None, request=w.request, check=check)
        self._geometry(ws, p, *sent.take(), sent.ended)

    def _geometry(self, ws: _WorkState, p: Partition, status: str, outcome: Any, started: float,
                  ended: Optional[float]) -> None:
        """Settle a boundary work by what its request came to."""
        if status == "limit":
            self._limited(ws, outcome)
            return
        if status != "ok":
            if outcome.kind == "credential_echo":
                self._end(ws, "failed", kind="credential_echo", reason=outcome.reason)
                return
            self._end(ws, "failed", kind="geometry_unavailable", reason="The boundaries could not be fetched.",
                      retryable=outcome.retryable)
            return
        pairs, reply = outcome
        http = reply.status
        # The boundary checks: an unusable geometry gives its row no
        # boundary, and so does a second, different shape for an identifier,
        # in this reply or an earlier one (one rule, in the checks).
        held = self.features.get(p.target, {})
        with self._turn():
            merged, refused = C.reconcile_features(held, self.refused_features.get(p.target), pairs)
        n = len({g for g, _ in pairs if isinstance(g, str) and g in merged})
        quantity = ("features", p.target)
        grown = len(merged) - self.account.used(quantity)
        # The boundaries a result holds are retained, as its rows are.
        added = sum(feature_bytes(f) for g, f in merged.items() if held.get(g) is not f)
        removed = sum(feature_bytes(f) for g, f in held.items() if merged.get(g) is not f)
        charge = {}
        if grown > 0:
            charge[quantity] = grown
        if added > removed:
            charge["retained_bytes"] = added - removed
        over = self.account.charge(charge) if charge else None
        if over is not None:
            # The reply arrived (and was counted); the limit refuses it.
            self.ctx.attempt(ws, "ok", status=http, rows=n, nbytes=reply.bytes, started=started, ended=ended)
            self._limited(ws, over)
            return
        if grown < 0:
            self.account.reduce({quantity: -grown})
        if removed > added:
            self._held_changed(added - removed)
        self.features[p.target] = merged
        self.refused_features[p.target] = refused
        nbytes = reply.bytes
        self.ctx.attempt(ws, "ok" if n else "empty", status=http, rows=n, nbytes=nbytes, started=started,
                         ended=ended)
        self._end(ws, "answered" if n else "empty", rows=n)

    # -- the result ----------------------------------------------------------

    def _records(self) -> list:
        return list(self.prior) + [self.states[wid].record() for wid in self.order]

    def _geometry_facts(self, records: list, rows: dict, segments: dict, features: dict) -> dict:
        """Each leaf's boundary facts, by the shared rule
        (:func:`cendat.engine.ledger.geometry_facts`) the checks repeat,
        from the boundaries the result holds (``features``)."""
        geoid_columns = {i: next((c.index for c in cols or () if c.role == "geoid"), None) for i, cols in enumerate(self.columns)}
        return L.geometry_facts(self.intents, self.partitions, records, segments, features, geoid_columns,
                                self.resolution.boundaries)

    def assemble(self, started_at: Any, finished_at: Any, *, digest: Any = "plan", cancelled_lookups: bool = False,
                 safe: bool = False) -> tuple:
        """The result, checked before it is published, and its state.

        The ledger must be what the query owes
        (:func:`cendat.engine.ledger.ledger_problems`): a mismatch is an
        internal error of this run (``_Internal`` is raised), never a wrong
        "complete". The stored rows must agree with the ledger
        (:func:`cendat.engine.ledger.rows_problems`): a leaf whose rows
        disagree ends unresolved with an ``exception`` failure naming the
        check and its rows are not published; the result so rebuilt is
        checked again, whole, and a second disagreement is an internal
        error. Every segment the result's pieces and fragments use must be
        sealed (:func:`cendat.engine.store.open_segment_problems`): one that
        is not is an internal error, so the result follows the rule for a
        result that cannot be assembled. ``safe``: every measure is read as
        text, without checking its cells (for a second attempt after the
        first failed).

        A result with every obligation met is ``COMPLETED`` even if a cancel
        arrived: nothing was left to cancel."""
        with self._turn():
            return self._assembled(started_at, finished_at, digest=digest, cancelled_lookups=cancelled_lookups, safe=safe)

    def _assembled(self, started_at: Any, finished_at: Any, *, digest: Any, cancelled_lookups: bool, safe: bool) -> tuple:
        result = self._build(started_at, finished_at, digest, {}, safe)
        try:
            # Published storage is sealed storage, on every path that comes
            # here (normal, measures as text, the empty placeholder, a
            # cancelled run, a retry that shares its parent's pieces).
            unsealed = open_segment_problems(result.sets)
            if unsealed:
                self._log_mismatch("rows in a segment that was never sealed", unsealed)
                raise _Internal("the run's result holds a segment that was never sealed")
            mismatch = L.ledger_problems(result)
            if mismatch:
                self._log_mismatch("a ledger that is not what its query owes", mismatch)
                raise _Internal("the run's ledger is not what its query owes")
            # A geography cell that is not a code (a blank one, say) is set
            # aside with its leaf, like rows that disagree with the ledger:
            # what is published can always be saved and loaded again.
            with L.publication(result, self.gaps, self.account):
                problems = L.rows_problems(result) + tuple(geography_problems(result.sets))
            if problems:
                leaves = [pc for pc in result.coverage.partitions if pc.is_leaf]
                broken: dict = {}
                for pid, message in problems:
                    for pc in leaves if pid is None else [pc for pc in leaves if pc.id == pid]:
                        if pc.data == "answered":
                            broken.setdefault(pc.id, message)
                self._log_mismatch("rows that disagree with its ledger", [m for _, m in problems])
                self._close(result)
                result = self._build(started_at, finished_at, digest, broken, safe)
                again = (L.result_problems(result) + tuple((None, m) for m in open_segment_problems(result.sets))
                         + tuple(geography_problems(result.sets)))
                if again:
                    self._log_mismatch("a rebuilt result that still disagrees with its ledger", [m for _, m in again])
                    raise _Internal("the run's rebuilt result still disagrees with its ledger")
        except BaseException:
            self._close(result)
            raise
        # The account holds what the published result holds, and is given
        # it back when the result's storage is released.
        try:
            result._charged(self.account)
        except BaseException:
            self._close(result)
            raise
        if cancelled_lookups or digest is None:
            state = RunState.CANCELLED
        elif result.coverage.complete:
            state = RunState.COMPLETED
        else:
            state = RunState.CANCELLED if self.cancelled else RunState.INCOMPLETE
        return result, state

    @staticmethod
    def _close(result: Any) -> None:
        """Close a result that is not published: it may hold the last use of
        a loaded parent's files."""
        with aside():
            result.close()

    def _log_mismatch(self, what: str, problems: Sequence) -> None:
        text = self.ctx.redact("; ".join(list(problems)[:5]))
        with aside():  # the logging handlers are the caller's
            logger.error("cendat: run %s stored %s: %s", self.control.run_id, what, text)

    def final_progress(self, result: Any) -> None:
        """The last ``Progress`` describes the result as published: when the
        rows check set rows aside (or the result was replaced), one more
        with the published count. ``result`` None: nothing is published
        (the run ends ``FAILED``), so the last one says no rows."""
        if self.plan is None:
            return
        rows = 0 if result is None else sum(s.n_rows for s in result.sets)
        if rows != self.rows_total:
            self.rows_total = rows
            self._emit(Progress, done=self._total(), total=self._total(), estimated=False, rows=rows,
                       bytes=self.bytes_total, failures=self.failures)

    def placeholder(self, started_at: Any, finished_at: Any) -> Any:
        """The last resort when no result can be assembled: one unresolved
        partition per target, with reason ``exception``, and nothing else."""
        partitions = [
            Partition(id=partition_id(i + 1), target=i, clauses=intent.clauses, path=(), codes=ALL, state="unresolved",
                      reason=_issue(failure_code("exception"), "An internal error stopped the run; what it fetched could not be kept."))
            for i, intent in enumerate(self.intents)
        ]
        # No rows: a set keeps its columns only where they are the query's.
        columns = tuple(cols if cols is not None and not column_problems(self.query, i, cols) else None
                        for i, cols in enumerate(self.columns))
        empty = _Execution(self.driver, plan=None, intents=self.intents, columns=columns, partitions=partitions,
                           prior=[], segments={}, fragments={}, features={}, notices=[],
                           provenance=dataclasses.replace(self.provenance, plan_digest=None),
                           resolution=dataclasses.replace(self.resolution, wildcards=None))
        result, _ = empty.assemble(started_at, finished_at, digest=None, safe=True)
        return result

    def _checkpoint_evidence(self) -> None:
        # Once cancellation is seen the remaining checks are required for
        # publication. Never return the partial comparison as a result.
        if self.control.cancel_token.cancelled:
            self.cancelled = True

    def _reconcile(self, records: list, segments: dict, fragments: dict, stack: ExitStack) -> tuple:
        """Return the prior positives that would otherwise disappear.

        A fresh listing can retire a root. A matching root keeps its
        earlier pieces until a validated reply covers their addresses.
        Read them through the lease, including after the caller closed
        the parent. Only the final choice is charged to the result.
        """
        parent = self.driver.parent
        if parent is None or not parent.resolution.finished or not self.resolution.finished:
            return (), (), None, ()
        past = parent.coverage
        restored = []
        sources = {r.work.id: r for r in past.work}
        old_chunks: dict = {}
        for f in self.lease.fragments():
            old_chunks.setdefault(f.partition, []).append(f)
        retired = []
        matching = []
        count = 0
        decisions = L.decide_leaves(self.partitions, records)
        positions = {r.work.id: k for k, r in enumerate(records)}
        for pc in past.partitions:
            if not pc.is_leaf:
                continue
            pid = pc.id
            i = pc.partition.target
            prior = self.lease.segments_of(pid)
            chunks = old_chunks.get(pid, ())
            if not prior and not chunks:
                continue
            decision = decisions.get(pid)
            if decision is None:
                # An omitted root cannot authorize any request. Retain
                # only positives no surviving source can reconstruct.
                retired.extend((i, self.lease.columns(i), p, sources[p.work]) for p in prior)
                retired.extend((i, f.columns, f.segment, sources[f.work_id]) for f in chunks)
                continue
            new = segments.get(pid, ())
            replacing = decision.work in self.states and self.states[decision.work].state in ("answered", "empty", "expanded")
            if replacing and new:
                count += sum(p.n_rows for p in new) + sum(p.n_rows for p in prior) + sum(f.n_rows for f in chunks)
            matching.append((pid, i, decision, prior, chunks, new, replacing))
        width = max(len(t.level.hierarchy) for t in self.query.targets)
        compared = stack.enter_context(L.ReplacementRows.open(self.account, count, width))
        for pid, i, decision, prior, chunks, new, replacing in matching:
            if decision.work not in self.states:
                # The old producer still stands (also after a failed send).
                if prior:
                    segments[pid] = list(prior)
                    restored.append(pid)
            elif replacing and not compared.covers_previous(
                    self.query.targets[i], self.columns[i], new, prior, chunks, self._checkpoint_evidence):
                k = positions[decision.work]
                ws = self.states[decision.work]
                reason = "The replacement omitted a place with previously validated data. Its earlier pieces were kept."
                failure = _failure(ws, "code_unconfirmed", reason, retryable=True, redact=self.ctx.redact)
                records[k] = replace(records[k], state="failed", failure=failure, rows=None, children=())
                segments[pid] = list(prior)
                restored.append(pid)
            elif decision.data in ("answered", "empty"):
                continue
            elif prior and not new:
                segments[pid] = list(prior)
                restored.append(pid)
            if chunks:
                held = {f.id: f for f in chunks}
                held.update((f.id, f) for f in fragments.get(pid, ()))
                fragments[pid] = list(held.values())
        return past.witnesses, retired, compared, tuple(restored)

    def _restored_features(self, restored: Sequence[str], segments: dict) -> dict:
        """The boundaries the result holds: this run's, and for the rows of
        earlier pieces put back at assembly (``restored``), the parent's
        boundary of each such row this run did not fetch itself (nor refuse:
        an identifier refused in this run stays refused)."""
        features = dict(self.features)
        if not restored or self.lease is None:
            return features
        by_target: dict = {}
        for pid in restored:
            p = self.by_id.get(pid)
            if p is not None and p.target < len(self.intents) and self.intents[p.target].geometry:
                by_target.setdefault(p.target, []).append(pid)
        for i, pids in by_target.items():
            held = self.lease.features(i)
            if not held:
                continue
            gcol = next((c.index for c in self.lease.columns(i) or () if c.role == "geoid"), None)
            if gcol is None:
                continue
            mine = dict(features.get(i, {}))
            refused = self.refused_features.get(i) or {}
            for pid in pids:
                for piece in segments.get(pid, ()):
                    for g in piece.cells(gcol):
                        if g is not None and g not in mine and g not in refused and g in held:
                            mine[g] = held[g]
            features[i] = mine
        return features

    def _build(self, started_at: Any, finished_at: Any, digest: Any, broken: dict, safe: bool = False) -> Any:
        # What is stored is redacted where it is stored, every text field of
        # it: each work item's failure and each partition's reason, as well
        # as the failures and notices below.
        redact = self.ctx.redact
        records = [r if r.failure is None else replace(r, failure=_redacted(r.failure, redact)) for r in self._records()]
        self.partitions[:] = [p if p.reason is None else replace(p, reason=_redacted(p.reason, redact)) for p in self.partitions]
        self.by_id = {p.id: p for p in self.partitions}
        # The result holds sealed segments only: what is still open is
        # sealed now (encoded when the workspace is free), which only ever
        # gives memory back.
        for builder in self.builders.values():
            before = builder.nbytes
            builder.seal()
            self._held_changed(builder.nbytes - before)
        segments = {pid: segs for pid, segs in self.segments.items() if pid not in broken}
        fragments = dict(self.fragments)
        with ExitStack() as stack:
            previous, retired, compared, restored = self._reconcile(records, segments, fragments, stack)
            rows = {pid: sum(s.n_rows for s in segs) for pid, segs in segments.items()}
            features = self._restored_features(restored, segments)
            facts = self._geometry_facts(records, rows, segments, features)
            # The one way a publishable coverage is built: from what the query
            # owes, the ledger, the work and the facts of the data held.
            # A listing the rows held contradict is ``conflict``: derived from the
            # rows and the listing's answer, as every check of a saved result
            # derives it again.
            held_sets = [_Held(cols, [], []) for cols in self.columns]
            for p in self.partitions:
                held_sets[p.target].segments.extend(segments.get(p.id, ()))
                held_sets[p.target].fragments.extend(fragments.get(p.id, ()))
            discoveries, gaps, witnesses = L.place_evidence(
                self.query, self.intents, self.discoveries, self.partitions, records, held_sets,
                witnesses=previous, retired=retired, compared=compared, account=self.account, checkpoint=self._checkpoint_evidence,
                retained=held_bytes(segments, fragments, features) if previous or retired else 0)
        self.gaps = gaps.copy()
        gaps.update((pid, "exception") for pid in broken)
        coverage = L.derive_coverage(obligations(self.query, self.resolution, self.discoveries), self.partitions, records,
                                     rows=rows, geometry=facts, broken=gaps, discoveries=discoveries)
        if witnesses:
            coverage = replace(coverage, witnesses=witnesses)
        if self.driver.parent is not None:
            held = held_bytes(segments, fragments, features) + sum(w.nbytes for w in witnesses)
            amounts = {"rows": sum(rows.values()), "retained_bytes": held}
            # Boundaries put back with their rows count as carried ones do.
            amounts.update((("features", t), len(f)) for t, f in features.items() if f and f is not self.features.get(t))
            refused = self.account.charge({q: n - self.account.used(q) for q, n in amounts.items() if n > self.account.used(q)})
            if refused is not None:
                raise B.plan_refusal(refused, what="Keeping the retry's rows and evidence")
        leaves = [pc for pc in coverage.partitions if pc.is_leaf]
        notices = list(self.notices)
        sets = []
        for i, target in enumerate(self.query.targets):
            own = [pc for pc in leaves if pc.partition.target == i]
            segs = [s for pc in own for s in segments.get(pc.id, ())]
            columns = self.columns[i]
            if columns is not None and safe:
                columns = tuple(dataclasses.replace(c, effective_type="string") for c in columns)
                if any(c.role == "measure" and c.declared_type in ("int", "float") for c in columns):
                    notices.append(_issue("type.fallback_text", f"Every measure of set {i} is read as text: an internal error stopped the check of their cells."))
            elif columns is not None:
                widened: list = []
                columns, fallbacks = effective_columns(tuple(columns), segs, widened=widened)
                for name, bad, too_large in fallbacks:
                    if not too_large:
                        why = f"{bad:d} cell(s) are not numbers"
                    elif not bad:
                        why = f"{too_large:d} cell(s) are whole numbers too large to read exactly"
                    else:
                        why = f"{bad:d} cell(s) are not numbers and {too_large:d} are whole numbers too large to read exactly"
                    notices.append(_issue("type.fallback_text", f"Column {shown_text(name)} of set {i} is read as text: {why}.", value=name))
                for name, decimal in widened:
                    notices.append(_issue("type.widened", f"Column {shown_text(name)} of set {i} is declared a whole number and is served "
                                                          f"with decimals: read as decimal numbers. {decimal:d} cell(s) have a "
                                                          "fractional part or an exponent.", value=name))
            # Closing a provisional result clears its fragments. Keep the
            # execution's own hold on their rows for any later assembly.
            frags = tuple(f._share() for pc in own for f in fragments.get(pc.id, ()))
            owed = self.intents[i].geometry if i < len(self.intents) else False
            # The set's state is computed from the coverage by the result.
            sets.append(StoredSet(target=target, columns=columns, segments=segs, fragments=frags,
                                  features=dict(features.get(i, {})) if owed and columns is not None else None))
        extra = {}
        for pid, message in broken.items():
            p = self.by_id[pid]
            t = self.query.targets[p.target]
            extra[pid] = FailureRecord(stage="data", kind="exception", reason=f"The rows check against the ledger failed: {message}.",
                                       product=t.product, level=t.level)
        failures = tuple(_redacted(f, redact) for f in failure_records(coverage, self.query, extra))
        notices = [_redacted(n, redact) for n in notices]
        prov = self.provenance
        return StoredResult(
            run_id=self.control.run_id,
            parent_run_id=self.driver.parent.run_id if self.driver.parent is not None else None,
            query=self.query,
            plan_digest=prov.plan_digest,
            catalog_generation=prov.catalog_generation,
            started_at=started_at,
            finished_at=finished_at,
            sets=tuple(sets),
            coverage=coverage,
            failures=failures,
            notices=tuple(notices),
            policy_version=prov.policy.version,
            capability_version=prov.capability_version,
            policy=prov.policy,
            holders=self.holders,
            resolution=self.resolution,
        )


class _Held:
    """A target's columns and the pieces of rows held for it, as
    :func:`cendat.engine.ledger.place_evidence` reads a set."""

    __slots__ = ("columns", "segments", "fragments")

    def __init__(self, columns: Any, segments: list, fragments: list) -> None:
        self.columns = columns
        self.segments = segments
        self.fragments = fragments


def _asks_whole(w: Any, p: Partition) -> bool:
    """Whether work ``w`` (an item or its state) asks for exactly ``p``'s
    pattern: the leaf's primary request (else a check of it)."""
    work = getattr(w, "work", w)
    return tuple(work.expects.path) == tuple(p.path) and work.expects.codes == p.codes


def _describe(exc: BaseException) -> str:
    """Short text for an exception: the message of an internal error
    (``_Internal``), else the class and message. Redacted where it is stored."""
    try:
        if isinstance(exc, _Internal):
            return str(exc)
        text = str(exc)
        return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    except BaseException:  # noqa: BLE001 - an exception that cannot be shown
        return type(exc).__name__


#: The workspace a join reserves for each row of its first chunk: the
#: place's hash (8 bytes), its row in the table of buckets (4) and the
#: buckets' bounds (at most 8, and 4 while they are built).
JOIN_ROW_BYTES = 24
#: For each later chunk, the partner's offset (4 bytes) and a seen flag.
JOIN_CHUNK_ROW_BYTES = 5
#: During exact indexing one reader runs at a time. Half of the fixed
#: parser and output allowance can be reused for keys even at one row.
JOIN_KEY_SCRATCH = 64 * 1024
#: Usual space for all decoded streams, the output batch and parser buffers.
JOIN_WINDOW_BYTES = 8 * 1024 * 1024
#: Codes of the grammar never hold this character: it joins a place's codes
#: into one text.
_KEY_SEP = "\x1f"
#: The hash of a place (its codes as one text): Python's own, 64 bits on
#: every supported platform. Two places with one hash are told apart by
#: reading them again (the exact join).
_place_hash = hash


class _Collision(Exception):
    """Two places with one hash, or a place that may come twice: the join
    is made again by the exact rule."""


def _joined_header(chunks: Sequence) -> list:
    """The columns of a join: every chunk's, in order, each name once."""
    out: list = []
    for _wid, chunk in chunks:
        for name in chunk.header:
            if name not in out:
                out.append(name)
    return out


def _join_layout(chunks: Sequence) -> tuple:
    """Index bytes, fixed overhead and bytes per row across every input stream.

    Hash buckets and the current seen mask are packed. Each later chunk
    maps the first chunk's row number directly to a byte offset (to a row
    number for a table already held as rows). Headers, streams and the
    parser have a fixed allowance. For each live row allow 24 bytes per
    encoded byte for UTF-8 decoding, the JSON buffers and wide text, plus
    the cells, row containers, offsets and the output tuple. Whitespace
    between rows is limited to four bytes by the reader.
    """
    first = chunks[0][1].n_rows if chunks else 0
    indexes = JOIN_ROW_BYTES * first
    overhead = 128 * 1024
    row = 128
    for k, (_, chunk) in enumerate(chunks):
        table = chunk.table
        width = len(chunk.header)
        overhead += 2048 + 256 * width
        if k:
            indexes += JOIN_CHUNK_ROW_BYTES * max(first, chunk.n_rows)
            if table is not None and table.body_bytes >= 2**32:
                indexes += 4 * first
        row += 512 + 192 * width
        if isinstance(chunk, _StagedChunk):
            row += 24 * (chunk.largest_row() + 4)
        elif table is not None and table.body_backed:
            if R._join_body(table) is not None:
                row += 24 * (chunk.largest_row() + 4)
            else:
                # An injected non-JSON reader only supports sequential
                # reads. Allow its decoded table once for random access.
                indexes += 4 * table.body_bytes + table.n_rows * (128 + 192 * width)
    return indexes, overhead, row


def _join_workspace(chunks: Sequence, available: Optional[int] = None) -> int:
    """Reduce the batch to fit the grant, down to one complete row."""
    indexes, overhead, row = _join_layout(chunks)
    usual = indexes + JOIN_WINDOW_BYTES
    wanted = usual if available is None else min(available, usual)
    return max(indexes + overhead + row, wanted)


def _key_bytes(key: Any) -> int:
    """Text plus the key object, row number, hash entry and resize room.
    A non-grammar tuple keeps each of its component strings alive."""
    if isinstance(key, str):
        return 256 + _text_bytes(key)
    return 256 + sum(96 + _text_bytes(code) for code in key)


class _JoinReader:
    """Two passes over a checked body, or direct access to existing rows."""

    def __init__(self, chunk: Any, batch: int) -> None:
        self.header = chunk.header
        self.n_rows = chunk.n_rows
        self.batch = batch
        table = chunk.table
        self.body = R._join_body(table) if table is not None else None
        self.rows = None
        if self.body is None:
            if table is not None:
                self.rows = table.rows
            else:
                self.rows = () if not self.n_rows else chunk.rows

    def indexed(self) -> Any:
        """(Byte offset or row number, row) in the reply's order."""
        if self.body is None:
            return enumerate(self.rows)
        return R._indexed_rows(self.body, self.batch)

    def ordered(self, offsets: Any) -> Any:
        """Rows in the first chunk's order. In-order chunks decode in batches."""
        if offsets is None:
            for _, row in self.indexed():
                yield row
        elif self.body is None:
            for i in offsets:
                yield self.rows[i]
        else:
            for i in offsets:
                yield R._row_at(self.body, i)

    def offsets(self, n: int) -> array:
        wide = self.body is not None and len(self.body) >= 2**32
        return array("Q" if wide else "I", [0]) * n


class _StagedReader:
    """The same of a chunk whose rows are staged: a row's place is its number."""

    def __init__(self, chunk: _StagedChunk, batch: int) -> None:
        self.header, self.n_rows, self.batch = chunk.header, chunk.n_rows, batch
        self._store = chunk.store
        self._starts = chunk.store.staged.starts() if chunk.store is not None else [0]

    def indexed(self) -> Any:
        return enumerate(itertools.chain.from_iterable(self._rows()))

    def _rows(self) -> Any:
        for segment in self._store.staged.segments if self._store is not None else ():
            yield from segment_rows(segment, max(1, min(self.batch, REPLY_BATCH_ROWS)))

    def ordered(self, offsets: Any) -> Any:
        if offsets is None:
            yield from itertools.chain.from_iterable(self._rows())
            return
        for a in range(0, len(offsets), self.batch):
            yield from self._store.staged.at(offsets[a:a + self.batch])

    def offsets(self, n: int) -> array:
        return array("I", [0]) * n


def _reader_of(chunk: Any, batch: int) -> Any:
    return _StagedReader(chunk, batch) if isinstance(chunk, _StagedChunk) else _JoinReader(chunk, batch)


def _key(codes: list) -> Any:
    """A place's codes as one text (a tuple for codes not of the grammar)."""
    key: Any = _KEY_SEP.join(codes)
    if key.count(_KEY_SEP) != len(codes) - 1:
        key = tuple(codes)
    return key


def _join_tables(chunks: Sequence, target: Any, feed: Any, *, window_bytes: Optional[int] = None,
                 restart: Any = None, workspace_bytes: Optional[int] = None) -> Any:
    """Feed checked chunks joined in first-chunk order, or return a problem.

    The grant pays for indexes first. Divide the rest across all input
    streams and the output. Each later chunk is indexed in a single pass,
    and decoded once more, in sequence or by offset. Check exact geography
    codes before accepting a hash match. A collision starts over with an
    exact index, after releasing the hash tables and provisional rows.
    The optional window limits output even on an unbudgeted
    join of already materialised rows.
    """
    indexes, overhead, row = _join_layout(chunks)
    fixed = indexes + overhead
    grant = _join_workspace(chunks) if workspace_bytes is None else workspace_bytes
    if grant < fixed + row:
        return B.Refused("bytes_in_flight", fixed + row, grant)
    batch = min(REPLY_BATCH_ROWS, (grant - fixed) // row)
    if window_bytes is not None:
        batch = min(batch, max(1, window_bytes // row))
    readers = [(wid, _reader_of(chunk, batch)) for wid, chunk in chunks]
    try:
        return _join_indexed(readers, target, feed, batch)
    except _Collision:
        pass
    if restart is not None:
        restart()
    # Trade the unused batch space for exact keys. The offsets and
    # reader storage remain charged throughout both passes.
    for _, reader in readers:
        reader.batch = 1
    room = grant - fixed - row + JOIN_KEY_SCRATCH
    return _join_indexed(readers, target, feed, batch, key_room=room)


def _first_index(chunk: Any, pos: list) -> tuple:
    """The first chunk's places by hash: ``(null, hashes, rows, starts,
    mask)``: ``hashes[r]`` of row ``r``, and the rows of bucket ``b`` (the
    hash's low bits) at ``rows[starts[b]:starts[b + 1]]``. Raises
    :class:`_Collision` when two rows have one hash."""
    n = chunk.n_rows
    hashes = array("q", [0]) * n
    null = False
    r = 0
    for _, row in stepped(chunk.indexed(), JOIN_STEP):
        codes = [row[q] for q in pos]
        if None in codes:
            null = True
        else:
            hashes[r] = _place_hash(_key(codes))
        r += 1
    if r != n:  # pragma: no cover - a table gives the rows it counts
        raise _Collision()
    size = 1 << max(0, (n // 2).bit_length())
    mask = size - 1
    counts = array("I", [0]) * (size + 1)
    for h in stepped(hashes, 8192):
        counts[(h & mask) + 1] += 1
    starts = array("I", itertools.accumulate(counts))
    del counts
    fill = starts[:-1]
    rows = array("I", [0]) * n
    for r, h in enumerate(stepped(hashes, 8192)):
        b = h & mask
        rows[fill[b]] = r
        fill[b] += 1
    del fill
    if not null:
        for b in stepped(range(size), 4096):
            a, z = starts[b], starts[b + 1]
            # Keep the temporary set and each lookup bounded even for a
            # pathological hash distribution.
            if z - a > 64 or (z - a > 1 and len({hashes[rows[t]] for t in range(a, z)}) < z - a):
                raise _Collision()  # a place twice, or two places with one hash
    return null, hashes, rows, starts, mask


def _join_indexed(chunks: Sequence, target: Any, feed: Any, batch: int, *, key_room: Optional[int] = None) -> Any:
    exact = key_room is not None
    first_bytes = 0
    geo = list(target.level.hierarchy)
    headers = [chunk.header for _wid, chunk in chunks]
    ident = [n for n in ("GEO_ID", "NAME") if all(n in h for h in headers)]
    positions = []
    orders = [None]
    different = False
    n = chunks[0][1].n_rows if chunks else 0
    index: dict = {}
    for k, (wid, chunk) in enumerate(chunks):
        header = headers[k]
        if any(g not in header for g in geo):
            return f"Chunk {wid} lacks the geography columns to join on."
        pos = [header.index(g) for g in geo]
        positions.append(pos)
        if not k and not exact:
            null, hashes, rows_by, starts, mask = _first_index(chunk, pos)
            if null:
                return f"Chunk {wid} has a null geography code."
            continue
        null = twice = False
        same = chunk.n_rows == n
        different |= not same
        offsets = chunk.offsets(n) if k and same else None
        seen = bytearray(n) if k else None
        foreign: set = set()
        key_bytes = first_bytes
        for r, (offset, row) in enumerate(stepped(chunk.indexed(), JOIN_STEP)):
            codes = [row[q] for q in pos]
            if None in codes:
                null = True
                continue
            key = _key(codes)
            if not k:
                if key in index:
                    twice = True
                    continue
                key_bytes += _key_bytes(key)
                if key_bytes > key_room:
                    return B.Refused("bytes_in_flight", key_bytes, key_room)
                index[key] = r
                continue
            if exact:
                i = index.get(key)
            else:
                h = _place_hash(key)
                b = h & mask
                i = next((rows_by[t] for t in range(starts[b], starts[b + 1]) if hashes[rows_by[t]] == h), None)
            if i is None:
                if not exact:
                    # Foreign places can also repeat. The exact pass
                    # keeps their keys for this chunk only.
                    raise _Collision()
                if key in foreign:
                    twice = True
                    continue
                key_bytes += _key_bytes(key)
                if key_bytes > key_room:
                    return B.Refused("bytes_in_flight", key_bytes, key_room)
                foreign.add(key)
                different = True
            else:
                if seen[i]:
                    twice = True
                seen[i] = 1
                if offsets is not None:
                    offsets[i] = offset
                if i != r:
                    same = False
        if null:
            return f"Chunk {wid} has a null geography code."
        if twice:
            if not exact:
                raise _Collision()
            return f"Chunk {wid} repeats a geography, so its rows cannot be joined."
        if k:
            orders.append(None if same else offsets)
        else:
            first_bytes = key_bytes
    if different:
        return "The chunks hold different geographies."
    hashes = rows_by = starts = None
    index.clear()
    for _, reader in chunks:
        reader.batch = batch
    return _produce(chunks, headers, ident, positions, orders, n, feed, batch, verify=not exact)


def _produce(chunks: Sequence, headers: list, ident: list, positions: list, orders: list, n_first: int, feed: Any,
             batch: int, *, verify: bool) -> Optional[str]:
    """Match geography codes exactly and keep the first chunk's row order."""
    names: set = set()
    sources = []
    for k, header in enumerate(headers):
        for q, name in enumerate(header):
            if name not in names:
                names.add(name)
                sources.append((k, q))
    at = [[h.index(name) for name in ident] for h in headers]
    disagree = [False] * len(ident)
    later = range(1, len(chunks))
    streams = [chunk.ordered(order) for (_, chunk), order in zip(chunks, orders)]
    first_pos = positions[0]
    out: list = []
    for _ in stepped(range(n_first), JOIN_STEP):
        parts = [next(stream) for stream in streams]
        first = parts[0]
        if verify:
            for k in later:
                mine, pos = parts[k], positions[k]
                if any(mine[pos[q]] != first[first_pos[q]] for q in range(len(pos))):
                    raise _Collision()
        for t, places in enumerate(zip(*at)) if ident else ():
            if not disagree[t]:
                value = first[places[0]]
                if any(parts[k][places[k]] != value for k in later):
                    disagree[t] = True
        out.append(tuple(parts[k][q] for k, q in sources))
        if len(out) == batch:
            feed(out)
            out = []
    if out:
        feed(out)
    for t, name in enumerate(ident):
        if disagree[t]:
            return f"The chunks disagree on {name}."
    return None


class _Rows:
    """Rows as a chunk: a header, their number and their batches."""

    __slots__ = ("header", "rows", "table")

    def __init__(self, header: Sequence, rows: Sequence) -> None:
        self.header = list(header)
        self.rows = list(rows)
        self.table = None

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    def batches(self) -> Any:
        rows = self.rows
        return (rows[i:i + REPLY_BATCH_ROWS] for i in range(0, len(rows), REPLY_BATCH_ROWS))


def _join_rows(replies: list, target: Any) -> Any:
    """Join chunk replies given as ``(work id, header, rows)`` on the
    geography (:func:`_join_tables`): the joined ``(header, rows)``, or why
    the join is refused."""
    chunks = [(wid, _Rows(header, rows)) for wid, header, rows in replies]
    out: list = []
    problem = _join_tables(chunks, target, out.extend, restart=out.clear)
    if problem is not None:
        return problem
    return _joined_header(chunks), out
