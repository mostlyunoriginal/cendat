"""Check that a release tag names the version in pyproject.toml.

Usage:
    python check_release_tag.py TAG [PYPROJECT]

The tag must be exactly ``v`` followed by ``[project] version`` from
PYPROJECT (default: ``pyproject.toml`` in the current directory); for
example tag ``v0.9.0`` for version ``0.9.0``. The comparison is exact text:
no normalization, no prefix or suffix matching, so ``0.9.0``, ``v0.9.1`` and
``v0.9.0rc1`` are all rejected for version ``0.9.0``.

Standard library only. Reads pyproject.toml with ``tomllib`` (Python 3.11+)
and falls back to a minimal line parse of the ``[project]`` table otherwise.

Exit status: 0 when the tag matches, 1 when it does not or the version cannot
be read (the message names both the tag and the version).
"""

import re
import sys
from pathlib import Path

# A plain PEP 440 public version as written in pyproject.toml; anything else
# (empty, whitespace, quotes, shell metacharacters) is refused outright.
VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?$")


def _version_without_tomllib(text):
    in_project = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_project = line == "[project]"
            continue
        if in_project:
            match = re.match(r"""^version\s*=\s*(["'])(.*?)\1\s*(#.*)?$""", line)
            if match:
                return match.group(2)
    return None


def read_version(pyproject):
    """Return ``[project] version`` from the file at *pyproject*, or None."""
    text = Path(pyproject).read_text(encoding="utf-8")
    try:
        import tomllib
    except ModuleNotFoundError:  # Python < 3.11
        return _version_without_tomllib(text)
    version = tomllib.loads(text).get("project", {}).get("version")
    return version if isinstance(version, str) else None


def check(tag, version):
    """Return a problem message, or None when *tag* names *version*."""
    if not version or not VERSION_RE.match(version):
        return (
            f"release tag check FAILED: could not read a plain version from "
            f"pyproject.toml (found {version!r}); tag is {tag!r}"
        )
    expected = f"v{version}"
    if tag != expected:
        return (
            f"release tag check FAILED: tag {tag!r} does not match version "
            f"{version!r} in pyproject.toml; expected tag {expected!r}"
        )
    return None


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (1, 2):
        print(__doc__, file=sys.stderr)
        return 1
    tag = argv[0]
    pyproject = argv[1] if len(argv) == 2 else "pyproject.toml"
    try:
        version = read_version(pyproject)
    except (OSError, ValueError) as exc:
        print(f"release tag check FAILED: cannot read {pyproject}: {exc}; tag is {tag!r}",
              file=sys.stderr)
        return 1
    problem = check(tag, version)
    if problem:
        print(problem, file=sys.stderr)
        return 1
    print(f"release tag check passed: tag {tag!r} matches version {version!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
