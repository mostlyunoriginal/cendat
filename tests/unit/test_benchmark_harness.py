"""The benchmark harness still runs against the package under test.

``benchmarks/run.py`` measures whatever ``cendat`` the interpreter imports. These
tests run it in a subprocess of this interpreter, with this environment's
``PYTHONPATH`` (so the tree under test is what is measured) and without
``CENSUS_API_KEY``: listing the cases, one small offline case end to end, and the
same case made to fail on purpose. Every run is offline: the harness answers
every request from a fake service and blocks sockets.

The source distribution does not ship ``benchmarks/``; there the module skips.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import cendat

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN = REPO_ROOT / "benchmarks" / "run.py"
ADAPTER_1X = REPO_ROOT / "benchmarks" / "harness" / "api_1x.py"

if not RUN.is_file():
    pytest.skip(f"benchmarks/run.py is not beside the tests ({RUN.parent} is missing): "
                "the source distribution does not ship the benchmark harness",
                allow_module_level=True)

#: Seconds any one harness command may take.
TIMEOUT = 120
OFFLINE_SCENARIOS = ("metadata_workflow", "plan_discovery", "execute_many",
                     "convert_destring", "tabulate")


def _fake_key() -> str:
    """The made-up key the 1.0 adapter gives its client, read from its source."""
    text = ADAPTER_1X.read_text(encoding="utf-8")
    found = re.search(r'^FAKE_KEY = "([A-Za-z0-9]+)"$', text, re.MULTILINE)
    assert found, "benchmarks/harness/api_1x.py no longer defines FAKE_KEY"
    return found.group(1)


def _harness(*args):
    """``run.py`` with ``args``, in a subprocess of this interpreter; returns
    ``(exit status, stdout + stderr)``. Fails by name when it takes too long."""
    env = dict(os.environ)
    for name in [n for n in env if n.upper() == "CENSUS_API_KEY"]:
        del env[name]
    # UTF-8 for the harness's own output and for what it reads from its workers.
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run([sys.executable, str(RUN), *args], cwd=str(REPO_ROOT), env=env,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        pytest.fail(f"benchmarks/run.py {' '.join(args)} took more than {TIMEOUT} s")
    return proc.returncode, proc.stdout + proc.stderr


def _report(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_harness_lists_every_offline_scenario():
    status, output = _harness("--list")
    assert status == 0, output
    listed = {line.split()[0] for line in output.splitlines() if line.strip()}
    for name in OFFLINE_SCENARIOS:
        assert name in listed, f"{name} missing from --list:\n{output}"


def test_harness_measures_the_package_under_test(tmp_path):
    out = tmp_path / "result.json"
    status, output = _harness("--label", "test", "--scenario", "metadata_workflow",
                              "--repeats", "1", "--sizes", "10", "--out", str(out))
    assert status == 0, output
    report = _report(out)
    assert report["adapter"] == "1.0"
    assert Path(report["cendat"]["file"]).resolve() == Path(cendat.__file__).resolve()
    [case] = report["cases"]
    assert (case["scenario"], case["status"]) == ("metadata_workflow", "ok"), case.get("error")
    key = _fake_key()
    assert key not in out.read_text(encoding="utf-8")
    assert key not in output


def test_harness_marks_a_refused_request_as_an_error(tmp_path):
    out = tmp_path / "result.json"
    status, output = _harness("--label", "test", "--scenario", "metadata_workflow",
                              "--repeats", "1", "--sizes", "10", "--fake-refuse", "catalog",
                              "--out", str(out))
    assert status == 1, output
    [case] = _report(out)["cases"]
    assert case["status"] == "error"
    assert case["error"]["type"] == "UnexpectedRequest"
    assert "--fake-refuse catalog" in case["error"]["message"]
