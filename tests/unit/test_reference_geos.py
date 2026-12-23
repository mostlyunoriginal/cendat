"""Tests of the live coverage test's parts that need no key and no network.

* The reference lists in ``tests/data`` (``reference_geos.py`` reads them):
  each loads with its row count, its identifiers whole (leading zeros kept)
  and distinct, three known identifiers in it; each case's filters give the
  count the earlier live test compared against; a copy with CRLF line ends
  reads the same.
* The comparison of places, the count of the data requests a run sent, and
  the account of a failed run that leaves out URLs.
* One case run end to end on the recorded real replies: the counties of the
  2020 DHC, checked against the county list exactly as the live test checks
  them.
* The live module (``tests/integration/test_live_coverage.py``): its key
  rules, and in a separate interpreter, that collecting it, and running it
  without a key, opens no ``.env`` file and no socket, skips every case with
  a reason that does not repeat the value, and that the default run
  deselects it without importing what it runs on.

The source distribution ships ``tests/unit`` but neither ``tests/data`` nor
``tests/integration``: the tests that need one of them skip, saying which.
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

import reference_geos as ref

TESTS_DIR = Path(__file__).resolve().parents[1]
ROOT = TESTS_DIR.parent
LIVE_MODULE = TESTS_DIR / "integration" / "test_live_coverage.py"
KEY_NAME = "CENSUS_API_KEY"


def need_list(name: str) -> Path:
    path = ref.list_path(name)
    if not path.is_file():
        pytest.skip(f"tests/data/{path.name} is not in this tree (the source distribution does not ship tests/data)")
    return path


def need_lists(names) -> None:
    for name in names:
        need_list(name)


def need_live_module() -> Path:
    if not LIVE_MODULE.is_file():
        pytest.skip("tests/integration/test_live_coverage.py is not in this tree (the source distribution does not "
                    "ship tests/integration)")
    return LIVE_MODULE


# --------------------------------------------------------------------------
# The reference lists
# --------------------------------------------------------------------------

#: Each list's rows, the width of its identifiers, and three identifiers in
#: it (its first and last rows, and one between).
LIST_FACTS = {
    "counties": (3221, 5, ("01001", "10003", "72153")),
    "county_subs": (36640, 10, ("0100190171", "3102792696", "7803082900")),
    "tracts": (85395, 11, ("01001020100", "28049002200", "72153750602")),
    "block_groups": (242335, 12, ("010010201001", "280659501021", "721537506022")),
    "places": (32188, 7, ("0100100", "3104615", "7878300")),
    "places_by_county": (33618, 10, ("0100103220", "3102502795", "7803078300")),
}

#: What the earlier live test compared each level's rows with: the rows of
#: its list under its filters (the island areas out of the county
#: subdivisions and the places; Colorado's places by county).
OLD_COUNTS = {
    "counties": {"050": 3221},
    "county_subdivisions": {"060": 36568},
    "tracts": {"140": 85395},
    "block_groups": {"150": 242335},
    "places": {"160": 31909},
    "places_by_county_in_colorado": {"159": 511},
    "counties_and_tracts_of_delaware": {"050": 3, "140": 262},
}


def test_every_list_and_case_is_pinned():
    assert set(LIST_FACTS) == set(ref.LISTS)
    assert set(OLD_COUNTS) == {case.name for case in ref.CASES}
    for case in ref.CASES:
        assert sorted(e.sumlev for e in case.expected) == sorted(case.levels)
        assert set(OLD_COUNTS[case.name]) == set(case.levels)


@pytest.mark.parametrize("name", sorted(LIST_FACTS))
def test_a_list_loads_with_its_count_and_known_identifiers(name):
    need_list(name)
    rows, width, known = LIST_FACTS[name]
    ids = ref.identifiers(name)
    assert len(ids) == rows
    assert len(set(ids)) == rows, "an identifier is listed twice"
    wrong = [i for i in ids if len(i) != width or not i.isdigit()]
    assert not wrong, f"{len(wrong)} identifiers are not {width} digits, such as {wrong[:5]}"
    assert ids[0] == known[0] and ids[-1] == known[-1]
    assert set(known) <= set(ids)
    assert ids[0].startswith("0"), "the leading zero of the first state's code was lost"


@pytest.mark.parametrize("case", ref.CASES, ids=[case.name for case in ref.CASES])
def test_a_case_filters_give_the_count_the_earlier_test_compared_with(case):
    need_lists({e.list for e in case.expected})
    counts = {e.sumlev: len(e.identifiers()) for e in case.expected}
    assert counts == OLD_COUNTS[case.name]


def test_the_island_areas_are_in_the_lists_the_cases_filter():
    need_lists(["county_subs", "places"])
    for name in ("county_subs", "places"):
        states = {row["STATEFP"] for row in ref.read_rows(name)}
        assert states & ref.ISLAND_AREAS, f"{name} names no island area: its filter would do nothing"
    assert not {row["STATEFP"] for row in ref.read_rows("counties")} & ref.ISLAND_AREAS


def _crlf_copy(source: Path, target: Path) -> Path:
    """``source`` with every line ending CRLF, whichever ending the checkout
    gave it."""
    data = source.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    assert b"\r\n" in data
    target.write_bytes(data)
    return target


@pytest.mark.parametrize("name", sorted(LIST_FACTS))
def test_a_crlf_copy_of_a_list_reads_the_same(name, tmp_path):
    path = need_list(name)
    copy = _crlf_copy(path, tmp_path / path.name)
    for a, b in itertools.zip_longest(ref.read_rows(name), ref.read_rows(name, copy)):
        assert a == b
    assert ref.identifiers(name, path=copy)[-1] == LIST_FACTS[name][2][-1]


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
@pytest.mark.parametrize("final_newline", [True, False])
def test_a_list_reads_alike_with_either_line_ending(tmp_path, ending, final_newline):
    """Needs no reference list: runs in every tree."""
    lines = ["STATE|STATEFP|PLACEFP|PLACENS|PLACENAME|TYPE|CLASSFP|FUNCSTAT|COUNTIES",
             "AL|01|00100|02582661|Abanda CDP|CENSUS DESIGNATED PLACE|U1|S|Chambers County",
             "RI|44|05140|02378129|Charlestown town|INCORPORATED PLACE|C5|A|Washington County"]
    text = ending.join(lines) + (ending if final_newline else "")
    path = tmp_path / "places.txt"
    path.write_bytes(text.encode("utf-8"))
    assert ref.identifiers("places", path=path) == ["0100100", "4405140"]
    assert ref.identifiers("places", path=path, drop_states={"44"}) == ["0100100"]
    assert ref.identifiers("places", path=path, keep_states={"44"}) == ["4405140"]
    last = list(ref.read_rows("places", path))[-1]
    assert last["COUNTIES"] == "Washington County"


def test_a_list_without_an_identifier_column_is_refused_by_name(tmp_path):
    path = tmp_path / "counties.txt"
    path.write_text("STATEFP,NAME\n01,Alabama\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no column COUNTYFP"):
        ref.identifiers("counties", path=path)


def test_absent_lists_names_what_a_tree_lacks(monkeypatch, tmp_path):
    monkeypatch.setattr(ref, "DATA_DIR", tmp_path)
    assert ref.absent_lists() == tuple(ref.LISTS)
    (tmp_path / "counties.txt").write_text("STATEFP,COUNTYFP\n", encoding="utf-8")
    assert "counties" not in ref.absent_lists()


# --------------------------------------------------------------------------
# Comparing places, counting requests, describing a failure
# --------------------------------------------------------------------------


def test_the_same_places_make_no_difference():
    assert ref.place_difference(["02", "01"], ["01", "02"], "x") is None


def test_a_difference_gives_the_counts_and_the_identifiers():
    expected = [f"{n:05d}" for n in range(1, 101)]
    got = expected[1:] + ["99999", "00050"]  # 00001 missing, 99999 extra, 00050 twice
    message = ref.place_difference(got, expected, "counties, level 050")
    assert message == ("counties, level 050: 101 identifiers returned (100 distinct), 100 expected.\n"
                       "  missing (1): 00001\n"
                       "  not in the reference list (1): 99999\n"
                       "  returned more than once (1): 00050")


def test_a_difference_shows_at_most_ten_identifiers_of_each_kind():
    expected = [f"{n:05d}" for n in range(1, 1001)]
    got = expected[500:] + [f"9{n:04d}" for n in range(30)] + expected[600:625]
    message = ref.place_difference(got, expected, "x")
    lines = message.split("\n")
    assert lines[0] == "x: 555 identifiers returned (530 distinct), 1000 expected."
    assert lines[1] == "  missing (500): " + ", ".join(expected[:10]) + ", ... (490 more)"
    assert lines[2].startswith("  not in the reference list (30): 90000, ") and lines[2].endswith(", ... (20 more)")
    assert lines[3].startswith("  returned more than once (25): 00601, ") and lines[3].endswith(", ... (15 more)")
    assert all(line.count(", ") <= 10 for line in lines)


def _record(kind, attempts, run="r-1", request=True):
    return SimpleNamespace(work=SimpleNamespace(kind=kind, request=SimpleNamespace(to_json=lambda k=kind: {"k": k})
                                                if request else None),
                           attempts=tuple(range(attempts)), run=run)


def test_the_data_requests_sent_are_read_from_the_result_s_record_of_its_work():
    result = SimpleNamespace(run_id="r-1", coverage=SimpleNamespace(work=(
        _record("data", 2),                 # sent, then sent again
        _record("data", 1, run=None),       # a record that names no run
        _record("confirm", 1),              # a confirmation the run added
        _record("data", 0),                 # never sent
        _record("lookup", 1),               # not a data request
        _record("data", 1, run="r-0"),      # an earlier run's
        _record("join", 0, request=False),  # sends nothing
    )))
    sent, sends = ref.sent_data_requests(result)
    assert sent == Counter({json.dumps({"k": "data"}): 2, json.dumps({"k": "confirm"}): 1})
    assert sends == 4


def test_a_failed_run_is_described_without_its_urls():
    url = "https://api.census.gov/data/2020/dec/dhc?get=H9_001N&for=county:*"
    failure = SimpleNamespace(stage="data", kind="http_error", status=503, url=url, params=(("for", "county:*"),),
                              reason=f"GET {url} answered 503")
    exc = RuntimeError(f"GET {url} failed")
    exc.issues = (SimpleNamespace(code="result.incomplete", message=url),)
    exc.result = SimpleNamespace(failures=(failure, failure))
    text = ref.describe_error(exc)
    assert text == ("RuntimeError; issue codes {'result.incomplete': 1}; 2 failures by (stage, kind, status): "
                    "{('data', 'http_error', 503): 2}")
    assert "http" not in text.replace("http_error", "") and "county:" not in text


# --------------------------------------------------------------------------
# One case end to end, on the recorded real replies
# --------------------------------------------------------------------------


@pytest.fixture
def recorded_helper():
    from helper.recorded import Replay

    from cendat import CenDatHelper
    from cendat.testing import TEST_KEY

    replayed = Replay()
    h = CenDatHelper(key=TEST_KEY, engine=replayed.engine(), reporter=None)
    h.set_products("dec/dhc@2020").set_variables([ref.VARIABLE])
    yield replayed, h
    h.close()
    replayed.close()


COUNTIES = next(case for case in ref.CASES if case.name == "counties")


def test_the_counties_case_passes_on_the_recorded_replies(recorded_helper):
    """The recordings hold the DHC's counties without names, identifiers or
    attributes: the case runs with its ``include_`` switches off."""
    pytest.importorskip("polars")
    need_list("counties")
    replayed, h = recorded_helper
    counts = ref.check_run(h, COUNTIES, options={})
    replayed.check()
    assert counts == {"places": {"050": 3221}, "data_requests": 1, "sent": 1, "resends": 0, "frame_rows": 3221}
    # What the result's record says was sent is what the transport saw.
    data_sends = [s for s in replayed.transport.sends() if s.kind == "data"]
    assert len(data_sends) == counts["sent"] + counts["resends"]


def test_the_counties_case_fails_naming_a_county_the_reference_lacks(recorded_helper):
    pytest.importorskip("polars")
    need_list("counties")
    _, h = recorded_helper
    reference = {"050": [i for i in ref.identifiers("counties") if i != "10003"] + ["10999"]}
    with pytest.raises(AssertionError) as info:
        ref.check_run(h, COUNTIES, options={}, reference=reference)
    assert str(info.value) == ("counties, level 050: 3221 identifiers returned (3221 distinct), 3221 expected.\n"
                               "  missing (1): 10999\n"
                               "  not in the reference list (1): 10003")


def test_the_pandas_frame_of_a_case_is_checked_too(recorded_helper):
    pytest.importorskip("pandas")
    need_list("counties")
    _, h = recorded_helper
    case = ref.Case("counties_in_pandas", ("050",), "us", (ref.Expected("050", "counties"),), frame="pandas")
    assert ref.check_run(h, case)["frame_rows"] == 3221


# --------------------------------------------------------------------------
# The live module: its key, and what collecting and skipping it do
# --------------------------------------------------------------------------


@pytest.fixture
def live():
    path = need_live_module()
    spec = importlib.util.spec_from_file_location("live_coverage_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


A_KEY = "0123456789abcdef0123456789abcdef"
PLACEHOLDER = "REPLACE_WITH_YOUR_CENSUS_API_KEY_0123456789abcdef"


def _refuse_dotenv(monkeypatch):
    dotenv = pytest.importorskip("dotenv")

    def refuse(*args, **kwargs):
        raise AssertionError("the .env file was read although the environment holds the name")

    monkeypatch.setattr(dotenv, "dotenv_values", refuse)


def test_the_live_key_comes_from_the_environment_first(live, monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f"{KEY_NAME}={A_KEY}\n", encoding="utf-8")
    _refuse_dotenv(monkeypatch)
    assert live.census_key({KEY_NAME: A_KEY}, env_file) == (A_KEY, None)
    assert live.census_key({KEY_NAME: f"  {A_KEY}\n"}, env_file) == (A_KEY, None)
    # Set to nothing, or to the placeholder: no key, and the file is not read.
    assert live.census_key({KEY_NAME: ""}, env_file) == (None, f"{KEY_NAME} is not set")
    key, reason = live.census_key({KEY_NAME: PLACEHOLDER}, env_file)
    assert key is None and "placeholder" in reason and PLACEHOLDER not in reason and "REPLACE" not in reason


def test_the_live_key_comes_from_the_env_file_only_when_the_environment_lacks_the_name(live, tmp_path):
    pytest.importorskip("dotenv")
    env_file = tmp_path / ".env"
    assert live.census_key({}, env_file) == (None, f"{KEY_NAME} is not set")  # no file
    env_file.write_text(f"{KEY_NAME}={A_KEY}\n", encoding="utf-8")
    assert live.census_key({}, env_file) == (A_KEY, None)
    env_file.write_text(f"{KEY_NAME}={PLACEHOLDER}\n", encoding="utf-8")
    key, reason = live.census_key({}, env_file)
    assert key is None and "placeholder" in reason and PLACEHOLDER not in reason
    env_file.write_text("OTHER=1\n", encoding="utf-8")
    assert live.census_key({}, env_file) == (None, f"{KEY_NAME} is not set")


def test_the_live_key_reads_the_process_environment_by_default(live, monkeypatch, tmp_path):
    _refuse_dotenv(monkeypatch)
    monkeypatch.setenv(KEY_NAME, "")
    assert live.census_key(env_file=tmp_path / ".env") == (None, f"{KEY_NAME} is not set")
    monkeypatch.delenv(KEY_NAME, raising=False)
    assert live.census_key(env_file=tmp_path / "absent" / ".env") == (None, f"{KEY_NAME} is not set")


def test_the_live_module_reads_only_the_env_file_at_the_repository_root(live):
    assert live.ENV_FILE == ROOT / ".env"
    assert [case.name for case in live.ref.CASES] == [case.name for case in ref.CASES]


#: Runs pytest in a fresh interpreter with an audit hook that refuses (and
#: records) opening any file named ``.env`` and any socket connection or
#: name lookup, then prints what happened and which modules were imported.
PROBE = r"""
import json, os, sys
events = []
NETWORK = {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
           "socket.sendto", "socket.sendmsg"}
def hook(event, args):
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        if os.path.basename(os.fsdecode(args[0])) == ".env":
            events.append("open .env")
            raise PermissionError("a .env file was opened")
    elif event in NETWORK:
        events.append(event)
        raise PermissionError("the network was used: " + event)
sys.addaudithook(hook)
import pytest
code = pytest.main(sys.argv[1:])
modules = sorted(m for m in ("dotenv", "requests", "cendat.helper", "cendat.engine", "polars", "pandas")
                 if m in sys.modules)
print("PROBE " + json.dumps({"exit": int(code), "events": events, "modules": modules}))
"""


def _probe(args, key=None):
    """Run pytest on the live module in a fresh interpreter (see
    :data:`PROBE`), from the repository's root; ``key``, when given, is set
    as ``CENSUS_API_KEY`` (never left unset: the root's ``.env`` would then
    be read). Returns the output and the probe's record."""
    import cendat

    env = {name: value for name, value in os.environ.items() if name.upper() != KEY_NAME}
    env[KEY_NAME] = key
    source = str(Path(cendat.__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join([source, *filter(None, [os.environ.get("PYTHONPATH")])])
    done = subprocess.run([sys.executable, "-c", PROBE, "-p", "no:cacheprovider", *args, str(LIVE_MODULE)],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    lines = done.stdout.splitlines()
    probe = [line for line in lines if line.startswith("PROBE ")]
    assert probe, f"the probe printed no record (exit {done.returncode}):\n{done.stdout[-2000:]}{done.stderr[-2000:]}"
    return done.stdout, json.loads(probe[-1][len("PROBE "):])


N_CASES = len(ref.CASES)


def test_collecting_the_live_module_opens_no_env_file_and_no_socket():
    need_live_module()
    out, record = _probe(["--collect-only", "-q", "-m", "integration"], key="")
    assert record == {"exit": 0, "events": [], "modules": []}, out[-2000:]
    collected = [line for line in out.splitlines() if "test_live_coverage.py::" in line]
    assert len(collected) == N_CASES, out[-2000:]
    assert f"{N_CASES} tests collected" in out


def test_the_default_run_deselects_the_live_module_without_importing_what_it_runs_on():
    need_live_module()
    out, record = _probe(["-q"], key="")
    # Exit 5: nothing ran, every case deselected by pytest.ini's marker filter.
    assert record == {"exit": 5, "events": [], "modules": []}, out[-2000:]
    assert f"{N_CASES} deselected" in out


@pytest.mark.parametrize("key, reason", [("", "is not set"), (PLACEHOLDER, "placeholder value")],
                         ids=["empty", "placeholder"])
def test_without_a_key_every_live_case_skips_with_a_reason_that_does_not_repeat_it(key, reason):
    need_live_module()
    out, record = _probe(["-q", "-rs", "-m", "integration"], key=key)
    assert record == {"exit": 0, "events": [], "modules": []}, out[-2000:]
    assert f"{N_CASES} skipped" in out
    skips = [line for line in out.splitlines() if line.startswith("SKIPPED")]
    assert skips and all(reason in line for line in skips), out[-2000:]
    if key:
        assert key not in out and "REPLACE" not in out
