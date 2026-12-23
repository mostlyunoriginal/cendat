"""Decoding a large metadata document a member at a time
(:func:`cendat.engine.jsonpieces.decode_document`): it gives what
``json.loads`` gives, refuses what it refuses, and never hands the
standard library's scanner more than one member of the document's large
container at once. The catalog's parsers give the same records for both."""

import json
import random

import pytest

from cendat.contracts import ProductRef
from cendat.engine import jsonpieces
from cendat.engine.catalog import parse_catalog, parse_groups, parse_levels, parse_variables
from cendat.engine.jsonpieces import decode_document

from .catalog_support import RECORDED, recorded_metadata_paths, recorded_replies


def _same(text: str) -> None:
    expected = json.loads(text)
    got = decode_document(text)
    assert got == expected
    assert json.dumps(got) == json.dumps(expected)  # the order of every mapping too


def _refused_by_both(text: str) -> None:
    with pytest.raises(ValueError):
        json.loads(text)
    with pytest.raises(ValueError):
        decode_document(text)


#: Texts with characters a JSON writer escapes, and some it need not.
WORDS = ("Male", "Female", "\u00c9t\u00e9", "\u4e2d\u6587", 'a"b', "tab\tx", "back\\slash", "\U0001f600")


def _variables_document(rng: random.Random, entries: int) -> dict:
    out = {}
    for n in range(entries):
        word = rng.choice(WORDS)
        entry = {"label": f"Estimate!!Total:!!{word} {n}",
                 "concept": rng.choice([None, "SEX BY AGE", "\u00c2GE"]),
                 "predicateType": rng.choice(["int", "float", "string", "long", "fips-for"]),
                 "group": rng.choice(["N/A", "B01001", "B01001,B01002"]),
                 "limit": rng.randint(0, 10**12),
                 "weight": rng.random() * 1e6}
        if rng.random() < 0.3:
            entry["values"] = {"item": {str(k): f"Label {k}" for k in range(rng.randint(0, 40))},
                               "range": [{"min": "0", "max": str(rng.randint(1, 99)), "description": "x"}]}
        if rng.random() < 0.2:
            entry["attributes"] = "A,B"
            entry["is-weight"] = rng.random() < 0.5
        if rng.random() < 0.1:
            entry["nested"] = [[1, 2, [3, {"deep": [True, False, None]}]], {}, []]
        out[f"V{n:05d}_{rng.randint(0, 999):03d}E"] = entry
    out["for"] = {"label": "Census API FIPS 'for' clause", "predicateType": "fips-for", "predicateOnly": True}
    return {"variables": out}


@pytest.mark.parametrize("path", recorded_metadata_paths())
def test_every_recorded_document_decodes_as_json_loads_decodes_it(path):
    body = recorded_replies()[(path, ())][1]
    _same(json.dumps(body, ensure_ascii=False))
    _same(json.dumps(body, indent=2))  # white space everywhere it may be
    _same(json.dumps(body, separators=(",", ":")))


@pytest.mark.parametrize("seed", range(6))
def test_generated_documents_decode_as_json_loads_decodes_them(seed):
    rng = random.Random(seed)
    doc = _variables_document(rng, 300)
    for text in (json.dumps(doc), json.dumps(doc, ensure_ascii=False), json.dumps(doc, indent=1),
                 " \n\t" + json.dumps(doc, separators=(",", ":")) + "\r\n "):
        _same(text)
    _same(json.dumps({"dataset": [{"c_vintage": 2000 + k, "title": "t"} for k in range(50)], "@context": "x"}))


@pytest.mark.parametrize("text", [
    "{}", "[]", " { } ", "[ ]", "1", "\"text\"", "null", "true", "[1, [2, [3, [4]]]]", '{"a": {"b": {"c": {}}}}',
    '{"a": 1, "a": 2, "b": 3}', '{"a": {"x": 1, "x": {"y": 2}}}', '[{}, [], {"k": []}]', '{"": ""}',
    '{"\\u00e9\\ud83d\\ude00": "\\n\\t\\"\\\\\\/"}', "[1e5, -0.0, 12345678901234567890, 3.14]",
])
def test_small_and_odd_documents_decode_as_json_loads_decodes_them(text):
    _same(text)


@pytest.mark.parametrize("text", [
    "", " ", "{", "[", "}", "{,}", "[,]", '{"a" 1}', '{"a": 1,}', "[1,]", '{"a": 1 "b": 2}', "[1 2]", "{1: 2}",
    '{"a": 1}}', "[1]]", '{"a": 1} x', "\ufeff{}", '{"a": "\x01"}', '{"variables": {"a": {"label": }}}',
    '{"variables": {"a": {"label": "x"} "b": {}}}', '{"variables": {"a": 1,, "b": 2}}', "[1, 2", '{"a":',
    '{"a": nul}', "NaN x", '{"a": [1, 2}',
])
def test_what_json_loads_refuses_is_refused(text):
    _refused_by_both(text)


def test_constants_and_floats_are_read_through_the_given_functions():
    def finite(text):
        number = float(text)
        if number != number or number in (float("inf"), float("-inf")):
            raise ValueError("not finite")
        return number

    def constant(name):
        raise ValueError(f"not a number: {name}")

    for text in ('{"a": NaN}', '{"a": {"b": Infinity}}', '[1e400]', '{"a": [{"b": -Infinity}]}'):
        for decode in (lambda t: json.loads(t, parse_float=finite, parse_constant=constant),
                       lambda t: decode_document(t, parse_float=finite, parse_constant=constant)):
            with pytest.raises(ValueError):
                decode(text)
    assert decode_document('{"a": 1.5}', parse_float=str) == {"a": "1.5"}
    with pytest.raises(TypeError):
        decode_document(b"{}")


def test_nesting_deeper_than_the_interpreter_goes_raises_as_json_loads_does():
    text = '{"variables": {"a": ' + "[" * 200_000 + "]" * 200_000 + "}}"
    with pytest.raises(RecursionError):
        json.loads(text)
    with pytest.raises(RecursionError):
        decode_document(text)


def test_the_scanner_is_given_one_entry_of_the_large_container_at_a_time(monkeypatch):
    doc = _variables_document(random.Random(7), 2_000)
    text = json.dumps(doc)
    largest = max(len(json.dumps(entry)) for entry in doc["variables"].values())
    pieces = []
    real = jsonpieces._scanner

    def recording(parse_float, parse_constant):
        scan = real(parse_float, parse_constant)

        def once(s, pos):
            value, end = scan(s, pos)
            pieces.append(end - pos)
            return value, end

        return once

    monkeypatch.setattr(jsonpieces, "_scanner", recording)
    assert decode_document(text) == doc
    assert len(pieces) == len(doc["variables"]) and max(pieces) == largest < len(text) // 100


def test_the_catalogs_parsers_give_the_same_records_for_both_decodes():
    product = ProductRef(dataset="acs/acs5", vintage=2023)
    for seed in range(3):
        text = json.dumps(_variables_document(random.Random(seed), 200), ensure_ascii=False)
        assert parse_variables(product, decode_document(text)) == parse_variables(product, json.loads(text))
    parsers = {"variables.json": parse_variables, "groups.json": parse_groups, "geography.json": parse_levels}
    checked = 0
    for path in recorded_metadata_paths():
        text = json.dumps(recorded_replies()[(path, ())][1], ensure_ascii=False)
        if path == "/data.json":
            assert parse_catalog(decode_document(text)) == parse_catalog(json.loads(text))
            checked += 1
            continue
        name = path.rsplit("/", 1)[-1]
        if name in parsers:
            _, vintage, *dataset = path.split("/")[1:-1]
            ref = ProductRef(dataset="/".join(dataset), vintage=int(vintage))
            assert parsers[name](ref, decode_document(text)) == parsers[name](ref, json.loads(text))
            checked += 1
    assert checked >= 13 and RECORDED.is_dir()


def test_the_keys_every_entry_repeats_are_one_text_across_the_document():
    doc = {"variables": {f"V{n}": {"label": "x", "values": {"item": {"1": "a"}}} for n in range(5)},
           "list": [{"label": 1}, [{"label": 2}]]}
    got = decode_document(json.dumps(doc))
    assert got == doc
    labels = [next(iter(entry)) for entry in got["variables"].values()] + [next(iter(got["list"][0])), "label"]
    items = [next(iter(entry["values"]["item"])) for entry in got["variables"].values()]
    assert all(k is labels[0] for k in labels[:-1]) and all(k is items[0] for k in items)
    # A key that repeats inside one entry and in the document keeps its place and its value.
    assert decode_document('{"a": {"x": 1, "b": {"x": 2}}, "b": {"x": 3}}') == {"a": {"x": 1, "b": {"x": 2}}, "b": {"x": 3}}
    assert list(decode_document('{"v": {"e": {"z": 1, "a": 2}}, "w": {"e": {"a": 3, "z": 4}}}')["w"]["e"]) == ["a", "z"]


def test_a_decode_leaves_nothing_for_the_cyclic_collector():
    # The text of a document must be freed when the decode returns, not at
    # the collector's next pass: a 13.7 MB text kept until then is memory
    # the process cannot use.
    import gc

    text = json.dumps(_variables_document(random.Random(3), 50))
    gc.collect()
    gc.disable()
    try:
        for _ in range(3):
            decode_document(text)
            with pytest.raises(ValueError):
                decode_document(text + " x")
        assert gc.collect() == 0
    finally:
        gc.enable()
