"""A writer removes only the temporary file it made: when its exclusive
creation fails because a file of that name is already there, that file is
left as it was, and the error is the library's own."""

import pytest

from cendat.contracts import Clause, LevelRef, ProductRef, Query, QueryFileError, Target, Variables, save_query
from cendat.contracts import queryfile


def query():
    county = LevelRef(name="county", sumlev="050", requires=("state",))
    target = Target(product=ProductRef(dataset="acs/acs5", vintage=2023), level=county,
                    measures=Variables(names=("B01001_001E",)))
    return Query(targets=(target,), scope=(Clause(where={"state": "10"}),))


def test_save_query_leaves_a_file_it_did_not_make(tmp_path, monkeypatch):
    monkeypatch.setattr(queryfile.secrets, "token_hex", lambda n: "0" * (2 * n))
    theirs = tmp_path / ".q.json.tmp-00000000"
    theirs.write_text("someone else's", encoding="utf-8")
    with pytest.raises(QueryFileError) as info:
        save_query(query(), tmp_path / "q.json")
    assert info.value.codes == ("file.damaged",)
    assert theirs.read_text(encoding="utf-8") == "someone else's"
    assert not (tmp_path / "q.json").exists()


def test_save_query_removes_the_file_it_made_when_writing_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(queryfile.secrets, "token_hex", lambda n: "0" * (2 * n))

    def fails(src, dst):
        raise PermissionError("in use")

    monkeypatch.setattr(queryfile.os, "replace", fails)
    with pytest.raises(QueryFileError):
        save_query(query(), tmp_path / "q.json")
    assert sorted(p.name for p in tmp_path.iterdir()) == []
