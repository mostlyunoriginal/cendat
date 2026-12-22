import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
from cendat.testing import TEST_KEY, county_case

from cendat_gui.store import jsonfile, querydoc, recents, settings
from cendat_gui.store.guard import NO_KEYS
from cendat_gui.store.jsonfile import StoreError

from .test_store_support import FaultOps, hidden, key_guard

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def _query(states=None):
    return county_case(states or {"10": ["001"]}).query


# ---------------------------------------------------------------- reading


@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        (b'{"schema": 1, "a": ', "not valid JSON"),
        (b"\xff\xfe{}", "not UTF-8"),
        (b"[1, 2]", "not a JSON object"),
        (b'{"schema": 1, "a": NaN}', "not valid JSON"),
        (b'{"schema": 1, "schema": 2}', "given twice"),
        (b"[" * 100_000 + b"]" * 100_000, "nested too deeply"),
    ],
)
def test_damaged_json_is_a_store_error_never_a_parser_exception(data, fragment):
    with pytest.raises(StoreError) as info:
        jsonfile.parse(data, what="settings file")
    assert fragment in info.value.message


def test_size_is_checked_before_parsing(tmp_path):
    path = tmp_path / "settings.json"
    path.write_bytes(b" " * (settings.MAX_BYTES + 1))
    with pytest.raises(StoreError) as info:
        settings.load_settings(path)
    assert info.value.code == "too_large"


def test_a_folder_in_place_of_a_file_is_refused(tmp_path):
    (tmp_path / "settings.json").mkdir()
    with pytest.raises(StoreError):
        settings.load_settings(tmp_path / "settings.json")


def test_schema_newer_and_unknown_are_refused_with_a_message_a_user_can_act_on():
    with pytest.raises(StoreError) as info:
        jsonfile.check_schema({"schema": 7}, current=1, what="session file")
    assert info.value.code == "newer_schema" and "Update the app" in info.value.message
    with pytest.raises(StoreError) as info:
        jsonfile.check_schema({"schema": 0}, current=1, what="session file")
    assert info.value.code == "old_schema" and "Move it away" in info.value.message
    for bad in ({}, {"schema": "1"}, {"schema": True}):
        with pytest.raises(StoreError):
            jsonfile.check_schema(bad, current=1, what="session file")


def test_an_older_schema_is_migrated_when_a_migration_exists():
    document = jsonfile.check_schema({"schema": 1, "a": 1}, current=2, what="x",
                                     migrations={1: lambda d: {**d, "schema": 2, "b": 2}})
    assert document == {"schema": 2, "a": 1, "b": 2}


# ---------------------------------------------------------------- settings


def test_settings_round_trip(tmp_path):
    guard, _ = key_guard()
    path = tmp_path / "settings.json"
    assert settings.load_settings(path) == settings.Settings()
    value = settings.Settings(requests_in_flight=8, retries_per_request=0, appearance="dark", open_at_start="home",
                              library_location=str((tmp_path / "lib").absolute()), large_result_bytes=2_000_000,
                              cleanup_after_days=30, headers="identifiers", attributes=True,
                              map=settings.MapDefaults(classification="natural", classes=7, basemap="off"))
    settings.save_settings(path, value, guard)
    assert settings.load_settings(path) == value
    assert hidden(tmp_path) == []


def _settings_file(tmp_path, document):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "member",
    [
        {"requests_in_flight": 0},
        {"requests_in_flight": 257},
        {"requests_in_flight": "8"},
        {"requests_in_flight": True},
        {"retries_per_request": 11},
        {"appearance": "purple"},
        {"library_location": "relative/path"},
        {"library_location": 5},
        {"large_result_bytes": -1},
        {"attributes": "yes"},
        {"map": {"classes": 50}},
        {"map": []},
    ],
)
def test_settings_a_wrong_type_or_range_takes_its_default_and_is_reported(tmp_path, member):
    path = _settings_file(tmp_path, {"schema": 1, "appearance": "dark", "cleanup_after_days": 9, **member})
    read = settings.read_settings(path)
    name = next(iter(member))
    expected = settings.Settings(appearance="dark" if name != "appearance" else "system",
                                 cleanup_after_days=9)
    assert read.settings == expected
    assert len(read.problems) == 1 and name in read.problems[0] and "default" in read.problems[0]
    assert settings.load_settings(path) == expected


def test_several_bad_members_are_all_reported(tmp_path):
    path = _settings_file(tmp_path, {"schema": 1, "requests_in_flight": -3, "headers": 7, "map": {"basemap": "x"},
                                     "attributes": True})
    read = settings.read_settings(path)
    assert read.settings == settings.Settings(attributes=True)
    assert len(read.problems) == 3


def test_settings_unknown_members_are_ignored_and_missing_ones_default(tmp_path):
    path = _settings_file(tmp_path, {"schema": 1, "appearance": "light", "future_option": {"x": 1}})
    assert settings.load_settings(path) == settings.Settings(appearance="light")


@pytest.mark.parametrize(
    "member",
    [
        {"verify": False},
        {"verify_ssl": False},
        {"check_certificates": False},
        {"tls": {"insecure": True}},
        {"map": {"ca_bundle": "/x"}},
        {"Certificate_Check": "off"},
    ],
)
def test_no_setting_can_turn_off_certificate_checking(tmp_path, member):
    assert not any("verif" in f or "cert" in f for f in settings.Settings.__dataclass_fields__)
    path = _settings_file(tmp_path, {"schema": 1, **member})
    with pytest.raises(StoreError) as info:
        settings.load_settings(path)
    assert "always checks certificates" in info.value.message


def test_settings_unknown_schema_and_truncated(tmp_path):
    path = _settings_file(tmp_path, {"schema": 2})
    with pytest.raises(StoreError) as info:
        settings.load_settings(path)
    assert info.value.code == "newer_schema"
    settings.save_settings(path, settings.Settings(), NO_KEYS)
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])
    with pytest.raises(StoreError):
        settings.load_settings(path)


# ---------------------------------------------------------------- recents


def test_recents_round_trip_newest_first_once_and_at_most_twenty(tmp_path):
    guard, _ = key_guard()
    path = tmp_path / "recents.json"
    assert recents.load_recents(path) == []
    queries = [_query({f"{10 + i:02d}": ["001"]}) for i in range(25)]
    for i, q in enumerate(queries):
        recents.add_recent(path, q, NOW + timedelta(minutes=i), guard, recipe={"step": i})
    recents.add_recent(path, queries[10], NOW + timedelta(hours=5), guard)
    loaded = recents.load_recents(path)
    assert len(loaded) == recents.MAX_ENTRIES
    assert loaded[0].query.digest() == queries[10].digest() and loaded[0].run_at == NOW + timedelta(hours=5)
    assert loaded[1].query.digest() == queries[24].digest() and loaded[1].recipe == {"step": 24}
    assert len({r.query.digest() for r in loaded}) == recents.MAX_ENTRIES
    assert hidden(tmp_path) == []


def test_recents_damaged_files_are_refused(tmp_path):
    path = tmp_path / "recents.json"
    good = {"run_at": "2026-12-22T12:00:00Z", "query": _query().to_json(), "recipe": None}
    cases = [
        {"schema": 1, "entries": [good] * 21},  # a member too many
        {"schema": 1, "entries": [{**good, "run_at": "yesterday"}]},
        {"schema": 1, "entries": [{**good, "query": {"schema": 1}}]},
        {"schema": 1, "entries": [{**good, "recipe": [1]}]},
        {"schema": 1, "entries": {}},
        {"schema": 9, "entries": []},
    ]
    for document in cases:
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(StoreError):
            recents.load_recents(path)
    path.write_text(json.dumps({"schema": 1, "entries": [{**good, "extra": 1}], "extra": 2}), encoding="utf-8")
    assert len(recents.load_recents(path)) == 1


def test_a_damaged_recents_file_does_not_block_a_run(tmp_path):
    path = tmp_path / "recents.json"
    path.write_bytes(b"{")
    recents.add_recent(path, _query(), NOW, NO_KEYS)
    assert len(recents.load_recents(path)) == 1


# ---------------------------------------------------------------- query files


def test_query_file_round_trip_with_recipe(tmp_path):
    guard, _ = key_guard()
    path = tmp_path / "q.cendat.json"
    recipe = {"steps": ["pick", "filter"], "name": "Delaware counties"}
    querydoc.save_query_file(path, _query(), recipe, guard)
    document = querydoc.load_query_file(path)
    assert document.query == _query() and document.recipe == recipe and document.recipe_problem is None
    # the engine's own reader reads it too
    from cendat.contracts import load_query

    assert load_query(path) == _query()


def test_query_file_recipe_limits(tmp_path):
    with pytest.raises(StoreError) as info:
        querydoc.save_query_file(tmp_path / "q.cendat.json", _query(), {"x": "a" * (70 * 1024)}, NO_KEYS)
    assert info.value.code == "too_large"
    assert not (tmp_path / "q.cendat.json").exists()


def test_a_newer_or_damaged_recipe_leaves_the_query_readable(tmp_path):
    path = tmp_path / "q.cendat.json"
    for member, fragment in (({"schema": 5, "recipe": {}}, "newer version"), ({"recipe": {}}, "no schema"),
                             ({"schema": 1, "recipe": [1]}, "recipe")):
        path.write_text(json.dumps({**_query().to_json(), "app": member}), encoding="utf-8")
        document = querydoc.load_query_file(path)
        assert document.query == _query() and document.recipe is None
        assert fragment in document.recipe_problem


def test_a_damaged_query_file_is_a_store_error(tmp_path):
    path = tmp_path / "q.cendat.json"
    with pytest.raises(StoreError) as info:
        querydoc.load_query_file(path)
    assert info.value.code == "missing"
    path.write_bytes(b'{"schema": 1, "targets": ')
    with pytest.raises(StoreError):
        querydoc.load_query_file(path)
    path.write_text(json.dumps({**_query().to_json(), "schema": 99}), encoding="utf-8")
    with pytest.raises(StoreError):
        querydoc.load_query_file(path)


def test_result_app_files_round_trip(tmp_path):
    from .test_store_support import make_result

    guard, _ = key_guard()
    result, engine = make_result()
    try:
        info = querydoc.save_result_folder(result, tmp_path / "saved", result.query, {"r": 1}, guard)
    finally:
        result.close()
        engine.close()
    assert {name for name, _ in info.app_files} == {"query.cendat.json", "recipe.json"}
    assert querydoc.read_result_recipe(tmp_path / "saved") == ({"r": 1}, None)
    # the query file inside opens like any other
    assert querydoc.load_query_file(tmp_path / "saved" / "app" / "query.cendat.json").recipe == {"r": 1}


def test_result_app_files_limits():
    with pytest.raises(StoreError):
        querydoc.result_app_files(_query(), None, NO_KEYS, extra={f"f{i}": b"" for i in range(15)})
    with pytest.raises(StoreError):
        querydoc.result_app_files(_query(), None, NO_KEYS, extra={"big": b"x" * (1024 * 1024)})


# ---------------------------------------------------------------- the key, in every field


def _forms():
    return [
        TEST_KEY,
        TEST_KEY.upper(),
        f"see key={TEST_KEY}&x=1",
        quote(quote("%" + TEST_KEY)),  # percent-encoded twice
        "".join(f"&#{ord(c)};" for c in TEST_KEY),  # HTML character references
        "".join(f"\\u{ord(c):04x}" for c in TEST_KEY),  # JSON escapes, as text
    ]


@pytest.mark.parametrize("form", range(6))
def test_the_key_is_refused_in_every_field_written(tmp_path, form):
    text = _forms()[form]
    guard, _ = key_guard()
    q = _query()
    with pytest.raises(StoreError) as info:
        querydoc.save_query_file(tmp_path / "q.cendat.json", q, {"note": text}, guard)
    assert info.value.code == "key" and TEST_KEY not in info.value.message
    with pytest.raises(StoreError):
        querydoc.result_app_files(q, {"note": text}, guard)
    with pytest.raises(StoreError):
        recents.save_recents(tmp_path / "recents.json", [recents.Recent(q, NOW, {"n": text})], guard)
    with pytest.raises(StoreError):
        settings.save_settings(tmp_path / "settings.json",
                               settings.Settings(library_location=str(tmp_path.absolute() / "x") + "/" + text), guard)
    assert not any(p.name in ("q.cendat.json", "recents.json", "settings.json") for p in tmp_path.iterdir())
    assert hidden(tmp_path) == []


def test_a_key_held_later_is_looked_for_from_then_on(tmp_path):
    from cendat.engine import Credential

    from cendat_gui.store.guard import KeyGuard

    held = []
    guard = KeyGuard(lambda: tuple(held))
    path = tmp_path / "q.cendat.json"
    querydoc.save_query_file(path, _query(), {"note": TEST_KEY}, guard)  # no key held yet
    held.append(Credential(TEST_KEY))
    with pytest.raises(StoreError):
        querydoc.save_query_file(path, _query(), {"note": TEST_KEY}, guard, overwrite=True)


def test_a_full_disk_while_saving_settings_keeps_the_old_file(tmp_path):
    path = tmp_path / "settings.json"
    settings.save_settings(path, settings.Settings(appearance="dark"), NO_KEYS)
    for k in range(1, 6):
        with pytest.raises(StoreError) as info:
            settings.save_settings(path, settings.Settings(appearance="light"), NO_KEYS, ops=FaultOps(fail_at=k))
        assert "disk is full" in info.value.message
        assert settings.load_settings(path).appearance == "dark"
        assert hidden(tmp_path) == []
