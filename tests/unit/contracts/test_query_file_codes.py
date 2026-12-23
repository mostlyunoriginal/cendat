"""A query file's refusals are told apart by stable, public codes, and the
text a query file holds is public."""

import json

import pytest

from cendat import contracts
from cendat.contracts import QUERY_FILE_CODES, QueryFileError, load_query, query_text, save_query
from cendat.contracts import errors as E

from .contracts_helpers import query


def _query():
    return query()


def test_the_codes_are_named_constants_listed_and_in_the_closed_list():
    assert QUERY_FILE_CODES == (
        E.FILE_NOT_JSON, E.FILE_NOT_A_QUERY, E.FILE_NEWER_SCHEMA, E.FILE_UNKNOWN_FIELD, E.FILE_MISSING_FIELD,
        E.FILE_MALFORMED, E.QUERY_TOO_LARGE, E.FILE_NOT_FOUND, E.FILE_DAMAGED, E.FILE_EXISTS,
    )
    assert set(QUERY_FILE_CODES) <= E.ISSUE_CODES and len(set(QUERY_FILE_CODES)) == len(QUERY_FILE_CODES)
    for code in QUERY_FILE_CODES:
        assert f"``{code}``" in QueryFileError.__doc__
    assert contracts.QUERY_FILE_CODES is QUERY_FILE_CODES


def _document(**change):
    document = _query().to_json()
    document.update(change)
    return json.dumps(document).encode("utf-8")


@pytest.mark.parametrize("content, code", [
    (b"", E.FILE_NOT_JSON),
    (b"{", E.FILE_NOT_JSON),
    (b"\xff\xfe{}", E.FILE_NOT_JSON),
    (b'{"schema": NaN}', E.FILE_NOT_JSON),
    (b"[" * 100_000 + b"]" * 100_000, E.FILE_NOT_JSON),
    (b"[1, 2]", E.FILE_NOT_A_QUERY),
    (b'"a query"', E.FILE_NOT_A_QUERY),
    (b'{"schema": 1, "tabs": []}', E.FILE_NOT_A_QUERY),
    (b'{"schema": 1, "app": {}}', E.FILE_NOT_A_QUERY),
    (_document(schema=99), E.FILE_NEWER_SCHEMA),
    (_document(extra=1), E.FILE_UNKNOWN_FIELD),
    (json.dumps({k: v for k, v in _query().to_json().items() if k != "scope"}).encode(), E.FILE_MISSING_FIELD),
    (_document(options=[]), E.FILE_MALFORMED),
    (b'{"schema": 1, "schema": 1, "targets": [], "scope": [], "options": {}}', E.FILE_MALFORMED),
])
def test_each_kind_of_refusal_has_its_code(tmp_path, content, code):
    path = tmp_path / "q.json"
    path.write_bytes(content)
    with pytest.raises(QueryFileError) as info:
        load_query(path)
    assert info.value.code == code == info.value.codes[0]


def test_the_codes_of_a_file_that_cannot_be_read_or_written(tmp_path):
    with pytest.raises(QueryFileError) as info:
        load_query(tmp_path / "none.json")
    assert info.value.code == E.FILE_NOT_FOUND
    with pytest.raises(QueryFileError) as info:
        load_query(tmp_path)
    assert info.value.code == E.FILE_DAMAGED
    path = tmp_path / "q.json"
    save_query(_query(), path)
    with pytest.raises(QueryFileError) as info:
        save_query(_query(), path)
    assert info.value.code == E.FILE_EXISTS
    with pytest.raises(QueryFileError) as info:
        save_query(_query(), tmp_path / "no" / "q.json")
    assert info.value.code == E.FILE_NOT_FOUND


def test_query_text_is_exactly_what_save_query_writes(tmp_path):
    q = _query()
    save_query(q, tmp_path / "a.json")
    assert (tmp_path / "a.json").read_bytes() == query_text(q)
    save_query(q, tmp_path / "b.json", app={"note": "x"})
    assert (tmp_path / "b.json").read_bytes() == query_text(q, {"note": "x"})
    assert contracts.query_text is query_text and load_query(tmp_path / "b.json", with_app=True) == (q, {"note": "x"})
