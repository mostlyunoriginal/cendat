"""A saved result must agree with itself: whatever its folder says twice, or
says about something the loader can compute, agrees. (Authenticity is not
promised: a coherent rewrite of values is not detected, and one such edit
is kept here, loading, to say so.)

Every edit goes through :class:`Edit`, which keeps the ledger counts, the
lengths and the checksums in step, so only the deeper checks can tell."""

import json
import shutil
from pathlib import Path

import pytest

from cendat.contracts import QueryFileError
from cendat.engine import load_result

from .fixtures.archives import make_golden_archives as G
from .fixtures.archives.editing import Edit

HERE = Path(G.__file__).resolve().parent


@pytest.fixture
def complete(tmp_path):
    folder = tmp_path / "complete"
    shutil.copytree(HERE / "complete_geometry", folder)
    return folder


@pytest.fixture
def with_dictionaries(tmp_path):
    """The complete reference archive as the store wrote it when its small
    columns were dictionaries (the same format): the edits below change a
    dictionary's codes or values."""
    folder = tmp_path / "complete"
    shutil.copytree(HERE / "earlier_forms" / "complete_geometry", folder)
    return folder


@pytest.fixture
def incomplete(tmp_path):
    folder = tmp_path / "incomplete"
    shutil.copytree(HERE / "incomplete", folder)
    return folder


def refused(folder, *words):
    with pytest.raises(QueryFileError) as info:
        load_result(folder)
    assert info.value.codes == ("file.damaged",), str(info.value)
    for w in words:
        assert w in str(info.value), str(info.value)
    return str(info.value)


def column_index(e, name):
    return next(c["index"] for c in e.manifest["sets"][0]["columns"] if c["name"] == name)


def test_the_reference_archives_load_unedited(complete, incomplete):
    for folder in (complete, incomplete):
        with Edit(folder):
            pass  # written back as read
        load_result(folder).close()


# --------------------------------------------------------------------------
# Boundaries agree with their rows and with themselves
# --------------------------------------------------------------------------


def test_two_rows_with_one_identifier_leave_a_declared_feature_unused(with_dictionaries):
    """The second row gets the first row's identifier.
    The rows then use four of the five features the folder declares."""
    complete = with_dictionaries
    with Edit(complete) as e:
        desc = e.layout(0)["segments"][0]["columns"][column_index(e, "GEO_ID")]
        offset = desc["codes"]["offset"]
        assert desc["codes"]["type"] == "B"
        data = e.data(0)
        data[offset + 1] = data[offset]
    refused(complete, "declares 5 feature(s)", "use 4")


def test_stored_bounds_must_be_the_bounds_of_the_rings(complete):
    with Edit(complete) as e:
        path = complete / "geometry" / "0000.jsonl"
        lines = path.read_bytes().splitlines()
        first = json.loads(lines[0])
        first["bounds"] = [1, 2, 3, 4]
        lines[0] = json.dumps(first, separators=(",", ":")).encode()
        path.write_bytes(b"\n".join(lines) + b"\n")
        assert e  # the inventory is rehashed when the block ends
    refused(complete, "bounds other than its rings give")


def test_the_overall_bounds_are_the_union_of_the_features(complete):
    with load_result(complete) as r:
        g = r[0].geometry
        features = list(g.features())
        union = (min(f.bounds[0] for f in features), min(f.bounds[1] for f in features),
                 max(f.bounds[2] for f in features), max(f.bounds[3] for f in features))
        assert g.bounds == union


@pytest.mark.parametrize("code", ["", " ", "  "])
def test_a_geography_code_must_be_a_code(with_dictionaries, code):
    complete = with_dictionaries
    with Edit(complete) as e:
        values = e.layout(0)["segments"][0]["columns"][column_index(e, "county")]["values"]
        values[0] = code
    refused(complete, "county", "not a geography code")


def test_a_coherent_permutation_of_opaque_identifiers_still_loads(with_dictionaries):
    """Authenticity is not promised: reversing the identifier dictionary
    (and so which row each feature belongs to) is a self-consistent
    rewrite the loader does not try to detect."""
    complete = with_dictionaries
    with Edit(complete) as e:
        e.layout(0)["segments"][0]["columns"][column_index(e, "GEO_ID")]["values"].reverse()
    with load_result(complete) as r:
        assert r.complete and r[0].geometry.n_features == 5


# --------------------------------------------------------------------------
# What can be derived is not read
# --------------------------------------------------------------------------


def test_an_occurrence_is_computed_from_the_order_of_the_columns(complete):
    with Edit(complete) as e:
        e.manifest["sets"][0]["columns"][0]["occurrence"] = 2
    refused(complete, "occurrence 2", "makes it 1")


def test_a_fragments_columns_have_their_derived_occurrences(incomplete):
    with Edit(incomplete) as e:
        e.layout(0)["fragments"][0]["columns"][1]["occurrence"] = 2
    refused(incomplete, "occurrence")


def _copy_segment(e, segment):
    """A copy of a segment's buffers, appended to set 0's data file; the
    copy's description."""
    data = e.data(0)
    copy = json.loads(json.dumps(segment))

    def move(desc):
        nbytes = desc["length"] if "length" in desc else desc["count"] * {"B": 1, "H": 2, "I": 4, "Q": 8, "i": 4, "q": 8}[desc["type"]]
        chunk = bytes(data[desc["offset"]:desc["offset"] + nbytes])
        data.extend(b"\x00" * ((-len(data)) % 8))
        desc["offset"] = len(data)
        data.extend(chunk)

    for column in copy["columns"]:
        for key in ("codes", "data", "ends", "blob"):
            if key in column:
                move(column[key])
    return copy


def test_a_fragment_held_twice_is_damage(incomplete):
    """The retained fragment and its id duplicated, with
    buffers of its own and every count made to agree."""
    with Edit(incomplete) as e:
        fragment = e.layout(0)["fragments"][0]
        twin = dict(fragment, segment=_copy_segment(e, fragment["segment"]))
        e.layout(0)["fragments"].append(twin)
        e.manifest["sets"][0]["fragments"] += 1
        e.manifest["sets"][0]["fragment_rows"] += fragment["segment"]["n_rows"]
    refused(incomplete, "appears twice")


def _first_data_work(e):
    return next(w for w in e.ledger["work"] if w["work"]["kind"] == "data")


def test_a_request_asks_for_its_sets_columns(complete):
    with Edit(complete) as e:
        _first_data_work(e)["work"]["request"]["get"][0] = "EXTRA"
    refused(complete, "w000001", "asks for")


def test_an_expectation_is_its_requests_list(complete):
    with Edit(complete) as e:
        _first_data_work(e)["work"]["expects"]["columns"].reverse()
    refused(complete, "w000001")


def test_a_chunk_asks_for_columns_of_its_set_and_expects_what_it_asks(incomplete):
    with Edit(incomplete) as e:
        chunk = _first_data_work(e)
        get = chunk["work"]["request"]["get"]
        get.append("EXTRA")  # a name no column of the set has, asked for and expected
        chunk["work"]["expects"]["columns"].insert(len(get) - 1, "EXTRA")
    refused(incomplete, "w000001")


def test_a_lookup_expects_what_its_request_makes_the_reply_hold():
    from cendat.contracts import Attempt, Expectation, Work, WorkRecord
    from cendat.engine import archive as A
    from cendat.engine import planner as P

    from .test_store import TARGET

    work = P.lookup_work(1, TARGET, (("state", "10"),), "county", ["p000001"])
    record = WorkRecord(work=work, state="answered", attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="ok", rows=2),),
                        rows=2, found=("001", "003"))
    assert A._work_problem(record, TARGET, None, set(), False) is None
    wrong = WorkRecord(work=Work(id=work.id, kind="lookup", partitions=work.partitions, request=work.request,
                                 expects=Expectation(columns=("county", "NAME"), path=work.expects.path)),
                       state="answered", attempts=record.attempts, rows=2, found=("001", "003"))
    assert "lookup" in A._work_problem(wrong, TARGET, None, set(), False)


def test_the_settling_attempt_counted_the_works_rows(complete):
    """An attempt's row count changed, the work's left
    as it was."""
    with Edit(complete) as e:
        _first_data_work(e)["attempts"][-1]["rows"] = 1
    refused(complete, "w000001", "counted 3", "counted 1")


def test_a_failures_status_is_its_attempts(incomplete):
    """The top-level failure's status changed from 400
    to 200; and the same in the work record's own failure."""
    with Edit(incomplete) as e:
        failure = next(f for f in e.ledger["failures"] if f["status"] == 400)
        failure["status"] = 200
    refused(incomplete, "status 200", "had 400")
    shutil.rmtree(incomplete)
    shutil.copytree(HERE / "incomplete", incomplete)
    with Edit(incomplete) as e:
        record = next(w for w in e.ledger["work"] if (w["failure"] or {}).get("status") == 400)
        record["failure"]["status"] = 200
    refused(incomplete)
