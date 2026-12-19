"""Build, sign and package the desktop app with PyInstaller.

Usage (from the gui/ folder, inside its environment):

    python packaging/build.py [STAGE ...] [--out DIR]

Stages run in this order; with no stage given, all of them run:

    build     PyInstaller one-folder build (a .app bundle on macOS); on macOS
              the bundle is then ad-hoc signed (codesign --force --deep -s -).
    sign      Sign with a real identity. Runs only when the signing variables
              below are set; otherwise logs that it was skipped and succeeds.
    package   macOS: a .dmg holding the .app. Windows: a .zip of the folder.
              Linux (a local stand-in only): a .tar.gz of the folder.
    notarize  macOS only: notarize and staple the .dmg. Runs only when the
              notarization variables are set; otherwise skipped with a log line.

Output goes to --out (default: gui/.build). The path of the final artifact is
written to <out>/artifact.txt and, under GitHub Actions, to $GITHUB_OUTPUT as
`artifact`.

Signing variables (all optional; none is needed for an unsigned build)
  macOS:   MACOS_CERT_P12_BASE64, MACOS_CERT_PASSWORD, MACOS_SIGN_IDENTITY
           (e.g. "Developer ID Application: Name (TEAMID)")
  notary:  APPLE_ID, APPLE_TEAM_ID, APPLE_APP_PASSWORD (app-specific password)
  Windows: WINDOWS_CERT_PFX_BASE64, WINDOWS_CERT_PASSWORD
"""

from __future__ import annotations

import argparse
import base64
import glob
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SPEC = HERE / "cendat-gui.spec"
NAME = "cendat"
STAGES = ("build", "sign", "package", "notarize")
TIMESTAMP_URL_WINDOWS = "http://timestamp.digicert.com"
# The app's macOS minimum; LSMinimumSystemVersion in cendat-gui.spec matches.
# Nothing in the build compiles code today, but anything that does will target it.
MACOS_DEPLOYMENT_TARGET = "15.0"


def log(message: str) -> None:
    print(f"[build] {message}", flush=True)


def run(cmd: list[str], *, secret_args: tuple[str, ...] = ()) -> None:
    shown = " ".join("***" if part in secret_args else part for part in cmd)
    log(f"$ {shown}")
    subprocess.run(cmd, check=True)


def run_with_retry(cmd: list[str], *, tries: int = 3, delay: float = 5.0) -> None:
    """For hdiutil, which on CI runners sometimes fails with "Resource busy"."""
    for attempt in range(1, tries + 1):
        try:
            run(cmd)
            return
        except subprocess.CalledProcessError as exc:
            if attempt == tries:
                raise
            log(f"attempt {attempt} of {tries} failed (exit {exc.returncode}); retrying in {delay:g} s")
            time.sleep(delay)


def version() -> str:
    text = (ROOT / "src" / "cendat_gui" / "__init__.py").read_text(encoding="utf-8")
    return re.search(r'^__version__ = "([^"]+)"', text, re.M).group(1)


def platform_tag() -> str:
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)
    system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    return f"{system}-{arch}"


def have(*names: str) -> bool:
    return all(os.environ.get(name) for name in names)


class Paths:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.dist = out / "dist"
        self.work = out / "work"
        self.folder = self.dist / NAME  # one-folder build
        self.app = self.dist / f"{NAME}.app"  # macOS bundle
        stem = f"{NAME}-{version()}-{platform_tag()}"
        self.dmg = out / f"{stem}.dmg"
        self.zip = out / f"{stem}.zip"
        self.tgz = out / f"{stem}.tar.gz"


# -- stages -------------------------------------------------------------------


def stage_build(p: Paths) -> None:
    if sys.platform == "darwin":
        os.environ["MACOSX_DEPLOYMENT_TARGET"] = MACOS_DEPLOYMENT_TARGET
        log(f"MACOSX_DEPLOYMENT_TARGET={MACOS_DEPLOYMENT_TARGET}")
    for path in (p.dist, p.work):
        shutil.rmtree(path, ignore_errors=True)
    run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--distpath", str(p.dist), "--workpath", str(p.work), str(SPEC),
    ])
    if sys.platform == "darwin":
        if not p.app.is_dir():
            raise SystemExit(f"expected bundle not found: {p.app}")
        run(["codesign", "--force", "--deep", "-s", "-", str(p.app)])
        run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(p.app)])
        log(f"ad-hoc signed {p.app}")
    elif not p.folder.is_dir():
        raise SystemExit(f"expected folder not found: {p.folder}")


def stage_sign(p: Paths) -> None:
    if sys.platform == "darwin":
        needed = ("MACOS_CERT_P12_BASE64", "MACOS_CERT_PASSWORD", "MACOS_SIGN_IDENTITY")
        if not have(*needed):
            log("real signing skipped: macOS signing variables are not set (the bundle stays ad-hoc signed)")
            return
        _sign_macos(p)
    elif sys.platform == "win32":
        if not have("WINDOWS_CERT_PFX_BASE64", "WINDOWS_CERT_PASSWORD"):
            log("real signing skipped: Windows signing variables are not set (the app stays unsigned)")
            return
        _sign_windows(p)
    else:
        log("real signing skipped: not a release platform")


def _sign_macos(p: Paths) -> None:
    password = os.environ["MACOS_CERT_PASSWORD"]
    identity = os.environ["MACOS_SIGN_IDENTITY"]
    keychain_password = secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory() as tmp:
        cert = Path(tmp) / "cert.p12"
        cert.write_bytes(base64.b64decode(os.environ["MACOS_CERT_P12_BASE64"]))
        keychain = str(Path(tmp) / "signing.keychain-db")
        run(["security", "create-keychain", "-p", keychain_password, keychain], secret_args=(keychain_password,))
        try:
            run(["security", "set-keychain-settings", "-lut", "21600", keychain])
            run(["security", "unlock-keychain", "-p", keychain_password, keychain], secret_args=(keychain_password,))
            run(
                ["security", "import", str(cert), "-k", keychain, "-P", password, "-T", "/usr/bin/codesign"],
                secret_args=(password,),
            )
            run(
                ["security", "set-key-partition-list", "-S", "apple-tool:,apple:", "-s",
                 "-k", keychain_password, keychain],
                secret_args=(keychain_password,),
            )
            run(["security", "list-keychains", "-d", "user", "-s", keychain, "login.keychain-db"])
            run([
                "codesign", "--force", "--deep", "--options", "runtime", "--timestamp",
                "--keychain", keychain, "-s", identity, str(p.app),
            ])
            run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(p.app)])
        finally:
            subprocess.run(["security", "delete-keychain", keychain], check=False)
    log(f"signed {p.app} with a Developer ID identity")


def _signtool() -> str:
    found = shutil.which("signtool")
    if found:
        return found
    pattern = r"C:\Program Files (x86)\Windows Kits\10\bin\*\x64\signtool.exe"
    candidates = sorted(glob.glob(pattern))
    if not candidates:
        raise SystemExit("signtool.exe not found")
    return candidates[-1]


def _sign_windows(p: Paths) -> None:
    password = os.environ["WINDOWS_CERT_PASSWORD"]
    exe = p.folder / f"{NAME}.exe"
    with tempfile.TemporaryDirectory() as tmp:
        pfx = Path(tmp) / "cert.pfx"
        pfx.write_bytes(base64.b64decode(os.environ["WINDOWS_CERT_PFX_BASE64"]))
        run(
            [_signtool(), "sign", "/f", str(pfx), "/p", password, "/fd", "SHA256",
             "/tr", TIMESTAMP_URL_WINDOWS, "/td", "SHA256", str(exe)],
            secret_args=(password,),
        )
    run([_signtool(), "verify", "/pa", str(exe)])
    log(f"signed {exe}")


def stage_package(p: Paths) -> Path:
    if sys.platform == "darwin":
        p.dmg.unlink(missing_ok=True)
        with tempfile.TemporaryDirectory(dir=p.out) as staging:
            run(["ditto", str(p.app), str(Path(staging) / p.app.name)])
            os.symlink("/Applications", Path(staging) / "Applications")
            run_with_retry([
                "hdiutil", "create", "-volname", NAME, "-srcfolder", staging,
                "-fs", "HFS+", "-format", "UDZO", "-ov", str(p.dmg),
            ])
        artifact = p.dmg
    elif sys.platform == "win32":
        p.zip.unlink(missing_ok=True)
        shutil.make_archive(str(p.zip.with_suffix("")), "zip", root_dir=p.dist, base_dir=NAME)
        artifact = p.zip
    else:
        p.tgz.unlink(missing_ok=True)
        with tarfile.open(p.tgz, "w:gz") as tar:
            tar.add(p.folder, arcname=NAME)
        artifact = p.tgz
    size = artifact.stat().st_size / 1_000_000
    log(f"packaged {artifact} ({size:.1f} MB)")
    report_sizes(p, artifact)
    (p.out / "artifact.txt").write_text(str(artifact) + "\n", encoding="utf-8")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"artifact={artifact}\n")
    return artifact


def tree_size(path: Path) -> int:
    """Bytes on disk under path; links are counted as links, not followed."""
    if path.is_symlink() or not path.is_dir():
        return path.lstat().st_size
    total = 0
    for folder, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            total += (Path(folder) / name).lstat().st_size
    return total


def report_sizes(p: Paths, artifact: Path) -> None:
    """Log what the app weighs, and add it to the GitHub job summary."""
    bundle = p.app if sys.platform == "darwin" else p.folder
    # Where PyInstaller puts the payload: _internal/ next to the executable;
    # in a .app, Contents/Frameworks (binaries) and Contents/Resources (data),
    # cross-linked. Links are counted as links, so nothing is counted twice.
    if sys.platform == "darwin":
        payloads = [bundle / "Contents" / "Frameworks", bundle / "Contents" / "Resources"]
    else:
        payloads = [bundle / "_internal"]
    mb = 1_000_000
    lines = [
        f"unpacked bundle {bundle.name}: {tree_size(bundle) / mb:.1f} MB",
        f"artifact {artifact.name}: {artifact.stat().st_size / mb:.1f} MB",
    ]
    entries = sorted(
        (tree_size(e), f"{folder.name}/{e.name}")
        for folder in payloads
        if folder.is_dir()
        for e in folder.iterdir()
    )[::-1]
    lines.append(f"ten largest of {len(entries)} entries in {', '.join(f.name + '/' for f in payloads)}:")
    lines += [f"  {size / mb:8.1f} MB  {name}" for size, name in entries[:10]]
    for line in lines:
        log(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"### Size ({platform_tag()})\n\n```\n" + "\n".join(lines) + "\n```\n")


def stage_notarize(p: Paths) -> None:
    if sys.platform != "darwin":
        log("notarization skipped: macOS only")
        return
    if not have("APPLE_ID", "APPLE_TEAM_ID", "APPLE_APP_PASSWORD", "MACOS_SIGN_IDENTITY"):
        log("notarization skipped: notarization variables are not set (Gatekeeper will warn on first open)")
        return
    password = os.environ["APPLE_APP_PASSWORD"]
    run(
        ["xcrun", "notarytool", "submit", str(p.dmg), "--apple-id", os.environ["APPLE_ID"],
         "--team-id", os.environ["APPLE_TEAM_ID"], "--password", password, "--wait"],
        secret_args=(password,),
    )
    run(["xcrun", "stapler", "staple", str(p.dmg)])
    log(f"notarized and stapled {p.dmg}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stages", nargs="*", metavar="STAGE", help=f"any of: {', '.join(STAGES)}")
    parser.add_argument("--out", type=Path, default=ROOT / ".build")
    args = parser.parse_args(argv)
    unknown = sorted(set(args.stages) - set(STAGES))
    if unknown:
        parser.error(f"unknown stage(s): {', '.join(unknown)}")
    stages = args.stages or list(STAGES)
    paths = Paths(args.out.resolve())
    paths.out.mkdir(parents=True, exist_ok=True)
    for stage in STAGES:
        if stage in stages:
            log(f"--- {stage} ---")
            globals()[f"stage_{stage}"](paths)
    return 0


if __name__ == "__main__":
    sys.exit(main())
