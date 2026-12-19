import csv
import os

import pytest

from cendat_gui import export
from cendat_gui.export import SAMPLE_HEADER, SAMPLE_ROWS, write_csv_atomic, write_sample


def test_writes_csv(tmp_path):
    target = write_sample(tmp_path / "out.csv")
    with open(target, newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == list(SAMPLE_HEADER)
    assert len(rows) == len(SAMPLE_ROWS) + 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.csv"]


def test_replaces_existing_file(tmp_path):
    target = tmp_path / "out.csv"
    target.write_text("old\n")
    write_csv_atomic(target, [(1, 2)], ("a", "b"))
    assert target.read_text().splitlines() == ["a,b", "1,2"]


def test_failure_leaves_existing_file_and_no_temp(tmp_path, monkeypatch):
    target = tmp_path / "out.csv"
    target.write_text("keep me\n")

    def broken_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(export.os, "replace", broken_replace)
    with pytest.raises(OSError):
        write_sample(target)
    assert target.read_text() == "keep me\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.csv"]


def test_failure_while_writing_rows(tmp_path):
    def rows():
        yield (1, 2)
        raise RuntimeError("source broke")

    with pytest.raises(RuntimeError):
        write_csv_atomic(tmp_path / "out.csv", rows())
    assert list(tmp_path.iterdir()) == []


def test_refuses_a_folder(tmp_path):
    with pytest.raises(IsADirectoryError):
        write_sample(tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_new_file_is_not_private(tmp_path):
    target = write_sample(tmp_path / "out.csv")
    assert target.stat().st_mode & 0o044 == 0o044
