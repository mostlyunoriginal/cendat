"""Fail if a secret value appears in any file under the given directories.

Usage:
    python scan_for_key.py [--env-var NAME] DIR [DIR ...]

The secret is read from the environment variable NAME (default
CENSUS_API_KEY). It is never printed: on a hit, only the paths of the files
that contain it are reported. The match is case-insensitive and byte-wise, so
it covers HTML, notebook JSON, JavaScript search indexes and binary files.
Symlinks to regular files are scanned; directory symlinks are not followed.

Exit status:
    0  no file contains the secret
    1  the secret was found (the offending files are listed)
    2  the scan could not run: the variable is unset, empty or implausibly
       short, or a directory is missing. The scan fails closed, because a scan
       without a key would pass every time.
"""

import argparse
import os
import sys
from pathlib import Path

MIN_SECRET_LENGTH = 8
CHUNK_SIZE = 1 << 20


def file_contains(path: Path, needle: bytes) -> bool:
    """Return True if ``needle`` (lower-case bytes) occurs in the file."""
    overlap = len(needle) - 1
    tail = b""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                return False
            window = tail + chunk.lower()
            if needle in window:
                return True
            tail = window[-overlap:] if overlap else b""


def scan(roots, secret: str):
    """Return the sorted list of files under ``roots`` that contain ``secret``.

    A symlink whose target is a regular file is scanned (the hit is reported
    under the link's path). Directory symlinks are not followed, so a link
    loop cannot make the walk recurse, and broken links, devices and FIFOs
    are skipped.
    """
    needle = secret.lower().encode("utf-8")
    hits = []
    for root in roots:
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
            for name in filenames:
                path = Path(dirpath) / name
                # is_file() follows a symlink: True only for a regular-file target.
                if not path.is_file():
                    continue
                if file_contains(path, needle):
                    hits.append(path)
    return sorted(hits)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env-var", default="CENSUS_API_KEY")
    parser.add_argument("dirs", nargs="+", type=Path)
    args = parser.parse_args(argv)

    secret = os.environ.get(args.env_var, "").strip()
    if not secret:
        print(
            f"key scan: {args.env_var} is not set or empty; refusing to report "
            "a clean scan without a key to scan for.",
            file=sys.stderr,
        )
        return 2
    if len(secret) < MIN_SECRET_LENGTH:
        print(
            f"key scan: {args.env_var} is shorter than {MIN_SECRET_LENGTH} "
            "characters, which is not a plausible key; refusing to scan.",
            file=sys.stderr,
        )
        return 2

    missing = [d for d in args.dirs if not d.is_dir()]
    if missing:
        for d in missing:
            print(f"key scan: directory not found: {d}", file=sys.stderr)
        return 2

    hits = scan(args.dirs, secret)
    if hits:
        print(
            f"key scan: the value of {args.env_var} was found in {len(hits)} file(s):",
            file=sys.stderr,
        )
        for path in hits:
            print(f"  {path}", file=sys.stderr)
        return 1

    print(
        f"key scan: clean ({args.env_var} not found under "
        f"{', '.join(str(d) for d in args.dirs)})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
