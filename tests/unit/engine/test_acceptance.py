"""The acceptance exercise, run against the production assembly.

Every scenario is in ``acceptance.py``; this file only runs them. Each runs
on the ``production_harness`` fixture (``create_engine`` over the fake
services), except the scenarios that need what no metadata document states
(boundaries), which run on the ``harness`` fixture, the scripted reference
engine: the ``scenario_harness`` fixture chooses, by the list in
:data:`cendat.testing.world_harness.SCRIPTED`, which says why. The same
tests run against another engine by overriding the fixtures with that
engine's :class:`~cendat.testing.harness.AcceptanceHarness`.
"""

import pytest

from cendat.testing.harness import CASE_NAMES

from . import acceptance as A

SCENARIOS = [
    A.exercise_preview_then_start,
    A.exercise_complete_cases,
    A.exercise_group_with_boundaries,
    A.exercise_refresh_during_a_run,
    A.exercise_products_with_different_levels,
    A.exercise_paging_and_view,
    A.exercise_boundaries,
    # Recovery at every boundary.
    A.exercise_cancel_after_first_lookup,
    A.exercise_cancel_after_first_batch_twice,
    A.exercise_cancel_after_first_chunk,
    A.exercise_cancel_before_confirmation,
    A.exercise_cancel_before_geometry,
    A.exercise_cancel_after_first_geometry_reply,
    # Retries narrowed.
    A.exercise_retry_named_partitions,
    A.exercise_retry_data_then_geometry,
    A.exercise_geometry_retry_asks_only_for_missing,
    # Faults and wrong replies.
    A.exercise_missing_code_confirmed_empty,
    A.exercise_missing_code_recovered,
    A.exercise_confirmation_fails,
    A.exercise_subdivided_half_fails,
    A.exercise_asserted_code_missing_from_wildcard,
    A.exercise_lookup_fails_then_walked_again,
    A.exercise_expected_place_checked_after_an_empty_wildcard_reply,
    A.exercise_contradicted_listing,
    A.exercise_malformed_replies,
    A.exercise_wrong_columns,
    A.exercise_key_refused_mid_run,
    A.exercise_key_echoed,
    A.exercise_key_echoed_from_another_live_run,
    A.exercise_key_set_during_a_run,
    A.exercise_header_only_replies,
    A.exercise_join_fails_then_retry,
    A.exercise_chunks_joined_by_place,
    A.exercise_retry_the_second_of_two_targets,
    A.exercise_chunk_fails_then_retry,
    A.exercise_listing_fails_under_a_broader_clause,
    # A saved result is evidence, not authority.
    A.exercise_saved_intents_are_not_authority,
    A.exercise_saved_state_is_not_authority,
    A.exercise_budget_reached,
    A.exercise_long_lists_of_codes,
    # Concurrency, callbacks, closing.
    A.exercise_two_runs_share_the_limit,
    A.exercise_three_runs_share_a_limit_of_two,
    A.exercise_replies_delivered_in_reverse,
    A.exercise_cancelled_send_keeps_its_place,
    A.exercise_send_past_its_deadline,
    A.exercise_callbacks,
    A.exercise_close_during_run_and_preview,
    A.exercise_slow_catalog,
    # A case shaped like the app.
    A.exercise_app_shaped,
]


def name_of(scenario) -> str:
    return scenario.__name__.removeprefix("exercise_")


@pytest.mark.parametrize("scenario", SCENARIOS, ids=name_of)
def test_acceptance(scenario, scenario_harness, tmp_path):
    harness = scenario_harness(name_of(scenario))
    try:
        scenario(harness, tmp_path)
    finally:
        A.close_sessions()


def test_every_named_case_has_an_expected_answer(harness):
    for name in CASE_NAMES:
        ex = harness.expected(name)
        assert ex.query == harness.query(name) and len(ex.targets) == len(ex.query.targets)

