"""``decode_reply`` gives a :class:`~cendat.contracts.Reply` for any status,
headers and body bytes: a reply that cannot be used is a reported problem,
never an exception. Headers are read once, so a one-shot iterator is read
as a list is; anything that is not pairs is a programming error, raised at
once.

Generated bodies are seeded and bounded: ``CENDAT_REPLY_SEED`` sets the
seed and ``CENDAT_REPLY_CASES`` how many bodies are made."""

import hashlib
import json
import os
import random
from pathlib import Path

import pytest

from cendat.contracts import Reply
from cendat.engine import Credential
from cendat.engine import replies as R
from cendat.testing import TEST_KEY

SEED = int(os.environ.get("CENDAT_REPLY_SEED", "20261220"))
CASES = int(os.environ.get("CENDAT_REPLY_CASES", "3000"))
RECORDED = Path(__file__).parents[1] / "fixtures" / "recorded"
STATUSES = (200, 204, 302, 400, 404, 429, 500)
EXPECTS = ("table", "document")
JSON_HEADERS = (("Content-Type", "application/json"),)


def decode(body, *, status=200, expects="table", **kw):
    return R.decode_reply(status=status, headers=kw.pop("headers", JSON_HEADERS), body=body, expects=expects, **kw)


def problem(reply):
    return None if reply.failure is None else reply.failure.kind


# --------------------------------------------------------------------------
# Bytes a server could send that once raised
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [b'{"a": 1e400}', b'{"a": -1e400}', b'{"a": NaN}', b'{"a": Infinity}', b'{"a": -Infinity}', b'[1e999]',
     b'{"a": [' + b"1" * 5000 + b"]}"],
    ids=["1e400", "-1e400", "NaN", "Infinity", "-Infinity", "array-1e999", "5000-digit-integer"],
)
def test_a_number_json_cannot_hold_is_a_malformed_reply(body):
    for expects in EXPECTS:
        reply = decode(body, expects=expects)
        assert isinstance(reply, Reply) and reply.outcome == "retryable" and problem(reply) == "malformed_reply"


@pytest.mark.parametrize("status", [99, 1000, -(10**5000), 10**5000], ids=["low", "high", "huge-negative", "huge-positive"])
def test_out_of_range_status_has_a_bounded_explanation(status):
    reply = decode(b'[["NAME"]]', status=status)
    assert reply.status == status
    assert reply.outcome == "final" and problem(reply) == "unexpected_status"
    assert len(reply.failure.reason) < 100
    assert ("<100" if status < 100 else ">999") in reply.failure.reason


@pytest.mark.parametrize("depth", [150, 199, 205, 1000, 100_000])
def test_a_document_nested_deeper_than_the_decoder_allows_is_a_malformed_reply(depth):
    body = b'{"a": ' + b"[" * depth + b"]" * depth + b"}"
    reply = decode(body, expects="document")
    assert isinstance(reply, Reply)
    if depth < 199:
        assert reply.outcome == "document"
    elif depth > 200:
        assert problem(reply) == "malformed_reply"


def test_a_character_reference_of_any_length_with_a_key_held_never_raises():
    key = [Credential(TEST_KEY)]
    for ref in ("&#" + "0" * 4400 + "65;", "&#" + "9" * 9000 + ";", "&#x" + "0" * 9000 + "41;"):
        body = json.dumps([["NAME"], [ref]]).encode()
        reply = decode(body, credentials=key)
        assert reply.outcome == "table" and reply.table.rows == ((ref,),)


@pytest.mark.parametrize(
    "body",
    [b'[["NAME"],["\\ud800"]]', b'[["NAME"],["a\\udfffb"]]', b'[["\\ud800"],["x"]]', b'[["NAME","st\\udc00"],["x","y"]]'],
    ids=["cell", "cell-low-surrogate", "header", "header-second"],
)
def test_a_table_cell_or_header_that_is_not_unicode_text_is_a_malformed_reply(body):
    reply = decode(body)
    assert reply.outcome == "retryable" and problem(reply) == "malformed_reply"


def test_a_document_holding_a_lone_surrogate_anywhere_is_a_malformed_reply():
    for body in (b'{"a": "\\ud800"}', b'{"\\ud800": 1}', b'{"a": [{"b": "x\\udbff"}]}'):
        assert problem(decode(body, expects="document")) == "malformed_reply"
    assert decode(b'{"a": "\\ud83d\\ude00"}', expects="document").outcome == "document"  # a pair is a character


def test_one_shot_iterator_headers_are_read_as_a_list_is():
    location = ("Location", "https://api.census.gov/data/invalid_key.html")
    as_list = R.decode_reply(status=302, headers=[location], body=b"")
    as_iter = R.decode_reply(status=302, headers=iter([location]), body=b"")
    as_gen = R.decode_reply(status=302, headers=(h for h in [location]), body=b"")
    assert as_list.outcome == as_iter.outcome == as_gen.outcome == "key_refused"
    retry = [("Retry-After", "7")]
    assert R.decode_reply(status=429, headers=iter(retry), body=b"").retry_after == 7.0
    echo = iter([("X-Echo", TEST_KEY)])
    assert problem(R.decode_reply(status=200, headers=echo, body=b'[["NAME"]]', credentials=[Credential(TEST_KEY)])) == "credential_echo"


def test_header_bytes_and_mappings_are_text_pairs():
    assert R.decode_reply(status=302, headers={b"Location": b"https://api.census.gov/data/missing_key.html"}, body=b"").outcome == "key_refused"
    assert R.decode_reply(status=302, headers=[(b"x-datawebapi-keyerror", b"1")], body=b"").outcome == "key_refused"


@pytest.mark.parametrize("headers", [5, object(), "Location: x", b"Location: x", 2.5], ids=["int", "object", "text", "bytes", "float"])
def test_headers_that_are_not_an_iterable_of_pairs_are_a_programming_error_raised_at_once(headers):
    with pytest.raises(TypeError):
        R.decode_reply(status=200, headers=headers, body=b'[["NAME"]]')
    assert "TypeError" in R.decode_reply.__doc__


def test_an_item_that_is_not_a_pair_is_skipped_and_the_rest_read():
    location = ("Location", "https://api.census.gov/data/invalid_key.html")
    for junk in (("only-a-name",), ("a", "b", "c"), "ab", 5, None):
        assert R.decode_reply(status=302, headers=iter([junk, location]), body=b"").outcome == "key_refused", junk


def test_none_headers_are_no_headers():
    assert R.decode_reply(status=200, headers=None, body=b'[["NAME"]]').outcome == "table"


# --------------------------------------------------------------------------
# Generated bodies: mutations of the recorded replies
# --------------------------------------------------------------------------


def _recorded():
    out = []
    for path in sorted(RECORDED.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        body = record["body"]
        raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
        out.append((path.name, record["status"], tuple((record.get("headers") or {}).items()), raw))
    return out


def _mutate(rng, raw):
    choice = rng.randrange(9)
    if choice == 0 and raw:  # truncate
        return raw[: rng.randrange(len(raw))]
    if choice == 1 and len(raw) > 2:  # swap two bytes
        b = bytearray(raw)
        i, j = rng.randrange(len(b)), rng.randrange(len(b))
        b[i], b[j] = b[j], b[i]
        return bytes(b)
    if choice == 2:  # a huge or non-finite number where a value goes
        number = rng.choice([b"1e400", b"-1e999", b"NaN", b"Infinity", b"1" * rng.randint(4000, 6000), b"0." + b"0" * 5000 + b"1"])
        return raw.replace(b'"', number + b',"', 1) if rng.random() < 0.5 else b"[" + number + b"]"
    if choice == 3:  # deep nesting
        depth = rng.choice([50, 199, 201, 300, 5000])
        return b"[" * depth + raw + b"]" * depth
    if choice == 4:  # an invalid or lone escape
        escape = rng.choice([b"\\ud800", b"\\udfff", b"\\uZZZZ", b"\\x41", b"\\", b"\\u12"])
        i = raw.find(b'"', rng.randrange(max(1, len(raw))))
        return raw if i < 0 else raw[: i + 1] + escape + raw[i + 1:]
    if choice == 5:  # an enormous character reference
        ref = b"&#" + b"0" * rng.randint(4300, 5000) + b"65;"
        i = raw.find(b'"')
        return raw if i < 0 else raw[: i + 1] + ref + raw[i + 1:]
    if choice == 6:  # bytes that are not UTF-8
        i = rng.randrange(max(1, len(raw)))
        return raw[:i] + rng.choice([b"\xff", b"\xc3", b"\xed\xa0\x80", b"\x00"]) + raw[i:]
    if choice == 7:  # a byte-order mark or UTF-16
        return rng.choice([b"\xef\xbb\xbf" + raw, raw.decode("utf-8", "replace").encode("utf-16")])
    return bytes(rng.randrange(256) for _ in range(rng.randrange(64)))  # noise


def test_every_generated_body_with_every_status_and_expectation_decodes_to_a_reply():
    rng = random.Random(SEED)
    recorded = _recorded()
    key = [Credential(TEST_KEY)]
    made = 0
    for n in range(CASES):
        _, _, headers, raw = rng.choice(recorded)
        body = _mutate(rng, raw)
        made += 1
        statuses = STATUSES if n % 25 == 0 else (STATUSES[n % len(STATUSES)],)  # every status, in turn
        for status in statuses:
            for expects in EXPECTS:
                reply = R.decode_reply(status=status, headers=iter(headers), body=body, expects=expects,
                                       credentials=key if n % 3 == 0 else ())
                assert isinstance(reply, Reply)
    assert made == CASES


# --------------------------------------------------------------------------
# Every recorded reply decodes as it did
# --------------------------------------------------------------------------

#: The SHA-256 of ``repr(decode_reply(...))`` for each recorded reply, made on
#: the decoder before replies were held to these rules (the replies recorded
#: since, and the product list recorded again with two more products, on the
#: decoder of their day); with and without the test key held.
RECORDED_DIGESTS = {
    "api_data_2020_dec_dhc_e6fde7e928.json": ("79e9c7b8f8ea90f6", "79e9c7b8f8ea90f6"),
    "api_data_2020_dec_dhc_geography_json_dbbc64b057.json": ("5229a7b03b7d372b", "5229a7b03b7d372b"),
    "api_data_2020_dec_dhc_groups_H9_json_ed60b0d5c4.json": ("12f2e08817d48562", "12f2e08817d48562"),
    "api_data_2020_dec_dhc_groups_P1_json_951e89b1a0.json": ("c42b1bbff04f27d6", "c42b1bbff04f27d6"),
    "api_data_2020_dec_dhc_groups_json_b4acf26239.json": ("04b96a7992b200b1", "04b96a7992b200b1"),
    "api_data_2020_dec_dhc_variables_json_5f6a7d3314.json": ("c5500d5e04d98ec1", "c5500d5e04d98ec1"),
    "api_data_2022_acs_acs1_pums_9c9007c5cd.json": ("09729c08aee05941", "09729c08aee05941"),
    "api_data_2022_acs_acs1_pums_geography_json_a23a9d8c3a.json": ("b9e1606e5ec49445", "b9e1606e5ec49445"),
    "api_data_2022_acs_acs1_pums_groups_json_d1681c9b95.json": ("69b49b3abcd0070c", "69b49b3abcd0070c"),
    "api_data_2022_acs_acs1_pums_variables_json_ace61ee266.json": ("d366edaccf29d76a", "d366edaccf29d76a"),
    "api_data_2022_acs_acs5_129fe85cab.json": ("e28c923a82b2671c", "e28c923a82b2671c"),
    "api_data_2022_acs_acs5_geography_json_a4eb4c86e5.json": ("513adc3838a45804", "513adc3838a45804"),
    "api_data_2022_acs_acs5_groups_B01001_json_f5b770f48c.json": ("99bc9399ca533075", "99bc9399ca533075"),
    "api_data_2022_acs_acs5_groups_json_73e2482f8d.json": ("0f67f779f5f1d573", "0f67f779f5f1d573"),
    "api_data_2022_acs_acs5_variables_json_24828c734d.json": ("dbf210a3c32799e6", "dbf210a3c32799e6"),
    "api_data_2023_acs_acs5_08e1bb0f0a.json": ("fbbb39b8434bac42", "fbbb39b8434bac42"),
    "api_data_2023_acs_acs5_181e954013.json": ("833c255cb056f262", "833c255cb056f262"),
    "api_data_2023_acs_acs5_1ec0490074.json": ("6352f4019cb44643", "6352f4019cb44643"),
    "api_data_2023_acs_acs5_238955e7c3.json": ("a893ec857668050c", "a893ec857668050c"),
    "api_data_2023_acs_acs5_27aa67f217.json": ("d66a61cf49a60691", "d66a61cf49a60691"),
    "api_data_2023_acs_acs5_2dcbb39a47.json": ("1089162081a5a30d", "1089162081a5a30d"),
    "api_data_2023_acs_acs5_3b4551e9ae.json": ("5ef36ee72cd0a0af", "5ef36ee72cd0a0af"),
    "api_data_2023_acs_acs5_4cbe57240f.json": ("fe70e77d6654e47a", "fe70e77d6654e47a"),
    "api_data_2023_acs_acs5_5cd53fb667.json": ("e2bea44743b66062", "e2bea44743b66062"),
    "api_data_2023_acs_acs5_631d0f8cb3.json": ("9d3f0c64f3bceaab", "9d3f0c64f3bceaab"),
    "api_data_2023_acs_acs5_67ec03388e.json": ("b33f04490af5bcda", "b33f04490af5bcda"),
    "api_data_2023_acs_acs5_86bda05fa2.json": ("4de1fe0e7b53d300", "4de1fe0e7b53d300"),
    "api_data_2023_acs_acs5_881159deaa.json": ("fddd03a7844ef65d", "fddd03a7844ef65d"),
    "api_data_2023_acs_acs5_a1e0c529a6.json": ("beebbdcd4aaa45ba", "beebbdcd4aaa45ba"),
    "api_data_2023_acs_acs5_ab08a91139.json": ("4e5fa11374ac1659", "4e5fa11374ac1659"),
    "api_data_2023_acs_acs5_b4e83d4286.json": ("829779d207fc0014", "829779d207fc0014"),
    "api_data_2023_acs_acs5_beefea2624.json": ("38e644e49dbf7069", "38e644e49dbf7069"),
    "api_data_2023_acs_acs5_c177df7baf.json": ("cd70cada3e33a9ee", "cd70cada3e33a9ee"),
    "api_data_2023_acs_acs5_ce27b1e428.json": ("6af955140fdac6df", "6af955140fdac6df"),
    "api_data_2023_acs_acs5_ce96b375d0.json": ("1bac64c5122d2d96", "1bac64c5122d2d96"),
    "api_data_2023_acs_acs5_d187c39600.json": ("4e1d2697e49697a3", "4e1d2697e49697a3"),
    "api_data_2023_acs_acs5_d3e74b839b.json": ("7014221c312e1469", "7014221c312e1469"),
    "api_data_2023_acs_acs5_d908d4bb1a.json": ("a217cacd78c00c10", "a217cacd78c00c10"),
    "api_data_2023_acs_acs5_f296639121.json": ("9ada932e7cb09b02", "9ada932e7cb09b02"),
    "api_data_2023_acs_acs5_f3ceda166d.json": ("3ce5d2b3e42b5d7d", "3ce5d2b3e42b5d7d"),
    "api_data_2023_acs_acs5_f953637818.json": ("db648fe49e407944", "db648fe49e407944"),
    "api_data_2023_acs_acs5_fddf6f49c5.json": ("9d620b9953c68ae0", "9d620b9953c68ae0"),
    "api_data_2023_acs_acs5_geography_json_525bb63284.json": ("5c9dfe75657c48a8", "5c9dfe75657c48a8"),
    "api_data_2023_acs_acs5_groups_B01001_json_323e4f53ca.json": ("061c1f78fe8a54e2", "061c1f78fe8a54e2"),
    "api_data_2023_acs_acs5_groups_B19013_json_fff906be19.json": ("e991e637c1c6892f", "e991e637c1c6892f"),
    "api_data_2023_acs_acs5_groups_json_dfbc94fc35.json": ("53afd91121680a8a", "53afd91121680a8a"),
    "api_data_2023_acs_acs5_variables_json_9092479be1.json": ("1b2981db74c964ae", "1b2981db74c964ae"),
    "api_data_2023_cps_basic_mar_ffd4f40d1c.json": ("33b3baad682e7aec", "33b3baad682e7aec"),
    "api_data_2023_cps_basic_mar_geography_json_ec0764d8e4.json": ("87ce9d41b0e45561", "87ce9d41b0e45561"),
    "api_data_2023_cps_basic_mar_groups_json_ba2b530993.json": ("69b49b3abcd0070c", "69b49b3abcd0070c"),
    "api_data_2023_cps_basic_mar_variables_json_5cf22910df.json": ("186c15756e602ee4", "186c15756e602ee4"),
    "api_data_2024_cps_basic_mar_6866c520a8.json": ("ddc4e49adece5b1b", "ddc4e49adece5b1b"),
    "api_data_2024_cps_basic_mar_geography_json_fb4fd35ea4.json": ("db3035def526b143", "db3035def526b143"),
    "api_data_2024_cps_basic_mar_groups_json_773f0eae3d.json": ("69b49b3abcd0070c", "69b49b3abcd0070c"),
    "api_data_2024_cps_basic_mar_variables_json_c3601438b6.json": ("186c15756e602ee4", "186c15756e602ee4"),
    "api_data_json_dada9df17c.json": ("69c1a64d9167fe0b", "69c1a64d9167fe0b"),
    "api_data_missing_key_html_c21d298004.json": ("b17936d538d6844e", "b17936d538d6844e"),
    "tigerweb_arcgis_rest_services_TIGERweb_165f920bb4.json": ("6d2df7da87af6bfc", "6d2df7da87af6bfc"),
    "tigerweb_arcgis_rest_services_TIGERweb_tigerWMS_ACS2023_MapServer_d1a3bc3323.json": ("7908300df8e16e75", "7908300df8e16e75"),
    "tigerweb_arcgis_rest_services_TIGERweb_tigerWMS_Census2020_MapServer_493365ab84.json": ("2adc9cb379e5ccdc", "2adc9cb379e5ccdc"),
    "tigerweb_s_rest_services_TIGERweb_tigerWMS_ACS2023_MapServer_82_query_429916ba32.json": ("28b4fbbe8acb3d33", "28b4fbbe8acb3d33"),
    "tigerweb_s_rest_services_TIGERweb_tigerWMS_ACS2023_MapServer_82_query_8f8378f8c0.json": ("bbe8dabbff562f30", "bbe8dabbff562f30"),
}


def _digest(reply):
    return hashlib.sha256(repr(reply).encode("utf-8")).hexdigest()[:16]


def test_every_recorded_reply_decodes_to_what_it_decoded_to_before():
    key = [Credential(TEST_KEY)]
    got = {}
    for name, status, headers, raw in _recorded():
        expects = "table" if raw.startswith(b"[") else "document"
        got[name] = (_digest(R.decode_reply(status=status, headers=headers, body=raw, expects=expects)),
                     _digest(R.decode_reply(status=status, headers=headers, body=raw, expects=expects, credentials=key)))
    assert len(got) == 62
    assert got == RECORDED_DIGESTS


def test_a_body_that_is_not_bytes_or_a_status_that_is_not_a_number_is_a_programming_error():
    with pytest.raises(TypeError):
        R.decode_reply(status=200, body="[]")
    for status in (None, "200", 200.0, True):
        with pytest.raises(TypeError):
            R.decode_reply(status=status, body=b"[]")
    assert R.decode_reply(error="timeout").failure.kind == "connection_error"  # no status needed


def test_header_values_that_are_not_text_are_read_as_text():
    assert R.decode_reply(status=429, headers=[("Retry-After", 7)], body=b"").retry_after == 7.0


def test_the_key_page_is_recognised_when_the_window_edge_cuts_a_character_in_two():
    head = b"<html><head><title>Missing Key</title></head><body>"
    pad = b"x" * (R._TITLE_WINDOW - len(head) - 1)
    body = head + pad + "é".encode("utf-8") + b" more"  # its two bytes straddle the edge
    assert len(head + pad) == R._TITLE_WINDOW - 1
    assert R.is_invalid_key(200, (), body)
    assert R.decode_reply(status=200, headers=(), body=body).outcome == "key_refused"
