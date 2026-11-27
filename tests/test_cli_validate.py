"""Tests for `stackdoctor validate`, using fake runners and test-only rules."""

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import cli, rules
from stackdoctor.discovery import RunResult, discover, parse_compose_config
from stackdoctor.evidence import make_evidence
from stackdoctor.models import ComposeProject, Finding, Severity
from stackdoctor.validation import validate_project

runner = CliRunner(env={"TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "200", "LINES": "50"})


def use_output(monkeypatch: pytest.MonkeyPatch, result: RunResult | Exception) -> None:
    def fake_runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        if isinstance(result, Exception):
            raise result
        return result

    def fake_discover(
        project_dir: Path | str, compose_files: Sequence[Path | str] = (), *, timeout: float
    ) -> Any:
        return discover(project_dir, compose_files, runner=fake_runner, timeout=timeout)

    monkeypatch.setattr(cli, "discover", fake_discover)


def rule_with(*severities: Severity) -> rules.Rule:
    def rule(project: ComposeProject) -> list[Finding]:
        return [
            Finding(
                rule_id=f"TEST{index}",
                severity=severity,
                title=f"Problem {index}",
                message=f"Something is wrong with api ({severity.value}).",
                service="api",
                hint="Fix it." if index == 0 else None,
                evidence=(
                    make_evidence(project, "services", "api", "environment", "DATABASE_URL"),
                ),
            )
            for index, severity in enumerate(severities)
        ]

    return rule


@pytest.fixture
def fixture_stdout(basic_compose_dir: Path) -> str:
    return (basic_compose_dir / "config.json").read_text(encoding="utf-8")


def test_clean_project_exits_0(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, fixture_stdout: str
) -> None:
    monkeypatch.setattr(rules, "ALL_RULES", ())
    use_output(monkeypatch, RunResult(0, fixture_stdout, ""))

    result = runner.invoke(cli.app, ["validate", str(basic_compose_dir)])

    assert result.exit_code == 0, result.stderr
    assert result.stdout.startswith(
        "Project: stackdoctor-fixture-basic\nNo problems found.\n\nDependencies\n"
    )


def test_findings_are_printed_with_evidence(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, fixture_stdout: str
) -> None:
    monkeypatch.setattr(rules, "ALL_RULES", (rule_with(Severity.ERROR, Severity.WARNING),))
    use_output(monkeypatch, RunResult(0, fixture_stdout, ""))

    result = runner.invoke(cli.app, ["validate", str(basic_compose_dir)])

    assert result.exit_code == 1
    assert (
        "Findings: 1 error, 1 warning\n"
        "\n"
        "error   TEST0  api  Problem 0\n"
        "  Something is wrong with api (error).\n"
        "  hint: Fix it.\n"
        "  evidence: services.api.environment.DATABASE_URL = "
        "postgres://app:[REDACTED]@db:5432/app\n"
        "\n"
        "warning TEST1  api  Problem 1\n"
    ) in result.stdout


@pytest.mark.parametrize(
    ("severities", "args", "exit_code"),
    [
        ((), [], 0),
        ((Severity.WARNING,), [], 0),
        ((Severity.WARNING,), ["--fail-on", "warning"], 1),
        ((Severity.WARNING,), ["--fail-on", "WARNING"], 1),
        ((Severity.ERROR,), [], 1),
        ((Severity.ERROR,), ["--fail-on", "error"], 1),
    ],
)
def test_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    basic_compose_dir: Path,
    fixture_stdout: str,
    severities: tuple[Severity, ...],
    args: list[str],
    exit_code: int,
) -> None:
    monkeypatch.setattr(rules, "ALL_RULES", (rule_with(*severities),))
    use_output(monkeypatch, RunResult(0, fixture_stdout, ""))

    result = runner.invoke(cli.app, ["validate", str(basic_compose_dir), *args])

    assert result.exit_code == exit_code, result.output


def test_json_output_is_the_report(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, fixture_stdout: str
) -> None:
    rule = rule_with(Severity.WARNING)
    monkeypatch.setattr(rules, "ALL_RULES", (rule,))
    use_output(monkeypatch, RunResult(0, fixture_stdout, ""))

    result = runner.invoke(cli.app, ["validate", str(basic_compose_dir), "--json"])

    assert result.exit_code == 0, result.stderr
    expected = validate_project(parse_compose_config(json.loads(fixture_stdout)), [rule])
    assert json.loads(result.stdout) == expected.model_dump(mode="json")


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError("docker"),
        subprocess.TimeoutExpired(["docker"], 30),
        RunResult(1, "", "no configuration file provided"),
        RunResult(0, "not json", ""),
    ],
)
def test_discovery_failure_exits_3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: RunResult | Exception
) -> None:
    use_output(monkeypatch, failure)

    result = runner.invoke(cli.app, ["validate", str(tmp_path)])

    assert result.exit_code == 3
    assert result.stdout == ""
    assert result.stderr.startswith("Error: ")


def test_invalid_fail_on_is_usage_error(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["validate", str(tmp_path), "--fail-on", "info"])

    assert result.exit_code == 2


def test_report_text_escapes_control_characters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = {
        "name": "demo",
        "services": {"api": {"environment": {"DATABASE_URL": "x\x1b]0;pwned\x07"}}},
    }
    monkeypatch.setattr(rules, "ALL_RULES", (rule_with(Severity.WARNING),))
    use_output(monkeypatch, RunResult(0, json.dumps(config), ""))

    result = runner.invoke(cli.app, ["validate", str(tmp_path)])

    assert "\x1b" not in result.stdout
    assert "DATABASE_URL = x\\x1b]0;pwned\\x07" in result.stdout
