"""Assert that the built sdist and wheel contain only what should ship.

Usage:
    python check_dist_contents.py DIST_DIR

DIST_DIR must hold exactly one ``*.tar.gz`` sdist and one ``*.whl`` wheel.

sdist: every member lives under the single top-level ``<name>-<version>/``
directory and is one of ``src/cendat/**``, ``tests/unit/**``,
``tests/conftest.py`` (so the shipped unit tests run as they do in the
checkout), ``pytest.ini``, ``README.md``, ``LICENSE``, ``pyproject.toml``,
``PKG-INFO``, ``.gitignore`` (hatchling always adds it) or ``CHANGELOG.md``.
Nothing else under ``tests/`` may ship: ``tests/tools`` and
``tests/integration`` stay out.

wheel: every member is under ``cendat/`` or ``cendat-<version>.dist-info/``.

In both, compiled files and ``__pycache__`` directories are rejected, as are
absolute paths, ``..`` components, links, device files and duplicate members
(hatchling before 1.19 wrote README.md and LICENSE into the sdist twice).

Exit status: 0 when both archives pass, 1 otherwise (offending paths listed).
"""

import re
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

PACKAGE = "cendat"

SDIST_FILES = {
    "pytest.ini",
    "README.md",
    "LICENSE",
    "pyproject.toml",
    "PKG-INFO",
    ".gitignore",
    "CHANGELOG.md",
    "tests/conftest.py",
}
SDIST_TREES = ("src/cendat/", "tests/unit/")
SDIST_REQUIRED = {"pyproject.toml", "PKG-INFO", "src/cendat/__init__.py"}

WHEEL_REQUIRED_PACKAGE = f"{PACKAGE}/__init__.py"
DIST_INFO = re.compile(rf"^{PACKAGE}-[^/]+\.dist-info/")


def _unsafe(path: str) -> bool:
    pure = PurePosixPath(path)
    return pure.is_absolute() or ".." in pure.parts or "\\" in path


def _compiled(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return "__pycache__" in parts or path.endswith((".pyc", ".pyo", ".pyd"))


def _duplicates(kind, names):
    counts = {}
    for name in names:
        counts[name] = counts.get(name, 0) + 1
    return [f"{kind}: duplicate member {n}" for n, c in sorted(counts.items()) if c > 1]


def check_sdist_members(members):
    """Return a list of problems for sdist members given as (name, is_file)."""
    problems = []
    names = [name for name, _ in members]
    tops = {PurePosixPath(n).parts[0] for n in names if n}
    if len(tops) != 1:
        return [f"sdist: expected one top-level directory, found {sorted(tops)}"]
    top = tops.pop()
    if not top.startswith(f"{PACKAGE}-"):
        problems.append(f"sdist: unexpected top-level directory {top!r}")

    problems += _duplicates("sdist", names)
    seen = set()
    for name, is_file in members:
        if _unsafe(name):
            problems.append(f"sdist: unsafe path {name}")
            continue
        rel = name[len(top) + 1 :] if name.startswith(top + "/") else ""
        if not is_file:
            # Directory entries are fine if they lie on an allowed path.
            if rel == "" or any(
                t.startswith(rel.rstrip("/") + "/") or rel.startswith(t)
                for t in SDIST_TREES
            ):
                continue
            problems.append(f"sdist: unexpected entry {name}")
            continue
        seen.add(rel)
        if _compiled(rel):
            problems.append(f"sdist: compiled file {name}")
        elif rel not in SDIST_FILES and not rel.startswith(SDIST_TREES):
            problems.append(f"sdist: unexpected path {name}")
    for required in sorted(SDIST_REQUIRED - seen):
        problems.append(f"sdist: missing {required}")
    return problems


def check_wheel_members(names):
    """Return a list of problems for wheel member names."""
    problems = _duplicates("wheel", names)
    for name in names:
        if name.endswith("/"):
            continue
        if _unsafe(name):
            problems.append(f"wheel: unsafe path {name}")
        elif _compiled(name):
            problems.append(f"wheel: compiled file {name}")
        elif not (name.startswith(f"{PACKAGE}/") or DIST_INFO.match(name)):
            problems.append(f"wheel: unexpected path {name}")
    if WHEEL_REQUIRED_PACKAGE not in names:
        problems.append(f"wheel: missing {WHEEL_REQUIRED_PACKAGE}")
    if not any(DIST_INFO.match(n) and n.endswith("/METADATA") for n in names):
        problems.append("wheel: missing dist-info METADATA")
    return problems


def read_sdist(path: Path):
    problems = []
    members = []
    with tarfile.open(path, "r:gz") as tar:
        for member in tar.getmembers():
            if not (member.isfile() or member.isdir()):
                problems.append(f"sdist: link or special file {member.name}")
                continue
            members.append((member.name, member.isfile()))
    return problems + check_sdist_members(members)


def read_wheel(path: Path):
    with zipfile.ZipFile(path) as wheel:
        return check_wheel_members(wheel.namelist())


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 1
    dist = Path(argv[0])
    sdists = sorted(dist.glob("*.tar.gz"))
    wheels = sorted(dist.glob("*.whl"))
    problems = []
    if len(sdists) != 1:
        problems.append(f"expected one sdist in {dist}, found {len(sdists)}")
    if len(wheels) != 1:
        problems.append(f"expected one wheel in {dist}, found {len(wheels)}")
    if not problems:
        problems += read_sdist(sdists[0])
        problems += read_wheel(wheels[0])

    if problems:
        print("dist contents check FAILED:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    print(f"dist contents check passed: {sdists[0].name}, {wheels[0].name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
