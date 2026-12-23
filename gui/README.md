# cendat-gui (developer notes)

`cendat-gui` is the desktop app for [cendat](https://github.com/mostlyunoriginal/cendat),
built with PySide6 (Qt for Python) and shipped as a separate distribution. It depends on
the `cendat` package (the engine), which in development and CI is this repository's own,
installed editable (`[tool.uv.sources]` in `pyproject.toml`).

What is here is the app's structure, thin but complete from launch to a table on screen:
one window with tabs; each tab's home screen (recent, saved and sample queries) and its
page (the query, read-only for now; Run, Cancel and "Retry what failed"; progress; the
results strip with a Table and a Log panel); the key dialog; the About dialog; the
session restored at the next start; dark and light themes. The query builder, the
assistant, the map, tabulation, exports and the library come later, each into the
structure already here.

`--demo` shows the app on sample data from the engine's test kit (a fake Census API): no
network, no keychain, a throwaway data folder. Until the engine offers its real-API
constructor, a run without `--demo` says so.

## Structure

Modules are **plain** (no Qt, directly or through another module) or **Qt**; the list is
in `tests/test_layering.py`, which checks it. The rules the code follows:

- **One context** (`context.py`): the engine, the store's parts, the key provider, the
  job runner, the log and the tabs, made once at start and closed at exit.
- **One job runner** (`jobs.py`): everything that can block (results loaded, saved and
  closed; the session restored; files read; runs started and retried) runs on its pool,
  never on the window's thread. A reserved lane serves the table's page fetches. Workers
  never emit a Qt signal: they queue the outcome and ask for one wake-up.
- **Tabs** (`tabs.py`) hold each tab's controller (`controller.py`), its run log and its
  state; the session is written on every change.
- **Widgets never hold a run or a result**; panels are refreshed with the controller's
  update after each drain (`results/`).
- **The theme is data** (`theme/tokens.py`); `theme/apply.py` makes the palette and the
  style sheet. No widget writes a colour, a size or a font.
- **The key** stays in the key provider and the engine's credential; the log is
  key-guarded (`applog.py`).

`tools/screenshots.py` writes pictures of every main state in both themes from the demo.

**Only the Qt the app needs.** The app depends on `PySide6-Essentials`, not the `PySide6`
meta-package (which adds the Qt add-ons, some of them GPL-only). After a build,
`packaging/inventory.py` lists every Qt module, plugin and library in the bundle and
fails on anything not on its allowlist or from Qt's GPL-only modules; the build workflow
runs it on every system and keeps the listing. An environment made before this change
needs `uv sync --reinstall-package pyside6-essentials` once: removing the meta-package
takes a file it shares with Essentials.

## Placeholders to decide before any release

The bundle identifier (`io.github.mostlyunoriginal.cendat`, in
`packaging/cendat-gui.spec`) and the keychain service name (`cendat-gui`, in
`src/cendat_gui/keychain.py`) are **placeholders** in this proof. Saved API keys, and
later the app's settings, hang off them: changing either after a release strands what
users have already saved. Decide both before the first release.

## Layout

| Path | What |
|---|---|
| `src/cendat_gui/app.py` | Entry point and command line (`--demo`, `--smoke`, files to open) |
| `src/cendat_gui/context.py`, `jobs.py`, `tabs.py`, `controller.py` | The plain core |
| `src/cendat_gui/shell/` | The window, the home screen, a tab's page, the dialogs |
| `src/cendat_gui/results/` | The results panels (Table, Log) and the progress line |
| `src/cendat_gui/workbench/` | The query pane |
| `src/cendat_gui/theme/` | The theme's tokens and how they are applied |
| `src/cendat_gui/store/` | What the app keeps on disk, and the key provider |
| `src/cendat_gui/demo.py`, `samples.py` | The demo's scenario; the sample queries |
| `src/cendat_gui/fetch.py`, `keychain.py`, `export.py`, `info.py`, `smoke.py` | The smoke run's steps |
| `packaging/` | PyInstaller spec, build, package and smoke-test scripts |
| `tools/screenshots.py` | Pictures of the app from the demo |
| `tests/` | Unit tests (offline), offscreen window tests |

## Develop

The app has its own lock file, separate from the `cendat` package at the repository
root. From this folder:

```bash
uv sync --locked --group dev          # app + pytest + PyInstaller, from gui/uv.lock
uv run --locked python -m cendat_gui  # open the window
uv run --locked python -m cendat_gui --demo  # on sample data: no network, no keychain
QT_QPA_PLATFORM=offscreen uv run --locked python -m pytest -q
```

On Linux, opening a real window needs the usual X11 / Wayland libraries for Qt
(for example `libxcb-cursor0`); the tests and smoke mode use Qt's offscreen platform and
do not.

## Smoke mode

```bash
cendat-gui --smoke report.json                 # installed entry point
python -m cendat_gui --smoke report.json       # from source
cendat.app/Contents/MacOS/cendat --smoke r.json  # packaged, macOS
cendat\cendat.exe --smoke r.json               # packaged, Windows
```

Smoke mode shows no window (it forces `QT_QPA_PLATFORM=offscreen`). It constructs the
main window over the demo's context without showing it, and closes it as the app does, fetches the catalog (30-second limit), stores, reads back
and deletes a random throwaway value in the keychain under a random account name, and
exports a CSV to a temporary folder. It then writes a JSON report: each step's result
(`ok`, or the error class and message), the versions, the certificate bundle path, and
whether the app ran from a packaged build (`frozen`). The exit status is 0 only if the
window, fetch and export steps succeeded. An unavailable keychain is reported
(`"status": "unavailable"`), as is one that does not answer within 15 seconds
(`"status": "timed_out"`, with the `operation` it was waiting on), or an error; none of
these fails the run. The report never contains the throwaway value.

A smoke run cannot hang: after 90 seconds (a normal run takes under 10) a watchdog
prints every thread's stack to stderr (to `<report>.hang.txt` when the build has no
stderr, as a windowed Windows build does) and exits with status **86**, which no other
outcome uses; once the report is written the process ends at once, whatever threads
are still blocked. Smoke mode also prints a timestamped line to stderr before and after
each step, and the report records each step's `step_seconds`, the window step's
`qt_import_seconds` and `written_at`. Qt is loaded only by the window step.
`packaging/run_smoke.py` prints the app's output and any hang dump.

Use it to check a downloaded build on a real machine: run the packaged executable with
`--smoke` and read the report.

## Build

```bash
uv run --locked python packaging/build.py --out .build   # all stages
uv run --locked python packaging/run_smoke.py .build/cendat-<version>-<platform>.<ext> --report smoke.json
```

Stages (`build`, `sign`, `package`, `notarize`) can be run one at a time; see the
docstring of `packaging/build.py`. Output:

- **Windows**: a one-folder build (`cendat\cendat.exe` and `cendat\_internal\`), zipped
  as `cendat-<version>-windows-x64.zip`. Unsigned unless the Windows signing variables
  are set; SmartScreen will warn on first run.
- **macOS**: `cendat.app`, ad-hoc signed with `codesign --force --deep -s -`, in
  `cendat-<version>-macos-arm64.dmg`. Without a Developer ID signature and notarization,
  Gatekeeper blocks the first open of a downloaded copy: Control-click the app, choose
  Open, then Open again (on macOS 15 and later, allow it under System Settings > Privacy
  & Security), or remove the quarantine flag with
  `xattr -dr com.apple.quarantine /Applications/cendat.app`.
- **Linux**: a `.tar.gz` of the one-folder build, used only as a local stand-in for the
  two real targets.

Signing with a real identity and notarization run only when their variables are set
(listed in `packaging/build.py`); otherwise those stages log that they were skipped and
succeed. CI (`.github/workflows/gui-build.yml`) builds Windows x64 and macOS 15 and 26 on
every push to
`update/**` or `spike/**` that touches `gui/`, smoke-tests the unpacked zip / dmg (a unit-test failure still lets the
build, smoke test and uploads run, then fails the job at the end), logs
the unpacked and packed sizes and the largest entries of the bundle (also in the job
summary), and keeps the zip / dmg and the smoke report as workflow artifacts for 7 days.

PyInstaller choices: one-folder rather than one-file (faster start, nothing unpacked to a
temporary folder at each launch, fewer antivirus false positives), windowed (no console
on Windows; smoke mode writes its report to a file), UPX off (it damages Qt libraries),
no `argv_emulation` (arguments reach the app unchanged). `keyring`'s backends and
certifi's CA bundle are collected by the hooks that ship with PyInstaller and
pyinstaller-hooks-contrib.

## Supported operating systems

The app pins PySide6 6.12, which wraps Qt 6.12:

- **macOS**: **macOS 15 or later on Apple silicon, tested in CI on 15 and 26.** The
  bundle's `LSMinimumSystemVersion` and the build's deployment target are 15.0. (PySide6
  6.12 itself would allow less: its wheels are tagged `macosx_14_0` and Qt 6.12 lists
  macOS 14.4 or later, per
  [Qt 6.12 supported platforms](https://doc.qt.io/qt-6/supported-platforms.html).)
  An Intel build has not been made or tested.
- **Windows**: Qt 6.12 supports **Windows 10 (1809 or later) and Windows 11**, x64 (same
  page). Qt 6.12 is the last Qt release that supports Windows 10. The app targets
  Windows 11 x64.
- **Python**: 3.11 or later for development; the builds use Python 3.13.
