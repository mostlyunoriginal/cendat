"""A reply read as its bytes come (:class:`cendat.engine.replies.Receiver`) is the
reply the same bytes are when they are read whole, wherever they were cut: the
same outcome, kind, reason, size and rows, in the same batches; and both are what
a decoder that parses the body in one piece says
(:mod:`cendat.testing.reply_oracle`)."""

import json
import random
import sys
from types import SimpleNamespace

import pytest

from cendat.engine import Credential
from cendat.engine import attempts as A
from cendat.engine import backend as B
from cendat.engine import replies as R
from cendat.engine import store as S
from cendat.engine.budget import Account
from cendat.engine.credential import reply_echoes
from cendat.engine.permit import Permit
from cendat.testing import TEST_KEY
from cendat.testing.reply_oracle import decode_whole

from .traced_memory import measured

KEY = Credential(TEST_KEY)
JSON = (("Content-Type", "application/json"),)
MiB = 1024 * 1024


def facts(reply):
    f = reply.failure
    return (reply.outcome, reply.status, reply.bytes, reply.retry_after, f and (f.kind, f.reason, f.retryable),
            reply.table and reply.table.header)


def whole(body, status=200, headers=JSON, **kw):
    """The reply of a body that is there whole, and its rows by batches."""
    reply = R.decode_reply(status=status, headers=headers, body=body, credentials=(KEY,), **kw)
    return facts(reply), None if reply.table is None else [list(b) for b in reply.table.batches()]


def arriving(body, cuts, status=200, headers=JSON, *, keys=(KEY,), given=None, eager=True, **kw):
    """The same, its bytes given in pieces cut at ``cuts``. ``given``: takes each
    batch that is handed on. ``eager``: every step is made as soon as it can be."""
    r = R.Receiver(status=status, pairs=R._headers(headers), credentials=keys, **kw)
    batches = [] if given is None else given
    at = 0

    def read(final):
        while (made := r.step(final)) is not None:
            if made is not R.HEADER and r.keeps:
                batches.append([tuple(row) for row in made.rows()])

    for cut in [*sorted(cuts), len(body)]:
        r.push(body[at:cut])
        at = cut
        if eager:
            read(False)
    read(True)
    reply = r.finish()
    return facts(reply), batches if reply.outcome == "table" else None


class Sink:
    """What an arrival is given by whoever checks its rows: a store of its own, and
    a verdict that is the rows, by batches."""

    def open(self, header, received=0):
        self.width, self.batches, self.closed = len(header), [], False
        self.store = S.ProvisionalStore(self.width, range(self.width), Account({}))
        return self

    def take(self, rows):
        self.batches.append([tuple(r) for r in rows])
        return self.store.add(rows)

    def arrived(self, reply, intake, over):
        assert intake is self and over is None and reply.table.header
        assert [tuple(r) for b in self.store.batches() for r in b] == [r for b in self.batches for r in b]
        return list(reply.table.header), self, reply

    def close(self):
        self.closed = True


class Still:
    """An attempt whose time does not pass."""

    stretch = None

    def came(self, nbytes, *, hold):
        return None

    def go_on(self):
        pass


def taken(body, cuts, status=200, headers=JSON, *, keys=(KEY,), **kw):
    """The same through what a transport is given (``Arrival``): the reply, the
    batches, and whether it was read at once."""
    sink = Sink()
    sink.closed = None
    lent = SimpleNamespace(permit=PERMIT, cancel=None, attempt=Still(), grant=None)
    call = SimpleNamespace(check=sink, streams=True, limit=None, decoding=lent, room=2 * MiB, page=64 * MiB,
                           context=SimpleNamespace(credentials=keys, max_reply_bytes=64 * MiB))
    a = A.Arrival(call, lent, status, headers, kw)
    at = 0
    for cut in [*sorted(cuts), len(body)]:
        for k in range(at, cut, A.PIECE):
            assert a.take(body[k:min(cut, k + A.PIECE)]) is None
            a.reading()
        at = cut
    reply = a.finish(0.0)
    if a.error is not None:
        raise a.error
    if reply.outcome != "table":
        assert a.judged is None and sink.closed in (None, True)  # nothing of it is kept
        return facts(reply), None, a.at_once
    made = a.handed_over(reply)
    assert made[1] is sink and made[2] is reply
    return facts(reply), sink.batches, a.at_once


PERMIT = Permit()
#: How many bodies were read at once, and how many not though they were short.
WAYS = {True: 0, False: 0}


def agree(body, cuts, status=200, **kw):
    one, came = whole(body, status, **kw), arriving(body, cuts, status, **kw)
    assert came == one, (status, body[:120], len(body), list(cuts)[:5])
    *short, at_once = taken(body, cuts, status, **kw)
    assert tuple(short) == one, (status, body[:120], len(body), list(cuts)[:5])
    WAYS[at_once] += 1
    with pytest.MonkeyPatch.context() as m:
        m.setattr(A, "SHORT", -1)  # not even an empty one
        *long, slowly = taken(body, cuts, status, **kw)
    assert tuple(long) == one and slowly is (not body), (status, body[:120], len(body), list(cuts)[:5])
    return one


SMALL = b' [["A","B"],\n["1",null],["x\\"]","[,"] , ["\\u00e9","\xc3\xa9"]]\n'
ESCAPED = "".join(f"\\u{ord(c):04x}" for c in TEST_KEY)
PERCENT = "".join(f"%{ord(c):02X}" for c in TEST_KEY)
BODIES = [
    b"", b"  \n", b"[]", b"[[]]", b'[["a"]]', b'[["a"]] x', b'[["a"],]', b'[["a"],["b"],]', b'[["a"],["b"]', b'[["a"],["b","c"]]',
    b'[["a"],[1]]', b'[["a"],["b"]][', b'[["a"],{"x":1}]', b'[["a"],[["b"]]]', b'[[null],["b"]]', b'[["a"],["\\ud800"]]',
    b'[["a"],["\x01"]]', b'[["a"],["\xff"]]', b"<html><title>Invalid Key</title>", "\u00a0<html>".encode(),
    b"error: unknown variable 'X'", b"  ERROR", b"erro", b"error\xff", b'{"error": {"code": 1}}', b'{"a": 1}', b'{"a": NaN}', b"{",
    b"123", b'"x"', b"null", "\ufeff[[\"a\"]]".encode(), b"\x00[[", b'{"error": "' + TEST_KEY.encode() + b'"}',
    b"<html>" + TEST_KEY.encode(), f"error {PERCENT}".encode(), f'[["a"],["{TEST_KEY}"]]'.encode(), f'[["a"],["{ESCAPED}"]]'.encode(),
    f'[["a"],["{PERCENT}"]]'.encode(), f'[["{TEST_KEY}"],["b"]]'.encode(), f'[["a"],["b"]] {TEST_KEY}'.encode(),
    f'[["a"],["b","c"],["{TEST_KEY}"]]'.encode(), TEST_KEY.encode("utf-16"), TEST_KEY.encode("utf-16-le"),
    f'[["a"],["b"],[1,"{ESCAPED}"]]'.encode(), f'[["a"],["x{TEST_KEY.upper()}y"]]'.encode(),
]


def test_a_small_table_cut_anywhere_and_in_any_two_places():
    for i in range(len(SMALL) + 1):
        for j in range(i, len(SMALL) + 1):
            assert agree(SMALL, (i, j))[0][0] == "table"
    agree(SMALL, range(1, len(SMALL)))


@pytest.mark.parametrize("status", [200, 204, 302, 400, 404, 414, 429, 500, 520, 418])
def test_every_kind_of_body_cut_into_single_bytes_and_by_chance(status):
    rng = random.Random(status)
    for body in BODIES:
        for cuts in ((), range(1, len(body)), [rng.randrange(len(body) + 1) for _ in range(3)]):
            kw = dict(batched=rng.random() < 0.5, url_bytes=rng.choice([0, 3000]))
            made = agree(body, cuts, status, **kw)[0]
            assert made == facts(decode_whole(status=status, headers=JSON, body=body, credentials=(KEY,), **kw)), body


def _table(rng, n, width):
    cells = ["", "0", "-666666666", "Tract 1, \"A\" [b], {c}", "\u00e9\u4e2d", "a\\b", None, "x" * 90, "\n", "/", "%41&#65;", "\U0001f600"]
    rows = [[f"C{i}" for i in range(width)]] + [[rng.choice(cells) for _ in range(width)] for _ in range(n)]
    sep = rng.choice([(",", ":"), (", ", ": ")])
    text = json.dumps(rows, separators=sep, ensure_ascii=rng.random() < 0.5)
    return (text.replace("]" + sep[0] + "[", "],\n[") if rng.random() < 0.5 else text).encode()


@pytest.mark.parametrize("seed", range(6))
def test_tables_whole_and_damaged_cut_by_chance(seed):
    rng = random.Random(seed)
    for _ in range(120):
        body = bytearray(_table(rng, rng.choice([0, 1, 5, 40, 300, 700]), rng.choice([1, 3, 20])))
        for _ in range(rng.choice([0, 0, 1, 2])):
            at = rng.randrange(len(body)) if rng.random() < 0.7 else len(body) - 1 - rng.randrange(min(len(body), 12))
            what = rng.randrange(4)
            if what == 0:
                del body[at:at + rng.choice([1, 5])]
            elif what == 1:
                body[at:at] = rng.choice([b",", b"[", b"]", b'"', b"\\", b"1", b" " * 70000, b"\xff", TEST_KEY.encode(), ESCAPED.encode()])
            elif what == 2:
                body[at] = rng.randrange(256)
            else:
                del body[at:]
            if not body:
                break
        body = bytes(body)
        status = rng.choice([200, 200, 200, 400])
        made = agree(body, [rng.randrange(len(body) + 1) for _ in range(rng.choice([0, 1, 7, 60]))], status)
        assert made[0] == facts(decode_whole(status=status, headers=JSON, body=body, credentials=(KEY,)))
        if made[1] is not None:
            assert [list(r) for b in made[1] for r in b] == json.loads(body)[1:]


@pytest.mark.parametrize("gap", [0, 1, 2900, 2901, 4095, 4096, 4097, 65535, 65536, 65537, MiB - 14, MiB - 13, MiB - 12, MiB - 1, MiB,
                                 MiB + 1, MiB + 65536])
def test_white_space_of_any_length_changes_nothing_wherever_the_pieces_are_cut(gap):
    ws = b" " * gap
    for body in (ws + b'[["A"],["1"]]', b"[" + ws + b'["A"],["1"]]', b'[["A"]' + ws + b',["1"]]', b'[["A"],' + ws + b'["1"]]',
                 b'[["A"],["1"]' + ws + b"]", b'[["A"],["1"]]' + ws):
        assert agree(body, range(65536, len(body), 65536))[0][0] == "table"
        assert agree(body, range(2901, len(body), 2901))[0][0] == "table"
        agree(body, range(32769, len(body), 32769), 400)
    for body in (b'[["A"],["1"' + ws + b"]]", b'[["A"' + ws + b'],["1"]]', ws + b"<html>", ws + b"error: x", ws, ws + b"x",
                 ws + "\u00a0".encode() + b'[["A"],["1"]]'):
        for size in (2901, 65536):
            agree(body, range(size, len(body), size), 200 if gap % 2 else 400)


@pytest.mark.parametrize("seed", range(4))
def test_whether_a_row_is_too_long_never_depends_on_the_cuts(seed):
    """Tables of short and long rows, damaged or not, with every size of limit: the
    same end, after the same batches, wherever the bytes were cut."""
    rng, seen = random.Random(seed), set()
    for _ in range(60):
        most = rng.choice([60, 300, 5_000, 65_535, 65_536, 90_000])
        rows = [["A", "B"]] + [["x" * rng.choice([0, 3, 40, most // 2]), None] for _ in range(rng.choice([1, 5, 300]))]
        if rng.random() < 0.6:
            rows[rng.randrange(len(rows))][0] = "y" * (most + rng.choice([-20, -9, -8, -7, -6, 0, 1, 3000]))
        body = bytearray(json.dumps(rows).encode())
        if rng.random() < 0.4:
            at = rng.randrange(len(body))
            body[at:at + 1] = rng.choice([b"", b"[", b"]", b'"', b"\\", b"1", b" " * 2 * most])
        body, ends = bytes(body), set()
        for step in (65_536, 48_000, 7_001, max(1, len(body) // rng.randrange(20, 90)), 10**9):
            r = R.Receiver(status=200, pairs=(), most=most)
            batches = []
            for at in range(0, len(body), step):
                r.push(body[at:at + step])
                while (made := r.step()) is not None:
                    batches.append(made is R.HEADER or [tuple(row) for row in made.rows()])
            while (made := r.step(True)) is not None:
                batches.append(made is R.HEADER or [tuple(row) for row in made.rows()])
            ends.add((r.over, r.finish().outcome, repr(batches)))
        assert len(ends) == 1, (seed, most, len(body), [e[:2] for e in ends])
        (over, outcome, _), = ends
        if over:
            assert outcome == "table"  # nothing else was found wrong with it
        elif outcome == "table":
            assert all(len(json.dumps(row)) <= most for row in rows) or len(body) != len(json.dumps(rows))
        seen.add((over, outcome))
    assert seen >= {(True, "table"), (False, "table")}


def _sized(size, kind):
    """A body of exactly ``size`` bytes."""
    head, tail = {"a table": (b'[["a","b"],["1","2"],["', b'","3"],["4","5"]]'), "a table with a key at its end": (
        b'[["a"],["', f'"],["{TEST_KEY}"]]'.encode()), "a table with white space after it": (b'[["a"],["1"]]', b""),
        "a table cut short": (b'[["a"],["', b'"],["1"]'), "error text": (b"error: ", b""), "an object": (b'{"error": "', b'"}')}[kind]
    return head + (b" " if "white" in kind else b"x") * (size - len(head) - len(tail)) + tail


@pytest.mark.parametrize("kind", ["a table", "a table with a key at its end", "a table with white space after it", "a table cut short",
                                  "error text", "an object"])
def test_the_longest_reply_that_is_read_at_once_and_one_byte_more(kind):
    """However many pieces it came in."""
    for size in (A.SHORT - 1, A.SHORT, A.SHORT + 1):
        body = _sized(size, kind)
        assert len(body) == size
        for cuts in ((), (1,), (size // 2,), range(1000, size, 1000)):
            for status in (200, 400):
                made = agree(body, cuts, status)[0]
                assert made == facts(decode_whole(status=status, headers=JSON, body=body, credentials=(KEY,)))
                assert taken(body, cuts, status)[2] is (size <= A.SHORT and "white" not in kind)


@pytest.mark.parametrize("where", ["row", "header"])
@pytest.mark.parametrize("size", [64 * 1024 + 1, 500_000, B.MAX_ROW_BYTES, B.MAX_ROW_BYTES + 1])
def test_a_row_and_a_header_may_be_as_long_as_the_bound_and_no_longer(where, size):
    """With more of the reply still to come after it, so nothing waits for the end."""
    long = b'["' + b"a" * (size - 4) + b'"]'
    body = (b'[["X"],' + long if where == "row" else b"[" + long + b',["X"]') + b',["z"]]' + b" " * (2 * MiB)
    made = agree(body, range(65536, len(body), 65536))
    assert made[0][0] == ("table" if size <= B.MAX_ROW_BYTES else "retryable")
    r = R.Receiver(status=200, pairs=())
    seen = 0
    for at in range(0, len(body), 65536):
        r.push(body[at:at + 65536])
        while r.step() is not None:
            seen += 1
        assert r.held <= B.MAX_ROW_BYTES + 65536 and r.rows.wanted <= B.MAX_ROW_BYTES
        if size <= B.MAX_ROW_BYTES and at >= size + 65536:
            assert r.rows.n_rows >= 1, "it was not read when it was whole"
    assert seen >= 1 or size > B.MAX_ROW_BYTES


@pytest.mark.parametrize("size", [R.SMALL_BODY, R.SMALL_BODY + 1])
@pytest.mark.parametrize("shape", ["a large member", "white space before it"])
def test_a_json_object_longer_than_is_collected_is_malformed_on_http_200_and_on_nothing_else(size, shape):
    """The API's error object is some tens of bytes. One of more than a MiB
    on HTTP 200 is not read: the request is sent again. Every other verdict on
    it stands."""
    body = b'{"error": "' + b"x" * (size - 13) + b'"}' if shape == "a large member" else b" " * (size - 11) + b'{"error":1}'
    assert len(body) == size
    small = size <= R.SMALL_BODY
    for cuts in ((), range(2901, size, 2901), range(65536, size, 65536)):
        assert agree(body, cuts)[0][4][0] == ("error_object" if small else "malformed_reply")
        assert agree(body, cuts)[0][0] == ("final" if small else "retryable")
        assert agree(body, cuts, 400)[0][:1] + (agree(body, cuts, 400)[0][4][0],) == ("final", "unexpected_status")
        assert agree(body, cuts, 500)[0][4][0] == "server_error"
    echo = body[:-3] + b'"' + TEST_KEY.encode() + b'"}' if shape == "a large member" else body + TEST_KEY.encode()
    assert agree(echo, range(65536, len(echo), 65536))[0][4][0] == "credential_echo"


def test_a_document_that_was_asked_for_is_read_whatever_its_length():
    body = b'{"error": "' + b"x" * R.SMALL_BODY + b'"}'
    assert R.decode_reply(status=200, body=body, expects="document").failure.kind == "error_object"
    body = b'{"variables": "' + b"x" * R.SMALL_BODY + b'"}'
    assert R.decode_reply(status=200, body=body, expects="document").outcome == "document"


# -- the key ---------------------------------------------------------------------


FORMS = {
    "plain": TEST_KEY,
    "upper case": TEST_KEY.upper(),
    "JSON escapes": ESCAPED,
    "percent": PERCENT,
    "references": "".join(f"&#x{ord(c):x};" for c in TEST_KEY),
    "percent, twice": "".join(f"%25{ord(c):02X}" for c in TEST_KEY),
}
FILL = ',["' + "z" * 40 + '","1"]'
PLACES = {
    "a cell": ('[["a","b"]' + FILL * 3 + ',["x', 'y","2"]' + FILL * 3 + "]"),
    "a cell of a later batch": ('[["a","b"]' + FILL * 300 + ',["x', 'y","2"]' + FILL * 300 + "]"),
    "the header": ('[["a","x', '"],["1","2"]]'),
    "a row that is no row": ('[["a","b"]' + FILL * 3 + ',["1"],["x', '","2"]]'),
    "after the table": ('[["a","b"]' + FILL * 3 + "] ", ""),
    "an error text": ("error: unknown ", " here"),
    "a page": ("<html>", "</html>"),
    "a document": ('{"error": "', '"}'),
}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("place", PLACES)
def test_an_echoed_key_is_found_wherever_the_pieces_cut_it_and_no_batch_holds_it(form, place):
    before, after = PLACES[place]
    body, at = (before + FORMS[form] + after).encode(), len(before.encode())
    for cut in range(at - 1, at + len(FORMS[form]) + 2, 1 if len(body) < 5000 else 7):
        cut = max(0, cut)
        for cuts in ((cut,), (cut, min(cut + 1, len(body)))):
            handed = []
            made, _ = arriving(body, cuts, given=handed)
            assert made[0] == "final" and made[4][0] == "credential_echo", (cut, made)
            assert not reply_echoes((KEY,), parsed=handed), "a batch that held the key was handed on"


def test_the_raw_half_of_the_search_carries_what_a_key_could_have_begun_with():
    search = R._KeySearch((KEY,))
    text = f"no {TEST_KEY[:20]}".encode()
    assert not search.raw(text) and search._carry == TEST_KEY[:20].encode()
    assert not search.raw(b", ") and search._carry == b""
    assert not search.raw(TEST_KEY[:20].encode()) and search.raw(TEST_KEY[20:].encode())


HOWS = {
    "plain": lambda c: c, "upper": str.upper, "lower": str.lower, "percent": lambda c: f"%{ord(c):02x}", "PERCENT": lambda c: f"%{ord(c):02X}",
    "decimal": lambda c: f"&#{ord(c)};", "open": lambda c: f"&#{ord(c)}", "hex": lambda c: f"&#x{ord(c):x};", "HEX": lambda c: f"&#X{ord(c):X};",
    "zeros": lambda c: f"&#0{ord(c)};", "json": lambda c: f"\\u{ord(c):04x}", "JSON": lambda c: f"\\u{ord(c):04X}",
    "wide": lambda c: chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c,
}
OTHER_KEYS = [TEST_KEY, "a1b2c3d4e5f60718293a4b5c6d7e8f9001122334", "Zz9" * 14]


def _written(rng, key):
    text = key
    for _ in range(rng.choice([0, 1, 1, 2, 3, 4])):
        hows = rng.choice([[rng.choice(list(HOWS))], rng.sample(list(HOWS), 3), list(HOWS)])
        text = "".join(HOWS[rng.choice(hows)](c) for c in text)
        if len(text) > 1500:
            break
    if rng.random() < 0.5:
        at = rng.randrange(len(text))
        text = text[:at] + rng.choice([" ", "\n", "\\", "\U0001d7d8", "\u200b", '"', "\x00"]) + text[at:]
    return text


def _cell(rng, key):
    k = rng.randrange(6)
    if k == 0:
        return None
    if k == 1:
        return rng.choice(["", "12", "Tract 1; A", "%4", "&#4", "a\\", "&amp;", "\u00e9" * 5, "\U0001f600"])
    if k == 2:  # half in one cell and half in the next: no key
        return key[: len(key) // 2] if rng.random() < 0.5 else key[len(key) // 2:]
    return rng.choice(["", "x ", "%", "&#", "=", "\u00e9"]) + _written(rng, key) + rng.choice(["", " y", ";", "&", "0"])


@pytest.mark.parametrize("seed", range(4))
def test_searching_a_batchs_bytes_is_searching_its_cells_when_they_hold_no_backslash(seed):
    """Every form a cell can hold a key in, layer on layer, broken or whole,
    written by every JSON writer. Without a backslash a cell is the bytes between
    its quotes: both searches find the same. With one, a batch's suspects
    are what either search finds, and they decide as the one checker does."""
    rng = random.Random(seed)
    seen = set()
    for _ in range(150):
        key = rng.choice(OTHER_KEYS)
        keys = (Credential(key),)
        width = rng.choice([1, 2, 5])
        rows = [[_cell(rng, key) for _ in range(width)] for _ in range(rng.choice([1, 3]))]
        body = json.dumps(rows, ensure_ascii=rng.random() < 0.3, separators=rng.choice([(",", ":"), (", ", ": "), (",\n", ":")]))[1:-1].encode()
        by_bytes, by_cells = reply_echoes(keys, body=body), reply_echoes(keys, parsed=rows)
        escaped = b"\\" in body
        if not escaped:
            assert by_bytes == by_cells, body[:300]
        search = R._KeySearch(keys)
        batch = B.PYTHON.batch(body, 0, len(body), width, search.forms, True)
        assert batch.rows() == rows and batch.used == len(body)
        assert search.judge(batch.suspects) == (by_bytes or by_cells), body[:300]
        seen.add((escaped, by_bytes, by_cells))
    assert {(False, True, True), (False, False, False), (True, True, True)} <= seen


def test_a_key_that_only_the_cells_show_is_found_when_the_bytes_hold_a_backslash():
    """Three layers in the cell, and the JSON writer's own is the fourth."""
    cell = TEST_KEY
    for _ in range(3):
        cell = "".join(f"%{ord(c):02X}" for c in cell)
    body = ('["' + "".join(f"\\u{ord(c):04x}" for c in cell) + '"]').encode()
    assert json.loads(body) == [cell]
    assert reply_echoes((KEY,), parsed=[cell]) and not reply_echoes((KEY,), body=body)
    search = R._KeySearch((KEY,))
    assert search.judge(B.PYTHON.batch(body, 0, len(body), 1, search.forms, True).suspects)


def test_a_backend_that_does_not_say_where_a_key_could_stand_is_refused():
    class Silent(B.PythonBackend):
        name = "silent"

        def batch(self, *args):
            made = super().batch(*args)
            if isinstance(made, B.Batch):
                made.suspects = None
            return made

    r = R.Receiver(status=200, pairs=(), credentials=(KEY,), backend=Silent())
    r.push(b'[["a"],["b"]]')
    assert r.step(True) is R.HEADER
    with pytest.raises(RuntimeError, match="silent did not say"):
        r.step(True)


def test_a_key_held_since_the_reply_began_is_looked_for_in_what_is_left_of_it():
    late = Credential("b" * 40)
    for body, headers, found in ((b"error: " + b"b" * 40, (), True), (b'{"error": "' + b"b" * 40 + b'"}', (), True),
                                 (b'[["a"],["1"]]', (("X", "b" * 40),), True), (b'[["a"],["1"]]', (), False)):
        r = R.Receiver(status=200, pairs=R._headers(headers), credentials=(KEY,))
        r.push(body)
        while r.step(True) is not None:
            pass
        kind = getattr(r.finish(credentials=(late,)).failure, "kind", None)
        assert (kind == "credential_echo") is found


def test_a_refused_key_comes_before_an_echo_of_it():
    headers = (("X-DataWebAPI-KeyError", "1"), ("Set-Cookie", TEST_KEY))
    assert agree(TEST_KEY.encode(), (5,), 302, headers=headers)[0][0] == "key_refused"


# --------------------------------------------------------------------------
# A body that is here whole, and long
# --------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["in the first row", "in the header"])
def test_a_key_is_refused_however_many_batches_come_after_it(where):
    """More of them than the interpreter has frames for."""
    n = 256 * (sys.getrecursionlimit() + 200)
    rows = b',["1"]' * n
    body = b'[["a"],["' + TEST_KEY.encode() + b'"]' + rows + b"]" if where == "in the first row" else (
        b'[["' + TEST_KEY.encode() + b'"]' + rows + b"]")
    assert len(body) < 2 * MiB
    reply = R.decode_reply(status=200, headers=JSON, body=body, credentials=(KEY,))
    assert reply.failure.kind == "credential_echo" and reply.table is None and TEST_KEY not in repr(reply)
    assert facts(reply) == facts(decode_whole(status=200, headers=JSON, body=body, credentials=(KEY,)))
    eager, late = arriving(body, range(A.PIECE, len(body), A.PIECE)), arriving(body, (), eager=False)
    assert eager == late == (facts(reply), None)
    assert taken(body, range(A.PIECE, len(body), A.PIECE))[:2] == (facts(reply), None)


@pytest.mark.parametrize("kind", [bytes, bytearray])
@pytest.mark.parametrize("what", ["a bad row first", "a bad row in the middle", "a bad row last", "more after the table", "a table", "a page",
                                  "an error text", "no text"])
def test_a_whole_body_is_never_copied(what, kind):
    """Whatever it is found to be: what reading it takes does not grow with it."""
    row, n = b',["0123456789","abc"]', 8 * MiB // 21
    body = {"a bad row first": lambda: b'[["a","b"],[1,2]' + row * n + b"]", "a bad row in the middle": lambda: b'[["a","b"]' + row * (n // 2) + (
        b",[1,2]") + row * (n // 2) + b"]", "a bad row last": lambda: b'[["a","b"]' + row * n + b",[1,2]]", "more after the table": lambda: (
        b'[["a","b"]' + row * n + b"] x"), "a table": lambda: b'[["a","b"]' + row * n + b"]", "a page": lambda: b"<html>" + b"x" * (8 * MiB),
        "an error text": lambda: b"error: " + b"y" * (8 * MiB), "no text": lambda: b"<" + b"\xff" * (8 * MiB)}[what]()
    body = kind(body)
    reply, peak = measured(lambda: R.decode_reply(status=200, headers=JSON, body=body, credentials=(KEY,)))
    assert (reply.outcome == "table") is (what == "a table")
    assert peak < 5 * MiB, peak  # the search looks at a window of 1 MiB at a time
