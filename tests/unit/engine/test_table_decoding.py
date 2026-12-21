"""A table reply is decoded a row at a time, and the table it gives is backed
by its body.

* The decoder frames a table itself: it finds each row's end in the bytes,
  holds a row to :data:`~cendat.engine.replies.MAX_ROW_BYTES`, refuses any
  nesting or any value but text and null inside a row, and only then gives
  the standard library's parser a batch of rows; separators and the end of
  input are required. The general parser is never handed an enormous or
  deeply nested row.
* :class:`~cendat.contracts.ReplyTable` has two forms that read the same: a
  tuple of rows, and a table backed by the checked body whose rows are
  given again in batches as often as asked.
* The whole-body decoder of the test kit
  (:mod:`cendat.testing.reply_oracle`) is the reference: given the same
  bodies (every recorded reply; seeded, bounded generated tables written
  compactly, a row a line and with other white space; seeded mutations of
  them), both come to the same outcome and, for a table, the same header
  and rows.

``CENDAT_TABLE_SEED`` sets the seed of the generated bodies.
"""

import dataclasses
import json
import os
import pickle
import random
from pathlib import Path

import pytest

from cendat.contracts import Reply, ReplyTable
from cendat.contracts.plan import REPLY_BATCH_ROWS
from cendat.engine import Credential
from cendat.engine import replies as R
from cendat.testing import TEST_KEY
from cendat.testing.reply_oracle import decode_whole, whole_body_kind

SEED = int(os.environ.get("CENDAT_TABLE_SEED", "20261221"))
RECORDED = Path(__file__).parents[1] / "fixtures" / "recorded"
JSON = (("Content-Type", "application/json;charset=utf-8"),)
KEY = Credential(TEST_KEY)


def decode(body, *, status=200, expects="table", credentials=()):
    return R.decode_reply(status=status, headers=JSON, body=body, expects=expects, credentials=credentials)


def kind_of(reply):
    return reply.outcome, None if reply.failure is None else reply.failure.kind


class _Spy:
    """Stands for the ``json`` module inside the decoder: records the length
    of every text its parser is given."""

    def __init__(self):
        self.lengths = []

    def loads(self, text, **kw):
        self.lengths.append(len(text))
        return json.loads(text, **kw)


@pytest.fixture
def spy(monkeypatch):
    s = _Spy()
    monkeypatch.setattr(R, "json", s)
    return s


# --------------------------------------------------------------------------
# The decoder frames a table itself
# --------------------------------------------------------------------------


def test_a_table_reply_is_backed_by_its_body_and_read_in_batches():
    rows = [[f"Place {i}", str(i), "06", f"{i:06d}"] for i in range(1000)]
    body = ("[" + json.dumps(["NAME", "B01001_001E", "state", "tract"]) + "".join(",\n" + json.dumps(r) for r in rows) + "]").encode()
    reply = decode(body)
    table = reply.table
    assert reply.outcome == "table" and table.body_backed and table.body_bytes == len(body) and table.n_rows == 1000
    batches = list(table.batches())
    assert all(0 < len(b) <= REPLY_BATCH_ROWS for b in batches) and all(isinstance(r, tuple) for b in batches for r in b)
    assert [list(r) for b in batches for r in b] == rows
    assert list(table.batches()) == batches  # as often as asked
    assert table.rows == tuple(tuple(r) for r in rows)


def test_a_row_longer_than_its_bound_is_a_malformed_reply_never_handed_to_the_parser(spy):
    long_cell = "x" * (R.MAX_ROW_BYTES + 10)
    for body in (json.dumps([["NAME"], ["a"], [long_cell], ["b"]]).encode(),
                 json.dumps([[long_cell]]).encode(),  # the header too
                 ("[" + json.dumps(["NAME"]) + ",\n" + json.dumps([long_cell]) + "]").encode()):
        spy.lengths.clear()
        reply = decode(body)
        assert kind_of(reply) == ("retryable", "malformed_reply")
        assert max(spy.lengths, default=0) <= R.MAX_ROW_BYTES + 2, "the parser was given a row longer than the bound"
    # Below the bound the same row is a table.
    fits = "y" * (R.MAX_ROW_BYTES - 100)
    assert decode(json.dumps([["NAME"], [fits]]).encode()).table.n_rows == 1


def test_nesting_or_a_value_that_is_not_text_or_null_inside_a_row_is_refused_before_parsing(spy):
    deep = "[" * 100_000 + "]" * 100_000
    for row in (deep, '["a", ["b"]]', '["a", {"b": "c"}]', '["a", 1]', '["a", true]', '["a", false]', '["a", 1e400]',
                '["a", NaN]', '[["a"]]'):
        body = ('[["NAME","x"],["p","q"],' + row + "]").encode()
        spy.lengths.clear()
        assert kind_of(decode(body)) == ("retryable", "malformed_reply"), row[:20]
        # The rows before it were parsed; the offending row never was.
        assert all(n < 64 for n in spy.lengths), (row[:20], spy.lengths)


@pytest.mark.parametrize("body", [
    b'[["NAME"],["a"],]',          # a trailing comma
    b'[["NAME"],["a"]["b"]]',      # no separator
    b'[["NAME"],["a"],["b"]',      # no end
    b'[["NAME"],["a"]] x',         # text after the end
    b'[["NAME"],["a"]]]',          # a bracket after the end
    b'[["NAME"] ["a"]]',           # no comma after the header
    b'[["NAME"],["a","b"]]',       # a long row
    b'[["NAME","x"],["a"]]',       # a short row
    b'[["NAME"],[]]',              # an empty row
    b'[[]]',                       # no header
    b'[]',                         # nothing
    b'[["NAME",null],["a","b"]]',  # a null column name
    b'[["NAME"],["a\x01b"]]',      # a control character in text
    b'[["NAME"],["a\\qb"]]',       # an escape JSON does not have
    b'[["NAME"],["\xff"]]',        # bytes that are not UTF-8
    b'[["NAME"],["a"\n\x0c]]',     # white space JSON does not have
])
def test_separators_the_end_of_input_and_the_cells_are_required(body):
    assert kind_of(decode(body)) == ("retryable", "malformed_reply")
    assert kind_of(decode_whole(status=200, headers=JSON, body=body)) == ("retryable", "malformed_reply")


def test_any_legal_white_space_between_tokens_reads_the_same():
    plain = decode(b'[["NAME","state"],["a",null],["b","02"]]').table
    for body in (b' \r\n\t[ [ "NAME" , "state" ] ,\r\n [ "a" , null ]\t,[\n"b"\n,\n"02"\n]\n] \n',
                 b'[["NAME","state"],\n["a",null],\n["b","02"]]', b'\n[\n\n["NAME","state"]\n,\n["a",null],["b","02"]]\r\n'):
        table = decode(body).table
        assert table == plain and table.rows == (("a", None), ("b", "02"))


def test_the_refused_key_and_a_held_key_in_any_row_are_found_as_before():
    rows = [[f"r{i}", "1"] for i in range(2000)]
    rows[1500][0] = f"x{TEST_KEY}y"
    body = json.dumps([["NAME", "B"]] + rows).encode()
    assert kind_of(decode(body, credentials=[KEY])) == ("final", "credential_echo")
    escaped = json.dumps([["NAME"], ["".join(f"\\u{ord(c):04x}" for c in TEST_KEY)]]).replace("\\\\", "\\").encode()
    assert kind_of(decode(escaped, credentials=[KEY])) == ("final", "credential_echo")  # found as parsed text
    assert kind_of(decode(json.dumps([[TEST_KEY]]).encode(), credentials=[KEY])) == ("final", "credential_echo")
    refusal = R.decode_reply(status=200, headers=[("X-DataWebAPI-KeyError", "1")], body=body, credentials=[KEY])
    assert refusal.outcome == "key_refused"
    assert decode(body).outcome == "table"  # no key held: nothing to find


def test_a_bytearray_body_is_kept_as_a_read_only_view_never_copied():
    raw = bytearray(json.dumps([["NAME"], ["a"], ["b"]]).encode())
    table = R.decode_reply(status=200, headers=JSON, body=raw).table
    held = table._body
    assert isinstance(held, memoryview) and held.readonly and held.obj is raw
    with pytest.raises(TypeError):
        held[0] = 0
    assert table.rows == (("a",), ("b",))
    # Any other reply keeps nothing of it.
    assert R.decode_reply(status=200, headers=JSON, body=bytearray(b'{"a": 1}'), expects="document").table is None


def test_body_kind_gives_the_table_backed_by_the_body():
    kind, table = R.body_kind(b'[["NAME"],["a"]]')
    assert kind == "table" and isinstance(table, ReplyTable) and table.body_backed and table.rows == (("a",),)
    assert R.body_kind(b"[1, 2]") == ("other", None)  # an array that is not a table is never parsed whole
    assert R.body_kind(b'{"a": [1]}') == ("document", {"a": [1]})


def test_table_batches_refuses_a_body_that_is_not_a_table():
    assert list(R.table_batches(b'[["a"],["b"],["c"]]')) == [(("b",), ("c",))]
    for body in (b'[["a"],["b"]', b'{"a": 1}', b"  "):
        with pytest.raises(ValueError):
            list(R.table_batches(body))


def test_two_tables_backed_by_equal_bodies_are_equal_without_reading_them(monkeypatch):
    body = json.dumps([["NAME"]] + [[str(i)] for i in range(300)]).encode()
    a, b = decode(body).table, decode(bytes(bytearray(body))).table

    def unread(_):
        raise AssertionError("read")

    assert a == b and a._body is not b._body
    monkeypatch.setattr(ReplyTable, "batches", unread)
    assert a == b


def test_the_whole_body_decoder_judges_every_kind_of_body():
    assert whole_body_kind(b"") == (None, None) and whole_body_kind(b" \n") == (None, None)
    assert whole_body_kind(b"\xff") == ("other", None) and whole_body_kind(b"<html>")[0] == "html"
    assert whole_body_kind(b"error: x")[0] == "error_text" and whole_body_kind(b"[1e400]") == ("other", None)
    assert whole_body_kind(b"[NaN]") == ("other", None) and whole_body_kind(b"5") == ("other", 5)
    assert whole_body_kind(b'{"error": "x"}')[0] == "error_object" and whole_body_kind(b'{"a": 1.5}')[0] == "document"
    assert whole_body_kind(b'{"\\ud800": 1}')[0] == "other" and whole_body_kind(b"[" * 300 + b"]" * 300)[0] == "other"
    for body in (b'[["a"],["b","c"]]', b'[["a"],"b"]', b'[["a"],[1]]', b'[[1]]', b"[]", b'[["\\ud800"]]'):
        assert whole_body_kind(body)[0] == "other", body
    assert decode_whole(status=204, body=b"").outcome == "empty"
    assert decode_whole(status=200, body=b'{"a": 1}', expects="document").document == {"a": 1}
    assert decode_whole(status=503, body=b"x").failure.retryable


# --------------------------------------------------------------------------
# The table's two forms
# --------------------------------------------------------------------------


def _both(header, rows):
    body = json.dumps([list(header)] + [list(r) for r in rows]).encode()
    return ReplyTable(header=header, rows=rows), decode(body).table


def test_the_two_forms_read_the_same_compare_equal_and_hash_alike():
    header = ("NAME", "state")
    rows = tuple((f"n{i}", None if i % 3 else "01") for i in range(700))
    plain, backed = _both(header, rows)
    assert not plain.body_backed and backed.body_backed and plain.body_bytes == 0
    assert plain == backed and backed == plain and hash(plain) == hash(backed) and repr(plain) == repr(backed)
    assert plain.n_rows == backed.n_rows == 700 and plain.rows == backed.rows == rows
    assert [len(b) for b in plain.batches()] == [256, 256, 188]
    assert sum(len(b) for b in backed.batches()) == 700
    other = ReplyTable(header=header, rows=rows[:-1] + (("x", None),))
    assert other != backed and backed != other
    assert ReplyTable(header=("a",), rows=()) != ReplyTable(header=("b",), rows=())
    assert (plain == "table") is False


def test_a_reply_holding_either_form_is_immutable():
    plain, backed = _both(("NAME",), (("a",),))
    for table in (plain, backed):
        for name in ("header", "rows", "_rows", "_body", "_n_rows", "_read", "anything"):
            with pytest.raises(dataclasses.FrozenInstanceError):
                setattr(table, name, None)
        with pytest.raises(dataclasses.FrozenInstanceError):
            del table.header
        reply = Reply(outcome="table", status=200, table=table)
        with pytest.raises(dataclasses.FrozenInstanceError):
            reply.table = None
        assert hash(reply) == hash(Reply(outcome="table", status=200, table=plain))
        assert reply.rows_empty is False
    assert Reply(outcome="table", status=200, table=decode(b'[["NAME"]]').table).rows_empty


def test_both_forms_survive_pickling_and_copying():
    import copy

    for table in _both(("NAME", "x"), (("a", None), ("b", "c"))):
        again = pickle.loads(pickle.dumps(table))
        assert again == table and again.body_backed == table.body_backed
        assert copy.deepcopy(table) == table and copy.copy(table) == table


def test_a_table_of_rows_still_checks_its_rows_and_a_body_backed_one_its_parts():
    with pytest.raises(ValueError):
        ReplyTable(header=("a",), rows=(("1", "2"),))
    with pytest.raises(ValueError):
        ReplyTable(header=("a",), rows=((1,),))
    with pytest.raises(ValueError):
        ReplyTable(header=(), rows=())
    with pytest.raises(ValueError):
        ReplyTable.from_body(header=("a",), n_rows=1, body=bytearray(b"x"), read=R.table_batches)
    with pytest.raises(ValueError):
        ReplyTable.from_body(header=("a",), n_rows=-1, body=b"x", read=R.table_batches)
    with pytest.raises(ValueError):
        ReplyTable.from_body(header=("a",), n_rows=0, body=b"x", read=None)
    assert ReplyTable(header=["a"], rows=[["1"]]).rows == (("1",),)


# --------------------------------------------------------------------------
# The whole-body decoder is the reference
# --------------------------------------------------------------------------


def _same(body, *, status=200, credentials=(), expects="table"):
    """Both decoders on one body: the same outcome and, for a table, the
    same header and rows."""
    mine = R.decode_reply(status=status, headers=JSON, body=body, expects=expects, credentials=credentials)
    ref = decode_whole(status=status, headers=JSON, body=body, expects=expects, credentials=credentials)
    assert isinstance(mine, Reply)
    assert kind_of(mine) == kind_of(ref), (body[:200], kind_of(mine), kind_of(ref))
    assert (mine.status, mine.bytes, mine.retry_after) == (ref.status, ref.bytes, ref.retry_after)
    if ref.table is not None:
        assert mine.table.header == ref.table.header and mine.table.n_rows == ref.table.n_rows
        assert mine.table.rows == ref.table.rows and mine.table == ref.table
    if ref.document is not None:
        assert mine.document == ref.document
    return mine


def _recorded():
    out = []
    for path in sorted(RECORDED.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        body = record["body"]
        raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
        out.append((path.name, record["status"], raw))
    return out


def test_every_recorded_reply_decodes_as_the_whole_body_decoder_decodes_it():
    tables = 0
    for name, status, raw in _recorded():
        expects = "table" if raw.lstrip().startswith(b"[") else "document"
        for credentials in ((), (KEY,)):
            reply = _same(raw, status=status, credentials=credentials, expects=expects)
            tables += reply.outcome == "table"
        assert whole_body_kind(raw)[0] == R.body_kind(raw)[0], name
    assert tables >= 2 * 10


_ESCAPES = {'"': '\\"', "\\": "\\\\", "/": "\\/", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_ALPHABET = list('abcXYZ019 ,;:.-_"\\/[]{}\n\r\t\b\f') + ["\x00", "\x1f", "é", "ß", "中", "\u2028", "\U0001f600", "\ufeff"]


def _text(rng, cell):
    """A JSON string for ``cell``, each character written plainly where JSON
    allows it, or as one of its escapes, at random."""
    out = ['"']
    for ch in cell:
        forms = []
        if ch in _ESCAPES:
            forms.append(_ESCAPES[ch])
        if ch not in '"\\' and ord(ch) >= 0x20:
            forms.append(ch)
        if ord(ch) < 0x10000:
            forms.append(f"\\u{ord(ch):04x}")
            forms.append(f"\\u{ord(ch):04X}")
        else:
            v = ord(ch) - 0x10000
            forms.append(f"\\u{0xD800 + (v >> 10):04x}\\u{0xDC00 + (v & 0x3FF):04x}")
        out.append(rng.choice(forms))
    out.append('"')
    return "".join(out)


def _cell(rng):
    roll = rng.random()
    if roll < 0.15:
        return None
    if roll < 0.25:
        return ""
    return "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 12)))


def _ws(rng, style):
    if style == "compact":
        return ""
    if style == "lines":
        return ""
    return "".join(rng.choice(" \t\r\n") for _ in range(rng.randint(0, 3)))


def _write(rng, header, rows, style):
    def value(c):
        return "null" if c is None else _text(rng, c)

    def row(r):
        return "[" + _ws(rng, style) + ("," + "").join(_ws(rng, style) + value(c) + _ws(rng, style) for c in r) + "]"

    sep = ",\n" if style == "lines" else ","
    parts = [row(header)] + [row(r) for r in rows]
    inner = "".join((sep if i else "") + _ws(rng, style) + p + _ws(rng, style) for i, p in enumerate(parts))
    return (_ws(rng, style) + "[" + inner + "]" + _ws(rng, style)).encode("utf-8")


def _tables(rng, n):
    for i in range(n):
        width = rng.choice([1, 1, 2, 3, 6, 50, 120])
        header = [_cell(rng) or f"c{k}" for k in range(width)]
        # Past a batch's rows (256) now and then; never more than a few
        # thousand cells.
        count = min(rng.choice([0, 0, 1, 2, 5, 40, 300]), 4000 // width)
        rows = [[_cell(rng) for _ in range(width)] for _ in range(count)]
        yield header, rows


def test_generated_tables_decode_as_the_whole_body_decoder_decodes_them():
    rng = random.Random(SEED)
    seen = set()
    longest = 0
    for header, rows in _tables(rng, 40):
        longest = max(longest, len(rows))
        for style in ("compact", "lines", "spaced"):
            body = _write(rng, header, rows, style)
            reply = _same(body)
            seen.add(reply.outcome)
            if reply.outcome == "table":
                assert reply.table.rows == tuple(tuple(r) for r in rows)
    assert seen == {"table"} and longest > REPLY_BATCH_ROWS
    # Written by the standard library, both ways of escaping.
    for header, rows in _tables(rng, 20):
        for ascii_only in (True, False):
            _same(json.dumps([header] + rows, ensure_ascii=ascii_only).encode("utf-8"))


def _mutations(rng, body):
    i = rng.randrange(len(body))
    row_start = body.find(b",[", rng.randrange(len(body)))
    at = row_start + 1 if row_start >= 0 else i
    return [
        body[:i] + body[i + 1:],                               # a byte dropped
        body[:i] + b"[" + body[i:],                            # a bracket added
        body[:i] + b"]" + body[i:],
        body[:at] + b'[["nested"],' + body[at + 1:],           # a nested array in a row
        body[:at] + b'[{"a":"b"},' + body[at + 1:],            # an object in a row
        body[:at] + b"[1," + body[at + 1:],                    # a number as a cell
        body[:at] + b"[true," + body[at + 1:],                 # true as a cell
        body[:at] + b'["short"],' + body[at:],                 # a short row
        body[:at] + b'["a","b","c","d","e","f","g"],' + body[at:],  # a long row
        body.rstrip()[:-1] + b",]",                            # a trailing comma
        body + b' {"x": 1}',                                   # text after the end
        body + b"]",
        body[:i] + b"\xff" + body[i:],                         # a byte that is not UTF-8
        body[:i] + b"\\" + body[i:],                           # a stray backslash
    ]


def test_mutations_of_valid_bodies_come_to_the_same_outcome_as_the_whole_body_decoder():
    rng = random.Random(SEED + 1)
    bodies = [raw for _, _, raw in _recorded() if raw.lstrip().startswith(b"[")]
    for header, rows in _tables(rng, 20):
        bodies.append(_write(rng, header, rows, rng.choice(["compact", "lines", "spaced"])))
    made = 0
    for body in bodies:
        for mutated in _mutations(rng, body):
            for credentials in ((), (KEY,)):
                _same(mutated, credentials=credentials)
                made += 1
    assert made > 700
