"""Tests for the PyPI publish workflow and its release-tag check.

Neither ``.github/workflows/publish.yml`` nor ``.github/scripts/`` ships in
the sdist, so this module skips itself when they are absent (for example,
when the unit suite runs from an unpacked sdist).

The workflow is checked as text, with a small indentation-based splitter, so
no YAML parser is needed in the test environment. One extra test cross-checks
the structure with PyYAML when it happens to be installed.
"""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / ".github" / "scripts"
WORKFLOW = ROOT / ".github" / "workflows" / "publish.yml"

if not (SCRIPTS_DIR / "check_release_tag.py").is_file() or not WORKFLOW.is_file():
    pytest.skip("CI files are not present in this tree", allow_module_level=True)


def _load(name):
    spec = importlib.util.spec_from_file_location(
        f"ci_{name}", SCRIPTS_DIR / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_release_tag = _load("check_release_tag")


# --- release tag check -------------------------------------------------------

PYPROJECT = """\
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "cendat"
version = "0.9.0"  # the release version
requires-python = ">=3.9"

[tool.other]
version = "9.9.9"
"""


@pytest.fixture
def pyproject(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text(PYPROJECT, encoding="utf-8")
    return path


def test_tag_check_accepts_v_plus_version(pyproject, capsys):
    assert check_release_tag.main(["v0.9.0", str(pyproject)]) == 0
    assert "passed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "tag",
    [
        "0.9.0",
        "v0.9.1",
        "v0.9.0rc1",
        "",
        "V0.9.0",
        "v0.9",
        "v0.9.0 ",
        " v0.9.0",
        "v0.9.0\n",
        "refs/tags/v0.9.0",
        "v0.9.0; rm -rf /",
        "v0.9.0$(id)",
        "v0.9.0`id`",
        "v0.9.0|cat",
        "v0.9.0&&true",
    ],
)
def test_tag_check_rejects_other_tags(pyproject, capsys, tag):
    assert check_release_tag.main([tag, str(pyproject)]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "FAILED" in err
    assert repr(tag) in err
    assert "'0.9.0'" in err


def test_tag_check_reads_pyproject_in_the_current_directory(pyproject, monkeypatch):
    monkeypatch.chdir(pyproject.parent)
    assert check_release_tag.main(["v0.9.0"]) == 0
    assert check_release_tag.main(["v0.9.1"]) == 1


def test_tag_check_fallback_parser_agrees_with_tomllib(pyproject):
    text = pyproject.read_text(encoding="utf-8")
    assert check_release_tag._version_without_tomllib(text) == "0.9.0"
    assert check_release_tag.read_version(pyproject) == "0.9.0"


def test_tag_check_reads_the_repository_version():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = check_release_tag.read_version(ROOT / "pyproject.toml")
    assert version == check_release_tag._version_without_tomllib(text)
    assert check_release_tag.check(f"v{version}", version) is None


@pytest.mark.parametrize("version", [None, "", "0.9.0 ", "0.9.0;id", "$(id)"])
def test_tag_check_refuses_an_unusable_version(capsys, version):
    problem = check_release_tag.check("v0.9.0", version)
    assert problem is not None
    assert "'v0.9.0'" in problem


def test_tag_check_fails_on_missing_version(tmp_path, capsys):
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "cendat"\n', encoding="utf-8")
    assert check_release_tag.main(["v0.9.0", str(path)]) == 1
    assert "'v0.9.0'" in capsys.readouterr().err


def test_tag_check_fails_on_missing_file(tmp_path, capsys):
    assert check_release_tag.main(["v0.9.0", str(tmp_path / "nope.toml")]) == 1
    assert "cannot read" in capsys.readouterr().err


def test_tag_check_needs_a_tag_argument(capsys):
    assert check_release_tag.main([]) == 1


# --- the workflow file -------------------------------------------------------

TEXT = WORKFLOW.read_text(encoding="utf-8")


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


LINES = _code_lines(TEXT)
JOBS = _block(LINES, "jobs", 0)[1]
BUILD = _block(JOBS, "build", 2)[1]
PUBLISH = _block(JOBS, "publish", 2)[1]


def test_workflow_has_exactly_the_two_jobs():
    names = [line.strip().rstrip(":") for line in JOBS if re.match(r"^  \S", line)]
    assert names == ["build", "publish"]


def test_workflow_only_trigger_is_a_published_release():
    header, body = _block(LINES, "on", 0)
    assert header == "on:"
    assert [line.strip() for line in body] == ["release:", "types: [published]"]
    for other in ("push", "pull_request", "schedule", "workflow_dispatch",
                  "workflow_call", "workflow_run", "pull_request_target"):
        assert not re.search(rf"^\s*{other}\s*:", TEXT, re.MULTILINE), other


def test_workflow_top_level_permissions_are_empty():
    top = [line for line in LINES if line.startswith("permissions")]
    assert top == ["permissions: {}"]


def test_workflow_concurrency_never_cancels_a_run():
    _, body = _block(LINES, "concurrency", 0)
    assert "cancel-in-progress: false" in [line.strip() for line in body]


def test_every_action_is_pinned_to_a_full_sha():
    uses = re.findall(r"^\s*(?:-\s+)?uses:\s*(.+)$", TEXT, re.MULTILINE)
    assert len(uses) == 5
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", ref), ref


def test_workflow_references_no_secret():
    assert "secrets." not in TEXT
    assert "secrets[" not in TEXT


def test_id_token_write_only_in_publish_job():
    assert len(re.findall(r"id-token:\s*write", TEXT)) == 1
    _, perms = _block(PUBLISH, "permissions", 4)
    assert [line.strip() for line in perms] == ["id-token: write"]


def test_build_job_is_read_only():
    _, perms = _block(BUILD, "permissions", 4)
    assert [line.strip() for line in perms] == ["contents: read"]


def test_publish_job_runs_no_project_code():
    body = "\n".join(PUBLISH)
    assert "actions/checkout" not in body
    assert not re.search(r"^\s*(-\s+)?run\s*:", body, re.MULTILINE)
    uses = re.findall(r"uses:\s*([\w.-]+/[\w.-]+)@", body)
    assert uses == ["actions/download-artifact", "pypa/gh-action-pypi-publish"]
    assert "needs: build" in [line.strip() for line in PUBLISH]


def test_publish_job_uses_the_pypi_environment():
    _, env = _block(PUBLISH, "environment", 4)
    assert [line.strip() for line in env] == [
        "name: pypi",
        "url: https://pypi.org/project/cendat/",
    ]


def test_build_job_checks_out_the_tag_without_credentials():
    body = "\n".join(BUILD)
    assert "ref: refs/tags/${{ github.event.release.tag_name }}" in body
    assert "persist-credentials: false" in body


def test_tag_reaches_shell_only_through_the_environment():
    """No ${{ }} expression is interpolated into any run: command."""
    for i, line in enumerate(LINES):
        if re.match(r"^\s*(-\s+)?run\s*:", line):
            indent = len(line) - len(line.lstrip())
            command = [line]
            for nxt in LINES[i + 1 :]:
                if len(nxt) - len(nxt.lstrip()) <= indent:
                    break
                command.append(nxt)
            assert "${{" not in "\n".join(command), line
    assert "RELEASE_TAG: ${{ github.event.release.tag_name }}" in TEXT
    assert 'check_release_tag.py "$RELEASE_TAG"' in TEXT


def test_build_job_runs_the_same_checks_as_tests_yml():
    body = "\n".join(BUILD)
    tests_yml = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    for command in (
        "uv build --out-dir dist",
        "uv run --locked --no-default-groups --group release twine check --strict dist/*",
        "python3 -I .github/scripts/check_dist_contents.py dist",
    ):
        assert command in body
        assert command in tests_yml
    order = [body.index(s) for s in (
        "check_release_tag.py", "uv build", "twine check", "check_dist_contents.py",
        "actions/upload-artifact",
    )]
    assert order == sorted(order)


def test_uv_pin_matches_tests_yml():
    pin = re.compile(r'^\s*UV_VERSION:\s*"([^"]+)"', re.MULTILINE)
    tests_yml = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert pin.findall(TEXT) == pin.findall(tests_yml)
    assert len(pin.findall(TEXT)) == 1


def test_structure_with_yaml_parser_when_available():
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(TEXT)
    # PyYAML reads the bare key "on" as the boolean True.
    assert data[True] == {"release": {"types": ["published"]}}
    assert data["permissions"] == {}
    assert set(data["jobs"]) == {"build", "publish"}
    assert data["jobs"]["build"]["permissions"] == {"contents": "read"}
    publish = data["jobs"]["publish"]
    assert publish["permissions"] == {"id-token": "write"}
    assert publish["needs"] == "build"
    assert publish["environment"] == {
        "name": "pypi", "url": "https://pypi.org/project/cendat/",
    }
    assert all("run" not in step for step in publish["steps"])
