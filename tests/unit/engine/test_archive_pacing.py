"""Saving and loading report progress and can be cancelled: progress from
the calling thread, in bytes, ending at the total; a cancel or a failing
progress function leaves the destination exactly as it was, and a load
holds nothing; the archive written is the same either way."""

import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from cendat.contracts import OperationCancelled, QueryError
from cendat.engine import CancelToken, load_result
from cendat.engine import archive as A
from cendat.engine import store

from .test_archive import engine, run, same  # noqa: F401 - the fixture is used by name

WHEN = datetime(2027, 1, 2, tzinfo=timezone.utc)


def files_of(folder):
    root = Path(folder)
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def every_step(monkeypatch):
    """Progress reported at every step (no time need pass between calls)."""
    monkeypatch.setattr(store, "PROGRESS_INTERVAL", 0.0)


class Recorder:
    def __init__(self):
        self.calls = []
        self.threads = set()

    def __call__(self, done, total):
        import threading

        self.threads.add(threading.get_ident())
        self.calls.append((done, total))

    def check(self):
        import threading

        assert len(self.calls) >= 3
        assert self.threads == {threading.get_ident()}
        assert len({t for _, t in self.calls}) == 1 and self.calls[-1][0] == self.calls[-1][1] > 0
        assert all(0 <= d <= t for d, t in self.calls)
        assert all(a[0] <= b[0] for a, b in zip(self.calls, self.calls[1:]))


def test_a_save_reports_progress_and_writes_the_same_archive(engine, tmp_path, every_step):  # noqa: F811
    result = run(engine, engine.cases[0])
    plain = A.save_result(result, tmp_path / "plain", created_at=WHEN)
    seen = Recorder()
    paced = A.save_result(result, tmp_path / "paced", created_at=WHEN, cancel=CancelToken(), progress=seen)
    seen.check()
    assert files_of(tmp_path / "plain") == files_of(tmp_path / "paced")
    assert plain.n_rows == paced.n_rows
    seen = Recorder()
    result.save(tmp_path / "third", progress=seen)
    seen.check()


def _cancel_at(monkeypatch, k):
    """A token cancelled at the ``k``-th step of a pacer; the count."""
    token = CancelToken()
    steps = []
    original = store.Pacer.step

    def step(self, amount=0.0):
        steps.append(1)
        if len(steps) == k:
            token.cancel()
        return original(self, amount)

    monkeypatch.setattr(store.Pacer, "step", step)
    return token, steps


@pytest.mark.parametrize("k", [1, 3, 8, 20])
def test_a_cancelled_save_leaves_no_folder(engine, tmp_path, monkeypatch, k):  # noqa: F811
    result = run(engine, engine.cases[0])
    token, steps = _cancel_at(monkeypatch, k)
    with pytest.raises(OperationCancelled) as info:
        result.save(tmp_path / "a", cancel=token)
    assert info.value.codes == ("operation.cancelled",) and len(steps) == k
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("k", [2, 10, 25])
def test_a_cancelled_save_does_not_replace_an_existing_archive(engine, tmp_path, monkeypatch, k):  # noqa: F811
    first = run(engine, engine.cases[0])
    first.save(tmp_path / "a")
    before = files_of(tmp_path / "a")
    second = run(engine, engine.cases[1])
    token, _steps = _cancel_at(monkeypatch, k)
    with pytest.raises(OperationCancelled):
        second.save(tmp_path / "a", overwrite=True, cancel=token)
    assert os.listdir(tmp_path) == ["a"] and files_of(tmp_path / "a") == before


def test_an_exception_from_progress_ends_a_save_and_is_raised_as_it_was(engine, tmp_path, every_step):  # noqa: F811
    result = run(engine, engine.cases[0])

    class Stop(ValueError):
        pass

    def progress(done, total):
        if done > total / 3:
            raise Stop("enough")

    with pytest.raises(Stop, match="enough"):
        result.save(tmp_path / "a", progress=progress)
    assert os.listdir(tmp_path) == []


def test_bad_pacing_arguments_are_refused_before_any_work(engine, tmp_path):  # noqa: F811
    result = run(engine, engine.cases[0])
    with pytest.raises(QueryError):
        result.save(tmp_path / "a", cancel=object())
    with pytest.raises(QueryError):
        result.save(tmp_path / "a", progress="no")
    result.save(tmp_path / "a")
    with pytest.raises(QueryError):
        load_result(tmp_path / "a", cancel=1)
    with pytest.raises(QueryError):
        load_result(tmp_path / "a", progress=1)
    assert os.listdir(tmp_path) == ["a"]


@pytest.mark.parametrize("from_disk", [None, False, True])
def test_a_load_reports_progress_and_loads_the_same_result(engine, tmp_path, every_step, from_disk):  # noqa: F811
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    seen = Recorder()
    loaded = load_result(tmp_path / "a", from_disk=from_disk, cancel=CancelToken(), progress=seen)
    seen.check()
    plain = load_result(tmp_path / "a")
    same(plain, loaded)
    loaded.close()
    plain.close()


def _tracked_files(monkeypatch):
    made = []
    original = A.ArchiveFiles.__init__

    def init(self):
        original(self)
        made.append(self)

    monkeypatch.setattr(A.ArchiveFiles, "__init__", init)
    return made


@pytest.mark.parametrize("k", [1, 4, 12, "last"])
def test_a_cancelled_load_returns_nothing_and_holds_nothing(engine, tmp_path, monkeypatch, k):  # noqa: F811
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    if k == "last":  # the last step of a load is its report of the total
        _token, counted = _cancel_at(monkeypatch, 0)
        load_result(tmp_path / "a").close()
        k = len(counted)
        monkeypatch.undo()
    made = _tracked_files(monkeypatch)
    token, steps = _cancel_at(monkeypatch, k)
    with pytest.raises(OperationCancelled):
        load_result(tmp_path / "a", cancel=token)
    assert len(steps) == k and all(files.closed for files in made)


def test_a_load_is_cancellable_while_its_rows_are_checked(engine, tmp_path, monkeypatch):  # noqa: F811
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    token = CancelToken()
    original = A._derived_problems
    inside = []

    def derived(*args):
        inside.append(True)
        token.cancel()  # the checks of the rows step the pacer: the next step stops the load
        return original(*args)

    monkeypatch.setattr(A, "_derived_problems", derived)
    made = _tracked_files(monkeypatch)
    with pytest.raises(OperationCancelled):
        load_result(tmp_path / "a", cancel=token)
    assert inside and all(files.closed for files in made)


def test_an_exception_from_progress_ends_a_load_and_is_raised_as_it_was(engine, tmp_path, monkeypatch, every_step):  # noqa: F811
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    made = _tracked_files(monkeypatch)

    class Stop(ValueError):  # a ValueError: not mistaken for damage in the archive
        pass

    def progress(done, total):
        if done:
            raise Stop("enough")

    with pytest.raises(Stop, match="enough"):
        load_result(tmp_path / "a", progress=progress)
    assert all(files.closed for files in made)


def test_progress_of_a_load_is_called_at_most_about_twenty_times_a_second(engine, tmp_path, monkeypatch):  # noqa: F811
    result = run(engine, engine.cases[0])
    result.save(tmp_path / "a")
    clock = [0.0]
    monkeypatch.setattr(store.time, "monotonic", lambda: clock[0])
    original = store.Pacer.step

    def step(self, amount=0.0):
        clock[0] += 0.001
        return original(self, amount)

    monkeypatch.setattr(store.Pacer, "step", step)
    seen = Recorder()
    load_result(tmp_path / "a", progress=seen).close()
    assert len(seen.calls) <= 2 + clock[0] / store.PROGRESS_INTERVAL + 1
