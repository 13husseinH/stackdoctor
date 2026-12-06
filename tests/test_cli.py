"""Tests for the StackDoctor command-line skeleton."""

import io
import os
import re
import subprocess
import sys
import tomllib
from importlib.metadata import entry_points, version
from pathlib import Path

import pytest
from typer.testing import CliRunner

from stackdoctor import DISTRIBUTION, __version__
from stackdoctor.cli import app, tolerate_unencodable_output

# Typer renders help with Rich, which forces styled terminal output when
# GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is set, and wraps to the detected
# terminal width. Rich reads these variables whenever Typer creates its console,
# so render help as a plain, wide, fixed-size terminal for deterministic output:
# - TERM=dumb disables all ANSI styling (Rich detects no color system),
# - NO_COLOR disables color as a second signal,
# - COLUMNS and LINES fix the size; Rich only honors COLUMNS on a dumb terminal
#   when both are set (otherwise it falls back to 80x25).
PLAIN_TERMINAL_ENV = {"TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "200", "LINES": "50"}

# CSI escape sequences such as "\x1b[1;36m". Stripped as a safety net in case a
# future Rich or Typer release emits styling despite PLAIN_TERMINAL_ENV.
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

runner = CliRunner(env=PLAIN_TERMINAL_ENV)


def plain(text: str) -> str:
    return ANSI_ESCAPE.sub("", text)


def test_help_lists_version_option() -> None:
    result = runner.invoke(app, ["--help"])
    output = plain(result.output)

    assert result.exit_code == 0
    assert "Usage" in output
    assert "--version" in output


def test_version_matches_package_metadata() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == f"stackdoctor {version(DISTRIBUTION)}"
    assert __version__ == version(DISTRIBUTION)


def test_distribution_name_matches_pyproject() -> None:
    # The distribution is "stackdoctor-cli" (PyPI's "stackdoctor" is an
    # unrelated project); the import package and the command stay
    # "stackdoctor". Version lookups use DISTRIBUTION, so it must match.
    pyproject = tomllib.loads(
        (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )

    assert pyproject["project"]["name"] == DISTRIBUTION == "stackdoctor-cli"
    assert pyproject["tool"]["uv"]["build-backend"]["module-name"] == "stackdoctor"
    assert pyproject["project"]["scripts"] == {"stackdoctor": "stackdoctor.cli:app"}


def test_the_command_is_installed_from_the_distribution() -> None:
    [command] = entry_points(group="console_scripts", name="stackdoctor")

    assert command.dist is not None
    assert command.dist.name == DISTRIBUTION
    assert command.value == "stackdoctor.cli:app"


def test_python_dash_m_entry_point() -> None:
    # Force UTF-8 on both ends so the help text decodes identically on Windows,
    # where the default pipe encoding is the legacy code page.
    completed = subprocess.run(
        [sys.executable, "-m", "stackdoctor", "--help"],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, **PLAIN_TERMINAL_ENV, "PYTHONIOENCODING": "utf-8"},
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "Usage" in plain(completed.stdout)


def test_unencodable_output_is_escaped_instead_of_crashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)

    tolerate_unencodable_output()
    print("café → 日本")
    stream.flush()

    expected = "café \\u2192 \\u65e5\\u672c"
    assert buffer.getvalue().decode("cp1252").strip() == expected


def test_streams_that_are_not_text_wrappers_are_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)

    tolerate_unencodable_output()

    assert sys.stdout is stream
