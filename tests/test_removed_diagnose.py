"""`stackdoctor diagnose` was removed in 2.0: it only says so, and nothing calls an AI."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from stackdoctor import cli

ROOT = Path(__file__).parents[1]
SENTINEL = re.compile(r"SD_FAKE_SENTINEL_[A-Z0-9_]+")
runner = CliRunner(env={"COLUMNS": "300", "NO_COLOR": "1"})


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["."],
        ["--help"],
        ["-h"],
        ["path/to/project", "--provider", "groq", "--fallback", "gemini:x", "--live", "--json"],
        ["-f", "compose.yaml", "--max-cost=0.05", "--no-such-option"],
    ],
)
def test_diagnose_says_what_to_use_instead(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the removed command must not read the project")

    monkeypatch.setattr(cli, "discover", refuse)

    result = runner.invoke(cli.app, ["diagnose", *arguments])

    assert result.exit_code == 2
    assert result.stdout == ""  # `--json` users parse stdout
    assert "removed in 2.0" in result.stderr
    assert "stackdoctor validate" in result.stderr
    assert "stackdoctor mcp" in result.stderr


def test_the_help_does_not_offer_it() -> None:
    assert "diagnose" not in runner.invoke(cli.app, ["--help"]).stdout


def test_commands_do_not_load_the_mcp_sdk() -> None:
    code = (
        "import sys, stackdoctor.cli; print([m for m in sys.modules if m.split('.')[0] == 'mcp'])"
    )

    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )

    assert completed.stdout.strip() == "[]"


def test_the_kept_benchmark_results_contain_no_fixture_secret() -> None:
    files = [path for path in (ROOT / "benchmarks").rglob("*") if path.is_file()]

    assert files
    for path in files:
        assert not SENTINEL.search(path.read_text(encoding="utf-8")), path
