"""Live checks of containers that stopped, never started, or lost a shared network."""

from typing import Any

import pytest

from stackdoctor.cli import format_report
from stackdoctor.discovery import RunResult
from stackdoctor.errorlog import ERROR_TAIL_LINES
from stackdoctor.live import INSPECT_TEMPLATE
from stackdoctor.models import ComposeProject, Finding, ValidationReport
from test_live_gaps import Docker, check, compose, notes, running

SECRET = "Fake sentinel starts 1701"
PORT_TAKEN = (
    "failed to set up container networking: driver failed programming external connectivity "
    "on endpoint shop-web-1 (4a3a49bb9a8fa6d1ee46bba09dc141ce75c2a058fd16d937181fdf9f49bc8ad0): "
    "Bind for 0.0.0.0:8080 failed: port is already allocated"
)


def sd2(report: ValidationReport) -> list[tuple[str, str, str | None]]:
    return [
        (f.rule_id, f.severity.value, f.service)
        for f in report.findings
        if f.rule_id.startswith("SD2")
    ]


def created(service: str, **state: Any) -> dict[str, Any]:
    return running(service, **{"status": "created", "started_at": "0001-01-01T00:00:00Z", **state})


def log(text: str) -> RunResult:
    return RunResult(0, "", f"2026-12-22T10:00:00.000000000Z {text}\n")


def only(report: ValidationReport) -> Finding:
    [finding] = [f for f in report.findings if f.rule_id.startswith("SD2")]
    return finding


# --- The last error of a stopped container ---------------------------------------------------


@pytest.mark.parametrize("state", [{"status": "exited", "exit_code": 1}, {"status": "restarting"}])
def test_a_stopped_container_shows_its_last_error(state: dict[str, Any]) -> None:
    project = compose(db={"environment": {"DB_PASSWORD": SECRET}})
    docker = Docker(running("db", **state), logs=log(f"Error: {SECRET} is not valid"))
    report = check(project, docker, error_lines=True)

    finding = only(report)
    assert finding.rule_id == "SD201"
    assert 'Its log says: "Error: [REDACTED] is not valid"' in finding.message
    assert finding.evidence[-1].item == "error:db"
    assert SECRET not in report.model_dump_json() + format_report(report)
    [args] = [args for args, _ in docker.calls if args[1] == "logs"]
    assert args[2:] == ["--timestamps", "--tail", str(ERROR_TAIL_LINES), "db0001"]


def test_the_name_of_a_missing_variable_stays_readable() -> None:
    docker = Docker(running("app", status="exited", exit_code=1), logs=log("KeyError: 'DB_KEY'"))
    report = check(compose(app={}), docker, error_lines=True)

    assert "Its log says: \"KeyError 'DB_KEY'\"" in only(report).message


def test_error_lines_are_only_read_when_asked_for() -> None:
    # MCP and `diagnose` don't ask: the text would go to an AI provider.
    docker = Docker(running("app", status="exited", exit_code=1), logs=log("Error: x"))
    report = check(compose(app={}), docker)

    assert "log says" not in only(report).message
    assert not [args for args, _ in docker.calls if args[1] == "logs"]


@pytest.mark.parametrize("state", [{}, {"status": "exited"}, {"status": "paused"}])
def test_the_log_of_a_container_without_a_problem_is_not_read(state: dict[str, Any]) -> None:
    docker = Docker(running("app", **state), logs=log("Error: x"))
    check(compose(app={}), docker, error_lines=True)

    assert not [args for args, _ in docker.calls if args[1] == "logs"]


def test_a_log_that_cannot_be_read_is_a_note() -> None:
    docker = Docker(running("app", status="dead"), logs=RunResult(1, "", "no such driver"))
    report = check(compose(app={}), docker, error_lines=True)

    assert only(report).message.endswith("is dead.")
    assert notes(report, "log_unreadable") == ["The log of app could not be read: no such driver."]


# --- Containers that never started -------------------------------------------------------------


def test_a_start_that_docker_refused() -> None:
    docker = Docker(running("db"), created("web", exit_code=128, start_error=PORT_TAKEN))
    report = check(compose(db={}, web={}), docker)

    finding = only(report)
    assert (finding.rule_id, finding.severity.value, finding.service) == ("SD201", "error", "web")
    assert finding.title == "web never started"
    assert "Bind for 0.0.0.0:8080 failed: port is already allocated" in finding.message
    assert "4a3a49bb" not in finding.message
    assert finding.hint and "docker ps --filter publish=8080" in finding.hint


def test_dockers_reason_is_redacted_and_plain() -> None:
    project = compose(web={"environment": {"API_TOKEN": SECRET}})
    error = f'exec: "{SECRET}": \x1b[31mnot found'
    report = check(project, Docker(created("web", exit_code=127, start_error=error)))

    assert 'exec: "[REDACTED]": not found' in only(report).message
    assert SECRET not in report.model_dump_json()
    assert "\\u001b" not in report.model_dump_json()


def test_a_start_that_failed_after_an_earlier_run_shows_that_reason() -> None:
    state = {"status": "exited", "exit_code": 128, "start_error": PORT_TAKEN}
    docker = Docker(running("web", **state), logs=log("Error: from the earlier run"))
    report = check(compose(web={}), docker, error_lines=True)

    assert "port is already allocated" in only(report).message
    assert "earlier run" not in report.model_dump_json()


def waits(condition: str) -> dict[str, Any]:
    return {"depends_on": {"db": {"condition": condition}}}


@pytest.mark.parametrize(
    ("condition", "state"),
    [
        ("service_healthy", {"health": "unhealthy"}),
        ("service_healthy", {"status": "exited", "exit_code": 1}),
        ("service_completed_successfully", {"status": "exited", "exit_code": 2}),
        ("service_started", {"status": "created", "exit_code": 127, "start_error": "x"}),
    ],
)
def test_a_service_that_waits_for_one_that_failed(condition: str, state: dict[str, Any]) -> None:
    project = compose(db={"healthcheck": {"test": ["CMD", "x"]}}, web=waits(condition))
    report = check(project, Docker(running("db", **state), created("web")))

    [finding] = [f for f in report.findings if f.service == "web"]
    assert (finding.rule_id, finding.severity.value) == ("SD201", "warning")
    assert finding.title == "web never started"
    assert "db" in finding.message


@pytest.mark.parametrize(
    ("project", "containers"),
    [
        # Still coming up.
        (
            compose(db={"healthcheck": {"test": ["CMD", "x"]}}, web=waits("service_healthy")),
            [running("db", health="starting"), created("web")],
        ),
        (
            compose(db={}, web=waits("service_completed_successfully")),
            [running("db"), created("web")],
        ),
        # `docker compose create`, or a service that was never asked for.
        (compose(db={}, web={}), [created("db"), created("web")]),
        (compose(db={}, web={}), [running("db"), created("web")]),
        (compose(db={}, web={}), [running("db")]),
        # A job that finished.
        (
            compose(db={}, web=waits("service_completed_successfully")),
            [running("db", status="exited"), running("web")],
        ),
        (compose(db={}, web={}), [running("db", status="exited"), running("web")]),
    ],
)
def test_no_finding_without_a_failure(
    project: ComposeProject, containers: list[dict[str, Any]]
) -> None:
    assert sd2(check(project, Docker(*containers), error_lines=True)) == []


def test_a_needed_service_that_never_started_is_reported_once() -> None:
    project = compose(db={}, web={"environment": {"DB_HOST": "db"}})
    docker = Docker(created("db", exit_code=128, start_error=PORT_TAKEN), running("web"))

    assert sd2(check(project, docker)) == [("SD201", "error", "db")]


# --- A shared network that is gone ---------------------------------------------------------------

OWNER = "a" * 64
EARLY, LATE = "2026-12-22T10:00:00.5Z", "2026-12-22T10:00:00.500000001Z"


def sharing(owner: dict[str, Any], cache: dict[str, Any]) -> ValidationReport:
    project = compose(vpn={}, cache={"network_mode": "service:vpn", "networks": None})
    states = {"network_mode": f"container:{OWNER}", "networks": [], **cache}
    return check(project, Docker(running("vpn", id=OWNER, **owner), running("cache", **states)))


@pytest.mark.parametrize(
    ("owner", "cache", "reason"),
    [
        ({"started_at": LATE}, {"started_at": EARLY}, "restarted"),
        (
            {"started_at": LATE},
            {"started_at": LATE, "network_mode": f"container:{'b' * 64}"},
            "replaced",
        ),
    ],
)
def test_the_owner_of_a_shared_network_was_restarted(
    owner: dict[str, Any], cache: dict[str, Any], reason: str
) -> None:
    finding = only(sharing(owner, cache))

    assert (finding.rule_id, finding.severity.value, finding.service) == (
        "SD211",
        "error",
        "cache",
    )
    assert reason in finding.message
    assert finding.hint == "Recreate it: docker compose up -d --force-recreate cache"


@pytest.mark.parametrize(
    ("owner", "cache"),
    [
        ({"started_at": EARLY}, {"started_at": LATE}),
        ({"started_at": EARLY}, {"started_at": EARLY}),
        ({"started_at": LATE}, {"started_at": EARLY, "status": "exited"}),
        ({"started_at": LATE, "status": "exited"}, {"started_at": EARLY}),
        ({"started_at": None}, {"started_at": EARLY}),
        ({"started_at": LATE}, {"started_at": EARLY, "network_mode": "shop_net"}),
    ],
)
def test_a_shared_network_that_works(owner: dict[str, Any], cache: dict[str, Any]) -> None:
    assert "SD211" not in {rule for rule, _, _ in sd2(sharing(owner, cache))}


def test_with_several_owners_the_network_is_not_judged() -> None:
    project = compose(vpn={}, cache={"network_mode": "service:vpn", "networks": None})
    docker = Docker(
        running("vpn", id="b" * 64),
        running("vpn", id=OWNER),
        running("cache", network_mode=f"container:{OWNER}", networks=[]),
    )

    assert sd2(check(project, docker)) == []


def test_only_named_fields_are_asked_for() -> None:
    assert ".State.Error" in INSPECT_TEMPLATE
    assert ".HostConfig.NetworkMode" in INSPECT_TEMPLATE
    assert "Env" not in INSPECT_TEMPLATE
