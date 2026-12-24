"""The acceptance exercise with one request out at a time, and with up to eight
whose replies come in the reverse of the order they were asked for: one
expected answer, the one :mod:`test_acceptance` holds the default width to;
and the answers themselves, compared."""

import dataclasses

import pytest

from cendat.contracts import RunSettings
from cendat.testing import Fault, ReferenceHarness, ReversingTransport, WorldHarness
from cendat.testing.harness import CASE_NAMES
from cendat.testing.world_harness import SCRIPTED

from . import acceptance as A
from .test_acceptance import SCENARIOS, name_of
from .test_expansion import COUNTIES, SERIES, wide_query
from .window_kit import answer

#: Its runs have the widths they ask for, whatever width the suite is run at.
OWN_WIDTH = True
ONE = dict(run_settings=RunSettings(max_workers=1))
SEVERAL = dict(run_settings=RunSettings(max_workers=8))
REVERSED = dict(SEVERAL, transport=ReversingTransport)


@pytest.mark.parametrize("mode", [ONE, REVERSED], ids=["one at a time", "eight, in reverse"])
@pytest.mark.parametrize("scenario", SCENARIOS, ids=name_of)
def test_acceptance_at_other_widths(scenario, mode, tmp_path):
    harness = (ReferenceHarness if name_of(scenario) in SCRIPTED else WorldHarness)(**mode)
    try:
        scenario(harness, tmp_path)
    finally:
        A.close_sessions()
        harness.close()


FAULTS = {
    "a batch without a code": ("batches", Fault("data", "withhold", withhold=("003",), times=1)),
    "a batch that fails once": ("batches", Fault("data", "fail", times=1, skip=1)),
    "a tract request that fails for good": ("tracts_two_states", Fault("data", "fail", path={"county": "003"})),
    "a chunk too long": (wide_query(), Fault("data", "too_long", columns=(SERIES[55],), times=1)),
    "chunks without a code": (wide_query([*COUNTIES, "999"]), None),
}


def _answered(harness, query, fault):
    try:
        if fault is not None:
            harness.inject(fault)
        query = harness.query(query) if isinstance(query, str) else query
        with harness.engine.start(query, settings=harness.run_settings).result(timeout=60) as result:
            sends = sorted((s.kind, repr(s.path), repr(s.codes), repr(s.columns)) for s in harness.sends())
            return answer(result), sends, getattr(harness.transport, "most", None)
    finally:
        harness.close()


@pytest.mark.parametrize("case", [*CASE_NAMES, *FAULTS])
def test_one_answer_whatever_the_width_and_the_order_of_the_replies(case):
    """The same work ids, ledger, notices, rows, pieces and order, and the
    same requests."""
    query, fault = FAULTS.get(case, (case, None))
    one, sends, _ = _answered(WorldHarness(**ONE), query, fault)
    for mode in SEVERAL, REVERSED:
        many, sent, most = _answered(WorldHarness(**mode), query, fault and dataclasses.replace(fault))
        assert many == one and sent == sends
    if len([s for s in sends if s[0] == "data"]) > 3 and "chunk" not in case:
        assert most > 1  # there was an order to reverse
