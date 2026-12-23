"""The reporter: what ``get_data`` writes while it runs, on any stream,
and what the library logs."""

import io
import logging
import sys
from pathlib import Path

import pytest

import cendat.helper as helper_module
import cendat.report as report_module
from cendat.contracts import Issue, Notice, PhaseChanged, RunFinished, RunState
from cendat.helper import CenDatHelper
from cendat.report import DEFAULT, ConsoleReporter, Reporter, describe_query, event_line, write_text
from cendat.testing import TEST_KEY
from cendat.testing.harness import Fault

POP = "B01001_001E"
MALE = "B01001_002E"
WITHIN = [{"state": "10"}, {"state": "44"}]
RUN = "r-0123456789abcdef"

COMPLETE = """\
Requesting from acs/acs5@2023, at county (050), 2 variables, within {'state': '10'} or {'state': '44'}.
  Phase: resolving
  Phase: planning
  Planned 2 requests.
  Phase: executing
  Phase: finishing
Finished: complete. 7 rows.
"""

INCOMPLETE = """\
Requesting from acs/acs5@2023, at county (050), 2 variables, within {'state': '10'} or {'state': '44'}.
  Phase: resolving
  Phase: planning
  Planned 2 requests.
  Phase: executing
  Phase: finishing
Finished: incomplete. 3 rows; 1 part of the query without data; 1 request failed.
"""

PLACES = "Do\u00f1a Ana County, New Mexico; Hawai\u02bbi County; \u0110\u1ea1i"


def counties(stream=None, reporter=None):
    return CenDatHelper(2023, TEST_KEY, reporter=reporter or ConsoleReporter(stream)).set_products("acs/acs5").set_geos(
        "050").set_variables([POP, MALE])


def notice(message):
    return Notice(run_id=RUN, seq=2, at=0.0, issue=Issue(code="scope.code_returned_nothing", message=message))


# --------------------------------------------------------------------------
# The text
# --------------------------------------------------------------------------


def test_the_text_of_a_complete_run(owned):
    out = io.StringIO()
    with counties(out) as h:
        h.get_data(within=WITHIN).close()
    assert out.getvalue() == COMPLETE


def test_the_text_of_an_incomplete_run(owned):
    out = io.StringIO()
    with counties(out) as h:
        owned.transport.inject(Fault("data", "fail_final", path={"state": "44"}))
        h.get_data(within=WITHIN, strict="none").close()
    assert out.getvalue() == INCOMPLETE


def test_the_closing_line_is_written_before_get_data_returns_or_raises(owned):
    out = io.StringIO()
    with counties(out) as h:
        owned.transport.inject(Fault("data", "fail_final"))
        with pytest.raises(Exception):
            h.get_data(within=WITHIN)
        assert out.getvalue().splitlines()[-1].startswith("Finished: incomplete.")


def test_verbose_adds_a_line_per_request(owned):
    out = io.StringIO()
    with counties(out) as h:
        h.get_data(within=WITHIN, verbose=True).close()
    lines = out.getvalue().splitlines()
    assert sum(1 for line in lines if " attempt 1: " in line) == 2
    assert [line for line in lines if " attempt " not in line] == COMPLETE.splitlines()


def test_a_failed_run_says_why(owned):
    out = io.StringIO()
    with counties(out) as h:
        with pytest.raises(Exception):
            h.get_data(within={"tract": "000100"})  # refused before the engine starts: nothing written
        assert out.getvalue() == ""
    line = event_line(RunFinished(run_id=RUN, seq=3, at=0.0, state=RunState.FAILED, complete=False,
                                  issues=(Issue(code="selection.unknown_level", message="No such level."),) * 2))
    assert line == "Failed: No such level. (and 1 more)"


def test_the_default_lines_use_no_internal_words(owned):
    out = io.StringIO()
    with counties(out) as h:
        h.get_data(within=WITHIN).close()
        owned.transport.inject(Fault("data", "fail_final", path={"state": "44"}))
        h.get_data(within=WITHIN, strict="none", include_geometry=True).close()
    text = out.getvalue()
    assert "partition" not in text.lower() and " w0" not in text
    assert text.splitlines()[-1] == ("Finished: incomplete. 3 rows; 1 part of the query without data; 1 request failed; "
                                     "3 rows without boundaries.")


def test_the_plans_warnings_and_each_notice_are_written(owned):
    out = io.StringIO()
    with counties(out) as h:
        h.get_data(within={"state": "10"}, include_geometry=True, strict="data").close()
    text = out.getvalue()
    assert "  Warning: " in text and "boundaries" in text.splitlines()[0]
    assert "without boundaries" in text.splitlines()[-1]
    assert event_line(notice("Code 99 returned nothing.")) == "  Notice: Code 99 returned nothing."


def test_reporter_none_is_silent_and_default_writes_to_stdout(owned, capsys):
    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        h.set_products("acs/acs5").set_geos("050").set_variables([POP, MALE]).get_data(within=WITHIN).close()
    assert capsys.readouterr().out == ""
    with CenDatHelper(2023, TEST_KEY) as h:  # reporter=DEFAULT
        h.set_products("acs/acs5").set_geos("050").set_variables([POP, MALE]).get_data(within=WITHIN).close()
    assert capsys.readouterr().out == COMPLETE
    assert repr(DEFAULT) == "DEFAULT"


def test_describe_query_counts_and_lists(owned):
    with counties() as h:
        line = describe_query(h.query(include_names=True))
    assert line == "Requesting from acs/acs5@2023, at county (050), 2 variables, within the nation, with names."


# --------------------------------------------------------------------------
# Streams that cannot hold every character, or are not there
# --------------------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
def test_a_stream_that_cannot_encode_a_place_name_gets_replacements_never_an_error(encoding):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors="strict", newline="\n")
    reporter = ConsoleReporter(stream)
    reporter.event(notice(f"Nothing in {PLACES}."))
    stream.flush()
    text = raw.getvalue().decode(encoding)
    assert text.startswith("  Notice: Nothing in Do") and text.endswith(".\n")
    assert "?" in text  # what the encoding lacks is replaced
    if encoding == "cp1252":
        assert "Do\u00f1a Ana" in text  # what it has is kept


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
def test_a_whole_run_on_a_narrow_stream(owned, encoding):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors="strict", newline="\n")
    with counties(stream) as h:
        h.get_data(within=WITHIN).close()
    stream.flush()
    assert raw.getvalue().decode(encoding) == COMPLETE


def test_sys_stdout_none_is_silence_not_an_error(owned, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    with CenDatHelper(2023, TEST_KEY) as h:
        result = h.set_products("acs/acs5").set_geos("050").set_variables(POP).get_data(within=WITHIN)
    assert result.complete
    result.close()


def test_a_closed_or_failing_stream_is_skipped():
    closed = io.StringIO()
    closed.close()
    assert write_text(closed, "x\n") is False
    assert write_text(None, "x\n") is False

    class Broken:
        encoding = "utf-8"

        def write(self, text):
            raise OSError("the console went away")

    assert write_text(Broken(), "x\n") is False

    class Unknown(io.StringIO):
        encoding = "no-such-encoding"

    odd = Unknown()
    assert write_text(odd, "Do\u00f1a\n") is True and odd.getvalue() == "Do?a\n"
    ConsoleReporter(closed).event(PhaseChanged(run_id=RUN, seq=2, at=0.0, phase="planning"))


# --------------------------------------------------------------------------
# A reporter never breaks a run; the logger
# --------------------------------------------------------------------------


class Raising(Reporter):
    def __init__(self):
        self.calls = 0

    def begin(self, query):
        self.calls += 1
        raise RuntimeError("begin")

    def event(self, event, *, verbose=False):
        self.calls += 1
        raise RuntimeError("event")


def test_a_reporter_that_raises_never_breaks_a_run_and_is_logged_once(owned, caplog):
    reporter = Raising()
    with caplog.at_level(logging.WARNING, logger="cendat"):
        with counties(reporter=reporter) as h:
            result = h.get_data(within=WITHIN)
    assert result.complete and reporter.calls > 2
    result.close()
    complaints = [r for r in caplog.records if "reporter raised" in r.getMessage()]
    assert len(complaints) == 1 and complaints[0].name.startswith("cendat")


def test_the_base_reporter_does_nothing_and_a_non_reporter_is_refused(owned):
    with counties(reporter=Reporter()) as h:
        h.get_data(within=WITHIN).close()
    with pytest.raises(TypeError):
        CenDatHelper(reporter=print)


def test_the_library_logs_to_the_cendat_logger_and_installs_no_handler(owned, caplog):
    with caplog.at_level(logging.INFO, logger="cendat"):
        with counties(reporter=Reporter()) as h:
            h.get_data(within=WITHIN).close()
    assert any(r.name == "cendat.helper" and "started" in r.getMessage() for r in caplog.records)
    for name in ("cendat", "cendat.helper", "cendat.report"):
        assert [type(x) for x in logging.getLogger(name).handlers if type(x).__module__.startswith("cendat")] == []
    assert not any(type(x).__module__.startswith("cendat") for x in logging.getLogger().handlers)
    for module in (helper_module, report_module):
        text = Path(module.__file__).read_text(encoding="utf-8")
        assert "addHandler" not in text and "basicConfig" not in text and "print(" not in text


def test_the_lines_for_groups_empty_parts_estimates_and_a_run_without_a_summary(owned):
    from cendat.contracts import CoverageSummary, PlanReady

    with CenDatHelper(2023, TEST_KEY, reporter=None) as h:
        query = h.set_products("acs/acs5").set_geos("040").set_groups("B01001").query()
    assert describe_query(query) == "Requesting from acs/acs5@2023, at state (040), group B01001, within the nation."
    summary = CoverageSummary(partitions=2, answered=1, empty=1, unresolved=0, split=0, geometry_unresolved=0, rows=3,
                              rows_without_geometry=0, work=2, attempts=2, work_unresolved=0, complete=True,
                              data_complete=True)
    done = RunFinished(run_id=RUN, seq=5, at=0.0, state=RunState.COMPLETED, complete=True, summary=summary)
    assert event_line(done) == "Finished: complete. 3 rows; 1 part of the query with no rows."
    bare = RunFinished(run_id=RUN, seq=5, at=0.0, state=RunState.CANCELLED, complete=False)
    assert event_line(bare) == "Finished: cancelled."
    ready = PlanReady(run_id=RUN, seq=3, at=0.0, intents=1, work=1, requests_exact=1, requests_estimated=3)
    assert event_line(ready) == "  Planned 1 request (up to 3 if the replies call for more)."
