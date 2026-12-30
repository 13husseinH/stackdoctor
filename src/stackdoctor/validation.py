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
from stackdoctor.appenv import AppEnv
from stackdoctor.evidence import check_report, config_item
from stackdoctor.live import Snapshot, dns_answers, live_findings, live_notices
from stackdoctor.logins import unchecked_server_logins
from stackdoctor.models import (
    ComposeProject,
    LiveSummary,
    Severity,
    UncheckedConnection,
    ValidationReport,
)
from stackdoctor.postgres import unchecked_logins
from stackdoctor.references import unchecked_connections
from stackdoctor.rules import Rule
from stackdoctor.scope import checked, has_gaps, notices

_SEVERITY_RANK = {Severity.ERROR: 2, Severity.WARNING: 1}


def validate_project(
    project: ComposeProject,
    rules: Sequence[Rule] | None = None,
    *,
    live: Snapshot | None = None,
    live_error: str | None = None,
    app_env: AppEnv | None = None,
) -> ValidationReport:
    """Run ``rules`` (default: all registered rules) and build a report.

    With ``live`` (collected by `stackdoctor.live.collect`), the live rules run
    too, and the report carries the live evidence and a summary. ``live_error``
    says why they could not run (redacted). ``app_env`` is what
    `stackdoctor.appenv.check_app_env` found in the `.env` files of apps outside Docker.
    """
    env = app_env or AppEnv()
    active = rules_module.ALL_RULES if rules is None else rules
    static = [finding for rule in active for finding in rule(project)]
    dynamic = live_findings(project, live) if live is not None else []
    findings = sorted(
        (*static, *env.findings, *dynamic),
        key=lambda f: (
            -_SEVERITY_RANK[f.severity],
            f.rule_id,
            f.service or "",
            [str(part) for part in f.evidence[0].path],
        ),
    )
    # A probe that got an answer has checked the connection after all.
    answered = dns_answers(live) if live is not None else frozenset()
    unchecked = tuple(
        item
        for item in (
            *unchecked_connections(project),
            *unchecked_logins(project),
            *unchecked_server_logins(project),
        )
        if not (item.reason == "external_network" and (item.service, item.host) in answered)
    )
    report = ValidationReport(
        project=project.name,
        dependencies=project.dependencies,
        findings=tuple(findings),
        error_count=sum(f.severity is Severity.ERROR for f in findings),
        warning_count=sum(f.severity is Severity.WARNING for f in findings),
        unchecked=unchecked,
        unchecked_count=len(unchecked),
        checked=checked(project, env_files=env.files, env_addresses=env.addresses),
        notices=(
            *notices(project, judged=len(unchecked) + env.addresses),
            *env.notices,
            *(live_notices(project, live) if live is not None else ()),
        ),
        evidence=(
            config_item(project),
            *env.evidence,
            *(live.evidence() if live is not None else ()),
        ),
        live=(
            LiveSummary(status="unavailable", reason=live_error)
            if live_error is not None
            else live.summary()
            if live is not None
            else None
        ),
    )
    check_report(report)
    return report


def result_line(report: ValidationReport) -> str | None:
    """The result in one sentence when there are no findings, or None."""
    if report.findings:
        return None
    if not report.unchecked:
        gaps = " in what could be checked" if has_gaps(report) else ""
        return f"No problems found{gaps}."
    return (
        "No problems found in what could be checked. "
        f"{count_connections(report)} couldn't be checked."
    )


def count_connections(report: ValidationReport) -> str:
    """The number of unchecked connections, as text ("1 connection")."""
    count = report.unchecked_count
    return f"{count} connection{'' if count == 1 else 's'}"


def format_connection(item: UncheckedConnection) -> str:
    """An unchecked connection in a few words, for example ``DB_HOST -> db:5432``."""
    if item.host is None:
        return f"{item.variable} -> (hidden)"
    if not item.host:
        return f"{item.variable} -> (no host)"
    host = f"[{item.host}]" if ":" in item.host else item.host
    port = "" if item.port is None else f":{item.port}"
    return f"{item.variable} -> {host}{port}"


def fails(report: ValidationReport, threshold: Severity) -> bool:
    """Whether the report has a finding at or above ``threshold``.

    Connections that could not be checked never count.
    """
    return any(_SEVERITY_RANK[f.severity] >= _SEVERITY_RANK[threshold] for f in report.findings)
