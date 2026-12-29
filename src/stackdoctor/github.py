"""GitHub Actions output for `stackdoctor validate --github`.

Findings become workflow annotations (``::error`` and ``::warning`` lines on
stdout), and a Markdown table goes to the job summary (the file named by
``GITHUB_STEP_SUMMARY``). Connections that couldn't be checked get their own
table, and one ``::notice`` with their number. The summary also says how much
was checked.

Everything shown comes from the report, which is already redacted, but its
text is untrusted: a configuration value can contain anything. So:

- annotation text and properties are escaped as GitHub's toolkit escapes them
  (``%``, CR and LF; also ``:`` and ``,`` in properties), so a value cannot end
  the annotation or start a workflow command of its own;
- the human-readable report printed after the annotations is wrapped in
  ``::stop-commands::`` with a random token, so no line of it is read as a
  workflow command;
- summary cells are HTML-escaped and Markdown's special characters are
  escaped, so a value cannot add links, images or layout.

The Compose project is discovered from ``docker compose config``, which keeps
no line numbers, so annotations name the Compose file but no line.
"""

import html
import os
import re
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from stackdoctor.evidence import format_ref
from stackdoctor.models import Finding, Severity, UncheckedConnection, ValidationReport
from stackdoctor.scope import GAP_NOTICES, format_checked, format_env_files, format_live, has_gaps
from stackdoctor.validation import count_connections, format_connection, result_line

# Compose's own lookup order for the default file in a project directory.
DEFAULT_COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
# Longest annotation message, in characters; GitHub shows the start of it.
MAX_MESSAGE = 4000

# Markdown characters that can format, link or end a table cell. "<" and "&"
# are HTML-escaped first; "#" is left alone so those escapes stay intact.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]|~])")


def escape_data(text: str) -> str:
    """Escape an annotation's message, as @actions/core escapes command data."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """Escape an annotation property (file, title), as @actions/core does."""
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def annotation_file(
    project_dir: Path, files: Sequence[Path], workspace: Path | None = None
) -> str | None:
    """The Compose file to annotate, relative to the workspace, or None.

    The first ``--file`` if any were given, otherwise the first file of
    Compose's default lookup that exists. None if there is none, or it is
    outside the workspace (GitHub could not show it).
    """
    directory = project_dir.resolve()
    if files:
        chosen: Path | None = (directory / files[0]).resolve()
    else:
        chosen = next(
            (directory / name for name in DEFAULT_COMPOSE_FILES if (directory / name).is_file()),
            None,
        )
    if chosen is None:
        return None
    base = (workspace or Path.cwd()).resolve()
    try:
        return chosen.resolve().relative_to(base).as_posix()
    except ValueError:
        return None


def workspace() -> Path | None:
    """The workflow's workspace, where annotated files are looked up."""
    value = os.environ.get("GITHUB_WORKSPACE")
    return Path(value) if value else None


def annotations(report: ValidationReport, file: str | None) -> list[str]:
    """One workflow command per finding, and one notice if anything is unchecked."""
    location = [] if file is None else [f"file={escape_property(file)}"]
    lines = []
    for finding in report.findings:
        command = "error" if finding.severity is Severity.ERROR else "warning"
        properties = [*location, f"title={escape_property(_title(finding))}"]
        message = _message(finding)[:MAX_MESSAGE]
        lines.append(f"::{command} {','.join(properties)}::{escape_data(message)}")
    if has_gaps(report):
        # Not a finding, so it never fails the run, but it must not look like a pass.
        reasons = [str(format_live(report))]
        reasons += [notice.message for notice in report.notices if notice.kind in GAP_NOTICES]
        properties = [*location, "title=StackDoctor"]
        message = "\n".join(reasons)[:MAX_MESSAGE]
        lines.append(f"::warning {','.join(properties)}::{escape_data(message)}")
    if report.unchecked:
        # One for all: there is no way to dismiss an item, so one each would
        # repeat on every run.
        message = (
            f"{count_connections(report)} couldn't be checked. See the job summary for the reasons."
        )
        properties = [*location, "title=StackDoctor"]
        lines.append(f"::notice {','.join(properties)}::{escape_data(message)}")
    return lines


def _title(finding: Finding) -> str:
    service = f" ({finding.service})" if finding.service else ""
    return f"StackDoctor {finding.rule_id}{service}: {finding.title}"


def _message(finding: Finding) -> str:
    parts = [finding.message]
    if finding.hint:
        parts.append(f"Hint: {finding.hint}")
    parts += [f"Evidence: {format_ref(ref)} = {ref.excerpt}" for ref in finding.evidence]
    return "\n".join(parts)


def stop_commands_token() -> str:
    """A random token for ``::stop-commands::``; it must not be guessable."""
    return secrets.token_hex(16)


def without_commands(text: str, token: str) -> list[str]:
    """Lines that print ``text`` with workflow commands turned off around it."""
    return [f"::stop-commands::{token}", text, f"::{token}::"]


def message(command: Literal["error", "warning"], text: str) -> str:
    """An annotation about the run itself, not about a finding."""
    return f"::{command} title=StackDoctor::{escape_data(text[:MAX_MESSAGE])}"


def failure_summary(reason: str) -> str:
    """The job summary if there is no report."""
    return f"## StackDoctor\n\nStackDoctor could not check the project: {_cell(reason)}\n"


def summary(report: ValidationReport) -> str:
    """The job summary, in Markdown."""
    lines = [f"## StackDoctor: `{_cell(report.project)}`", ""]
    if report.checked is not None:
        lines += [f"Checked: {format_checked(report.checked)}.", ""]
        env_files = format_env_files(report.checked)
        lines += [f"{_cell(env_files)}.", ""] if env_files else []
        for notice in report.notices:
            lines += [f"Note: {_cell(notice.message)}", ""]
    live = format_live(report)
    if live is not None:
        lines += [_cell(live), ""]
    result = result_line(report)
    lines += [result, ""] if result else _findings_table(report)
    if report.unchecked:
        lines += _unchecked_table(report)
    if report.findings or report.unchecked:
        lines += [
            "The evidence is from the configuration and, with live checks, from Docker and "
            "container logs. Secrets are redacted.",
            "",
        ]
    return "\n".join(lines).rstrip("\n") + "\n"


def _findings_table(report: ValidationReport) -> list[str]:
    counts = (
        f"{report.error_count} error{'' if report.error_count == 1 else 's'}, "
        f"{report.warning_count} warning{'' if report.warning_count == 1 else 's'}"
    )
    lines = [
        f"Findings: {counts}.",
        "",
        "| Severity | Rule | Service | Finding | Evidence |",
        "|---|---|---|---|---|",
    ]
    for finding in report.findings:
        lines.append(
            f"| {finding.severity.value} | {_cell(finding.rule_id)} | "
            f"{_cell(finding.service or '')} | "
            f"**{_cell(finding.title)}**<br>{_cell(finding.message)}{_hint(finding)} | "
            f"{_evidence_cell(finding)} |"
        )
    return [*lines, ""]


def _unchecked_table(report: ValidationReport) -> list[str]:
    lines = [] if result_line(report) else [f"{count_connections(report)} couldn't be checked.", ""]
    lines += ["| Service | Connection | Why | Evidence |", "|---|---|---|---|"]
    for item in report.unchecked:
        why = _cell(item.message) + _hint(item)
        lines.append(
            f"| {_cell(item.service)} | {_cell(format_connection(item))} | {why} | "
            f"{_evidence_cell(item)} |"
        )
    return [*lines, ""]


def _hint(entry: Finding | UncheckedConnection) -> str:
    return f"<br>Hint: {_cell(entry.hint)}" if entry.hint else ""


def _evidence_cell(entry: Finding | UncheckedConnection) -> str:
    return "<br>".join(_cell(f"{format_ref(ref)} = {ref.excerpt}") for ref in entry.evidence)


def _cell(text: str) -> str:
    """Untrusted text as plain text inside a Markdown table cell."""
    flat = " ".join(text.split())
    return _MARKDOWN_SPECIAL.sub(r"\\\1", html.escape(flat, quote=True))


def write_summary(text: str) -> bool:
    """Append to the job summary, if this runs in GitHub Actions. True if written."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return False
    with open(path, "a", encoding="utf-8") as file:
        file.write(text)
    return True
