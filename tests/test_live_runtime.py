"""Live checks against real containers (opt in with --run-runtime).

Starts fixtures through the isolation harness (tests/runtime_harness.py) and
runs `stackdoctor.live.collect` against them, so the inspect template and the
parsing are exercised on a real Docker engine.
"""

from pathlib import Path

import pytest

from runtime_harness import IsolatedProject
from stackdoctor.evidence import check_report
from stackdoctor.live import collect
from stackdoctor.models import Finding
from stackdoctor.validation import validate_project

pytestmark = pytest.mark.runtime

FIXTURES = Path(__file__).parent / "fixtures"


def live_only(findings: tuple[Finding, ...]) -> list[Finding]:
    # The harness replaces `api` with a client from the postgres image, so the
    # static rules see an extra, unconfigured postgres. These tests are about
    # the live rules (SD2xx); the static ones are tested on the fixtures.
    return [f for f in findings if f.rule_id.startswith("SD2")]


def test_healthy_project_has_no_live_findings(tmp_path: Path) -> None:
    with IsolatedProject(FIXTURES / "runtime" / "control", tmp_path) as harness:
        assert harness.start("db").returncode == 0
        harness.wait_until_ready("db", "app")
        project = harness.project()

        snapshot = collect(project)

    report = validate_project(project, live=snapshot)
    check_report(report)
    assert live_only(report.findings) == []
    assert sorted(snapshot.containers) == ["db"]
    db = snapshot.containers["db"]
    assert (db.status, db.exit_code, db.health) == ("running", 0, None)
    assert db.networks == (f"{harness.name}_default",)


def test_exited_database_is_reported_live(tmp_path: Path) -> None:
    # SD107's fixture: the database refuses to initialize and exits.
    with IsolatedProject(FIXTURES / "compose" / "faults" / "postgres-no-password", tmp_path) as h:
        h.start("db")
        h.wait_until_exited("db")
        project = h.project()

        report = validate_project(project, live=collect(project))

    check_report(report)
    (sd201,) = live_only(report.findings)
    assert (sd201.rule_id, sd201.service) == ("SD201", "db")
    assert "exited with code 1" in sd201.message
