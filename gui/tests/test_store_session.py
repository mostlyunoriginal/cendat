import json
import os

import pytest
from cendat.testing import TEST_KEY

from cendat_gui.store.guard import NO_KEYS
from cendat_gui.store.jsonfile import StoreError
from cendat_gui.store.session import ARCHIVE, SessionStore, TabState

from .test_store_support import Crash, FaultOps, hidden, key_guard, make_result

STATES_A = {"10": ["001", "003"]}
STATES_B = {"44": ["001", "003", "005"]}
STATES_C = {"11": ["001"]}


@pytest.fixture
def results():
    made = []

    def make(states):
        result, engine = make_result(states)
        made.append((result, engine))
        return result

    yield make
    for result, engine in made:
        result.close()
        engine.close()


def _tab(tab_id, **kw):
    base = dict(name=f"Tab {tab_id}", mode="workbench", selection={"picked": [tab_id]}, recipe={"r": tab_id},
                view={"view": "table", "sort": ["NAME"], "split": 0.4})
    base.update(kw)
    return TabState(id=tab_id, **base)


def test_round_trip_with_one_good_one_corrupted_and_one_interrupted(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    good, bad = results(STATES_A), results(STATES_B)
    d_good = store.save_archive("t1", good)
    d_bad = store.save_archive("t2", bad)
    tabs = [
        _tab("t1", query=good.query, archive=d_good),
        _tab("t2", query=bad.query, archive=d_bad, mode="guided"),
        _tab("t3", selection={"half": True}, running=True),
        _tab("t4", selection=None, recipe=None, view={}),
    ]
    store.write(tabs, active="t2")
    # damage one data file of t2's archive without changing its length
    data_file = next((tmp_path / "session" / "t2" / ARCHIVE / "sets").iterdir())
    raw = bytearray(data_file.read_bytes())
    raw[20] ^= 0xFF
    data_file.write_bytes(bytes(raw))

    restored = SessionStore(tmp_path, NO_KEYS).restore()
    assert restored.problem is None and restored.active == "t2"
    by_id = {t.state.id: t for t in restored.tabs}
    assert [t.state for t in restored.tabs] == tabs
    # t1 loads lazily, in full
    result, problem = store.open_result(by_id["t1"])
    assert problem is None and result.query == good.query
    result.close()
    # t2 passed the cheap check (same length) but not the full one: query kept, reason given
    result, problem = store.open_result(by_id["t2"])
    assert result is None and "could not be read" in problem
    assert by_id["t2"].state.query == bad.query
    # t3 was running
    assert by_id["t3"].interrupted and by_id["t3"].archive_path is None and by_id["t3"].problem is None
    assert not by_id["t4"].interrupted and by_id["t4"].archive_path is None


def test_a_truncated_or_missing_or_foreign_archive_is_caught_at_restore(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    a, b = results(STATES_A), results(STATES_B)
    d_a = store.save_archive("t1", a)
    d_b = store.save_archive("t2", b)
    store.save_archive("t3", a)
    tabs = [_tab("t1", archive=d_a), _tab("t2", archive=d_b), _tab("t3", archive=d_b)]  # t3 holds a's archive
    store.write(tabs)
    data_file = next((tmp_path / "session" / "t1" / ARCHIVE / "sets").iterdir())
    data_file.write_bytes(data_file.read_bytes()[:-8])
    import shutil

    shutil.rmtree(tmp_path / "session" / "t2" / ARCHIVE)
    by_id = {t.state.id: t for t in store.restore().tabs}
    assert "missing or damaged" in by_id["t1"].problem and by_id["t1"].archive_path is None
    assert "missing" in by_id["t2"].problem
    for tab in (by_id["t1"], by_id["t2"]):
        assert store.open_result(tab)[0] is None
    # t3's archive is whole but of another query than the session names: it
    # describes itself, so the tab takes it
    assert by_id["t3"].recovered and by_id["t3"].state.archive == d_a and by_id["t3"].state.query == a.query
    result, problem = store.open_result(by_id["t3"])
    assert problem is None and result.query == a.query
    result.close()


def test_replacing_a_working_archive(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    first, second = results(STATES_A), results(STATES_B)
    store.save_archive("t1", first)
    digest = store.save_archive("t1", second)
    store.write([_tab("t1", archive=digest)])
    tab = store.restore().tabs[0]
    result, problem = store.open_result(tab)
    assert problem is None and result.query == second.query
    result.close()
    assert hidden(tmp_path / "session" / "t1") == []


def _steps(fn):
    ops = FaultOps()
    fn(ops)
    return len(ops.calls)


def test_a_full_disk_at_each_step_of_saving_a_working_archive_keeps_the_old_one(tmp_path, results):
    old, new = results(STATES_A), results(STATES_B)
    root = tmp_path / "count"
    SessionStore(root, NO_KEYS).save_archive("t1", old)
    steps = _steps(lambda ops: SessionStore(root, NO_KEYS, ops=ops).save_archive("t1", new))
    assert steps >= 6
    for k in range(1, steps + 1):
        root = tmp_path / str(k)
        store = SessionStore(root, NO_KEYS)
        d_old = store.save_archive("t1", old)
        store.write([_tab("t1", archive=d_old)])
        failing = SessionStore(root, NO_KEYS, ops=FaultOps(fail_at=k))
        try:
            d_new = failing.save_archive("t1", new)
        except StoreError as exc:
            assert "disk is full" in exc.message or "could not be kept" in exc.message
            d_new = None
        # the session still names the archive it had; whichever is on disk is whole
        tab = store.restore().tabs[0]
        result, problem = store.open_result(tab)
        if d_new is None:
            assert problem is None and result.query == old.query, k
            result.close()
        else:  # only the last sync failed: the new archive is in place and is taken
            assert problem is None and result.query == new.query and tab.recovered, k
            result.close()
        assert hidden(root / "session" / "t1") == [], k


def test_a_crash_at_each_step_of_saving_a_working_archive(tmp_path, results):
    old, new = results(STATES_A), results(STATES_B)
    root = tmp_path / "count"
    SessionStore(root, NO_KEYS).save_archive("t1", old)
    steps = _steps(lambda ops: SessionStore(root, NO_KEYS, ops=ops).save_archive("t1", new))
    for k in range(1, steps + 1):
        root = tmp_path / str(k)
        store = SessionStore(root, NO_KEYS)
        store.save_archive("t1", old)
        ops = FaultOps(fail_at=k, mode="crash")
        with pytest.raises(Crash):
            SessionStore(root, NO_KEYS, ops=ops).save_archive("t1", new)
        ops.die()
        # the next start, with the session file still naming the old archive
        store.write([_tab("t1", archive=old.query.digest(), running=True)])
        tab = store.restore().tabs[0]
        assert hidden(root / "session" / "t1") == [], k
        result, problem = store.open_result(tab)
        assert problem is None, k
        assert result.query.digest() in (old.query.digest(), new.query.digest()), k
        if result.query.digest() == new.query.digest():
            assert tab.recovered and not tab.interrupted
        result.close()


def test_a_full_disk_at_each_step_of_writing_the_session_keeps_the_last_one(tmp_path):
    store = SessionStore(tmp_path, NO_KEYS)
    before = [_tab("t1"), _tab("t2")]
    store.write(before)
    after = [_tab("t1", name="renamed"), _tab("t2"), _tab("t3")]
    for k in range(1, 6):
        with pytest.raises(StoreError) as info:
            SessionStore(tmp_path, NO_KEYS, ops=FaultOps(fail_at=k)).write(after)
        assert "disk is full" in info.value.message
        assert [t.state for t in store.restore().tabs] == before
        assert hidden(tmp_path) == []


def test_a_crash_while_writing_the_session(tmp_path):
    store = SessionStore(tmp_path, NO_KEYS)
    before, after = [_tab("t1")], [_tab("t1", name="renamed")]
    for k in range(1, 7):
        store.write(before)
        ops = FaultOps(fail_at=k, mode="crash")
        with pytest.raises(Crash):
            SessionStore(tmp_path, NO_KEYS, ops=ops).write(after)
        ops.die()
        restored = [t.state for t in store.restore().tabs]
        assert restored == (after if k > 5 else before), k
        assert hidden(tmp_path) == []


def test_a_closed_tab_folder_left_by_a_crash_is_removed_at_restore(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    digest = store.save_archive("t9", results(STATES_C))
    store.write([_tab("t1")])  # t9 was closed; the crash came before its folder was deleted
    (tmp_path / "session" / ".t8.old-abcd").mkdir()
    restored = store.restore()
    assert [t.state.id for t in restored.tabs] == ["t1"]
    assert sorted(os.listdir(tmp_path / "session")) == []
    assert digest.startswith("sha256:")


def test_drop_tab_and_working_bytes(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    store.save_archive("t1", results(STATES_A))
    assert store.working_bytes() > 0
    store.drop_tab("t1")
    assert store.working_bytes() == 0 and hidden(tmp_path / "session") == []


def _session_file(tmp_path, document):
    (tmp_path / "session.json").write_text(json.dumps(document), encoding="utf-8")
    return SessionStore(tmp_path, NO_KEYS).restore()


def test_damaged_session_files_are_refused_with_a_reason(tmp_path):
    tab = _tab("t1").to_json()
    cases = [
        {"schema": 2, "tabs": []},
        {"schema": 1, "tabs": [{**tab, "mode": "other"}]},
        {"schema": 1, "tabs": [{**tab, "name": 5}]},
        {"schema": 1, "tabs": [{**tab, "id": "../x"}]},
        {"schema": 1, "tabs": [{**tab, "archive": "sha256:zz"}]},
        {"schema": 1, "tabs": [{**tab, "view": "x" * 10}]},
        {"schema": 1, "tabs": [{**tab, "view": {"x": "y" * 70_000}}]},
        {"schema": 1, "tabs": [{**tab, "query": {"schema": 1}}]},
        {"schema": 1, "tabs": [tab, tab]},
        {"schema": 1, "tabs": [{**tab, "id": f"t{i}"} for i in range(201)]},  # a tab too many
        {"schema": 1},
    ]
    for document in cases:
        restored = _session_file(tmp_path, document)
        assert restored.tabs == () and restored.problem, document
    # an unknown member is ignored
    restored = _session_file(tmp_path, {"schema": 1, "tabs": [{**tab, "later": 1}], "later": 2})
    assert restored.problem is None and restored.tabs[0].state == _tab("t1")


def test_truncated_and_oversized_session_files(tmp_path):
    store = SessionStore(tmp_path, NO_KEYS)
    store.write([_tab("t1"), _tab("t2")])
    data = (tmp_path / "session.json").read_bytes()
    (tmp_path / "session.json").write_bytes(data[:-30])
    assert "cut short" in store.restore().problem
    with open(tmp_path / "session.json", "wb") as f:
        f.truncate(65 * 1024 * 1024)  # sparse: the size is checked before anything is read
    assert "larger than the app ever writes" in store.restore().problem


def test_a_newer_session_leaves_the_tab_folders_alone(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    store.save_archive("t1", results(STATES_A))
    (tmp_path / "session.json").write_text(json.dumps({"schema": 3, "tabs": []}), encoding="utf-8")
    restored = store.restore()
    assert "newer version" in restored.problem and restored.tabs == ()
    assert (tmp_path / "session" / "t1" / ARCHIVE).is_dir()


@pytest.mark.parametrize("field", ["name", "selection", "recipe", "view"])
def test_the_key_is_refused_in_every_field_of_the_session(tmp_path, field):
    guard, _ = key_guard()
    store = SessionStore(tmp_path, guard)
    store.write([_tab("t1")])
    value = f"x {TEST_KEY.upper()} y" if field == "name" else {"k": f"%{TEST_KEY[:4]}{TEST_KEY[4:]}"}
    with pytest.raises(StoreError) as info:
        store.write([_tab("t1", **{field: value})])
    assert info.value.code == "key" and TEST_KEY not in info.value.message
    assert TEST_KEY not in (tmp_path / "session.json").read_text(encoding="utf-8")
    assert hidden(tmp_path) == []


def test_tab_state_is_checked():
    for bad in (dict(id="T1"), dict(id="a" * 33), dict(mode="x"), dict(archive="nope"), dict(name="n" * 201)):
        with pytest.raises(ValueError):
            TabState(**{"id": "t1", "name": "n", **bad})


class GatedStore(SessionStore):
    """A store whose writes wait at a gate the test opens, and are counted."""

    def __init__(self, root, fail=False):
        super().__init__(root, NO_KEYS)
        import threading

        self.gate = threading.Event()
        self.entered = threading.Event()
        self.written = []
        self.fail = fail

    def write(self, tabs, active=None):
        self.entered.set()
        assert self.gate.wait(10)
        if self.fail:
            raise StoreError("The session file could not be written (the disk is full).", code="write")
        super().write(tabs, active)
        self.written.append([t.name for t in tabs])


def test_the_session_writer_coalesces_and_never_blocks_the_caller(tmp_path):
    from cendat_gui.store.session import SessionWriter

    store = GatedStore(tmp_path)
    writer = SessionWriter(store)
    writer.submit([_tab("t1", name="first")])
    assert store.entered.wait(10)  # the first write is under way and blocked
    for i in range(50):  # the caller is never held up by it
        writer.submit([_tab("t1", name=f"change {i}")])
    assert not writer.flush(timeout=0)
    store.gate.set()
    assert writer.flush(timeout=10)
    assert store.written == [["first"], ["change 49"]]  # one write for the burst
    assert store.restore().tabs[0].state.name == "change 49"
    assert writer.close(timeout=10)
    with pytest.raises(RuntimeError):
        writer.submit([])


def test_the_session_writer_reports_a_failed_write(tmp_path):
    from cendat_gui.store.session import SessionWriter

    store = GatedStore(tmp_path, fail=True)
    store.gate.set()
    errors = []
    writer = SessionWriter(store, on_error=errors.append)
    writer.submit([_tab("t1")])
    assert writer.flush(timeout=10)
    assert writer.last_error is not None and errors and "disk is full" in errors[0].message
    writer.close(timeout=10)


# ---------------------------------------------------------------- losing session.json


def _three_tabs(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    a, b = results(STATES_A), results(STATES_B)
    d_a = store.save_archive("t1", a, name="Delaware", mode="guided", recipe={"r": 1})
    d_b = store.save_archive("t2", b, name="Rhode Island", recipe={"r": 2})
    store.write([_tab("t1", archive=d_a), _tab("t2", archive=d_b), _tab("t3")])
    return store, a, b


def test_a_working_archive_describes_itself(tmp_path, results):
    from cendat.engine import read_app_files

    from cendat_gui.store.querydoc import load_query_file

    store, a, _ = _three_tabs(tmp_path, results)
    files = read_app_files(tmp_path / "session" / "t1" / ARCHIVE)
    assert set(files) == {"query.cendat.json", "recipe.json", "tab.json"}
    assert json.loads(files["tab.json"]) == {"schema": 1, "name": "Delaware", "mode": "guided"}
    document = load_query_file(tmp_path / "session" / "t1" / ARCHIVE / "app" / "query.cendat.json")
    assert document.query == a.query and document.recipe == {"r": 1}


@pytest.mark.parametrize("damage", ["missing", "damaged", "truncated", "old schema"])
def test_a_lost_session_file_deletes_nothing_and_is_rebuilt_from_the_archives(tmp_path, results, damage):
    store, a, b = _three_tabs(tmp_path, results)
    session = tmp_path / "session.json"
    if damage == "missing":
        session.unlink()
    elif damage == "damaged":
        session.write_bytes(b"\x00garbage")
    elif damage == "truncated":
        session.write_bytes(session.read_bytes()[:40])
    else:
        session.write_text(json.dumps({"schema": 0, "tabs": []}), encoding="utf-8")
    # a third archive that cannot be read
    import shutil

    shutil.copytree(tmp_path / "session" / "t2", tmp_path / "session" / "t5")
    (tmp_path / "session" / "t5" / ARCHIVE / "manifest.json").write_bytes(b"{")
    restored = store.restore()
    assert restored.problem
    assert [t.state.id for t in restored.tabs] == ["t1", "t2"]
    assert all(t.recovered for t in restored.tabs)
    t1, t2 = restored.tabs
    assert (t1.state.name, t1.state.mode, t1.state.recipe, t1.state.query) == ("Delaware", "guided", {"r": 1}, a.query)
    assert (t2.state.name, t2.state.mode, t2.state.recipe) == ("Rhode Island", "workbench", {"r": 2})
    assert len(restored.unreadable) == 1 and "t5" in restored.unreadable[0]
    for tab, result in ((t1, a), (t2, b)):
        loaded, problem = store.open_result(tab)
        assert problem is None and loaded.query == result.query
        loaded.close()
    # nothing was deleted
    assert sorted(os.listdir(tmp_path / "session")) == ["t1", "t2", "t5"]  # t3 never had results
    # the app writes the rebuilt session; from then on unlisted folders are a closed tab's
    store.write([t.state for t in restored.tabs])
    assert [t.state.id for t in store.restore().tabs] == ["t1", "t2"]
    assert sorted(os.listdir(tmp_path / "session")) == ["t1", "t2"]


def test_a_first_start_has_no_problem_to_report(tmp_path):
    restored = SessionStore(tmp_path, NO_KEYS).restore()
    assert restored.tabs == () and restored.problem is None and restored.unreadable == ()


def test_an_archive_without_tab_files_is_still_rebuilt(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    a = results(STATES_A)
    (tmp_path / "session" / "t1").mkdir(parents=True)
    a.save(tmp_path / "session" / "t1" / ARCHIVE)  # no app files at all
    tab = store.restore().tabs[0]
    assert tab.recovered and tab.state.name == "Recovered tab" and tab.state.query == a.query


def test_a_crash_between_the_archive_and_the_session_file(tmp_path, results):
    store = SessionStore(tmp_path, NO_KEYS)
    old, new = results(STATES_A), results(STATES_B)
    # a tab's first run: the session lists the tab, running, with no archive yet
    store.write([_tab("t1", running=True)])
    store.save_archive("t1", old, name="Tab t1")
    # the app stops here, before writing the session
    tab = store.restore().tabs[0]
    assert tab.recovered and not tab.interrupted and tab.state.archive == old.query.digest()
    result, problem = store.open_result(tab)
    assert problem is None and result.query == old.query
    result.close()
    # a later run: the session names the old archive, the new one was written
    store.write([_tab("t1", archive=old.query.digest(), query=old.query, running=True)])
    store.save_archive("t1", new, name="Tab t1")
    tab = store.restore().tabs[0]
    assert tab.recovered and tab.state.query == new.query and tab.state.archive == new.query.digest()
    assert tab.state.selection == {"picked": ["t1"]}  # what the session knew is kept


def test_the_key_is_refused_in_a_working_archive_s_files(tmp_path, results):
    guard, _ = key_guard()
    store = SessionStore(tmp_path, guard)
    for kw in ({"name": TEST_KEY}, {"recipe": {"k": TEST_KEY.upper()}}):
        with pytest.raises(StoreError) as info:
            store.save_archive("t1", results(STATES_A), **kw)
        assert info.value.code == "key"
    assert not (tmp_path / "session" / "t1" / ARCHIVE).exists()


def test_a_loaded_result_holds_none_of_its_archives_files_open(tmp_path, results, monkeypatch):
    """However large the archive: left to itself the engine would read these
    rows from the file (its limit is made nothing here), and the folder could
    not be moved on Windows while the result is shown."""
    from cendat.engine import archive as engine_archive
    from cendat.engine import load_result

    store = SessionStore(tmp_path, NO_KEYS)
    good = results(STATES_A)
    store.write([_tab("t1", query=good.query, archive=store.save_archive("t1", good))], active="t1")
    monkeypatch.setattr(engine_archive, "LOAD_BYTES", 0)
    (tab,) = store.restore().tabs
    with load_result(tab.archive_path) as left_to_itself:
        assert [h.open_files for h in left_to_itself.holders] == [1]
    result, problem = store.open_result(tab)
    try:
        assert problem is None and all(h.open_files == 0 for h in result.holders)
        moved = tab.archive_path.with_name("moved")
        os.rename(tab.archive_path, moved)
        for path in (p for p in moved.rglob("*") if p.is_file()):
            path.write_bytes(b"")
        assert result[0].page(0, result[0].n_rows).rows == good[0].page(0, good[0].n_rows).rows
    finally:
        result.close()
