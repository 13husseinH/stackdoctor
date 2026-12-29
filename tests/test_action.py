"""Tests for the script in action.yml, without GitHub."""

import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ACTION = Path(__file__).parent.parent / "action.yml"
# The action runs on Linux; Windows' own `bash` may be WSL.
needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="the action's script needs bash")


def test_the_checked_repository_cannot_replace_python_modules(tmp_path: Path) -> None:
    # The step runs in the user's workspace, where a json.py could be planted.
    code = re.search(r"python (?P<args>.*?-c '[^']+')", ACTION.read_text(encoding="utf-8"))
    assert code is not None
    marker = tmp_path / "was-run"
    (tmp_path / "json.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    report = tmp_path / "report.json"
    counts = {"error_count": 2, "warning_count": 1, "unchecked_count": 3}
    report.write_text(json.dumps(counts), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, *shlex.split(code["args"]), str(report)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert not marker.exists()
    assert result.stdout.split() == ["errors=2", "warnings=1", "unchecked=3"]


def script() -> str:
    text = ACTION.read_text(encoding="utf-8").split("      run: |\n")[1]
    return "\n".join(line[8:] for line in text.splitlines())


def run_script(tmp_path: Path, **inputs: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the action's script with a fake uv that prints what it was given."""
    tools = tmp_path / "bin"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text(
        '#!/bin/sh\necho "uv python=[$UV_PYTHON] env=[$UV_PROJECT_ENVIRONMENT] $*"\n',
        encoding="utf-8",
    )
    uv.chmod(0o755)
    output = tmp_path / "output"
    env = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_ACTION_PATH": "/action",
        "UV_PYTHON": "3.11",
        "UV_PROJECT_ENVIRONMENT": "/users-own",
        "SD_PATH": ".",
        "SD_FILES": "",
        "SD_FAIL_ON": "error",
        "SD_LIVE": "false",
        "SD_LIVE_TIMEOUT": "",
        "SD_APP_ENV": "true",
        **inputs,
    }
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script()],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return done, output.read_text(encoding="utf-8")


@needs_bash
def test_uv_settings_of_the_job_are_ignored(tmp_path: Path) -> None:
    done, _ = run_script(tmp_path)

    assert done.returncode == 0, done.stderr
    assert "uv python=[] env=[] run --project /action" in done.stdout


@needs_bash
@pytest.mark.parametrize(
    ("name", "value"),
    [("SD_FAIL_ON", "info"), ("SD_LIVE", "yes"), ("SD_LIVE_TIMEOUT", "abc"), ("SD_APP_ENV", "x")],
)
def test_invalid_inputs_are_annotated(tmp_path: Path, name: str, value: str) -> None:
    done, output = run_script(tmp_path, **{"SD_LIVE": "true", name: value})

    assert done.returncode == 2
    assert done.stdout.startswith("::error title=StackDoctor::The ")
    assert "uv " not in done.stdout
    assert "exit-code=2" in output


@needs_bash
@pytest.mark.parametrize(("value", "is_off"), [("true", False), ("false", True)])
def test_the_search_for_env_files_can_be_turned_off(
    tmp_path: Path, value: str, is_off: bool
) -> None:
    done, _ = run_script(tmp_path, SD_APP_ENV=value)

    assert ("--no-app-env" in done.stdout) is is_off


def test_the_uv_version_can_build_the_project_itself() -> None:
    # Otherwise uv downloads the newest uv_build, which uv.lock does not pin.
    action = re.search(r'version: "(\d+)\.(\d+)\.(\d+)"', ACTION.read_text(encoding="utf-8"))
    project = tomllib.loads((ACTION.parent / "pyproject.toml").read_text(encoding="utf-8"))
    (needed,) = project["build-system"]["requires"]
    bounds = re.fullmatch(r"uv_build>=(\d+)\.(\d+)\.(\d+),<(\d+)\.(\d+)\.(\d+)", needed)
    assert action is not None
    assert bounds is not None
    low, high = tuple(map(int, bounds.groups()[:3])), tuple(map(int, bounds.groups()[3:]))
    assert low <= tuple(map(int, action.groups())) < high
