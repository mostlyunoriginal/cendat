"""Unpack a built artifact into a fresh folder, run it in smoke mode, check the report.

Usage:

    python packaging/run_smoke.py ARTIFACT --report REPORT.json [--timeout SECONDS] [--workdir DIR]

ARTIFACT is the .dmg (macOS), .zip (Windows) or .tar.gz (Linux stand-in) made
by build.py. The app is run from the unpacked copy, as a user would run it,
not from the build folder. The JSON report is printed. Exit status is 0 only
when the app exited 0, the report says it ran from a packaged build, and the
window, fetch and export steps are ok.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path

NAME = "cendat"
REQUIRED = ("window", "fetch", "export")
WATCHDOG_EXIT = 86  # cendat_gui.watchdog.WATCHDOG_EXIT: the app's hang guard fired


def log(message: str) -> None:
    print(f"[smoke] {message}", flush=True)


def run_with_retry(cmd: list[str], *, tries: int = 3, delay: float = 5.0) -> None:
    """For hdiutil, which on CI runners sometimes fails with "Resource busy"."""
    for attempt in range(1, tries + 1):
        log("$ " + " ".join(cmd))
        completed = subprocess.run(cmd, check=False)
        if completed.returncode == 0:
            return
        if attempt == tries:
            raise subprocess.CalledProcessError(completed.returncode, cmd)
        log(f"attempt {attempt} of {tries} failed (exit {completed.returncode}); retrying in {delay:g} s")
        time.sleep(delay)


def detach(mount: Path) -> None:
    """Detach the dmg if it is mounted; never raises."""
    if not os.path.ismount(mount):
        return
    try:
        run_with_retry(["hdiutil", "detach", str(mount)])
    except subprocess.CalledProcessError:
        subprocess.run(["hdiutil", "detach", "-force", str(mount)], check=False)


def unpack(artifact: Path, dest: Path) -> Path:
    """Unpack and return the path of the app's executable."""
    suffixes = "".join(artifact.suffixes[-2:])
    if artifact.suffix == ".dmg":
        mount = dest / "mnt"
        mount.mkdir()
        # The app is copied out and the image detached before the app runs, as
        # a user would install it; the finally detaches after any failure too.
        try:
            run_with_retry(["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", str(mount), str(artifact)])
            subprocess.run(["ditto", str(mount / f"{NAME}.app"), str(dest / f"{NAME}.app")], check=True)
        finally:
            detach(mount)
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(dest / f"{NAME}.app")], check=True)
        return dest / f"{NAME}.app" / "Contents" / "MacOS" / NAME
    if artifact.suffix == ".zip":
        with zipfile.ZipFile(artifact) as archive:
            archive.extractall(dest)
        return dest / NAME / f"{NAME}.exe"
    if suffixes == ".tar.gz":
        with tarfile.open(artifact) as archive:
            archive.extractall(dest, filter="tar")
        return dest / NAME / NAME
    raise SystemExit(f"unknown artifact type: {artifact.name}")


def check(report: dict) -> list[str]:
    problems = []
    if report.get("frozen") is not True:
        problems.append("the report does not say it ran from a packaged build")
    steps = report.get("steps", {})
    for name in REQUIRED:
        step = steps.get(name, {})
        if step.get("ok") is not True:
            problems.append(f"{name} failed: {step.get('error')}: {step.get('message')}")
    keychain = steps.get("keychain", {})
    log(f"keychain step (informational): {keychain.get('status')} via {keychain.get('backend')}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--workdir", type=Path, default=None, help="where to unpack (default: the system temp folder)")
    args = parser.parse_args(argv)

    report_path = args.report.resolve()
    report_path.unlink(missing_ok=True)
    Path(f"{report_path}.hang.txt").unlink(missing_ok=True)
    if args.workdir is not None:
        args.workdir.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    returncode: int | None = None
    with tempfile.TemporaryDirectory(prefix="cendat-smoke-", dir=args.workdir, ignore_cleanup_errors=True) as tmp:
        exe = unpack(args.artifact.resolve(), Path(tmp))
        if not exe.is_file():
            raise SystemExit(f"executable not found after unpacking: {exe}")
        log(f"running {exe} --smoke {report_path}")
        # subprocess waits for a windowed (GUI-subsystem) .exe as well.
        # The app's own watchdog (90 s) prints every thread's stack and exits
        # with WATCHDOG_EXIT; this timeout is only the last resort.
        output = ""
        try:
            completed = subprocess.run(
                [str(exe), "--smoke", str(report_path)],
                timeout=args.timeout, check=False, capture_output=True, text=True, errors="replace",
            )
            returncode = completed.returncode
            output = (completed.stdout or "") + (completed.stderr or "")
            log(f"exit status {returncode}")
            if returncode == WATCHDOG_EXIT:
                problems.append("the app hung: its watchdog dumped every thread's stack (see the app output)")
        except subprocess.TimeoutExpired as exc:  # subprocess.run kills the app first
            problems.append(f"the app did not exit within {args.timeout:g} s")
            output = _text(exc.stdout) + _text(exc.stderr)
        _print_block("app output (stdout and stderr)", output)
        hang_file = Path(f"{report_path}.hang.txt")
        if hang_file.is_file():
            problems.append("the app hung: its watchdog dumped every thread's stack (see the hang dump)")
            _print_block(f"hang dump {hang_file.name}", hang_file.read_text(encoding="utf-8", errors="replace"))

    if report_path.is_file():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        print(json.dumps(report, indent=2), flush=True)
        problems += check(report)
    else:
        problems.append("no report was written")
    if returncode not in (0, None, WATCHDOG_EXIT):
        problems.append(f"the app exited with status {returncode}")
    for problem in problems:
        log(f"FAIL: {problem}")
    if not problems:
        log("PASS")
    _summary(problems, report_path)
    return 1 if problems else 0


def _text(data: bytes | str | None) -> str:
    if data is None:
        return ""
    return data if isinstance(data, str) else data.decode("utf-8", "replace")


def _print_block(title: str, text: str) -> None:
    text = text.strip()
    log(f"--- {title}: {'(empty)' if not text else ''}")
    if text:
        print(text, flush=True)
        log(f"--- end of {title}")


def _summary(problems: list[str], report_path: Path) -> None:
    """Add the result, and the keychain outcome, to the GitHub job summary."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    keychain = ""
    if report_path.is_file():
        step = json.loads(report_path.read_text(encoding="utf-8")).get("steps", {}).get("keychain", {})
        keychain = f"\n\nKeychain (informational): {step.get('status')} via {step.get('backend')}"
        if step.get("status") != "ok":
            where = f"{step['operation']}: " if step.get("operation") else ""
            keychain += f" ({where}{step.get('message')})"
    lines = "\n".join(f"- {p}" for p in problems)
    result = "PASS" if not problems else f"FAIL\n\n{lines}"
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(f"### Packaged smoke test\n\n{result}{keychain}\n")


if __name__ == "__main__":
    sys.exit(main())
