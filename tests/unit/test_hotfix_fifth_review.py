"""Regression tests for fixes from the fifth (last) review of this release (0.9.0).

* A variables listing made under the current group selection is always usable;
  only after the selected groups change does the group-name check decide.
* The note about a ``within`` key that does not restrict a level is not printed
  for a level the clause is refused for.
* An interruption (such as KeyboardInterrupt) at any line of ``get_data`` leaves
  the helper neither locked nor marked as running.
* Setters do not raise for a string subclass that cannot be hashed, or for an
  argument that claims to be iterable but cannot be iterated.

All tests are offline: ``FakeAPI`` serves the recordings under
``tests/unit/fixtures/`` unless a route answers a request itself.
"""

import sys
import threading

import pytest

from cendat import CenDatHelper

from conftest import HELPER_MODULE
from test_hotfix_failure_visibility import ACS5, FAKE_KEY, FakeAPI, acs5_helper
from test_hotfix_second_review import DE, answer_data, data_calls, kinds, set_names

OTHER_SELECTION = "made under a different product or group selection"


def helper(cls=CenDatHelper):
    cdh = cls(key=FAKE_KEY)
    assert cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    return cdh


def notes(out):
    return [line for line in out.splitlines() if "does not restrict" in line]


# --- A. A listing made under the current selection is always usable -----------------------


def test_listing_of_another_group_made_under_the_current_selection_is_set(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_groups("B19013")
    listed = cdh.list_variables(
        groups="B01001", patterns="^B01001_001E$", match_in="name", to_dicts=False
    )
    assert listed == ["B01001_001E"]
    cdh.set_variables()
    assert set_names(cdh) == ["B01001_001E"]
    response = cdh.get_data(within=DE)
    assert [(p["get"], p["for"], p["in"]) for p in data_calls(api)] == [
        ("B01001_001E", "county:*", "state:10")
    ]
    assert response.failures == []


def test_listing_is_refused_after_a_change_to_a_group_that_does_not_hold_it(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_groups("B01001")
    cdh.list_variables(patterns="^B01001_001E$", match_in="name")
    cdh.set_groups("B19013")
    capsys.readouterr()
    cdh.set_variables()
    assert OTHER_SELECTION in capsys.readouterr().out
    response = cdh.get_data(within=DE, preview_only=True)
    assert cdh.n_calls == 0 and kinds(response.failures) == ["failed_selection"]


def test_listing_with_groups_argument_then_that_group_selected(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.list_variables(groups="B01001", patterns="^B01001_001E$", match_in="name")
    cdh.set_groups("B01001")
    cdh.set_variables()
    assert set_names(cdh) == ["B01001_001E"]


@pytest.mark.parametrize("override", [None, "B01001"], ids=["same-group", "groups-argument"])
def test_listing_survives_selecting_the_same_groups_again(monkeypatch, capsys, override):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_groups("B19013")
    group = override or "B19013"
    listed = cdh.list_variables(
        groups=override, patterns=f"^{group}_001E$", match_in="name", to_dicts=False
    )
    cdh.set_groups("B19013")  # the same selection again
    cdh.set_variables()
    assert set_names(cdh) == listed


# --- B. No note for a level the clause is refused for ------------------------------------


def test_no_note_for_a_level_the_clause_is_refused_for(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(["050", "313"])
    capsys.readouterr()
    response = cdh.get_data(within={"state": "10", "county": "*"}, preview_only=True)
    out = capsys.readouterr().out
    assert [n for n in notes(out) if "313" in n] == []
    assert notes(out) == []
    assert cdh.n_calls == 1
    [failure] = response.failures
    assert (failure["kind"], failure["sumlev"]) == ("invalid_scope", "313")


def test_note_for_a_planned_level_is_still_printed(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    metro = "metropolitan statistical area/micropolitan statistical area (or part)"
    cdh = acs5_helper(["050", "322"])
    capsys.readouterr()
    cdh.get_data(within={"state": "10", metro: "20100", "county": "*"}, preview_only=True)
    [note] = notes(capsys.readouterr().out)
    assert "does not restrict county (summary level 050)," in note


# --- C. An interruption leaves the helper usable -------------------------------------------


class Hooked(CenDatHelper):
    hook = None

    def _create_params(self):
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()
        return super()._create_params()


def interrupt_at(target, index, call):
    """Run `call` with KeyboardInterrupt raised at the `index`-th line event of
    `target`'s own get_data frame. True if that line was reached."""
    code = CenDatHelper.get_data.__code__
    seen = [0]

    def tracer(frame, event, arg):
        if frame.f_code is code and frame.f_locals.get("self") is target and event == "line":
            seen[0] += 1
            if seen[0] == index:
                raise KeyboardInterrupt
        return tracer

    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        call()
    except KeyboardInterrupt:
        pass
    finally:
        sys.settrace(previous)
    return seen[0] >= index


def assert_usable(target):
    assert HELPER_MODULE._active_runs() == frozenset()
    finished = {}
    thread = threading.Thread(
        target=lambda: finished.setdefault("r", target.get_data(within=DE, preview_only=True)),
        daemon=True,
    )
    thread.start()
    thread.join(3)
    assert not thread.is_alive(), "another thread's get_data waited: the lock was left held"
    assert finished["r"].failures == []
    other = helper(Hooked)
    other.set_variables("B01001_001E")
    nested = {}
    other.hook = lambda: nested.setdefault("r", target.get_data(within=DE, preview_only=True))
    other.get_data(within=DE, preview_only=True)
    assert nested["r"].failures == [], "a nested call on the idle helper was refused"


@pytest.mark.parametrize("nested", [False, True], ids=["plain-call", "nested-call"])
def test_an_interruption_at_any_line_leaves_the_helper_usable(monkeypatch, capsys, nested):
    FakeAPI(monkeypatch, answer_data)
    target = helper()
    target.set_variables("B01001_001E")
    positions = 0
    for index in range(1, 100):
        if nested:
            outer = helper(Hooked)
            outer.set_variables("B01001_001E")
            reached = []
            outer.hook = lambda: reached.append(
                interrupt_at(target, index, lambda: target.get_data(within=DE, preview_only=True))
            )
            outer.get_data(within=DE, preview_only=True)
            [reached] = reached
        else:
            reached = interrupt_at(
                target, index, lambda: target.get_data(within=DE, preview_only=True)
            )
        if not reached:
            break
        positions += 1
        assert_usable(target)
    assert positions >= 4


# --- D. Setter arguments of unusual types --------------------------------------------------


class Label(str):
    __hash__ = None


class NotIterable:
    """Claims to be iterable but is not, like a zero-dimensional NumPy array."""

    def __init__(self, value=None):
        self.value = value

    def __iter__(self):
        raise TypeError("iteration over a 0-d array")

    def __repr__(self):
        return "NotIterable()"


class Scalar(NotIterable):
    def item(self):
        return self.value


def test_an_unhashable_string_subclass_is_text(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_products(Label(cdh.products[0]["title"]))
    assert len(cdh.products) == 1 and "set_products" not in cdh._failed_setters
    cdh.set_geos([Label("050"), Label("050")])
    cdh.set_variables([Label("B01001_001E")])
    assert set_names(cdh) == ["B01001_001E"]
    assert cdh.get_data(within=DE, preview_only=True).failures == []


def test_an_argument_that_cannot_be_iterated_is_one_item(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    capsys.readouterr()
    cdh.set_variables(NotIterable())
    assert "are text" in capsys.readouterr().out
    assert "set_variables" in cdh._failed_setters


def test_a_single_value_holder_counts_as_its_value(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_variables(Scalar("B01001_001E"))
    assert set_names(cdh) == ["B01001_001E"]
