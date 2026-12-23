"""The app tells the engine's refusals of a query file and of a saved
result apart by their codes, never by their wording."""

import json

import pytest
from cendat.contracts import Issue, QueryFileError
from cendat.contracts import errors as E
from cendat.testing import county_case

from cendat_gui.store import querydoc, session
from cendat_gui.store.guard import NO_KEYS
from cendat_gui.store.jsonfile import StoreError

from .test_store_support import make_result


def _query():
    return county_case({"10": ["001"]}).query


@pytest.mark.parametrize("data", [b'{"schema": 1, "targets": ', b"\xff\xfe", b"[1, 2]", b'{"tabs": []}'])
def test_a_file_that_is_not_a_query_says_so(tmp_path, data):
    path = tmp_path / "q.cendat.json"
    path.write_bytes(data)
    with pytest.raises(StoreError) as info:
        querydoc.load_query_file(path)
    assert info.value.message == "q.cendat.json is not a query file." and info.value.code == "damaged"


def test_a_newer_query_file_is_told_by_its_code_not_its_wording(tmp_path, monkeypatch):
    path = tmp_path / "q.cendat.json"
    path.write_text(json.dumps({**_query().to_json(), "schema": 99}), encoding="utf-8")
    with pytest.raises(StoreError) as info:
        querydoc.load_query_file(path)
    assert info.value.code == "newer_schema"

    def refuse(*a, **k):  # the same code, worded otherwise
        raise QueryFileError(Issue(code=E.FILE_NEWER_SCHEMA, message="Schema 99 is not read here."))

    monkeypatch.setattr(querydoc, "load_query", refuse)
    with pytest.raises(StoreError) as info:
        querydoc.load_query_file(path)
    assert info.value.code == "newer_schema"

    def other(*a, **k):  # wording that mentions "newer" does not make it one
        raise QueryFileError(Issue(code=E.FILE_MALFORMED, message="A newer field was expected."))

    monkeypatch.setattr(querydoc, "load_query", other)
    with pytest.raises(StoreError) as info:
        querydoc.load_query_file(path)
    assert info.value.code == "damaged"


def test_writing_over_a_query_file_is_told_by_its_code(tmp_path):
    path = tmp_path / "q.cendat.json"
    querydoc.save_query_file(path, _query(), None, NO_KEYS)
    with pytest.raises(StoreError) as info:
        querydoc.save_query_file(path, _query(), None, NO_KEYS)
    assert info.value.code == "write" and "already exists" in info.value.message


def test_a_working_archive_from_a_newer_version_says_so(tmp_path):
    result, engine = make_result()
    try:
        folder = tmp_path / "archive"
        result.save(folder)
    finally:
        result.close()
        engine.close(timeout=5)
    manifest = folder / "manifest.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["schema"] = 99
    manifest.write_text(json.dumps(document), encoding="utf-8")
    info, problem = session._info(folder)
    assert info is None and "newer version of cendat" in problem
    assert "missing" in session._archive_problem(QueryFileError(Issue(code=E.FILE_NOT_FOUND, message="x")))
    assert "could not be read (y)" in session._archive_problem(QueryFileError(Issue(code=E.FILE_DAMAGED, message="y")))
