"""One query under different hash seeds: the same plan, the same column
order and the same rows.

Each seed runs in a fresh interpreter (``sys.executable``) with its own
``PYTHONHASHSEED``, over the recorded real replies (no network, a made-up
key). The probe plans shapes whose order could follow a set or a dict
(two states, attribute columns beside names and identifiers, clauses of
two kinds) and fetches one; see ``recorded.seed_probe``. Each interpreter
is bounded by a timeout, and the number of seeds is fixed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import cendat

#: The seeds tried: "0" turns hash randomization off; the others differ.
SEEDS = ("0", "1", "2", "3", "4")
#: The most seconds one interpreter may take.
TIMEOUT = 120

UNIT_DIR = Path(__file__).resolve().parents[1]
#: The folder ``cendat`` is imported from here (``src`` or site-packages).
PACKAGE_ROOT = Path(cendat.__file__).resolve().parents[1]

PROBE = (
    "import socket, sys\n"
    "def refuse(*a, **k):\n"
    "    raise OSError('the hash-seed probe must not use the network')\n"
    "socket.socket.connect = refuse\n"
    "socket.create_connection = refuse\n"
    "socket.getaddrinfo = refuse\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from helper.recorded import seed_probe\n"
    "sys.stdout.write(seed_probe())\n"
)


def run_probe(seed: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k.upper() != "CENSUS_API_KEY"}
    env["PYTHONHASHSEED"] = seed
    paths = [str(PACKAGE_ROOT)] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join(paths)
    done = subprocess.run([sys.executable, "-c", PROBE, str(UNIT_DIR)], env=env, capture_output=True, timeout=TIMEOUT,
                          cwd=str(UNIT_DIR))
    stderr = done.stderr.decode("utf-8", "replace")
    assert done.returncode == 0, f"seed {seed}: exit {done.returncode}\n{stderr[-3000:]}"
    return json.loads(done.stdout.decode("utf-8"))


def test_the_same_query_under_different_hash_seeds_plans_and_returns_the_same():
    outputs = {seed: run_probe(seed) for seed in SEEDS}
    first = outputs[SEEDS[0]]
    # What the probe holds, so that an empty probe cannot pass.
    tracts = first["tracts_of_one_county"]
    assert len(tracts["rows"]) == 1 and len(tracts["rows"][0]) == 145
    assert tracts["result_columns"] == ["B01001_001E", "state", "county", "tract"]
    assert first["counties_with_names_identifiers_and_attributes"]["columns"] == [
        ["B01001_001E", "B01001_001EA", "B01001_001M", "B01001_001MA", "NAME", "GEO_ID", "state", "county"]]
    assert len(first["counties_of_two_states"]["requests"]) == 2
    for seed, output in outputs.items():
        assert output == first, f"seed {seed} differs from seed {SEEDS[0]}"
