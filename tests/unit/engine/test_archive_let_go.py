"""When the files of a result read from disk are given back: when it is closed,
or when it is dropped without; what the cache kept of them goes with them; what a
load says when no more files can be opened; and a lease that ends is counted
once, whatever fails around it."""

import errno
import gc
import os

import pytest

from cendat.contracts import QueryFileError, RunStateError
from cendat.engine import archive as A
from cendat.engine import load_result
from cendat.engine import store as S
from cendat.testing import ReferenceEngine, Retryable, Scenario, county_case, large_case

STATES = {s: [f"{c:03d}" for c in range(1, 12, 2)] for s in ("01", "10", "44")}


@pytest.fixture
def engine_and_folder(key, tmp_path):
    """An engine, and a saved result of two answered states, one that failed."""
    case = county_case(STATES)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    engine = ReferenceEngine(Scenario(case), key)
    with engine.start(case.query).result(timeout=10) as first:
        first.save(tmp_path / "a")
    yield engine, tmp_path / "a"
    engine.close()


@pytest.fixture
def folder(engine_and_folder):
    return engine_and_folder[1]


def numbers(result):
    """The descriptors of the files a result reads from."""
    (files,) = result.holders
    return [source._fd for source in files._sources]


def is_open(fd):
    try:
        os.fstat(fd)
    except OSError as exc:
        assert exc.errno == errno.EBADF
        return False
    return True


def tokens(result):
    """Those its sections are kept under in the cache."""
    return {p.segment.sealed_block.token for s in result.sets for p in s.pieces}


def kept(of):
    return [k for k in [*S.CACHE._idle, *S.CACHE._pinned] if k[0] in of]


# --------------------------------------------------------------------------
# Dropped without close()
# --------------------------------------------------------------------------


def test_a_result_dropped_without_close_gives_its_files_back(folder):
    for _ in range(50):
        result = load_result(folder, from_disk=True)
        rows = result[0].page(0, 3).rows
        (fd,) = numbers(result)
        assert is_open(fd) and len(rows) == 3
        del result
        gc.collect()
        assert not is_open(fd)


def test_a_file_is_open_for_as_long_as_anything_reads_from_it(folder):
    """A set, a view and a page half read are enough to keep the result."""
    result = load_result(folder, from_disk=True)
    (fd,) = numbers(result)
    rows_set, expected = result[0], result[0].page(0, 12).rows
    del result
    gc.collect()
    assert is_open(fd) and rows_set.page(0, 12).rows == expected
    del rows_set
    gc.collect()
    assert not is_open(fd)


@pytest.mark.parametrize("order", ["parent first", "child first"])
@pytest.mark.parametrize("closed", [False, True], ids=["both dropped", "the first closed"])
def test_a_retrys_result_and_its_parent_share_the_file_until_neither_is_left(folder, key, order, closed):
    engine = ReferenceEngine(Scenario(county_case(STATES)), key)
    parent = load_result(folder, from_disk=True)
    (fd,) = numbers(parent)
    run = engine.retry(parent)
    child = run.result(timeout=10)
    del run
    expected = child[0].page(0, 18).rows
    assert child.complete and len(expected) == 18
    held = {"parent": parent, "child": child}
    del parent, child
    first, second = ("parent", "child") if order == "parent first" else ("child", "parent")
    if closed:
        held[first].close()
    del held[first]
    gc.collect()
    assert is_open(fd)
    n = held[second][0].n_rows
    assert held[second][0].page(0, n).rows == expected[:n]
    engine.close()
    held.clear()
    del engine  # it keeps the last run it made
    gc.collect()
    assert not is_open(fd)


def test_a_file_is_closed_once_however_it_ends(folder, monkeypatch):
    closed = []
    real = os.close
    result = load_result(folder, from_disk=True)
    (fd,) = numbers(result)
    monkeypatch.setattr(os, "close", lambda n: closed.append(n) or real(n))
    result.close()
    result.close()
    del result
    gc.collect()
    assert closed.count(fd) == 1


# --------------------------------------------------------------------------
# No more files to open
# --------------------------------------------------------------------------


@pytest.fixture(params=["as they are", "with holes"])
def layout(request):
    """The numbers of the files that are open: as this process has them, and
    with sixty free ones among those taken, which is as likely."""
    held = []
    try:
        if request.param == "with holes":
            for _ in range(120):
                held.append(os.open(os.devnull, os.O_RDONLY))
            for fd in held[::2]:
                os.close(fd)
            del held[::2]
        yield request.param
    finally:
        for fd in held:
            os.close(fd)


@pytest.fixture
def few_files(layout):
    """``few_files(n)``: exactly ``n`` more files can be opened, until the test
    ends. The limit is on their numbers and not on how many there are, and a new
    file gets the lowest number that is free. So ``n`` are opened, the limit is
    put just above the last of them, below which none is free any more, and they
    are closed again."""
    resource = pytest.importorskip("resource", reason="the limit on open files is set by a POSIX call")
    before = resource.getrlimit(resource.RLIMIT_NOFILE)

    def limit(n):
        gc.collect()  # what is dropped already would give files back later
        opened = []
        try:
            for _ in range(n):
                opened.append(os.open(os.devnull, os.O_RDONLY))
            resource.setrlimit(resource.RLIMIT_NOFILE, (max(opened) + 1, before[1]))
        finally:
            for fd in opened:
                os.close(fd)

    try:
        yield limit
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, before)


@pytest.mark.parametrize("n", [1, 12, 20])
def test_so_many_files_can_be_opened_and_no_more(few_files, layout, n):
    """The fixture itself."""
    few_files(n)
    opened = []
    try:
        for _ in range(n):
            opened.append(os.open(os.devnull, os.O_RDONLY))
        with pytest.raises(OSError) as info:
            opened.append(os.open(os.devnull, os.O_RDONLY))
        assert info.value.errno == errno.EMFILE
        if layout == "with holes":  # there were some, or this shows nothing
            assert max(opened) - min(opened) >= 2 * (n - 1)
    finally:
        for fd in opened:
            os.close(fd)


def test_results_dropped_in_a_loop_do_not_use_the_files_up(folder, few_files):
    """Nobody collects them here: that is done when a file cannot be opened."""
    few_files(12)
    gc.collect()
    gc.disable()
    try:
        for _ in range(60):
            assert load_result(folder, from_disk=True)[0].n_rows == 12
    finally:
        gc.enable()


@pytest.mark.parametrize("from_disk", [False, True])
def test_no_more_files_to_open_is_not_a_damaged_archive(folder, few_files, from_disk):
    held = []
    few_files(12)
    try:
        with pytest.raises(QueryFileError) as info:
            for _ in range(60):
                held.append(load_result(folder, from_disk=True))
        if not from_disk:
            while len(held) < 60:  # what the failed load gave back, too
                try:
                    held.append(os.open(os.devnull, os.O_RDONLY))
                except OSError:
                    break
            with pytest.raises(QueryFileError) as info:
                load_result(folder, from_disk=False)
    finally:
        for x in held:
            os.close(x) if isinstance(x, int) else x.close()
    assert info.value.codes == ("file.unavailable",) and info.value.issues[0].retryable
    for words in ("Too many files are open", "close()", "from_disk=False", "raise the limit"):
        assert words in str(info.value)
    with load_result(folder, from_disk=True) as again:  # nothing was wrong with it
        assert again[0].n_rows == 12


def test_an_archive_of_more_files_than_may_be_open(key, tmp_path, few_files):
    case = large_case(4, n_measures=1, vintages=tuple(range(1990, 2020)), counties=1)
    engine = ReferenceEngine(Scenario(case), key)
    try:
        with engine.start(case.query).result(timeout=30) as result:
            result.save(tmp_path / "many")
    finally:
        engine.close()
    few_files(20)
    with pytest.raises(QueryFileError, match="Too many files are open"):
        load_result(tmp_path / "many", from_disk=True)
    with load_result(tmp_path / "many", from_disk=False) as result:
        assert len(result.sets) == 30


# --------------------------------------------------------------------------
# What the cache kept of them
# --------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["closed", "dropped"])
def test_nothing_of_a_result_stays_in_the_cache_when_it_is_gone(folder, how):
    with load_result(folder, from_disk=True) as other:
        other[0].page(0, 12)
        result = load_result(folder, from_disk=True)
        result[0].page(0, 12)
        mine, others = tokens(result), tokens(other)
        assert kept(mine) and kept(others) and not mine & others
        before = S.CACHE.held
        if how == "closed":
            result.close()
            assert not kept(mine)
        del result
        gc.collect()
        assert len(S.CACHE) == len(kept(others)) + len([k for k in S.CACHE._idle if k[0] not in others | mine])
        assert not kept(mine) and kept(others) and 0 < S.CACHE.held < before


def test_what_a_parent_and_its_retry_share_stays_until_both_are_closed(engine_and_folder):
    engine, folder = engine_and_folder
    parent = load_result(folder, from_disk=True)
    child = engine.retry(parent).result(timeout=10)
    mine = tokens(parent)
    child[0].page(0, 18)
    parent.close()
    assert kept(mine) and child[0].page(0, 18)
    child.close()
    assert not kept(mine)


# --------------------------------------------------------------------------
# A lease that ends
# --------------------------------------------------------------------------


@pytest.fixture
def leased(folder):
    """A result read from disk, closed by its caller, held by one lease."""
    result = load_result(folder, from_disk=True)
    (files,) = result.holders
    lease = S.lease_result(result)
    result.close()
    assert lease.active and result._leases == 1 and files.open_files == 1 and result.retained_bytes > 0
    return result, lease, files


def let_go(result, lease, files):
    return not lease.active and result._leases == 0 and files.closed and files.open_files == 0 and result.retained_bytes == 0


def test_a_lease_is_counted_once_however_often_it_is_released(leased):
    result, lease, files = leased
    for _ in range(3):
        lease.release()
        assert let_go(result, lease, files)


def test_a_release_that_fails_before_it_is_counted_can_be_repeated(leased, monkeypatch):
    result, lease, files = leased
    with monkeypatch.context() as patch:
        def fail(self, *a, **kw):
            raise MemoryError("before the count")

        patch.setattr(S.StoredResult, "_end_use", fail)
        with pytest.raises(MemoryError):
            lease.release()
    assert lease.active and result._leases == 1 and files.open_files == 1 and result.retained_bytes > 0
    assert lease.segments_of("p000001")  # it still holds what it held
    lease.release()
    assert let_go(result, lease, files)


def test_a_release_that_fails_as_it_is_counted_is_counted(leased, monkeypatch):
    """What the last use frees is worked out after the count: a failure there
    leaves nothing leased, and closing the result again frees it."""
    result, lease, files = leased
    with monkeypatch.context() as patch:
        def fail(self):
            raise MemoryError("after the count")

        patch.setattr(S.StoredResult, "_take_last", fail)
        with pytest.raises(MemoryError):
            lease.release()
    assert not lease.active and result._leases == 0
    lease.release()
    assert result._leases == 0 and files.open_files == 1
    result.close()
    assert let_go(result, lease, files)


@pytest.mark.parametrize("what", ["the file", "a set", "the account"])
def test_a_release_whose_freeing_fails_is_counted_and_frees_the_rest(leased, monkeypatch, what):
    result, lease, files = leased
    given = []
    with monkeypatch.context() as patch:
        if what == "the file":
            real = A.FileSource.close

            def close(self):
                real(self)
                raise OSError("could not be closed")

            patch.setattr(A.FileSource, "close", close)
        elif what == "a set":
            def release(self):
                raise OSError("a set")

            patch.setattr(S.StoredSet, "_release", release)
        else:
            class Account:
                def reduce(self, amounts):
                    given.append(amounts)
                    raise OSError("the account")

            result._account, result._charge = Account(), 7
        with pytest.raises(OSError):
            lease.release()
        assert not lease.active and result._leases == 0 and files.closed and files.open_files == 0
        lease.release()  # nothing is left to do, and nothing is raised
        result.close()
    assert result._leases == 0 and given in ([], [{"retained_bytes": 7}])
    with pytest.raises(RunStateError):
        lease.segments_of("p000001")


def test_a_read_that_ends_last_frees_as_a_lease_does(folder, monkeypatch):
    result = load_result(folder, from_disk=True)
    (files,) = result.holders
    with result._reading():
        result.close()
        assert files.open_files == 1
    assert result._readers == 0 and files.closed and result.retained_bytes == 0
