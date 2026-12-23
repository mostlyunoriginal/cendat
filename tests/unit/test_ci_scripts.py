"""Tests for the CI helper scripts under ``.github/scripts/``.

The scripts are not part of the package and are not shipped in the sdist, so
this module skips itself when they are absent (for example, when the unit
suite runs from an unpacked sdist).
"""

import importlib.util
import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / ".github" / "scripts"

if not SCRIPTS_DIR.is_dir():
    pytest.skip("CI scripts are not present in this tree", allow_module_level=True)

FAKE_KEY = "0123456789abcdef0123456789abcdef01234567"
ENV_VAR = "CENSUS_API_KEY"


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"ci_{name}", SCRIPTS_DIR / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scan_for_key = _load("scan_for_key")
check_dist_contents = _load("check_dist_contents")
smoke_no_extras = _load("smoke_no_extras")


# --- key scan ----------------------------------------------------------------


@pytest.fixture
def site(tmp_path):
    """A small built-site tree with no key in it."""
    root = tmp_path / "site"
    (root / "tutorials").mkdir(parents=True)
    (root / "index.html").write_text(
        "<html><body>cendat</body></html>", encoding="utf-8"
    )
    (root / "tutorials" / "page.html").write_text(
        "<p>key=REDACTED</p>", encoding="utf-8"
    )
    (root / "search_index.json").write_text(json.dumps({"docs": []}), encoding="utf-8")
    return root


def test_key_scan_passes_on_clean_tree(site, monkeypatch, capsys):
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    assert scan_for_key.main([str(site)]) == 0
    out, err = capsys.readouterr()
    assert "clean" in out
    assert FAKE_KEY not in out + err


def test_key_scan_finds_key_in_html(site, monkeypatch, capsys):
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    leaked = site / "tutorials" / "leak.html"
    leaked.write_text(
        f"<pre>GET https://api.census.gov/data?get=NAME&amp;key={FAKE_KEY}</pre>"
    )
    assert scan_for_key.main([str(site)]) == 1
    out, err = capsys.readouterr()
    assert str(leaked) in err
    assert "page.html" not in err
    assert FAKE_KEY not in out + err


def test_key_scan_finds_key_in_notebook_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    notebooks = tmp_path / "tutorials"
    notebooks.mkdir()
    cell = {
        "cell_type": "code",
        "source": ["cdh.get_data()"],
        "outputs": [
            {
                "output_type": "stream",
                "name": "stdout",
                "text": [f"❌ failed: {{'get': 'NAME', 'key': '{FAKE_KEY}'}}\n"],
            }
        ],
    }
    leaked = notebooks / "01_tutorial.ipynb"
    leaked.write_text(
        json.dumps({"cells": [cell], "nbformat": 4}, indent=1), encoding="utf-8"
    )
    (notebooks / "02_clean.ipynb").write_text(
        json.dumps({"cells": []}), encoding="utf-8"
    )
    assert scan_for_key.main([str(notebooks)]) == 1
    out, err = capsys.readouterr()
    assert "01_tutorial.ipynb" in err
    assert "02_clean.ipynb" not in err
    assert FAKE_KEY not in out + err


def test_key_scan_is_case_insensitive(site, monkeypatch):
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    (site / "upper.html").write_text(FAKE_KEY.upper(), encoding="utf-8")
    assert scan_for_key.main([str(site)]) == 1


def test_key_scan_finds_key_across_chunk_boundary(site, monkeypatch):
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    monkeypatch.setattr(scan_for_key, "CHUNK_SIZE", 16)
    (site / "big.js").write_text("x" * 37 + FAKE_KEY + "y" * 50, encoding="utf-8")
    assert scan_for_key.main([str(site)]) == 1


def _symlink(link, target, *, target_is_directory=False):
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:  # e.g. Windows without privilege
        pytest.skip(f"cannot create symlinks here: {exc}")


def test_key_scan_follows_a_symlink_to_a_regular_file(site, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    outside = tmp_path / "outside.js"
    outside.write_text(f"var k = '{FAKE_KEY}';", encoding="utf-8")
    link = site / "linked.js"
    _symlink(link, outside)
    assert scan_for_key.main([str(site)]) == 1
    out, err = capsys.readouterr()
    assert str(link) in err
    assert FAKE_KEY not in out + err


def test_key_scan_does_not_follow_directory_symlinks(site, monkeypatch, capsys):
    """A link back to the root must not make the walk loop, and a directory
    link's contents are not scanned through it."""
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    _symlink(site / "tutorials" / "loop", site, target_is_directory=True)
    assert scan_for_key.main([str(site)]) == 0
    assert "clean" in capsys.readouterr().out


def test_key_scan_skips_a_broken_symlink(site, tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    _symlink(site / "dangling.html", tmp_path / "does-not-exist.html")
    assert scan_for_key.main([str(site)]) == 0


@pytest.mark.parametrize("value", [None, "", "   ", "short"])
def test_key_scan_fails_closed_without_a_usable_key(site, monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv(ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(ENV_VAR, value)
    assert scan_for_key.main([str(site)]) == 2
    _, err = capsys.readouterr()
    assert ENV_VAR in err


def test_key_scan_fails_closed_on_missing_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ENV_VAR, FAKE_KEY)
    assert scan_for_key.main([str(tmp_path / "nope")]) == 2
    assert "not found" in capsys.readouterr().err


# --- dist contents check -----------------------------------------------------


def _write_sdist(path, names):
    with tarfile.open(path, "w:gz") as tar:
        for name in names:
            data = b"x"
            info = tarfile.TarInfo(f"cendat-0.8.1/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def _write_wheel(path, names):
    with zipfile.ZipFile(path, "w") as wheel:
        for name in names:
            wheel.writestr(name, "x")


GOOD_SDIST = [
    "src/cendat/__init__.py",
    "src/cendat/helper.py",
    "tests/unit/test_package_surface.py",
    "tests/unit/fixtures/a.json",
    "pytest.ini",
    "README.md",
    "LICENSE",
    "pyproject.toml",
    "PKG-INFO",
    ".gitignore",
]
GOOD_WHEEL = [
    "cendat/__init__.py",
    "cendat/helper.py",
    "cendat-0.8.1.dist-info/METADATA",
    "cendat-0.8.1.dist-info/WHEEL",
    "cendat-0.8.1.dist-info/RECORD",
]


@pytest.fixture
def dist(tmp_path):
    def build(sdist=GOOD_SDIST, wheel=GOOD_WHEEL):
        out = tmp_path / "dist"
        out.mkdir(exist_ok=True)
        _write_sdist(out / "cendat-0.8.1.tar.gz", sdist)
        _write_wheel(out / "cendat-0.8.1-py3-none-any.whl", wheel)
        return out

    return build


def test_contents_check_accepts_expected_archives(dist, capsys):
    assert check_dist_contents.main([str(dist())]) == 0
    assert "passed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "extra",
    [
        ".env",
        "docs/index.md",
        "tests/integration/test_live.py",
        "PLAN.md",
        "src/cendat/__pycache__/x.cpython-311.pyc",
    ],
)
def test_contents_check_rejects_unexpected_sdist_path(dist, capsys, extra):
    assert check_dist_contents.main([str(dist(sdist=GOOD_SDIST + [extra]))]) == 1
    err = capsys.readouterr().err
    assert f"cendat-0.8.1/{extra}" in err


def test_contents_check_accepts_the_suite_conftest(dist, capsys):
    """tests/conftest.py ships so the unpacked sdist's unit tests run as they do
    in the checkout (markers, --update-snapshots)."""
    assert check_dist_contents.main([str(dist(sdist=GOOD_SDIST + ["tests/conftest.py"]))]) == 0
    assert "passed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "extra",
    [
        "tests/tools/record_fixtures.py",
        "tests/integration/test_live.py",
        "tests/integration/conftest.py",
        "tests/data/counts.json",
    ],
)
def test_contents_check_rejects_other_test_trees(dist, capsys, extra):
    assert check_dist_contents.main([str(dist(sdist=GOOD_SDIST + [extra]))]) == 1
    assert f"cendat-0.8.1/{extra}" in capsys.readouterr().err


def test_contents_check_rejects_duplicate_sdist_members(dist, capsys):
    """Hatchling before 1.19 wrote README.md and LICENSE into the sdist twice."""
    out = dist(sdist=GOOD_SDIST + ["README.md", "LICENSE"])
    assert check_dist_contents.main([str(out)]) == 1
    err = capsys.readouterr().err
    assert "sdist: duplicate member cendat-0.8.1/README.md" in err
    assert "sdist: duplicate member cendat-0.8.1/LICENSE" in err


def test_contents_check_rejects_duplicate_wheel_members(dist, capsys):
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # zipfile: "Duplicate name"
        out = dist(wheel=GOOD_WHEEL + ["cendat/__init__.py"])
    assert check_dist_contents.main([str(out)]) == 1
    assert "wheel: duplicate member cendat/__init__.py" in capsys.readouterr().err


def test_contents_check_rejects_unexpected_wheel_path(dist, capsys):
    out = dist(wheel=GOOD_WHEEL + ["tests/unit/test_package_surface.py"])
    assert check_dist_contents.main([str(out)]) == 1
    assert "wheel: unexpected path tests/unit/test_package_surface.py" in capsys.readouterr().err


def test_contents_check_requires_core_files(dist, capsys):
    out = dist(sdist=[n for n in GOOD_SDIST if n != "pyproject.toml"])
    assert check_dist_contents.main([str(out)]) == 1
    assert "sdist: missing pyproject.toml" in capsys.readouterr().err


# --- smoke check without the optional libraries --------------------------------


def test_smoke_check_refuses_an_environment_with_an_optional_library(monkeypatch, capsys):
    """It runs only where polars, pandas and geopandas are all absent."""
    monkeypatch.setattr(smoke_no_extras, "_block_network", lambda: None)
    monkeypatch.setattr(smoke_no_extras.importlib.util, "find_spec", lambda name, *a: object() if name == "pandas" else None)
    assert smoke_no_extras.main() == 1
    out = capsys.readouterr().out
    assert out.splitlines() == ["smoke: FAIL optional libraries are installed: ['pandas']"]


def test_smoke_check_counts_a_conversion_that_does_not_raise_or_names_no_extra(capsys):
    smoke = smoke_no_extras.Smoke()

    def refuse(text):
        def call():
            raise ValueError(text)

        return call

    assert smoke.raises("named", refuse("install cendat[polars]"), ValueError, ("cendat[polars]",))
    assert not smoke.raises("silent", lambda: None, ValueError)
    assert not smoke.raises("unnamed", refuse("no library"), ValueError, ("cendat[polars]",))
    assert not smoke.raises("other", refuse("x"), KeyError)
    assert smoke.failures == 3
    lines = capsys.readouterr().out.splitlines()
    assert [line.split(":")[0] for line in lines] == ["smoke", "smoke", "smoke", "smoke"]
    assert lines[0].startswith("smoke: ok named") and all(line.startswith("smoke: FAIL ") for line in lines[1:])
