"""The Python examples of the user documents, run as written.

Every fenced Python block of ``README.md``, ``docs/index.md``,
``docs/migration.md`` and ``docs/tutorials.md`` is taken out of its file
unedited and run, unless the Markdown marks it as not run with an HTML
comment on the line before it (``<!-- not run: the reason -->``). The blocks
of one document run in order, in one namespace, as the cells of a notebook
would.

They run on the recorded real replies of the Census services (see
``tests/unit/helper/recorded.py``): ``cendat.CenDatHelper`` stands for a
helper on an engine over the recordings, silent, and ``CENSUS_API_KEY`` holds
the test kit's made-up key. A request with no recording fails the test, and
no reply is made up. A block that handles a failed request runs with the
request for Rhode Island (state 44) answered by a failure.

Each test then checks what the examples made against the values the API
gave. A document that is not there is skipped (the source distribution
ships ``README.md`` and not ``docs/``), and so is one whose examples need
polars or pandas when it is not installed.
"""

import re
from pathlib import Path

import pytest

import cendat
from cendat.testing import TEST_KEY
from cendat.testing.harness import Fault
from helper.recorded import Replay

ROOT = Path(__file__).resolve().parents[2]

#: ACS 5-year 2023 total population (B01001_001E) of Delaware's counties,
#: as the API gave it.
DE_COUNTY_POP = {"001": 185043, "003": 573030, "005": 247799}
POP = "B01001_001E"
CONTEXT = ["product", "vintage", "sumlev", "desc"]

_FENCE = re.compile(r"^(\s*)```\s*([\w+-]*)\s*$")
_NOT_RUN = re.compile(r"^<!--\s*not run:\s*(\S.*?)\s*-->$")

#: Text that marks a block handling a failed request: such a block runs with
#: the data requests for Rhode Island answered by a failure.
_HANDLES_A_FAILURE = ("except IncompleteResultError",)


class Block:
    """One fenced Python block: where it starts (the line of its opening
    fence, counted from 1), its text, and why it is not run (None when it
    is)."""

    def __init__(self, line, source, not_run):
        self.line = line
        self.source = source
        self.not_run = not_run

    def __repr__(self):
        return f"Block(line={self.line}, not_run={self.not_run!r})"


def python_blocks(text):
    """The fenced Python blocks of a Markdown text, in order. Every fence
    must start at the beginning of its line and be closed."""
    lines = text.splitlines()
    blocks = []
    i = 0
    while i < len(lines):
        match = _FENCE.match(lines[i])
        if not match:
            i += 1
            continue
        indent, language = match.groups()
        assert not indent, f"line {i + 1}: a fence is indented; examples start at the beginning of a line"
        start = i
        i += 1
        body = []
        while i < len(lines) and not _FENCE.match(lines[i]):
            body.append(lines[i])
            i += 1
        assert i < len(lines), f"line {start + 1}: the fence is never closed"
        closing = _FENCE.match(lines[i])
        assert closing.group(2) == "", f"line {i + 1}: a fence opens before the one at line {start + 1} is closed"
        i += 1
        if language != "python":
            continue
        before = next((lines[j] for j in range(start - 1, -1, -1) if lines[j].strip()), "")
        marked = _NOT_RUN.match(before.strip())
        blocks.append(Block(start + 1, "\n".join(body) + "\n", marked.group(1) if marked else None))
    return blocks


def read_document(relative):
    """The text of a document of the repository, or a skip when it is not
    there."""
    path = ROOT / relative
    if not path.is_file():
        pytest.skip(f"{relative} is not in this tree (the source distribution ships README.md, not docs/)")
    return path.read_text(encoding="utf-8")


class StandIn:
    """What stands for ``cendat.CenDatHelper`` while examples run: the real
    helper, silent, on an engine over the recorded replies. Records the key
    each helper was given."""

    def __init__(self, real, replayed):
        self._real = real
        self._replayed = replayed
        self.keys = []
        self.helpers = []

    def _made(self, helper):
        self.helpers.append(helper)
        return helper

    def __call__(self, years=None, key=None):
        self.keys.append(key)
        return self._made(self._real(years, key=key, engine=self._replayed.engine(), reporter=None))

    def from_query(self, query, key=None):
        self.keys.append(key)
        return self._made(self._real.from_query(query, key=key, engine=self._replayed.engine(), reporter=None))

    def close(self):
        for helper in self.helpers:
            helper.close()


@pytest.fixture
def replayed():
    made = Replay()
    yield made
    made.close()


@pytest.fixture
def run_document(replayed, monkeypatch, tmp_path, capsys):
    """Run the examples of a document in order, in one namespace, in an
    empty folder; returns the namespace and what the examples printed."""
    stand_in = StandIn(cendat.CenDatHelper, replayed)
    monkeypatch.setattr(cendat, "CenDatHelper", stand_in)
    monkeypatch.setenv("CENSUS_API_KEY", TEST_KEY)
    monkeypatch.chdir(tmp_path)

    def run(relative):
        text = read_document(relative)
        blocks = python_blocks(text)
        sources = [b.source for b in blocks if b.not_run is None]
        for package in ("polars", "pandas"):
            if any(f"to_{package}(" in s for s in sources):
                pytest.importorskip(package)
        names = {"__name__": "__main__"}
        try:
            for block in blocks:
                if block.not_run is not None:
                    continue
                fault = None
                if any(mark in block.source for mark in _HANDLES_A_FAILURE):
                    fault = replayed.transport.inject(Fault("data", "fail_final", path=(("state", "44"),)))
                try:
                    exec(compile(block.source, f"{relative}, line {block.line}", "exec"), names)  # noqa: S102
                finally:
                    if fault is not None:
                        fault.lift()
            replayed.check()
        finally:
            stand_in.close()
        printed = capsys.readouterr()
        assert TEST_KEY not in printed.out + printed.err
        assert stand_in.keys and all(k == TEST_KEY for k in stand_in.keys), "every helper got the key from the environment"
        return names, printed.out

    return run


def county_populations(frame):
    return dict(zip(frame["county"].to_list(), frame[POP].to_list()))


# --------------------------------------------------------------------------
# Reading the blocks
# --------------------------------------------------------------------------


SAMPLE = """# A page

<!-- not run: the old form -->
```python
old()
```

Text.

```python
new()
```

```bash
pip install cendat
```

```python
   indented = 1
```
"""


def test_blocks_are_read_in_order_with_the_reason_of_those_not_run():
    blocks = python_blocks(SAMPLE)
    assert [(b.line, b.not_run) for b in blocks] == [(4, "the old form"), (10, None), (18, None)]
    assert [b.source for b in blocks] == ["old()\n", "new()\n", "   indented = 1\n"]


def test_a_document_with_windows_line_endings_gives_the_same_blocks(tmp_path):
    text = read_document("README.md")
    crlf = tmp_path / "README.md"
    crlf.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    assert b"\r\n" in crlf.read_bytes()
    again = crlf.read_text(encoding="utf-8")
    pairs = [(b.line, b.source, b.not_run) for b in python_blocks(again)]
    assert pairs == [(b.line, b.source, b.not_run) for b in python_blocks(text)]
    assert pairs and all("\r" not in source for _, source, _ in pairs)


def test_an_unclosed_or_indented_fence_is_refused():
    with pytest.raises(AssertionError, match="never closed"):
        python_blocks("```python\nx = 1\n")
    with pytest.raises(AssertionError, match="indented"):
        python_blocks("- item\n\n    ```python\n    x = 1\n    ```\n")


@pytest.mark.parametrize("relative", ["README.md", "docs/index.md", "docs/migration.md", "docs/tutorials.md"])
def test_every_example_is_run_or_says_why_not(relative):
    blocks = python_blocks(read_document(relative))
    assert blocks, f"{relative} has no Python example"
    for block in blocks:
        assert block.not_run is None or len(block.not_run) > 10, f"{relative}, line {block.line}: give the reason"


# --------------------------------------------------------------------------
# The documents
# --------------------------------------------------------------------------


def test_the_readme_example_gives_the_county_populations_of_delaware(run_document):
    names, _ = run_document("README.md")
    df = names["df"]
    assert df.columns == [*CONTEXT, POP, "state", "county"]
    assert df.schema[POP].is_integer() and df.schema["county"] == df.schema["state"]
    assert county_populations(df) == DE_COUNTY_POP
    assert names["result"].complete and names["h"].closed


def test_the_docs_home_page_runs_as_written(run_document):
    names, printed = run_document("docs/index.md")
    assert names["products"].names == ("ACS 5-Year Detailed Tables (2023/acs/acs5)",)
    assert names["plan"].summary().data_requests == 1
    # Convert
    df = names["df"]
    assert df.columns == [*CONTEXT, POP, "state", "county"] and county_populations(df) == DE_COUNTY_POP
    (frame,) = names["frames"]
    assert dict(zip(frame["county"], frame[POP])) == DE_COUNTY_POP and str(frame[POP].dtype) == "Int64"
    assert {r["county"]: r[POP] for r in names["rows"]} == DE_COUNTY_POP
    assert names["info"].rows == 3
    assert Path("delaware.csv").read_text(encoding="utf-8").splitlines()[0] == "product,vintage,sumlev,desc,B01001_001E,state,county"
    # Tabulate: each county's share of the state's population
    table = names["table"]
    assert table.columns == ("county", "n", "pct", "cumn", "cumpct")
    assert [(row[0], row[1]) for row in table.rows] == sorted(DE_COUNTY_POP.items())
    assert table.rows[-1][3] == sum(DE_COUNTY_POP.values())
    # Incomplete: Delaware arrived, Rhode Island's request failed
    assert names["partial"].shape == (3, 7) and county_populations(names["partial"]) == DE_COUNTY_POP
    assert "error_object 400" in printed
    # Saving and loading
    assert names["again"] == names["query"]
    assert names["rerun"].complete and names["rerun"][0].n_rows == 3
    assert "CenDatHelper.from_query(query, key=os.environ.get(\"CENSUS_API_KEY\"))" in printed
    assert names["loaded"].to_polars(concat=True).shape == (3, 7)
    # Running in the background, and closing
    assert names["run"].state.name == "COMPLETED"
    assert names["result"].complete and names["result"][0].n_rows == 3
    assert names["h"].closed and names["states"].complete and names["states"][0].n_rows == 52


def test_the_migration_guide_runs_as_written(run_document):
    names, printed = run_document("docs/migration.md")
    assert names["plan"].summary().data_requests == 1
    assert "error_object" in printed
    # A weighted tabulation of the people of Delaware aged 18 and over
    table = names["table"]
    assert table.columns == ("SEX", "n", "pct", "cumn", "cumpct")
    assert [row[0] for row in table.rows] == [1, 2]
    rows = list(names["people"].to_records())
    adults = [r for r in rows if r["AGEP"] > 17]
    assert table.rows[-1][3] == sum(r["PWGTP"] for r in adults)
    # Several years: Delaware's counties in 2022 and 2023, stacked
    df = names["df"]
    assert sorted(set(df["vintage"].to_list())) == [2022, 2023] and df.height == 6
    assert {c: p for c, p, v in zip(df["county"], df[POP], df["vintage"]) if v == 2023} == DE_COUNTY_POP
    by_year = names["by_year"]
    assert by_year.columns == ("vintage", "county", "n", "pct", "cumn", "cumpct")
    assert {row[0] for row in by_year.rows} == {2022, 2023}


def test_the_tutorials_overview_runs_as_written(run_document):
    names, printed = run_document("docs/tutorials.md")
    assert names["acs5"].names == ("ACS 5-Year Detailed Tables (2023/acs/acs5)",)
    assert [str(r.ref) for r in names["pums"].records] == ["acs/acs1/pums@2022"]
    assert "dec/dhc@2020" in [str(r.ref) for r in names["decennial"].records]
    assert names["groups"].names == ("B19013",)
    assert "B19013_001E" in printed
    result = names["result"]
    assert result.complete and {row[2]: int(row[0]) for row in result[0].page(0, 3).rows} == DE_COUNTY_POP
