"""The CSV writer removes only the temporary file it made: when its
exclusive creation fails because a file of that name is already there,
that file is left as it was, and the error is the library's own."""

import pytest

from cendat.contracts import ConversionError
from cendat.engine import export

from .test_store import make_set, result_of


def test_a_csv_export_leaves_a_file_it_did_not_make(tmp_path, monkeypatch):
    monkeypatch.setattr(export.secrets, "token_hex", lambda n: "0" * (2 * n))
    theirs = tmp_path / ".out.csv.tmp-00000000"
    theirs.write_text("someone else's", encoding="utf-8")
    r = result_of([make_set()])
    with pytest.raises(ConversionError) as info:
        r.to_csv(tmp_path / "out.csv")
    assert info.value.codes == ("convert.failed",)
    assert theirs.read_text(encoding="utf-8") == "someone else's"
    assert not (tmp_path / "out.csv").exists()


def test_a_csv_export_removes_the_file_it_made_when_moving_it_fails(tmp_path, monkeypatch):
    def fails(src, dst):
        raise PermissionError("in use")

    monkeypatch.setattr(export.os, "replace", fails)
    r = result_of([make_set()])
    with pytest.raises(ConversionError):
        r.to_csv(tmp_path / "out.csv")
    assert list(tmp_path.iterdir()) == []
