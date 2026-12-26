"""A query file's refusals are told apart by stable, public codes, and the
text a query file holds is public."""

import json
import threading

import pytest

from cendat import contracts
from cendat.contracts import QUERY_FILE_CODES, QueryFileError, load_query, query_text, save_query
from cendat.contracts import errors as E
from cendat.contracts._json import MAX_DEPTH, load_document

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


def test_a_file_that_cannot_be_opened_now_has_a_code_that_query_files_do_not_use():
    assert E.FILE_UNAVAILABLE == "file.unavailable" and E.FILE_UNAVAILABLE in E.ISSUE_CODES
    assert E.FILE_UNAVAILABLE not in QUERY_FILE_CODES and "``file.unavailable``" in QueryFileError.__doc__


def _document(**change):
    document = _query().to_json()
    document.update(change)
    return json.dumps(document).encode("utf-8")


@pytest.mark.parametrize("content, code", [
    (b"", E.FILE_NOT_JSON),
    (b"{", E.FILE_NOT_JSON),
    (b"\xff\xfe{}", E.FILE_NOT_JSON),
    (b'{"schema": NaN}', E.FILE_NOT_JSON),
    (b"[" * 100_000 + b"]" * 100_000, E.FILE_MALFORMED),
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


# --------------------------------------------------------------------------
# Nesting: refused before parsing, with one code whatever the parser's stack
# --------------------------------------------------------------------------

DEEP = b"[" * 100_000 + b"]" * 100_000


def _code_of(path):
    try:
        load_query(path)
    except QueryFileError as exc:
        return exc.code
    return None


def test_a_deep_file_has_the_same_code_whether_or_not_the_parser_could_cope(tmp_path):
    """Where the JSON parser has stack enough (some builds do; a thread with
    a large stack does on any build), the deep text would parse; the code
    must not depend on that."""
    path = tmp_path / "q.json"
    path.write_bytes(DEEP)
    assert _code_of(path) == E.FILE_MALFORMED
    try:
        old = threading.stack_size(512 * 1024 * 1024)
    except (ValueError, RuntimeError):  # pragma: no cover - a platform that refuses a large stack
        pytest.skip("this platform does not allow a thread with a large stack")
    found = {}
    try:
        worker = threading.Thread(target=lambda: found.setdefault("code", _code_of(path)))
        worker.start()
    finally:
        threading.stack_size(old)
    worker.join()
    assert found == {"code": E.FILE_MALFORMED}


def _levels(n, kinds="["):
    """JSON text whose innermost container is ``n`` levels below the
    top-level one (the depth that ``MAX_DEPTH`` bounds), the containers
    taken in turn from ``kinds``."""
    opening, closing = "", ""
    for i in range(n + 1):
        if kinds[i % len(kinds)] == "[":
            opening, closing = opening + "[", "]" + closing
        else:
            opening, closing = opening + '{"a": ', "}" + closing
    inner = "1" if opening.endswith(": ") else ""
    return opening + inner + closing


@pytest.mark.parametrize("kinds", ["[", "{", "[{", "{["])
def test_nesting_up_to_the_bound_is_read_for_what_it_is_and_one_more_level_is_malformed(tmp_path, kinds):
    path = tmp_path / "q.json"
    path.write_text(_levels(MAX_DEPTH, kinds), encoding="utf-8")
    assert _code_of(path) == E.FILE_NOT_A_QUERY
    path.write_text(_levels(MAX_DEPTH + 1, kinds), encoding="utf-8")
    assert _code_of(path) == E.FILE_MALFORMED


def test_a_deep_file_is_malformed_with_a_message_that_says_so(tmp_path):
    path = tmp_path / "q.json"
    path.write_text('{"schema": 1, "targets": ' + _levels(MAX_DEPTH + 1) + "}", encoding="utf-8")
    with pytest.raises(QueryFileError) as info:
        load_query(path)
    assert info.value.code == E.FILE_MALFORMED
    assert "nested more deeply than a query file can be" in info.value.issues[0].message


def test_a_deep_app_member_is_malformed_too(tmp_path):
    path = tmp_path / "q.json"
    document = _query().to_json()
    text = json.dumps(document)[:-1] + ', "app": ' + _levels(MAX_DEPTH + 1, "{") + "}"
    path.write_text(text, encoding="utf-8")
    assert _code_of(path) == E.FILE_MALFORMED


@pytest.mark.parametrize("text", [
    '{"label": "' + "[" * 100_000 + '"}',
    '{"label": "' + "{" * 100_000 + '"}',
    '{"label": "\\\\"' + ', "x": "' + "[" * 100_000 + '"}',
    '{"label": "\\"' + "[" * 100_000 + '"}',
    '{"label": "\\u005b' + "\\u005b" * 10_000 + '"}',
])
def test_brackets_inside_text_do_not_count_as_nesting(tmp_path, text):
    path = tmp_path / "q.json"
    path.write_text(text, encoding="utf-8")
    assert _code_of(path) == E.FILE_NOT_A_QUERY
    assert isinstance(load_document(text, limit_bytes=10_000_000, what="document"), dict)


def test_an_escaped_backslash_ends_before_the_quote_so_what_follows_counts(tmp_path):
    path = tmp_path / "q.json"
    path.write_text('{"label": "\\\\", "x": ' + _levels(MAX_DEPTH) + "}", encoding="utf-8")
    assert _code_of(path) == E.FILE_MALFORMED


@pytest.mark.parametrize("content", [
    b'{"label": "' + b"[" * 100_000,
    b'"' + b'\\"' * 200_000 + b"\\",
    b"]" * 100_000 + b"[" * 100,
])
def test_text_that_is_not_json_is_still_not_json(tmp_path, content):
    path = tmp_path / "q.json"
    path.write_bytes(content)
    assert _code_of(path) == E.FILE_NOT_JSON


def test_the_shared_loader_refuses_deep_text_as_it_refuses_a_deep_mapping():
    for levels, refused in ((MAX_DEPTH, False), (MAX_DEPTH + 1, True)):
        text = _levels(levels, "{[")
        for given in (text, text.encode("utf-8"), json.loads(text)):
            if refused:
                with pytest.raises(QueryFileError) as info:
                    load_document(given, limit_bytes=10_000_000, what="document")
                assert info.value.code == E.FILE_MALFORMED
            else:
                assert load_document(given, limit_bytes=10_000_000, what="document") == json.loads(text)
    with pytest.raises(QueryFileError) as info:
        load_document("[" * 100_000 + "]" * 100_000, limit_bytes=10_000_000, what="document")
    assert info.value.code == E.FILE_MALFORMED
    assert "nested more deeply than a document can be" in info.value.issues[0].message


def test_a_parser_that_still_runs_out_of_stack_gives_the_same_code(tmp_path, monkeypatch):
    """The depth check comes first; should the parser recurse too far all
    the same, the refusal keeps the code a deep file has."""
    import types

    from cendat.contracts import _json, queryfile

    def recurse(*args, **kwargs):
        raise RecursionError

    path = tmp_path / "q.json"
    path.write_bytes(b"[[1]]")
    monkeypatch.setattr(queryfile, "json", types.SimpleNamespace(loads=recurse))
    assert _code_of(path) == E.FILE_MALFORMED
    monkeypatch.setattr(_json, "json", types.SimpleNamespace(loads=recurse))
    with pytest.raises(QueryFileError) as info:
        load_document("[[1]]", limit_bytes=100, what="document")
    assert info.value.code == E.FILE_MALFORMED


def test_the_bound_holds_among_many_shallow_containers(tmp_path):
    """Many containers side by side are not depth; the deepest chain decides."""
    path = tmp_path / "q.json"
    for levels, code in ((MAX_DEPTH, E.FILE_NOT_A_QUERY), (MAX_DEPTH + 1, E.FILE_MALFORMED)):
        siblings = ", ".join(['[{"a": [1]}, "]]]"]'] * 5_000)
        path.write_text(f'{{"x": [{siblings}], "y": {_levels(levels - 1)}, "z": [{siblings}]}}', encoding="utf-8")
        assert _code_of(path) == code


def _reference_depth(text):
    """The deepest nesting of JSON text, read one character at a time."""
    depth = deepest = 0
    i, in_string = 0, False
    while i < len(text):
        c = text[i]
        if in_string:
            if c == "\\":
                i += 1
            elif c == '"':
                in_string = False
        elif c == '"':
            in_string = True
        elif c in "[{":
            depth += 1
            deepest = max(deepest, depth)
        elif c in "]}":
            depth -= 1
        i += 1
    return deepest


def test_the_depth_check_agrees_with_reading_one_character_at_a_time():
    import random

    from cendat.contracts._json import too_deep

    rng = random.Random(20261222)
    pieces = ["[", "{", "]", "}", ",", "1", '"a"', '"["', '"\\\\"', '"\\"["', '"\\\\\\"{"', '""']
    weights = [6, 5, 4, 4, 1, 1, 1, 1, 1, 1, 1, 1]
    deep = 0
    for _ in range(3_000):
        max_depth = rng.choice([0, 1, 2, 3, 5, 8, 20, 40])
        text = "".join(rng.choices(pieces, weights, k=rng.randrange(1, 150)))
        if rng.random() < 0.2:
            text += '"' + rng.choice(["[[[", "\\\\", "\\", "\\\"{"])  # an unterminated string
        expected = _reference_depth(text) > max_depth + 1
        deep += expected
        assert too_deep(text, max_depth) == expected, (max_depth, text)
    assert 300 < deep < 2_700  # both answers were asked for many times


def test_the_depth_check_and_its_bound_are_public():
    from cendat.contracts import _json

    assert {"MAX_JSON_DEPTH", "nested_too_deep"} <= set(contracts.__all__)
    assert contracts.MAX_JSON_DEPTH == _json.MAX_DEPTH == MAX_DEPTH
    assert contracts.nested_too_deep is _json.too_deep
    assert contracts.nested_too_deep("[" * 100_000) and not contracts.nested_too_deep('["' + "[" * 100_000 + '"]')
