"""Tests for `stackdoctor scan`, using fake runners (no Docker needed)."""

import json
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import cli
from stackdoctor.discovery import RunResult, discover, parse_compose_config
from stackdoctor.redaction import REDACTED

PLAIN_TERMINAL_ENV = {"TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "200", "LINES": "50"}

runner = CliRunner(env=PLAIN_TERMINAL_ENV)

Behavior = Callable[[Sequence[str]], RunResult]


def patch_discover(monkeypatch: pytest.MonkeyPatch, behavior: Behavior) -> list[dict[str, Any]]:
    """Make the CLI's discover() use a fake runner; return the recorded calls."""
    calls: list[dict[str, Any]] = []

    def fake_runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        calls.append({"args": list(args), "cwd": cwd, "timeout": timeout})
        return behavior(args)

    def fake_discover(
        project_dir: Path | str, compose_files: Sequence[Path | str] = (), *, timeout: float
    ) -> Any:
        return discover(project_dir, compose_files, runner=fake_runner, timeout=timeout)

    monkeypatch.setattr(cli, "discover", fake_discover)
    return calls


def returning(returncode: int, stdout: str = "", stderr: str = "") -> Behavior:
    return lambda _args: RunResult(returncode, stdout, stderr)


def raising(error: Exception) -> Behavior:
    def behavior(_args: Sequence[str]) -> RunResult:
        raise error

    return behavior


@pytest.fixture
def fixture_stdout(basic_compose_dir: Path) -> str:
    return (basic_compose_dir / "config.json").read_text(encoding="utf-8")


def test_help_lists_scan() -> None:
    result = runner.invoke(cli.app, ["--help"])

    assert result.exit_code == 0
    assert "scan" in result.stdout


def test_scan_prints_readable_summary(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, fixture_stdout: str
) -> None:
    patch_discover(monkeypatch, returning(0, fixture_stdout))

    result = runner.invoke(cli.app, ["scan", str(basic_compose_dir)])

    assert result.exit_code == 0, result.stderr
    assert result.stderr == ""
    out = result.stdout
    assert out.startswith("Project: stackdoctor-fixture-basic\nServices: 3, networks: 2\n")
    assert "  ports:       127.0.0.1:8000->8000/tcp" in out
    assert "  ports:       8080->80/tcp" in out
    assert "  depends on:  db (service_healthy)" in out
    assert "  healthcheck: interval 5s, timeout 3s, retries 5" in out
    assert "  healthcheck: none" in out
    assert f"    DATABASE_URL=postgres://app:{REDACTED}@db:5432/app" in out
    assert f"    Db_Password={REDACTED}" in out
    assert "Networks\n  backend (bridge)\n  frontend" in out
    assert out.endswith(
        "Dependencies\n"
        "  api -> db  depends_on (service_healthy)\n"
        "  api -> db  env DATABASE_URL (postgres, port 5432)\n"
        "  web -> api  depends_on (service_started)\n"
    )


def test_scan_formats_dependency_kinds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = {
        "name": "demo",
        "services": {
            "api": {"links": ["db"], "environment": {"DB_HOST": "db"}},
            "db": {},
            "worker": {"network_mode": "service:api"},
        },
    }
    patch_discover(monkeypatch, returning(0, json.dumps(config)))

    out = runner.invoke(cli.app, ["scan", str(tmp_path)]).stdout

    assert "  api -> db  env DB_HOST\n" in out
    assert "  api -> db  links\n" in out
    assert "  worker -> api  network_mode\n" in out


def test_scan_without_dependencies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    patch_discover(monkeypatch, returning(0, json.dumps({"name": "demo", "services": {}})))

    out = runner.invoke(cli.app, ["scan", str(tmp_path)]).stdout

    assert out.endswith("Dependencies: none found\n")


def test_scan_json_matches_model(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, fixture_stdout: str
) -> None:
    patch_discover(monkeypatch, returning(0, fixture_stdout))

    result = runner.invoke(cli.app, ["scan", str(basic_compose_dir), "--json"])

    assert result.exit_code == 0, result.stderr
    expected = parse_compose_config(json.loads(fixture_stdout))
    assert json.loads(result.stdout) == expected.model_dump(mode="json")


def test_scan_passes_options_to_compose(
    monkeypatch: pytest.MonkeyPatch, basic_compose_dir: Path, fixture_stdout: str
) -> None:
    calls = patch_discover(monkeypatch, returning(0, fixture_stdout))

    result = runner.invoke(
        cli.app,
        ["scan", str(basic_compose_dir), "-f", "a.yaml", "--file", "b.yaml", "--timeout", "5"],
    )

    assert result.exit_code == 0, result.stderr
    assert calls == [
        {
            "args": [
                "docker",
                "compose",
                "-f",
                "a.yaml",
                "-f",
                "b.yaml",
                "config",
                "--format",
                "json",
            ],
            "cwd": basic_compose_dir,
            "timeout": 5.0,
        }
    ]


def test_scan_defaults_to_current_directory(
    monkeypatch: pytest.MonkeyPatch, fixture_stdout: str
) -> None:
    calls = patch_discover(monkeypatch, returning(0, fixture_stdout))

    result = runner.invoke(cli.app, ["scan"])

    assert result.exit_code == 0, result.stderr
    assert calls[0]["cwd"] == Path(".")
    assert calls[0]["timeout"] == 30.0


@pytest.mark.parametrize(
    ("behavior", "message"),
    [
        (raising(FileNotFoundError("docker")), "Error: Docker CLI not found on PATH."),
        (raising(subprocess.TimeoutExpired(["docker"], 30)), "Error: docker compose config did"),
        (returning(1, stderr="no configuration file provided"), "Error: docker compose config "),
        (returning(0, stdout="not json"), "Error: Compose returned invalid JSON (8 bytes)."),
    ],
)
def test_scan_errors_exit_1_with_message_on_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, behavior: Behavior, message: str
) -> None:
    patch_discover(monkeypatch, behavior)

    result = runner.invoke(cli.app, ["scan", str(tmp_path)])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.startswith(message)
    assert "Traceback" not in result.output


def test_scan_missing_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = patch_discover(monkeypatch, returning(0, "{}"))

    result = runner.invoke(cli.app, ["scan", str(tmp_path / "missing")])

    assert result.exit_code == 1
    assert result.stderr.startswith("Error: Project directory not found:")
    assert calls == []


def test_scan_rejects_invalid_timeout(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["scan", str(tmp_path), "--timeout", "0"])

    assert result.exit_code == 2


def test_scan_escapes_terminal_control_characters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = {
        "name": "demo",
        "services": {"app": {"image": "busybox", "environment": {"BANNER": "\x1b]0;pwned\x07"}}},
    }
    patch_discover(monkeypatch, returning(0, json.dumps(config)))

    result = runner.invoke(cli.app, ["scan", str(tmp_path)])

    assert result.exit_code == 0, result.stderr
    assert "\x1b" not in result.stdout
    assert "\x07" not in result.stdout
    assert "BANNER=\\x1b]0;pwned\\x07" in result.stdout


def test_scan_formats_optional_details(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = {
        "name": "demo",
        "services": {
            "app": {
                "build": {"context": "."},
                "ports": [{"target": 9000}],
                "environment": {"OPTIONAL": None},
                "healthcheck": {"test": ["CMD", "true"]},
            },
            "worker": {"image": "example/worker", "build": {"context": "."}},
        },
        "networks": {"shared": {"external": True}},
    }
    patch_discover(monkeypatch, returning(0, json.dumps(config)))

    result = runner.invoke(cli.app, ["scan", str(tmp_path)])

    out = result.stdout
    assert result.exit_code == 0, result.stderr
    assert "  image:       (built locally)" in out
    assert "  image:       example/worker (built locally)" in out
    assert "  ports:       9000/tcp" in out
    assert "  healthcheck: defined" in out
    assert "    OPTIONAL (unset)" in out
    assert "  environment: -" in out
    assert "  shared (external)" in out
