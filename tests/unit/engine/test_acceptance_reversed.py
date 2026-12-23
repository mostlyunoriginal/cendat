"""The acceptance exercise against the reference engine, with the fake
services giving every reply's rows in the reverse of their usual order:
the answer depends on no order of rows within a reply."""

import pytest

from cendat.testing import ReferenceHarness

from . import acceptance as A


#: Scenarios run again with the fake services giving every reply's rows in
#: the reverse of their usual order: the answer depends on no order of rows.
REVERSED = [
    A.exercise_complete_cases,
    A.exercise_group_with_boundaries,
    A.exercise_boundaries,
    A.exercise_cancel_after_first_batch_twice,
    A.exercise_missing_code_recovered,
    A.exercise_app_shaped,
]


@pytest.mark.parametrize("scenario", REVERSED, ids=lambda f: f.__name__.removeprefix("exercise_"))
def test_acceptance_with_rows_in_reverse(scenario, tmp_path):
    harness = ReferenceHarness(row_order="reverse")
    try:
        scenario(harness, tmp_path)
    finally:
        A.close_sessions()
        harness.close()
