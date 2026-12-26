"""No public entry point of a result, a view or a saved result repeats a
rejected text in full.

Each argument that takes text is given a value built around a
40-character marker; the error raised must be the library's own and must
not hold the marker in ``str(error)``, ``repr(error)`` or any issue's
JSON."""

import json

import pytest

from cendat.contracts import CendatError
from cendat.engine import load_result
from cendat.testing import ReferenceEngine, Scenario, county_case

from .fixtures.archives.editing import write_manifest

M = "MarkerTextMarkerTextMarkerTextMarkerText"  # 40 characters


@pytest.fixture
def result(key):
    case = county_case({"10": ["001", "003"]})
    engine = ReferenceEngine(Scenario(case), key)
    try:
        r = engine.start(case.query).result(timeout=30)
        try:
            yield r
        finally:
            r.close()
    finally:
        engine.close()


def check(fn):
    try:
        fn()
    except CendatError as error:
        shown = (str(error), repr(error), json.dumps([i.to_json() for i in error.issues], ensure_ascii=False))
        return [out for out in shown if M in out]
    except Exception as error:  # noqa: BLE001 - reported below
        return [f"not the library's own error: {type(error).__name__}"]
    return ["no error"]


def test_every_entry_point_of_a_result_keeps_the_marker_out(result, tmp_path):
    s = result.sets[0]
    view = result.view()
    cases = {
        "set page column": lambda: s.page(0, 1, columns=[M]),
        "set column": lambda: s.column(M),
        "set page columns text": lambda: s.page(0, 1, columns=M),
        "view page column": lambda: view.page(0, 1, columns=[M]),
        "view column": lambda: view.column(M),
        "view column_sources": lambda: view.column_sources(M),
        "view present": lambda: view.present(M),
        "result view sets": lambda: result.view(sets=[M]),
        "result to_csv typed": lambda: result.to_csv(tmp_path / "a.csv", typed=M),
        "view to_csv context": lambda: view.to_csv(tmp_path / "b.csv", context=M),
    }
    problems = {name: found for name, fn in cases.items() if (found := check(fn))}
    assert problems == {}


def test_a_saved_result_with_an_unknown_field_keeps_the_marker_out(result, tmp_path):
    folder = tmp_path / "saved"
    result.save(folder)
    path = folder / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest[M] = 1
    write_manifest(folder, manifest)
    assert check(lambda: load_result(folder)) == []
    with pytest.raises(CendatError) as info:
        load_result(folder)
    assert info.value.codes == ("file.unknown_field",)
