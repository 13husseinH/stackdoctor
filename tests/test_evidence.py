"""Tests for evidence items, references between them, and report checks."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import (
    EvidenceError,
    check_report,
    config_item,
    format_ref,
    make_evidence,
    make_item_evidence,
    resolve_path,
)
from stackdoctor.models import (
    REPORT_SCHEMA_VERSION,
    ComposeProject,
    EvidenceItem,
    EvidenceRef,
    Finding,
    InactiveService,
    Severity,
    ValidationReport,
)
from stackdoctor.redaction import REDACTED
from stackdoctor.validation import validate_project


@pytest.fixture
def project(basic_compose_dir: Path) -> ComposeProject:
    config = json.loads((basic_compose_dir / "config.json").read_text("utf-8"))
    return parse_compose_config(config)


def runtime_item() -> EvidenceItem:
    return EvidenceItem(
        id="inspect:db",
        source="container_inspect",
        subject="db",
        description="docker inspect db (state)",
        collected_at=datetime(2026, 1, 1, tzinfo=UTC),
        data={"state": {"status": "exited", "exit_code": 1}, "networks": ["backend"]},
    )


def finding(*refs: EvidenceRef) -> Finding:
    return Finding(rule_id="SD999", severity=Severity.ERROR, title="t", message="m", evidence=refs)


def report(
    project: ComposeProject, *findings: Finding, items: tuple[EvidenceItem, ...] = ()
) -> ValidationReport:
    return ValidationReport(
        project=project.name, findings=findings, evidence=(config_item(project), *items)
    )


# --- Evidence items ----------------------------------------------------------------------


def test_config_item_holds_the_keyed_project(project: ComposeProject) -> None:
    item = config_item(project)

    assert (item.id, item.source, item.collected_at) == ("config", "compose_config", None)
    assert resolve_path(item.data, ("services", "db", "depends_on")) == {}
    networks = item.data["networks"]
    assert isinstance(networks, dict)
    assert sorted(networks) == ["backend", "frontend"]


def test_item_data_strings_are_redacted_again() -> None:
    # Defense in depth: even if a producer forgets to redact, credentials in
    # URLs and sensitive key=value pairs do not survive into an item.
    item = EvidenceItem(
        id="log:db",
        source="container_log",
        description="d",
        data={
            "events": [
                {"line": "connect postgres://app:SD_FAKE_SENTINEL_ITEM_0901@db:5432/app"},
                {"line": "retrying with password=SD_FAKE_SENTINEL_ITEM_0901"},
            ],
            "count": 2,
        },
    )

    dumped = item.model_dump_json()
    assert "SD_FAKE_SENTINEL_ITEM_0901" not in dumped
    assert f"postgres://app:{REDACTED}@db:5432/app" in dumped
    assert item.data["count"] == 2


def test_item_requires_an_aware_timestamp() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        EvidenceItem(
            id="x",
            source="host_probe",
            description="d",
            collected_at=datetime(2026, 1, 1),  # naive on purpose
            data={},
        )


# --- References ---------------------------------------------------------------------------


def test_make_item_evidence_records_the_value() -> None:
    ref = make_item_evidence(runtime_item(), "state", "exit_code")

    assert ref == EvidenceRef(item="inspect:db", path=("state", "exit_code"), excerpt="1")
    assert format_ref(ref) == "inspect:db:state.exit_code"


def test_config_refs_are_formatted_without_the_item(project: ComposeProject) -> None:
    ref = make_evidence(project, "services", "api", "ports", 0)

    assert ref.item == "config"
    assert format_ref(ref) == "services.api.ports[0]"


def test_make_item_evidence_rejects_missing_paths() -> None:
    with pytest.raises(EvidenceError, match=r"state.health"):
        make_item_evidence(runtime_item(), "state", "health")


# --- Report checks ------------------------------------------------------------------------


def test_report_with_runtime_evidence_checks_out(project: ComposeProject) -> None:
    item = runtime_item()
    checked = report(
        project,
        finding(
            make_evidence(project, "services", "db", "image"), make_item_evidence(item, "state")
        ),
        items=(item,),
    )

    check_report(checked)
    assert checked.schema_version == REPORT_SCHEMA_VERSION


def test_report_rejects_refs_to_items_it_does_not_hold(project: ComposeProject) -> None:
    with pytest.raises(ValidationError, match=r"not in the report: \['inspect:db'\]"):
        report(project, finding(make_item_evidence(runtime_item(), "state")))


def test_report_rejects_duplicate_item_ids(project: ComposeProject) -> None:
    with pytest.raises(ValidationError, match="unique"):
        report(project, items=(config_item(project),))


@pytest.mark.parametrize(
    ("ref", "message"),
    [
        (EvidenceRef(path=("services", "nope"), excerpt="x"), "does not resolve: services.nope"),
        (EvidenceRef(path=("services", "db", "image"), excerpt="forged"), "does not match"),
    ],
)
def test_check_report_rejects_bad_refs(
    project: ComposeProject, ref: EvidenceRef, message: str
) -> None:
    with pytest.raises(EvidenceError, match=message):
        check_report(report(project, finding(ref)))


def test_validation_refuses_to_return_unsupported_findings(project: ComposeProject) -> None:
    def forging_rule(p: ComposeProject) -> list[Finding]:
        return [finding(EvidenceRef(path=("services", "db", "image"), excerpt="mysql:8"))]

    with pytest.raises(EvidenceError, match="SD999"):
        validate_project(project, [forging_rule])


def test_validation_report_carries_the_config_item(project: ComposeProject) -> None:
    result = validate_project(project, [])

    assert [item.id for item in result.evidence] == ["config"]
    assert result.evidence[0] == config_item(project)


def test_check_report_also_catches_missing_items_itself(project: ComposeProject) -> None:
    # model_construct() skips the report's own validator; check_report must
    # not rely on it.
    unchecked = ValidationReport.model_construct(
        project=project.name,
        findings=(finding(make_item_evidence(runtime_item(), "state")),),
        evidence=(config_item(project),),
    )

    with pytest.raises(EvidenceError, match="'inspect:db' is missing"):
        check_report(unchecked)


def test_inactive_services_and_networks_are_addressed_by_name() -> None:
    project = parse_compose_config(
        {
            "name": "demo",
            "services": {"api": {"networks": {"shared": None}}},
            "networks": {"shared": {"external": True}},
        },
        inactive_services=[InactiveService(name="cache", names=("c1",), profiles=("full",))],
        profile_lookup="read",
    )
    data = config_item(project).data

    assert resolve_path(data, ("inactive_services", "cache", "profiles")) == ["full"]
    assert resolve_path(data, ("networks", "shared", "external")) is True
