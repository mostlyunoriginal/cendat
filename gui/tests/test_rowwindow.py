"""Which rows of a tall table Qt is shown, and the row number a user types."""

import pytest

from cendat_gui.rowindex import RowIndex
from cendat_gui.rowwindow import MAX_PIXELS, WINDOW_ROWS, RowWindow, describe_window, parse_row, safe_rows


@pytest.mark.parametrize("height", [1, 20, 26, 27, 40, 1_000_000])
def test_the_limit_is_the_most_rows_whose_length_is_a_positive_32_bit_number(height):
    rows = safe_rows(height)
    assert 0 < rows * height <= MAX_PIXELS < (rows + 1) * height


def test_a_table_within_the_limit_is_shown_whole():
    window = RowWindow.around(RowIndex.identity(100), 70, limit=100, size=10)
    assert window.whole and (window.start, len(window)) == (0, 100) and describe_window(window) is None


def test_the_window_a_row_is_in_does_not_depend_on_how_it_was_reached():
    index = RowIndex.identity(2_500)
    for row, wanted in ((0, (0, 1_000)), (999, (0, 1_000)), (1_000, (1_000, 1_000)), (2_499, (2_000, 500))):
        window = RowWindow.around(index, row, limit=2_000, size=1_000)
        assert (window.start, len(window)) == wanted and window.holds(row) and not window.whole


def test_a_window_is_never_larger_than_the_limit():
    window = RowWindow.around(RowIndex.identity(100), 99, limit=30, size=1_000)
    assert (window.start, len(window)) == (90, 10)


def test_the_offset_is_added_once_and_a_range_stays_a_range():
    total = 2**32 + 123
    window = RowWindow.around(RowIndex.identity(total), total - 1, limit=82_595_524)
    assert window.start == 4_294 * WINDOW_ROWS and window.stop == total
    assert window.source(0) == window.start and window.source(len(window) - 1) == total - 1
    assert window.sources(128, 256) == range(window.start + 128, window.start + 256)
    assert window.sources(len(window) - 5, len(window) + 100) == range(total - 5, total)
    assert window.sources(5, 5) == () and window.sources(-3, 1) == range(window.start, window.start + 1)
    for outside in (-1, len(window)):
        with pytest.raises(IndexError):
            window.source(outside)


def test_the_line_says_which_rows_and_of_how_many():
    window = RowWindow(RowIndex.identity(97_810_002), 83_000_000, WINDOW_ROWS)
    assert describe_window(window) == "Rows 83,000,001 to 84,000,000 of 97,810,002"


@pytest.mark.parametrize("text, row", [
    ("1", 0), (" 42 ", 41), ("0042", 41), ("83,000,001", 83_000_000), ("4294967419", 4_294_967_418)])
def test_a_row_number_is_read_as_typed(text, row):
    assert parse_row(text, 2**32 + 123) == (row, None)


@pytest.mark.parametrize("text, says", [
    ("", "Type a number from 1 to 1,000."),
    ("0", "Rows are numbered from 1."),
    ("1001", "The table has only 1,000 rows."),
    ("9" * 5_000, "The table has only 1,000 rows."),  # more digits than Python converts
    ("-5", "That is not a row number."), ("1.5", "That is not a row number."), ("1,5", "That is not a row number."),
    ("ten", "That is not a row number."), ("\u0663", "That is not a row number.")])
def test_what_is_no_row_number_is_said_plainly(text, says):
    row, problem = parse_row(text, 1_000)
    assert row is None and problem.startswith(says) and problem.endswith("Type a number from 1 to 1,000.")
