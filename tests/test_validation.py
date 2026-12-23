"""Tests for the validation engine and evidence references."""

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from stackdoctor import rules
from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import (
    EvidenceError,
    check_report,
    format_path,
    format_value,
    make_evidence,
    resolve_evidence,
)
from stackdoctor.models import ComposeProject, EvidenceRef, Finding, Severity
from stackdoctor.redaction import REDACTED
from stackdoctor.validation import fails, validate_project

FIXTURES_ROOT = Path(__file__).parent / "fixtures" / "compose"


def load(compose_dir: Path) -> ComposeProject:
    return parse_compose_config(json.loads((compose_dir / "config.json").read_text("utf-8")))


@pytest.fixture
def project(basic_compose_dir: Path) -> ComposeProject:
    return load(basic_compose_dir)


def finding(rule_id: str, severity: Severity, project: ComposeProject, *path: str | int) -> Finding:
    return Finding(
        rule_id=rule_id,
        severity=severity,
        title="t",
        message="m",
        service=str(path[1]) if len(path) > 1 else None,
        evidence=(make_evidence(project, *path),),
    )


# --- Evidence resolution ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "excerpt"),
    [
        (("name",), "stackdoctor-fixture-basic"),
        (
            ("services", "api", "environment", "DATABASE_URL"),
            f"postgres://app:{REDACTED}@db:5432/app",
        ),
        (("services", "api", "environment", "Db_Password"), REDACTED),
        (("services", "api", "ports", 0, "published"), "8000"),
        (("services", "api", "networks"), "backend, frontend"),
        (("services", "api", "depends_on", "db", "condition"), "service_healthy"),
        (("services", "api", "healthcheck"), "(none)"),
        (("services", "api", "expose"), "(empty)"),
        (("services", "db", "healthcheck", "retries"), "5"),
        (("networks", "backend", "driver"), "bridge"),
        (
            ("services", "web", "ports", 0),
            '{"host_ip": null, "protocol": "tcp", "published": "8080", "target": 80}',
        ),
    ],
)
def test_make_evidence_resolves_and_renders(
    project: ComposeProject, path: tuple[str | int, ...], excerpt: str
) -> None:
    ref = make_evidence(project, *path)

    assert ref == EvidenceRef(path=path, excerpt=excerpt)
    assert format_value(resolve_evidence(project, path)) == excerpt


def test_an_empty_value_is_shown_as_one() -> None:
    api = {"environment": {"EMPTY": ""}, "networks": {"default": None}}
    config = {"name": "demo", "services": {"api": api}, "networks": {"default": None}}

    ref = make_evidence(parse_compose_config(config), "services", "api", "environment", "EMPTY")
    assert ref.excerpt == '""'


@pytest.mark.parametrize(
    ("path", "where"),
    [
        (("services", "missing"), "services.missing"),
        (("services", "api", "environment", "NOPE"), "services.api.environment.NOPE"),
        (("services", "api", "ports", 5), "services.api.ports[5]"),
        (("services", "api", "ports", "0"), "services.api.ports.0"),
        (("services", "api", "name", "x"), "services.api.name.x"),
        (("services", "api", "depends_on", "web"), "services.api.depends_on.web"),
    ],
)
def test_unresolvable_evidence_is_rejected(
    project: ComposeProject, path: tuple[str | int, ...], where: str
) -> None:
    with pytest.raises(EvidenceError, match=f"does not resolve: {re.escape(where)}$"):
        resolve_evidence(project, path)


def test_format_path() -> None:
    assert format_path(("services", "my.api", "ports", 0, "target")) == (
        "services.my.api.ports[0].target"
    )


def test_findings_require_evidence() -> None:
    with pytest.raises(ValidationError, match="at least 1 item"):
        Finding(rule_id="X", severity=Severity.ERROR, title="t", message="m", evidence=())


# --- Engine ---------------------------------------------------------------------------------


def test_no_rules_means_no_findings(project: ComposeProject) -> None:
    report = validate_project(project, [])

    assert report.project == "stackdoctor-fixture-basic"
    assert report.findings == ()
    assert report.dependencies == project.dependencies
    assert (report.error_count, report.warning_count) == (0, 0)
    assert not fails(report, Severity.WARNING)


def test_findings_are_sorted_and_counted(project: ComposeProject) -> None:
    def rule_a(p: ComposeProject) -> list[Finding]:
        return [
            finding("SD200", Severity.WARNING, p, "services", "web", "networks"),
            finding("SD100", Severity.ERROR, p, "services", "web", "networks"),
        ]

    def rule_b(p: ComposeProject) -> list[Finding]:
        return [
            finding("SD100", Severity.ERROR, p, "services", "api", "networks"),
            finding("SD050", Severity.WARNING, p, "services", "db", "networks"),
        ]

    report = validate_project(project, [rule_a, rule_b])

    assert [(f.severity.value, f.rule_id, f.service) for f in report.findings] == [
        ("error", "SD100", "api"),
        ("error", "SD100", "web"),
        ("warning", "SD050", "db"),
        ("warning", "SD200", "web"),
    ]
    assert (report.error_count, report.warning_count) == (2, 2)


@pytest.mark.parametrize(
    ("severities", "threshold", "expected"),
    [
        ([], Severity.ERROR, False),
        ([Severity.WARNING], Severity.ERROR, False),
        ([Severity.WARNING], Severity.WARNING, True),
        ([Severity.ERROR], Severity.ERROR, True),
        ([Severity.ERROR], Severity.WARNING, True),
    ],
)
def test_fails_threshold(
    project: ComposeProject, severities: list[Severity], threshold: Severity, expected: bool
) -> None:
    def rule(p: ComposeProject) -> list[Finding]:
        return [finding("SD1", s, p, "services", "api", "networks") for s in severities]

    assert fails(validate_project(project, [rule]), threshold) is expected


def test_default_rules_are_read_at_call_time(
    project: ComposeProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    def rule(p: ComposeProject) -> list[Finding]:
        return [finding("SD999", Severity.ERROR, p, "services", "api", "networks")]

    monkeypatch.setattr(rules, "ALL_RULES", (rule,))

    assert [f.rule_id for f in validate_project(project).findings] == ["SD999"]


# --- Every registered rule cites resolvable evidence --------------------------------------


def fixture_dirs() -> list[Path]:
    return sorted(path.parent for path in FIXTURES_ROOT.rglob("config.json"))


@pytest.mark.parametrize("compose_dir", fixture_dirs(), ids=lambda p: p.name)
def test_full_reports_check_out(compose_dir: Path) -> None:
    check_report(validate_project(load(compose_dir)))


@pytest.mark.parametrize("compose_dir", fixture_dirs(), ids=lambda p: p.name)
def test_all_rules_cite_resolvable_evidence(compose_dir: Path) -> None:
    project = load(compose_dir)

    for rule in rules.ALL_RULES:
        for result in rule(project):
            for ref in result.evidence:
                assert format_value(resolve_evidence(project, ref.path)) == ref.excerpt, (
                    f"{result.rule_id}: evidence {format_path(ref.path)} does not match"
                )


def test_fixture_dirs_are_found() -> None:
    assert FIXTURES_ROOT / "basic" in fixture_dirs()
