"""Tests for the StackDoctor command-line skeleton."""

import os
import subprocess
import sys
from importlib.metadata import version

from typer.testing import CliRunner

from stackdoctor import __version__
from stackdoctor.cli import app

runner = CliRunner()


def test_help_lists_version_option() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "Usage" in result.output
    assert "--version" in result.output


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
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "Usage" in completed.stdout
