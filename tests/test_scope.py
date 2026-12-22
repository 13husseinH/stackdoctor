"""Tests for what a report says about how much was checked, and what was not."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import cli
from stackdoctor.discovery import RunResult, discover, parse_compose_config
from stackdoctor.github import summary
from stackdoctor.models import Severity, ValidationReport
from stackdoctor.validation import fails, format_connection, validate_project

SENTINEL = "SD_FAKE_SENTINEL_SCOPE_0101"


def validate(environment: dict[str, str], **config: Any) -> ValidationReport:
    services = {"api": {"environment": environment}, "db": {"environment": {}}}
    return validate_project(parse_compose_config({"name": "demo", "services": services, **config}))


def notices(report: ValidationReport) -> dict[str, tuple[str, ...]]:
    return {notice.kind: notice.names for notice in report.notices}


# --- Addresses that redaction hides ----------------------------------------------------


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("CDN", "http://dbb:8000/npm/vue@3/x"),
        ("DATABASE_URL", f"postgres://app:12/{SENTINEL}@dbb:5432/app"),
        ("DATABASE_DSN", f"postgres://app:{SENTINEL}@dbb:5432/app"),
        ("AUTH_URL", "http://dbb:9000"),
        ("AUTH_URL", "http://db.example.com,http://dbb:9000"),
    ],
)
def test_a_hidden_address_is_listed(variable: str, value: str) -> None:
    report = validate({variable: value})

    (item,) = report.unchecked
    assert (item.service, item.variable, item.host) == ("api", variable, None)
    assert (item.rule_id, item.reason) == ("SD101", "hidden_address")
    assert format_connection(item) == f"{variable} -> (hidden)"
    assert not fails(report, Severity.WARNING)
    assert SENTINEL not in report.model_dump_json()
    assert "dbb" not in report.model_dump_json()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("AUTH_TOKEN", SENTINEL),
        ("SENTRY_DSN", f"https://{SENTINEL}@o1.ingest.example.com/1"),
        ("AUTH_URL", "https://login.example.com/x"),
        ("AUTH_URL", "http://10.0.0.1:80"),
        ("AUTH_KEY_URL", "file:///run/keys/a"),
        ("AUTH_BIND_URL", "http://0.0.0.0:80"),
        ("CDN", f"https://{SENTINEL}@cdn.example.com/x"),
        ("DATABASE_URL", f"postgres://app:{SENTINEL}@db:5432/app"),
    ],
)
def test_nothing_is_listed_without_a_hidden_address(variable: str, value: str) -> None:
    assert validate({variable: value}).unchecked == ()


# --- How much was checked --------------------------------------------------------------


def test_the_number_of_checked_connections() -> None:
    environment = {
        "DATABASE_URL": "postgres://app:x@db:5432/app",  # checked
        "CACHE_URL": "redis://cachee",  # checked: a problem
        "UI_URL": "http://localhost:3000",  # couldn't be checked
        "DOCS_URL": "https://example.com",  # outside the project
        "BUCKET": "s3://uploads",  # not a connection
        "TWO": "http://db:80,http://db:80",  # one connection
    }

    report = validate(environment)

    assert report.checked is not None
    assert (report.checked.services, report.checked.connections) == (2, 3)
    assert "no_connections" not in notices(report)


def test_no_connection_is_said() -> None:
    report = validate({"PGHOST": "databse"})

    assert report.checked is not None
    assert report.checked.connections == 0
    assert notices(report) == {"no_connections": ()}


def test_no_active_service_is_said() -> None:
    report = validate_project(parse_compose_config({"name": "demo", "services": {}}))

    assert notices(report) == {"no_services": ()}


def test_jobs_and_pre_start_steps_are_mentioned() -> None:
    config = {
        "name": "demo",
        "services": {"api": {"pre_start": [{"image": "x"}, {"image": "y"}]}},
        "jobs": {"backup": {"environment": {"TOKEN": SENTINEL}}},
    }

    report = validate_project(parse_compose_config(config))

    (notice,) = (n for n in report.notices if n.kind == "unread_containers")
    assert notice.message.startswith("1 job and 2 pre_start steps were not checked")
    assert SENTINEL not in report.model_dump_json()


@pytest.mark.parametrize("config", [{"jobs": 7}, {"jobs": None}])
def test_an_unknown_jobs_shape_does_not_fail(config: dict[str, Any]) -> None:
    assert "unread_containers" not in notices(validate({}, **config))


# --- What Compose says about variables and profiles ------------------------------------


class Runner:
    """Answers each Compose command by the option that tells them apart."""

    def __init__(self, config: dict[str, Any], stderr: str = "", profiles: str = "") -> None:
        self.answers = {
            "": RunResult(0, json.dumps(config), stderr),
            "--profiles": RunResult(0, profiles, ""),
            "--profile": RunResult(1, "", 'container name "ollama" is already in use by service'),
        }
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append(list(args))
        options = ("--no-consistency", "--profiles", "--profile", "")
        option = next(o for o in options if o in args or not o)
        return self.answers.get(option) or RunResult(1, "", f"unknown flag: {option}")


def unset(name: str) -> str:
    return (
        f'time="2026-12-21T23:33:49-05:00" level=warning msg="The \\"{name}\\" variable '
        'is not set. Defaulting to a blank string."\n'
    )


CONFIG: dict[str, Any] = {"name": "demo", "services": {"api": {"profiles": ["web"]}}}


def test_unset_variables_are_listed(tmp_path: Path) -> None:
    stderr = unset("DB_HOST") + unset("API_KEY") + unset("DB_HOST")
    stderr += 'WARN[0000] The "PORT" variable is not set. Defaulting to a blank string.\n'

    report = validate_project(discover(tmp_path, runner=Runner(CONFIG, stderr)))

    assert notices(report)["unset_variables"] == ("API_KEY", "DB_HOST", "PORT")
    assert not fails(report, Severity.WARNING)


@pytest.mark.parametrize("fragment", ["wordfake", "XK9FAKE"])
def test_a_name_that_may_be_part_of_a_password_is_not_shown(fragment: str, tmp_path: Path) -> None:
    # `pa$wordfake` in a Compose file reads the variable `wordfake`.
    report = validate_project(discover(tmp_path, runner=Runner(CONFIG, unset(fragment))))

    (notice,) = (n for n in report.notices if n.kind == "unset_variables")
    assert notice.names == ()
    assert "$$" in notice.message
    assert fragment not in report.model_dump_json()


def test_other_warnings_are_not_shown(tmp_path: Path) -> None:
    stderr = f'level=warning msg="{SENTINEL} is obsolete"\nThe "{SENTINEL} x" variable is not set'

    project = discover(tmp_path, runner=Runner(CONFIG, stderr))

    assert SENTINEL not in project.model_dump_json()
    assert "unset_variables" not in notices(validate_project(project))


def test_inactive_profiles_are_named(tmp_path: Path) -> None:
    runner = Runner(CONFIG, profiles="debug\nfull\nweb\n")

    project = discover(tmp_path, runner=runner)

    assert project.profile_lookup == "not_needed"
    assert notices(validate_project(project))["inactive_profiles"] == ("debug", "full")
    assert len(runner.calls) == 2


def test_a_secret_of_the_caller_in_a_profile_name_is_hidden(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MY_API_TOKEN", SENTINEL)

    project = discover(tmp_path, runner=Runner(CONFIG, profiles=f"{SENTINEL}\n"))

    assert SENTINEL not in project.model_dump_json()
    assert len(project.inactive_profiles) == 1


def test_profiles_are_read_when_services_share_a_container_name(tmp_path: Path) -> None:
    environment = {"REDIS_URL": "redis://cache:6379"}
    config = {"name": "demo", "services": {"api": {"environment": environment}}}
    runner = Runner(config, profiles="gpu\n")
    services = {**config["services"], "cache": {"profiles": ["gpu"]}}  # type: ignore[dict-item]
    runner.answers["--no-consistency"] = RunResult(0, json.dumps({"services": services}), "")

    project = discover(tmp_path, runner=runner)

    assert project.profile_lookup == "read"
    assert [service.name for service in project.inactive_services] == ["cache"]


# --- Output ----------------------------------------------------------------------------


def test_the_scope_is_shown_in_every_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    environment = {"DATABASE_URL": "postgres://db/app"}
    config = {"name": "demo", "services": {"api": {"environment": environment}, "db": {}}}
    for service in config["services"].values():  # type: ignore[attr-defined]
        service["networks"] = {"default": None}
    runner = Runner(config, unset("API_KEY"), "debug\n")

    def fake_discover(path: Path, files: Any = (), *, timeout: float) -> Any:
        return discover(path, files, runner=runner, timeout=timeout)

    monkeypatch.setattr(cli, "discover", fake_discover)

    result = CliRunner().invoke(cli.app, ["validate", str(tmp_path), "--fail-on", "warning"])

    assert result.exit_code == 0, result.output
    footer = result.stdout[result.stdout.index("Checked: ") :].splitlines()
    assert footer[0] == "Checked: 2 services, 1 connection"
    assert [line[:6] for line in footer[1:]] == ["Note: ", "Note: "]
    text = summary(validate_project(discover(tmp_path, runner=runner)))
    assert "Checked: 2 services, 1 connection" in text
    assert "API\\_KEY" in text


# --- Values that are not hosts ---------------------------------------------------------


@pytest.mark.parametrize("value", ["true", "False", "none", "null", "on", "1", "0xAb12"])
def test_a_flag_is_not_a_host(value: str) -> None:
    assert validate({"SELF_HOST": value}).unchecked == ()


def test_a_flag_with_a_port_is_a_host() -> None:
    assert [item.host for item in validate({"A_HOST": "on:80"}).unchecked] == ["on"]
