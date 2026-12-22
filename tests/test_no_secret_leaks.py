"""End-to-end check: fixture secrets never appear in any `scan` or `validate` output.

Covers normal output, JSON output and every error path, on both stdout and
stderr. New output paths should be added here.
"""

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import cli, rules
from stackdoctor.discovery import RunResult, discover
from stackdoctor.evidence import make_evidence
from stackdoctor.models import ComposeProject, Finding, Severity
from working_fixtures import WORKING_DIRS, captured_runner

runner = CliRunner(env={"TERM": "dumb", "NO_COLOR": "1"})


def fixture_text(compose_dir: Path) -> str:
    return (compose_dir / "config.json").read_text(encoding="utf-8")


def stderr_with_secrets(secrets: Sequence[str]) -> str:
    # Shapes that real Compose errors (or a misbehaving plugin) could take.
    password, url_password, token, *_ = secrets
    return (
        f"validating compose.yaml: DB_PASSWORD={password} is invalid\n"
        f"invalid url postgres://app:{url_password}@db:5432/app\n"
        f'"API_TOKEN": "{token}"\n'
    )


def invalid_values_output(compose_dir: Path) -> str:
    data: dict[str, Any] = json.loads(fixture_text(compose_dir))
    secret = data["services"]["api"]["environment"]["API_TOKEN"]
    # Put a secret where a validation error would echo it.
    data["services"]["api"]["ports"][0]["target"] = secret
    data["services"]["db"]["healthcheck"]["retries"] = secret
    return json.dumps(data)


CASES = ["text", "json", "config-error", "invalid-json", "invalid-values"]


def cite_every_environment_value(project: ComposeProject) -> list[Finding]:
    """Test-only rule: every environment value appears as an evidence excerpt."""
    return [
        Finding(
            rule_id="TEST001",
            severity=Severity.WARNING,
            title=f"{service.name} {key}",
            message=f"{key} is set",
            service=service.name,
            evidence=(make_evidence(project, "services", service.name, "environment", key),),
        )
        for service in project.services
        for key in service.environment
    ]


@pytest.mark.parametrize("command", ["scan", "validate"])
@pytest.mark.parametrize("case", CASES)
def test_commands_never_output_fixture_secrets(
    command: str,
    case: str,
    monkeypatch: pytest.MonkeyPatch,
    basic_compose_dir: Path,
    basic_fixture_secrets: tuple[str, ...],
) -> None:
    secrets = basic_fixture_secrets
    # Secrets from the process environment must not leak through stderr either.
    monkeypatch.setenv("STACKDOCTOR_TEST_SECRET", secrets[-1])
    monkeypatch.setattr(rules, "ALL_RULES", (cite_every_environment_value,))

    stdout = fixture_text(basic_compose_dir)
    result_for_case = {
        "text": RunResult(0, stdout, ""),
        "json": RunResult(0, stdout, ""),
        "config-error": RunResult(1, "", stderr_with_secrets(secrets) + secrets[-1]),
        "invalid-json": RunResult(0, stdout[:-20], ""),
        "invalid-values": RunResult(0, invalid_values_output(basic_compose_dir), ""),
    }[case]

    def fake_runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        return result_for_case

    def fake_discover(
        project_dir: Path | str, compose_files: Sequence[Path | str] = (), *, timeout: float
    ) -> Any:
        return discover(project_dir, compose_files, runner=fake_runner, timeout=timeout)

    monkeypatch.setattr(cli, "discover", fake_discover)
    args = [command, str(basic_compose_dir)] + (["--json"] if case == "json" else [])

    result = runner.invoke(cli.app, args)

    # Every case must produce output, so the assertions below are meaningful.
    assert result.stdout or result.stderr
    assert result.exit_code == (0 if case in ("text", "json") else 3)
    for secret in secrets:
        assert secret not in result.stdout, f"{case}: leaked on stdout"
        assert secret not in result.stderr, f"{case}: leaked on stderr"


FIXTURES_ROOT = Path(__file__).parent / "fixtures" / "compose"
FIXTURE_DIRS = [
    *sorted(path.parent for path in FIXTURES_ROOT.rglob("config.json")),
    *WORKING_DIRS,
]
SENTINEL = re.compile(r"SD_FAKE_SENTINEL_\w+")


@pytest.mark.parametrize("output", [[], ["--json"]], ids=["text", "json"])
@pytest.mark.parametrize("command", ["scan", "validate"])
@pytest.mark.parametrize("compose_dir", FIXTURE_DIRS, ids=lambda p: p.name)
def test_real_rules_never_output_fixture_secrets(
    compose_dir: Path, command: str, output: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Compose file also has the secrets of services behind inactive profiles.
    secrets = set(SENTINEL.findall((compose_dir / "compose.yaml").read_text(encoding="utf-8")))
    assert secrets, "every fixture should carry sentinel secrets"
    fake_runner = captured_runner(compose_dir)

    def fake_discover(
        project_dir: Path | str, compose_files: Sequence[Path | str] = (), *, timeout: float
    ) -> Any:
        return discover(project_dir, compose_files, runner=fake_runner, timeout=timeout)

    monkeypatch.setattr(cli, "discover", fake_discover)

    result = runner.invoke(cli.app, [command, str(compose_dir), *output])

    assert result.stdout
    for secret in secrets:
        assert secret not in result.stdout
        assert secret not in result.stderr


@pytest.mark.parametrize("output", [[], ["--json"], ["--github"]], ids=["text", "json", "github"])
@pytest.mark.parametrize("delimiter", ["/", "?", "#", " ", "@x/"])
def test_url_passwords_with_delimiters_never_appear(
    delimiter: str, output: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    halves = ("SD_FAKE_SENTINEL_LEFT_0005", "SD_FAKE_SENTINEL_RIGHT_0006")
    environment = {"BROKER_URL": f"kafka://app:{delimiter.join(halves)}@kafkaa:9092"}
    config = {"name": "demo", "services": {"api": {"environment": environment}, "kafka": {}}}
    summary = tmp_path / "summary.md"
    summary.touch()
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    def fake_discover(path: Path, files: Any = (), *, timeout: float) -> Any:
        def fake_runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            return RunResult(0, "" if "--profiles" in args else json.dumps(config), "")

        return discover(path, files, runner=fake_runner, timeout=timeout)

    monkeypatch.setattr(cli, "discover", fake_discover)

    result = runner.invoke(cli.app, ["validate", str(tmp_path), *output])

    shown = result.output + summary.read_text(encoding="utf-8")
    assert "BROKER_URL" in shown or delimiter == "@x/"  # there is something to leak into
    for half in halves:
        assert half not in shown
    assert 'Unknown host "app"' not in shown  # the username is not the host


@pytest.mark.parametrize("known", ["postgres", "password", "root"])
def test_a_common_word_as_a_secret_does_not_uncover_another(
    known: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "SD_FAKE_SENTINEL_COMMON_WORD_0007"
    monkeypatch.setenv("POSTGRES_PASSWORD", known)

    def fake_discover(path: Path, files: Any = (), *, timeout: float) -> Any:
        def fake_runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            return RunResult(1, "", f"bad postgres://root:{secret}@db and password={secret}")

        return discover(path, files, runner=fake_runner, timeout=timeout)

    monkeypatch.setattr(cli, "discover", fake_discover)

    result = runner.invoke(cli.app, ["validate", str(tmp_path)])

    assert result.exit_code == 3
    assert secret not in result.output
