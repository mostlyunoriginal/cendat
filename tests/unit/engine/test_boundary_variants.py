"""Deliberately wrong boundary services, each failing the check of the
behaviour it gets wrong: proof that the checks in
``test_boundary_service.py`` can fail."""

from __future__ import annotations

import pytest

from cendat.contracts import BoundaryMissing
from cendat.engine import boundaries as B
from cendat.testing import tigerweb_kit

from .test_boundary_service import (
    check_both_flag_places_are_read,
    check_labels_copies_are_never_used,
    check_layers_found_by_name_in_each_vintage,
    check_mixed_scales_are_recorded_per_feature,
    check_refusal_divides_and_never_resends_unchanged,
    check_short_answer_is_not_complete,
    check_water_only_only_on_evidence,
)


def test_a_layer_taken_by_its_number_fails(monkeypatch):
    # The number the ACS 2023 tracts have, wherever the name is.
    monkeypatch.setattr(B, "find_layer", lambda layers, name: 8 if name == "Census Tracts" else None)
    with pytest.raises(AssertionError):
        check_layers_found_by_name_in_each_vintage()


def test_a_labels_copy_chosen_fails(monkeypatch):
    def first_by_name(layers, name):
        for number, layer_name, _parent, group in layers:
            if layer_name == name and not group:
                return number
        return None

    monkeypatch.setattr(B, "find_layer", first_by_name)
    with pytest.raises(AssertionError):
        check_labels_copies_are_never_used()


def test_a_labels_copy_one_group_down_chosen_fails(monkeypatch):
    # Skips only a layer whose own parent is the Labels group.
    def parent_only(layers, name):
        names = {number: layer_name for number, layer_name, _p, _g in layers}
        for number, layer_name, parent, group in layers:
            if layer_name == name and not group and names.get(parent) != "Labels":
                return number
        return None

    monkeypatch.setattr(B, "find_layer", parent_only)
    with pytest.raises(AssertionError):
        check_labels_copies_are_never_used()


def test_the_refusal_page_retried_unchanged_fails(monkeypatch):
    # The refusal read as a reply that is not JSON, retried as such.
    monkeypatch.setattr(tigerweb_kit, "divisible", lambda request: False)
    with pytest.raises(AssertionError):
        check_refusal_divides_and_never_resends_unchanged()


def test_a_short_answer_accepted_fails(monkeypatch):
    original = B.BoundaryService._by_list

    def no_second_ask(self, job, request, located, batch, geoids, **kw):
        if request.geoids is None:
            return None  # what the filter gave is taken as the answer
        return original(self, job, request, located, batch, geoids, **kw)

    monkeypatch.setattr(B.BoundaryService, "_by_list", no_second_ask)
    with pytest.raises(AssertionError):
        check_short_answer_is_not_complete()


def test_a_missing_shape_called_water_only_without_evidence_fails(monkeypatch):
    def assumed(self, job, generation, request, scales):
        for geoid in job.open():
            job.settle(geoid, "water_only", "Assumed to be water.")

    monkeypatch.setattr(B.BoundaryService, "_evidence", assumed)
    with pytest.raises(AssertionError):
        check_water_only_only_on_evidence()


def test_a_mixed_scale_set_recorded_at_one_scale_fails(monkeypatch):
    original = B.BoundaryService._take

    def one_scale(self, job, request, batch, features, *, scale, step, nbytes):
        return original(self, job, request, batch, features, scale=request.scale if scale else None, step=step, nbytes=nbytes)

    monkeypatch.setattr(B.BoundaryService, "_take", one_scale)
    with pytest.raises(AssertionError):
        check_mixed_scales_are_recorded_per_feature()


@pytest.mark.parametrize("read", ["top", "properties"])
def test_the_flag_read_in_one_place_only_fails(monkeypatch, read):
    if read == "top":
        monkeypatch.setattr(B, "_flag", lambda document: document.get("exceededTransferLimit") is True)
        places = ("properties",)
    else:
        monkeypatch.setattr(B, "_flag", lambda document: (document.get("properties") or {}).get("exceededTransferLimit") is True)
        places = ("top",)
    with pytest.raises(AssertionError):
        check_both_flag_places_are_read(places)


def test_the_flag_read_as_present_when_false_or_absent_is_a_different_variant():
    # The service's own reading: only a true flag means more.
    assert B._flag({"exceededTransferLimit": False}) is False
    assert B._flag({}) is False
    assert B._flag({"properties": {"exceededTransferLimit": True}}) is True


def test_a_missing_reason_is_required():
    with pytest.raises(ValueError):
        BoundaryMissing(geoid="44001", status="water_only", reason="")
