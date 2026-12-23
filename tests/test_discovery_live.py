"""Live discovery against a real `docker compose` (opt in with --run-docker).

For every Compose fixture (the `basic` project, each fault scenario, the
other rules and the working examples), these
tests check that the installed Compose version still produces the captured
`config.json` (fixture drift), that validating the live result yields the
fixture's `expected.json`, and that no fixture secret leaks. They need
only the Docker CLI with the Compose plugin; `docker compose config` does not
start containers.
"""

import json
import re
from pathlib import Path

import pytest

from stackdoctor.discovery import discover
from stackdoctor.validation import validate_project
from working_fixtures import WORKING_DIRS, captured_runner

pytestmark = pytest.mark.docker

FIXTURES_ROOT = Path(__file__).parent / "fixtures" / "compose"
CHECKS_ROOT = Path(__file__).parent / "fixtures" / "checks"
FIXTURE_DIRS = [
    *sorted(path.parent for path in FIXTURES_ROOT.rglob("compose.yaml")),
    *sorted(path.parent for path in CHECKS_ROOT.glob("*/compose.yaml")),
    *WORKING_DIRS,
]
SENTINEL = re.compile(r"SD_FAKE_SENTINEL_\w+")


@pytest.mark.parametrize("compose_dir", FIXTURE_DIRS, ids=lambda p: p.name)
def test_live_discovery_matches_captured_fixture(compose_dir: Path) -> None:
    captured = discover(compose_dir, runner=captured_runner(compose_dir))

    assert discover(compose_dir) == captured


@pytest.mark.parametrize("compose_dir", FIXTURE_DIRS, ids=lambda p: p.name)
def test_live_validation_matches_expected_findings(compose_dir: Path) -> None:
    expected = json.loads((compose_dir / "expected.json").read_text(encoding="utf-8"))

    report = validate_project(discover(compose_dir))

    assert [(f.rule_id, f.service) for f in report.findings] == [
        (f["rule_id"], f["service"]) for f in expected["findings"]
    ]
    assert [(i.reason, i.variable, i.host) for i in report.unchecked] == [
        (i["reason"], i["variable"], i["host"]) for i in expected.get("unchecked", [])
    ]


@pytest.mark.parametrize("compose_dir", FIXTURE_DIRS, ids=lambda p: p.name)
def test_live_results_contain_no_fixture_secrets(compose_dir: Path) -> None:
    secrets = set(SENTINEL.findall((compose_dir / "compose.yaml").read_text(encoding="utf-8")))
    assert secrets, "every fixture should carry sentinel secrets"

    project = discover(compose_dir)
    dumped = project.model_dump_json() + validate_project(project).model_dump_json()

    for secret in secrets:
        assert secret not in dumped
