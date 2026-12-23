"""Paths from outside are opened only as local, regular query files."""

import os
import sys

import pytest

from cendat.testing import county_case

from cendat_gui.openfiles import local_file, open_query
from cendat_gui.store import StoreError
from cendat_gui.store.guard import NO_KEYS
from cendat_gui.store.querydoc import save_query_file


@pytest.mark.parametrize("path", ["\\\\server\\share\\q.cendat.json", "\\\\?\\C:\\q.cendat.json",
                                  "\\\\.\\PhysicalDrive0", "//server/share/q.cendat.json", "", "a\0b"])
def test_network_device_and_odd_paths_are_refused_before_they_are_touched(path):
    with pytest.raises(StoreError) as caught:
        local_file(path)
    assert caught.value.message.startswith("Could not open")


def test_a_missing_file_a_folder_and_a_non_query_file(tmp_path):
    with pytest.raises(StoreError, match="there is no such file"):
        local_file(tmp_path / "missing.cendat.json")
    with pytest.raises(StoreError, match="it is not a file"):
        local_file(tmp_path)
    other = tmp_path / "notes.txt"
    other.write_text("not a query", encoding="utf-8")
    with pytest.raises(StoreError) as caught:
        open_query(other)
    assert caught.value.message.startswith("Could not open notes.txt")


@pytest.mark.skipif(sys.platform.startswith("win") or not hasattr(os, "mkfifo"), reason="POSIX FIFOs")
def test_a_fifo_is_refused_without_being_opened(tmp_path):
    fifo = tmp_path / "q.cendat.json"
    os.mkfifo(fifo)  # opening it for reading would block: the check must not open it
    with pytest.raises(StoreError, match="it is not a file"):
        open_query(fifo)


def test_a_query_file_is_read_by_the_stores_loader(tmp_path):
    case = county_case()
    path = tmp_path / "q.cendat.json"
    save_query_file(path, case.query, {"note": "x"}, NO_KEYS)
    document = open_query(str(path))
    assert document.query.digest() == case.query.digest()
