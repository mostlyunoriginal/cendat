"""Regression tests: printing never raises for an encoding reason.

On Windows, when output is redirected to a file or a pipe, Python encodes
stdout with the legacy code page (cp1252). The status symbols ``cendat``
prints ("✅", "❌", "⚠️", "ℹ️") and the box characters of a ``tabulate`` table
cannot be encoded there, and the first such line raised ``UnicodeEncodeError``
out of whatever method printed it (0.8.1 too). Characters the stream cannot
encode are now replaced; on a stream that can encode everything, the output
is unchanged.

All tests are offline and never write to the real stdout: each replaces
``sys.stdout`` with an in-memory stream of a given encoding.
"""

import io
import json
import sys

import pytest

from cendat import CenDatHelper, CenDatResponse

from conftest import HELPER_MODULE
from test_hotfix_failure_visibility import (
    FAKE_KEY,
    FakeAPI,
    acs5_helper,
    data_reply,
    is_data_call,
)

RESPONSE_MODULE = sys.modules["cendat.CenDatResponse"]


def stream(encoding):
    return io.TextIOWrapper(io.BytesIO(), encoding=encoding, newline="\n")


def written(text_stream):
    text_stream.flush()
    return text_stream.buffer.getvalue()


def small_response():
    return CenDatResponse(
        [
            {
                "product": "Test (2022/acs/acs1/pums)",
                "vintage": [2022],
                "sumlev": "795",
                "desc": "public use microdata area",
                "names": ["SEX"],
                "attributes": ["N/A"],
                "schema": ["SEX", "state"],
                "data": [["1", "10"], ["2", "10"], ["1", "10"]],
            }
        ]
    )


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
def test_status_line_on_a_legacy_stream_does_not_raise(monkeypatch, encoding):
    out = stream(encoding)
    monkeypatch.setattr(sys, "stdout", out)
    CenDatHelper(years=2023)  # set_years prints "✅ Years set to: [2023]"
    assert written(out) == b"? Years set to: [2023]\n"


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
def test_response_message_on_a_legacy_stream_does_not_raise(monkeypatch, encoding):
    out = stream(encoding)
    monkeypatch.setattr(sys, "stdout", out)
    small_response().tabulate("SEX", weight_div=2)  # "ℹ️ `weight_div` is only valid ..."
    data = written(out)
    assert b"`weight_div` is only valid" in data
    assert data.startswith(b"?")


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
def test_tabulate_table_on_a_legacy_stream_does_not_raise(monkeypatch, encoding):
    out = stream(encoding)
    monkeypatch.setattr(sys, "stdout", out)
    small_response().tabulate("SEX")
    data = written(out).decode(encoding)
    assert "SEX" in data
    assert "66.7" in data  # the table itself was printed


def run_get_data():
    cdh = acs5_helper("050")
    response = cdh.get_data(within=[{"state": "10"}, {"state": "44"}])
    return response


def route(base, params):
    if is_data_call(base, params):
        if params.get("in") == "state:44":
            return 400, "error: unknown variable 'NOPE'"
        return data_reply(params)
    return None


def test_get_data_on_a_legacy_stream_returns_what_it_returns_on_utf8(monkeypatch):
    FakeAPI(monkeypatch, route)
    results = {}
    for encoding in ("utf-8", "cp1252"):
        out = stream(encoding)
        monkeypatch.setattr(sys, "stdout", out)
        response = run_get_data()
        results[encoding] = (
            json.dumps(response._data, sort_keys=True, default=str),
            json.dumps(response.failures, sort_keys=True, default=str),
            response.complete,
            written(out).decode(encoding),
        )
    utf8, legacy = results["utf-8"], results["cp1252"]
    assert legacy[:3] == utf8[:3]
    assert legacy[2] is False  # one request failed, and the report was printed
    assert "? 1 data request failed" in legacy[3]
    assert utf8[3].replace("✅", "?").replace("❌", "?").replace("⚠️", "??") == legacy[3]


def test_utf8_output_is_unchanged(monkeypatch):
    out = stream("utf-8")
    monkeypatch.setattr(sys, "stdout", out)
    CenDatHelper(years=[2023, 2022])
    HELPER_MODULE.print("a", "b", 3, sep="-", end="!\n")
    HELPER_MODULE.print()
    assert written(out) == "✅ Years set to: [2022, 2023]\na-b-3!\n\n".encode("utf-8")


def test_file_sep_end_and_flush_work_on_a_legacy_stream():
    for module in (HELPER_MODULE, RESPONSE_MODULE):
        out = stream("cp1252")
        module.print("✅", "x", sep="|", end="#", file=out, flush=True)
        assert out.buffer.getvalue() == b"?|x#"  # flushed: no explicit flush needed


def test_key_is_redacted_on_the_fallback_path(monkeypatch):
    CenDatHelper(key=FAKE_KEY)  # remembers the key for redaction
    out = stream("cp1252")
    monkeypatch.setattr(sys, "stdout", out)
    HELPER_MODULE.print(f"❌ echo {FAKE_KEY} and https://x/?key={FAKE_KEY}")
    data = written(out)
    assert FAKE_KEY.encode() not in data
    assert data == b"? echo [REDACTED] and https://x/?key=[REDACTED]\n"
