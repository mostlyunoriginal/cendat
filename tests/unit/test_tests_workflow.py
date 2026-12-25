"""Tests that pin the time limits, the coverage gate and the durations flag
of the jobs that run the unit suite.

``.github/workflows/tests.yml`` does not ship in the sdist, so this module
skips itself when it is absent (for example, when the unit suite runs from an
unpacked sdist).

The workflow is read as text (universal newlines) and split by indentation,
so no YAML parser is needed in the test environment. One extra test
cross-checks the structure with PyYAML when it happens to be installed.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"

if not WORKFLOW.is_file():
    pytest.skip("CI files are not present in this tree", allow_module_level=True)

TEXT = WORKFLOW.read_text(encoding="utf-8")

# The unit job's limit, and the limit on its test step: the step's fires
# first, so a run that is too slow fails on the test step itself.
UNIT_JOB_LIMIT = 50
UNIT_STEP_LIMIT = 45
# The same for the two other jobs that run the suite.
LOWEST_JOB_LIMIT, LOWEST_STEP_LIMIT = 30, 27
SDIST_JOB_LIMIT, SDIST_STEP_LIMIT = 20, 17
FREE_JOB_LIMIT, FREE_STEP_LIMIT = 45, 40
FREE_STEP = "Engine tests without the interpreter lock"
SDIST_STEP = "Run the unpacked tree's unit tests against its own source"
FLOOR = "97"
COVERED = {("ubuntu-latest", "3.11"), ("ubuntu-latest", "3.14")}


def _code_lines(text):
    """Lines with full-line comments and blank lines removed."""
    return [
        line for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _block(lines, key, indent):
    """The lines nested under ``key:`` found at exactly *indent* spaces."""
    prefix = " " * indent + key + ":"
    start = None
    for i, line in enumerate(lines):
        if line == prefix or line.startswith(prefix + " "):
            start = i
            break
    assert start is not None, f"{key!r} not found at indent {indent}"
    body = []
    for line in lines[start + 1 :]:
        if len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return lines[start], body


def _steps(job_lines):
    """The job's steps, each as one string of its lines."""
    _, body = _block(job_lines, "steps", 4)
    steps = []
    for line in body:
        if line.startswith("      - "):
            steps.append([])
        steps[-1].append(line)
    return ["\n".join(step) for step in steps]


def _step(job_lines, name):
    found = [s for s in _steps(job_lines) if re.search(rf"name: {name}$", s, re.M)]
    assert len(found) == 1, name
    return found[0]


def _value(lines, key, indent):
    header, _ = _block(lines, key, indent)
    return header.split(":", 1)[1].strip()


LINES = _code_lines(TEXT)
JOBS = _block(LINES, "jobs", 0)[1]
UNIT = _block(JOBS, "unit", 2)[1]
LOWEST = _block(JOBS, "lowest", 2)[1]
SDIST = _block(JOBS, "sdist-tests", 2)[1]
FREE = _block(JOBS, "free-threaded", 2)[1]
TESTED = _step(UNIT, "Unit tests with coverage")
UNTESTED = _step(UNIT, "Unit tests")
ONLY_IF = "if: env.MEASURE_COVERAGE == 'true'"
UNLESS = "if: env.MEASURE_COVERAGE != 'true'"


def test_unit_job_and_its_test_steps_have_the_pinned_limits():
    assert _value(UNIT, "timeout-minutes", 4) == str(UNIT_JOB_LIMIT)
    for step in (TESTED, UNTESTED):
        assert f"timeout-minutes: {UNIT_STEP_LIMIT}" in step
    # The step's limit leaves room for checkout, uv and the sync.
    assert UNIT_STEP_LIMIT + 5 <= UNIT_JOB_LIMIT


def test_exactly_one_test_step_runs_in_every_unit_job():
    assert ONLY_IF in TESTED and UNLESS not in TESTED
    assert UNLESS in UNTESTED and ONLY_IF not in UNTESTED
    run_lines = [s for s in _steps(UNIT) if "python -m pytest" in s]
    assert run_lines == [TESTED, UNTESTED]


def test_coverage_is_measured_with_the_floor_on_the_lowest_and_newest_linux_pythons():
    assert "--cov=cendat" in TESTED
    assert "--cov-fail-under=${{ env.COVERAGE_FLOOR }}" in TESTED
    assert "--cov" not in UNTESTED
    assert re.findall(r'^  COVERAGE_FLOOR: "(\d+)"$', TEXT, re.M) == [FLOOR]
    _, env = _block(UNIT, "env", 4)
    assert [line.strip() for line in env] == [
        "MEASURE_COVERAGE: ${{ matrix.os == 'ubuntu-latest' && "
        "(matrix.python == '3.11' || matrix.python == '3.14') }}"
    ]


def test_the_other_suite_jobs_time_out_on_their_test_step():
    for job, job_limit, step_name, step_limit in (
        (LOWEST, LOWEST_JOB_LIMIT, "Unit tests", LOWEST_STEP_LIMIT),
        (SDIST, SDIST_JOB_LIMIT, re.escape(SDIST_STEP), SDIST_STEP_LIMIT),
        (FREE, FREE_JOB_LIMIT, FREE_STEP, FREE_STEP_LIMIT),
    ):
        assert _value(job, "timeout-minutes", 4) == str(job_limit)
        step = _step(job, step_name)
        assert f"timeout-minutes: {step_limit}" in step
        assert step_limit + 3 <= job_limit


def test_every_step_that_runs_the_suite_prints_its_slowest_tests():
    steps = [TESTED, UNTESTED, _step(LOWEST, "Unit tests"), _step(SDIST, re.escape(SDIST_STEP)), _step(FREE, FREE_STEP)]
    for step in steps:
        assert "-m pytest -q" in step
        assert "--durations=15" in step
    suite_steps = [s for job in (UNIT, LOWEST, SDIST, FREE) for s in _steps(job) if "-m pytest" in s]
    assert suite_steps == steps


def test_the_free_threaded_job_runs_the_engines_tests_without_the_lock_and_may_fail():
    assert _value(FREE, "continue-on-error", 4) == "true"
    # No other job may: a failure anywhere else stops a change.
    assert re.findall(r"^    continue-on-error:.*$", "\n".join(LINES), re.M) == ["    continue-on-error: true"]
    step = _step(FREE, FREE_STEP)
    assert 'PYTHON_GIL: "0"' in step and "sys._is_gil_enabled()" in step
    assert "-m pytest -q --durations=15 tests/unit/engine" in step and "--cov" not in step
    install = _step(FREE, "Install the required dependencies and pytest at the locked versions")
    assert "uv export --locked" in install and "uv venv --python 3.14t" in install
    assert '--constraint "$RUNNER_TEMP/locked.txt" -e . pytest' in install  # nothing optional is asked for


def test_structure_with_yaml_parser_when_available():
    yaml = pytest.importorskip("yaml")
    unit = yaml.safe_load(TEXT)["jobs"]["unit"]
    assert unit["timeout-minutes"] == UNIT_JOB_LIMIT
    matrix = unit["strategy"]["matrix"]
    jobs = {(os, py) for os in matrix["os"] for py in matrix["python"]}
    jobs |= {(extra["os"], extra["python"]) for extra in matrix["include"]}
    assert COVERED <= jobs
    pythons = sorted({py for _, py in jobs}, key=lambda v: tuple(map(int, v.split("."))))
    assert {("ubuntu-latest", pythons[0]), ("ubuntu-latest", pythons[-1])} == COVERED
    tests = [s for s in unit["steps"] if "pytest" in s.get("run", "")]
    assert [s["timeout-minutes"] for s in tests] == [UNIT_STEP_LIMIT] * 2
    jobs_ = yaml.safe_load(TEXT)["jobs"]
    for name, job_limit, step_limit in (
        ("lowest", LOWEST_JOB_LIMIT, LOWEST_STEP_LIMIT),
        ("sdist-tests", SDIST_JOB_LIMIT, SDIST_STEP_LIMIT),
        ("free-threaded", FREE_JOB_LIMIT, FREE_STEP_LIMIT),
    ):
        assert jobs_[name]["timeout-minutes"] == job_limit
        [step] = [s for s in jobs_[name]["steps"] if "-m pytest" in s.get("run", "")]
        assert step["timeout-minutes"] == step_limit
        assert "--durations=15" in step["run"]
    assert jobs_["free-threaded"]["continue-on-error"] is True
    assert yaml.safe_load(TEXT)["env"]["COVERAGE_FLOOR"] == FLOOR
    assert sorted(s["if"] for s in tests) == sorted(
        [ONLY_IF.removeprefix("if: "), UNLESS.removeprefix("if: ")]
    )
