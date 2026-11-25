"""Tests for the StackDoctor command-line skeleton."""

import os
import re
import subprocess
import sys
from importlib.metadata import version

from typer.testing import CliRunner

from stackdoctor import __version__
from stackdoctor.cli import app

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
    assert result.output.strip() == f"stackdoctor {version('stackdoctor')}"
    assert __version__ == version("stackdoctor")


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
