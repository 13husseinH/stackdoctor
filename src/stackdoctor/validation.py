"""Configuration validation: run the rules over a discovered project.

Deterministic and read-only. It works on the redacted `ComposeProject`, so
findings, messages and evidence excerpts never contain secret values.

The report carries the evidence its findings cite, and every reference is
resolved again (`check_report`) before the report is returned: a rule that
cites data that does not exist is a bug, and fails loudly instead of producing
an unsupported finding.
"""

from collections.abc import Sequence

from stackdoctor import rules as rules_module
from stackdoctor.evidence import check_report, config_item
from stackdoctor.live import Snapshot, live_findings
from stackdoctor.models import ComposeProject, Severity, ValidationReport
from stackdoctor.rules import Rule

_SEVERITY_RANK = {Severity.ERROR: 2, Severity.WARNING: 1}


def validate_project(
    project: ComposeProject,
    rules: Sequence[Rule] | None = None,
    *,
    live: Snapshot | None = None,
) -> ValidationReport:
    """Run ``rules`` (default: all registered rules) and build a report.

    With ``live`` (collected by `stackdoctor.live.collect`), the live rules run
    too, and the report carries the live evidence and a summary.
    """
    active = rules_module.ALL_RULES if rules is None else rules
    static = [finding for rule in active for finding in rule(project)]
    dynamic = live_findings(project, live) if live is not None else []
    findings = sorted(
        (*static, *dynamic),
        key=lambda f: (
            -_SEVERITY_RANK[f.severity],
            f.rule_id,
            f.service or "",
            [str(part) for part in f.evidence[0].path],
        ),
    )
    report = ValidationReport(
        project=project.name,
        dependencies=project.dependencies,
        findings=tuple(findings),
        error_count=sum(f.severity is Severity.ERROR for f in findings),
        warning_count=sum(f.severity is Severity.WARNING for f in findings),
        evidence=(config_item(project), *(live.evidence() if live is not None else ())),
        live=live.summary() if live is not None else None,
    )
    check_report(report)
    return report


def fails(report: ValidationReport, threshold: Severity) -> bool:
    """Whether the report has a finding at or above ``threshold``."""
    return any(_SEVERITY_RANK[f.severity] >= _SEVERITY_RANK[threshold] for f in report.findings)
