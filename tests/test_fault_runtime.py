"""Runtime confirmation of the fault scenarios (opt in with --run-runtime).

Each fault fixture is started in an isolated, disposable environment
(tests/runtime_harness.py) and must fail at runtime exactly as
docs/fault-scenarios.md says. Each test also checks that `validate` reports the
scenario's rule on the same fixture, tying the static finding to the runtime
failure. A positive control, the same client and server configured correctly,
must connect; otherwise a failure could come from the harness.

These tests start containers. They run in the Docker integration workflow on
GitHub's disposable runners, and locally only with --run-runtime.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

from runtime_harness import IsolatedProject
from stackdoctor.discovery import parse_compose_config
from stackdoctor.validation import validate_project

FIXTURES = Path(__file__).parent / "fixtures"
FAULTS = FIXTURES / "compose" / "faults"
CONTROL = FIXTURES / "runtime" / "control"


@dataclass(frozen=True)
class Scenario:
    fixture: str
    rule_id: str
    # "client": the api client fails to connect, with `symptom` in its output.
    # "startup": `docker compose up api` fails, with `symptom` in its output.
    # "server": the database container exits, with `symptom` in its logs.
    kind: str
    symptom: str
    server: str = "db"  # the PostgreSQL service


SCENARIOS = [
    Scenario(
        "unknown-host",
        "SD101",
        "client",
        r'could not translate host name "postgress"',
        server="postgres",
    ),
    Scenario("no-shared-network", "SD102", "client", r'could not translate host name "db"'),
    Scenario("host-port-internal", "SD103", "client", r"port 5433 failed: Connection refused"),
    Scenario(
        "localhost-reference",
        "SD104",
        "client",
        r'server at "localhost" \([^)]*\), port 5432 failed: Connection refused',
    ),
    Scenario(
        "healthy-without-healthcheck",
        "SD105",
        "startup",
        r"dependency failed to start: container \S+ has no healthcheck configured",
    ),
    Scenario(
        "credential-mismatch",
        "SD106",
        "client",
        r'FATAL:\s+password authentication failed for user "app"',
    ),
    Scenario(
        "postgres-no-password",
        "SD107",
        "server",
        r"Database is uninitialized and superuser password is not specified",
    ),
    Scenario("database-mismatch", "SD108", "client", r'FATAL:\s+database "orders" does not exist'),
]


def static_rules(compose_dir: Path) -> set[str]:
    config = json.loads((compose_dir / "config.json").read_text(encoding="utf-8"))
    return {f.rule_id for f in validate_project(parse_compose_config(config)).findings}


def test_every_fault_fixture_has_a_runtime_scenario() -> None:
    fixtures = {path.name for path in FAULTS.iterdir() if (path / "compose.yaml").is_file()}

    assert fixtures == {scenario.fixture for scenario in SCENARIOS}


@pytest.mark.runtime
def test_positive_control_connects(tmp_path: Path) -> None:
    with IsolatedProject(CONTROL, tmp_path) as project:
        assert project.start("db").returncode == 0
        project.wait_until_ready("db", "app")
        # The isolation the harness promises, checked on the running project.
        networks = project.networks_internal()
        publishers = project.state("db").get("Publishers") or []

        client = project.run_client()

    assert networks and all(networks.values()), networks
    assert not [p for p in publishers if p.get("PublishedPort")], publishers

    assert client.returncode == 0, client.stderr
    assert static_rules(CONTROL) == set()


@pytest.mark.runtime
@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: f"{s.rule_id}-{s.fixture}")
def test_fault_fails_at_runtime_as_documented(scenario: Scenario, tmp_path: Path) -> None:
    compose_dir = FAULTS / scenario.fixture
    assert scenario.rule_id in static_rules(compose_dir)

    with IsolatedProject(compose_dir, tmp_path) as project:
        if scenario.kind == "client":
            assert project.start(scenario.server).returncode == 0
            project.wait_until_ready(scenario.server, "app")
            result = project.run_client()
            assert result.returncode != 0
            output = result.stdout + result.stderr
        elif scenario.kind == "startup":
            result = project.start("api")
            assert result.returncode != 0
            output = result.stdout + result.stderr
        else:
            project.start(scenario.server)
            state = project.wait_until_exited(scenario.server)
            assert state.get("ExitCode") != 0
            output = project.logs(scenario.server)

    assert re.search(scenario.symptom, output), output[-2000:]
