"""Live checks against real containers (opt in with --run-runtime).

Starts fixtures through the isolation harness (tests/runtime_harness.py) and
runs `stackdoctor.live.collect`, with probes, against them. This exercises the
inspect template, the log parser and the probe containers on a real Docker
engine, and checks that the live checks **agree** with the static rules: for
each fault scenario that is observable at runtime, `--live --probe` reports
the matching live finding.

SD104 (localhost) and SD105 (healthcheck) have no live counterpart: a probe
container has its own localhost, and with SD105 the client container is never
started, so there is nothing running to inspect.
"""

import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from runtime_harness import COMMAND_TIMEOUT, POSTGRES_IMAGE, TEST_LABEL, IsolatedProject
from stackdoctor.dependencies import find_host_references
from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.live import collect
from stackdoctor.models import Finding, ValidationReport
from stackdoctor.validation import validate_project

pytestmark = pytest.mark.runtime

FIXTURES = Path(__file__).parent / "fixtures"
FAULTS = FIXTURES / "compose" / "faults"


def live_only(findings: tuple[Finding, ...]) -> list[Finding]:
    # The harness replaces `api` with a client from the postgres image, so the
    # static rules see an extra, unconfigured postgres. These tests are about
    # the live rules (SD2xx); the static ones are tested on the fixtures.
    return [f for f in findings if f.rule_id.startswith("SD2")]


def live_report(harness: IsolatedProject) -> ValidationReport:
    project = harness.project()
    report = validate_project(project, live=collect(project, probe=True))
    check_report(report)
    return report


def test_healthy_project_has_no_live_findings(tmp_path: Path) -> None:
    with IsolatedProject(FIXTURES / "runtime" / "control", tmp_path) as harness:
        assert harness.start("db").returncode == 0
        harness.wait_until_ready("db", "app")
        project = harness.project()
        snapshot = collect(project, probe=True)

    report = validate_project(project, live=snapshot)
    check_report(report)
    assert live_only(report.findings) == []
    db = snapshot.containers["db"]
    assert (db.status, db.exit_code, db.health) == ("running", 0, None)
    assert db.networks == (f"{harness.name}_default",)
    # The probes ran and saw a working connection.
    assert [item.data["checks"] for _, item in snapshot.probes] == [
        [{"host": "db", "port": 5432, "dns": "ok", "tcp": "open"}]
    ]
    assert [item.data["result"] for _, _, item in snapshot.pg_checks] == ["accepting"]
    assert snapshot.probe_errors == 0


def test_docker_resolves_the_hostname_of_a_container(tmp_path: Path) -> None:
    with IsolatedProject(FIXTURES / "runtime" / "hostname", tmp_path) as harness:
        assert harness.start("db").returncode == 0
        harness.wait_until_ready("db", "app")
        project = harness.project()
        report = validate_project(project, live=collect(project, probe=True))
        client = harness.run_client()

    assert client.returncode == 0, client.stderr
    assert [ref.target for ref in find_host_references(project.services)] == ["db"]
    assert live_only(report.findings) == []


def test_the_probe_does_not_cause_an_error_in_the_next_run(tmp_path: Path) -> None:
    # A server with `trust` logs an error for each login with an unknown name.
    with IsolatedProject(FIXTURES / "runtime" / "trust", tmp_path) as harness:
        assert harness.start("db").returncode == 0
        harness.wait_until_ready("db", "app")
        assert harness.run_client().returncode == 0
        first, second = live_report(harness), live_report(harness)

    assert live_only(first.findings) == []
    assert live_only(second.findings) == []


def test_a_port_that_docker_publishes_twice_is_checked_once() -> None:
    # Docker lists such a port for IPv4 and for IPv6. The harness publishes no
    # ports, so this starts a container that only sleeps, on a random port.
    name = f"sdrt-port-{secrets.token_hex(4)}"
    config = {"name": name, "services": {"web": {"image": POSTGRES_IMAGE}}}
    project = parse_compose_config(config)
    labels = {"project": name, "service": "web", "oneoff": "False"}
    options = [f"--label=com.docker.compose.{key}={value}" for key, value in labels.items()]
    command = ["docker", "run", "-d", "--rm", "--name", name, f"--label={TEST_LABEL}=runtime"]
    command += [*options, "-p", "8000", "--entrypoint", "sleep", POSTGRES_IMAGE, "120"]
    subprocess.run(command, check=True, capture_output=True, timeout=COMMAND_TIMEOUT)
    try:
        snapshot = collect(project)
        report = validate_project(project, live=snapshot)
    finally:
        subprocess.run(
            ["docker", "rm", "-f", "-v", name], check=True, capture_output=True, timeout=60
        )

    check_report(report)
    assert snapshot.containers["web"].published
    assert [item.data["container_port"] for _, item in snapshot.host_checks] == [8000]


@dataclass(frozen=True)
class Agreement:
    fixture: str
    static_rule: str
    live_rule: str
    server: str = "db"
    # Run the client once first: the server logs the error when it connects, and
    # Compose creates the client's networks, which the probe joins.
    run_client_first: bool = False


AGREEMENTS = [
    Agreement("unknown-host", "SD101", "SD205", server="postgres"),
    # The probe joins api's networks, which exist once api has run.
    Agreement("no-shared-network", "SD102", "SD205", run_client_first=True),
    Agreement("host-port-internal", "SD103", "SD206"),
    Agreement("credential-mismatch", "SD106", "SD208", run_client_first=True),
    Agreement("database-mismatch", "SD108", "SD209", run_client_first=True),
]


@pytest.mark.parametrize("case", AGREEMENTS, ids=lambda c: f"{c.static_rule}-{c.live_rule}")
def test_live_checks_confirm_the_static_finding(case: Agreement, tmp_path: Path) -> None:
    with IsolatedProject(FAULTS / case.fixture, tmp_path) as harness:
        assert harness.start(case.server).returncode == 0
        harness.wait_until_ready(case.server, "app")
        if case.run_client_first:
            assert harness.run_client().returncode != 0
        report = live_report(harness)

    assert case.static_rule in {f.rule_id for f in report.findings}
    assert case.live_rule in {f.rule_id for f in live_only(report.findings)}, [
        (f.rule_id, f.message) for f in report.findings
    ]


def test_exited_database_is_reported_live(tmp_path: Path) -> None:
    # SD107's fixture: the database refuses to initialize and exits.
    with IsolatedProject(FAULTS / "postgres-no-password", tmp_path) as harness:
        harness.start("db")
        harness.wait_until_exited("db")
        report = live_report(harness)

    (sd201,) = [f for f in live_only(report.findings) if f.rule_id == "SD201"]
    assert sd201.service == "db"
    assert "exited with code 1" in sd201.message
    assert "SD107" in {f.rule_id for f in report.findings}
