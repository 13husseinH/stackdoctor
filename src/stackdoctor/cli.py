"""Command-line interface for StackDoctor."""

import io
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

import typer

from stackdoctor import __version__
from stackdoctor.discovery import DEFAULT_TIMEOUT_SECONDS, DiscoveryError, discover
from stackdoctor.evidence import format_ref
from stackdoctor.live import DEFAULT_BUDGET_SECONDS, LiveUnavailableError, collect
from stackdoctor.models import (
    ComposeProject,
    Dependency,
    Finding,
    LiveSummary,
    PortMapping,
    Service,
    Severity,
    ValidationReport,
)
from stackdoctor.validation import fails, validate_project

app = typer.Typer(
    name="stackdoctor",
    help=(
        "StackDoctor: integration validation and root cause analysis for "
        "containerized applications."
    ),
    no_args_is_help=True,
    add_completion=False,
    # Explicit, although it is Typer's default: a crash report must never
    # print local variables, which can hold configuration data.
    pretty_exceptions_show_locals=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"stackdoctor {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the StackDoctor version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """StackDoctor command-line interface."""
    tolerate_unencodable_output()


def tolerate_unencodable_output() -> None:
    """Escape characters the output encoding cannot represent, instead of crashing.

    Configuration values can contain any Unicode text. A console or pipe with a
    legacy encoding (for example cp1252 on Windows) would otherwise raise
    UnicodeEncodeError in the middle of the output. Found by the real-world
    corpus run.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


# Exit codes shared by commands that analyze a project.
EXIT_FINDINGS = 1  # validate: findings at or above --fail-on
EXIT_DISCOVERY_FAILED = 3  # the project could not be discovered
EXIT_LIVE_UNAVAILABLE = 4  # validate --live: Docker could not be reached
# (2 is Typer's exit code for invalid command-line usage.)

ProjectPath = Annotated[Path, typer.Argument(help="Directory of the Compose project.")]
ComposeFiles = Annotated[
    list[Path] | None,
    typer.Option(
        "--file",
        "-f",
        metavar="FILE",
        help="Compose file to use (repeatable). Defaults to Compose's own lookup.",
    ),
]
JsonOutput = Annotated[bool, typer.Option("--json", help="Print the result as JSON.")]
Timeout = Annotated[
    float, typer.Option(min=1.0, help="Seconds to wait for `docker compose config`.")
]


def _discover_or_exit(path: Path, files: list[Path] | None, timeout: float) -> ComposeProject:
    try:
        return discover(path, files or (), timeout=timeout)
    except DiscoveryError as error:
        typer.echo(f"Error: {_printable(str(error))}", err=True)
        raise typer.Exit(code=EXIT_DISCOVERY_FAILED) from None


@app.command()
def scan(
    path: ProjectPath = Path("."),
    files: ComposeFiles = None,
    json_output: JsonOutput = False,
    timeout: Timeout = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Discover the services, ports, networks and dependencies of a Compose project.

    Read-only: runs `docker compose config` and never starts or changes
    containers. Secrets in the configuration are redacted. Exits with 3 if the
    project cannot be discovered.
    """
    project = _discover_or_exit(path, files, timeout)

    if json_output:
        typer.echo(project.model_dump_json(indent=2))
    else:
        typer.echo(format_project(project))


@app.command()
def validate(
    path: ProjectPath = Path("."),
    files: ComposeFiles = None,
    json_output: JsonOutput = False,
    timeout: Timeout = DEFAULT_TIMEOUT_SECONDS,
    fail_on: Annotated[
        Severity,
        typer.Option(
            "--fail-on",
            case_sensitive=False,
            help="Lowest severity that makes the command exit with 1.",
        ),
    ] = Severity.ERROR,
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help=(
                "Also check the running containers (read-only): their state, health and "
                "networks, and whether published ports answer on the host."
            ),
        ),
    ] = False,
    live_timeout: Annotated[
        float,
        typer.Option(min=1.0, help="Total seconds allowed for the live checks."),
    ] = DEFAULT_BUDGET_SECONDS,
    probe: Annotated[
        bool,
        typer.Option(
            "--probe",
            help=(
                "With --live: also run short-lived, hardened probe containers on the "
                "project's networks to check names, ports and PostgreSQL readiness."
            ),
        ),
    ] = False,
) -> None:
    """Check a Compose project's configuration for integration problems.

    Read-only: no containers are started or changed and no AI is used. With
    --live, the project's running containers are inspected too.
    Exit codes: 0 no findings at or above --fail-on, 1 such findings,
    2 invalid usage, 3 the project could not be discovered, 4 live checks
    could not run (for example, the Docker daemon is not reachable).
    --probe is the only option that creates anything: probe containers that
    are removed when they finish.
    """
    if probe and not live:
        raise typer.BadParameter("--probe requires --live.", param_hint="--probe")
    project = _discover_or_exit(path, files, timeout)
    snapshot = None
    if live:
        try:
            snapshot = collect(project, timeout=timeout, budget=live_timeout, probe=probe)
        except LiveUnavailableError as error:
            typer.echo(f"Error: live checks could not run: {_printable(str(error))}", err=True)
            raise typer.Exit(code=EXIT_LIVE_UNAVAILABLE) from None
    report = validate_project(project, live=snapshot)

    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_report(report))
    if fails(report, fail_on):
        raise typer.Exit(code=EXIT_FINDINGS)


@app.command("mcp")
def mcp_command(
    roots: Annotated[
        list[Path] | None,
        typer.Option(
            "--root",
            metavar="DIR",
            help=(
                "Directory clients may discover projects in (repeatable). "
                "Defaults to the current directory."
            ),
        ),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option(min=1.0, help="Seconds allowed for each Docker command."),
    ] = DEFAULT_TIMEOUT_SECONDS,
    allow_probes: Annotated[
        bool,
        typer.Option(
            "--allow-probes",
            help=(
                "Let inspect_compose_runtime run probe containers (like validate --live "
                "--probe). Off by default; clients cannot turn it on."
            ),
        ),
    ] = False,
    no_live_tools: Annotated[
        bool,
        typer.Option(
            "--no-live-tools",
            help=(
                "Do not offer inspect_compose_runtime at all, so clients can only work "
                "from the configuration."
            ),
        ),
    ] = False,
) -> None:
    """Run the StackDoctor MCP server over stdio.

    Exposes read-only Compose discovery as an MCP tool for clients such as
    Claude Desktop or HolmesGPT. Clients can only reach projects inside the
    allowed roots.
    """
    # Imported here so other commands do not pay for loading the MCP SDK.
    from stackdoctor.mcp_server import create_server

    root_paths = roots or [Path.cwd()]
    for root in root_paths:
        if not root.is_dir():
            # stdout is the MCP protocol channel; errors go to stderr only.
            typer.echo(f"Error: root is not a directory: {_printable(str(root))}", err=True)
            raise typer.Exit(code=2)

    if allow_probes and no_live_tools:
        raise typer.BadParameter(
            "--allow-probes requires the live tool.", param_hint="--allow-probes"
        )
    create_server(
        root_paths, timeout=timeout, allow_probes=allow_probes, live_tools=not no_live_tools
    ).run("stdio")


def format_project(project: ComposeProject) -> str:
    """Render a discovered project as plain, human-readable text."""
    lines = [
        f"Project: {project.name}",
        f"Services: {len(project.services)}, networks: {len(project.networks)}",
    ]
    for service in project.services:
        lines += ["", *_format_service(service)]
    if project.networks:
        lines += ["", "Networks"]
        for network in project.networks:
            details = [d for d in (network.driver, "external" if network.external else None) if d]
            suffix = f" ({', '.join(details)})" if details else ""
            lines.append(f"  {network.name}{suffix}")
    lines += ["", *format_dependencies(project.dependencies)]
    return "\n".join(_printable(line) for line in lines)


def format_report(report: ValidationReport) -> str:
    """Render a validation report as plain, human-readable text."""
    errors = f"{report.error_count} error{'' if report.error_count == 1 else 's'}"
    warnings = f"{report.warning_count} warning{'' if report.warning_count == 1 else 's'}"
    lines = [f"Project: {report.project}"]
    if report.findings:
        lines.append(f"Findings: {errors}, {warnings}")
        for finding in report.findings:
            lines += ["", *_format_finding(finding)]
    else:
        lines.append("No problems found.")
    if report.live is not None:
        lines.append(_format_live(report.live))
    lines += ["", *format_dependencies(report.dependencies)]
    return "\n".join(_printable(line) for line in lines)


def _format_live(summary: LiveSummary) -> str:
    if summary.status == "not_running":
        return "Live: no containers of this project exist, so no live checks ran."
    containers = f"{summary.containers} container{'' if summary.containers == 1 else 's'}"
    checks = f"{summary.host_checks} host port check{'' if summary.host_checks == 1 else 's'}"
    parts = [f"{containers} inspected", checks]
    if summary.logs:
        parts.append(f"{summary.logs} PostgreSQL log{'' if summary.logs == 1 else 's'} read")
    if summary.probes or summary.probe_errors:
        parts.append(f"{summary.probes} probe{'' if summary.probes == 1 else 's'}")
    if summary.probe_errors:
        parts.append(f"{summary.probe_errors} probe(s) could not run")
    suffix = "" if summary.complete else " (stopped early: time budget or check limit reached)"
    return f"Live: {', '.join(parts)}{suffix}."


def _format_finding(finding: Finding) -> list[str]:
    service = f"  {finding.service}" if finding.service else ""
    lines = [
        f"{finding.severity.value:<8}{finding.rule_id}{service}  {finding.title}",
        f"  {finding.message}",
    ]
    if finding.hint:
        lines.append(f"  hint: {finding.hint}")
    lines += [f"  evidence: {format_ref(ref)} = {ref.excerpt}" for ref in finding.evidence]
    return lines


def format_dependencies(dependencies: Sequence[Dependency]) -> list[str]:
    """Render dependencies as one line each, for example
    ``api -> db  env DATABASE_URL (postgres, port 5432)``."""
    if not dependencies:
        return ["Dependencies: none found"]
    lines = ["Dependencies"]
    for dependency in dependencies:
        if dependency.via == "depends_on":
            reason = f"depends_on ({dependency.condition})"
        elif dependency.via == "environment":
            details = [
                d
                for d in (
                    dependency.scheme,
                    f"port {dependency.port}" if dependency.port is not None else None,
                )
                if d
            ]
            suffix = f" ({', '.join(details)})" if details else ""
            reason = f"env {dependency.variable}{suffix}"
        else:
            reason = dependency.via
        lines.append(f"  {dependency.source} -> {dependency.target}  {reason}")
    return lines


def _format_service(service: Service) -> list[str]:
    image = service.image or ""
    if service.has_build:
        image = f"{image} (built locally)".strip()
    fields = [
        ("image", image or "-"),
        ("ports", ", ".join(_format_port(port) for port in service.ports) or "-"),
        ("networks", ", ".join(service.networks) or "-"),
        (
            "depends on",
            ", ".join(f"{d.service} ({d.condition})" for d in service.depends_on) or "-",
        ),
        ("restart", service.restart or "-"),
        ("healthcheck", _format_healthcheck(service)),
    ]
    lines = [service.name, *(f"  {label + ':':<13}{value}" for label, value in fields)]
    if service.environment:
        lines.append("  environment:")
        for key, value in service.environment.items():
            lines.append(f"    {key}={value}" if value is not None else f"    {key} (unset)")
    else:
        lines.append(f"  {'environment:':<13}-")
    return lines


def _format_port(port: PortMapping) -> str:
    container = f"{port.target}/{port.protocol}"
    if port.published is None:
        return container
    host = f"{port.host_ip}:{port.published}" if port.host_ip else port.published
    return f"{host}->{container}"


def _format_healthcheck(service: Service) -> str:
    check = service.healthcheck
    if check is None:
        return "none"
    timing = [
        f"{name} {value}"
        for name, value in (
            ("interval", check.interval),
            ("timeout", check.timeout),
            ("retries", check.retries),
        )
        if value is not None
    ]
    return ", ".join(timing) or "defined"


def _printable(text: str) -> str:
    # Configuration values are untrusted. Escape control characters so a value
    # cannot inject terminal escape sequences (colors, cursor moves, titles).
    return "".join(
        char if char.isprintable() or char == "\n" else f"\\x{ord(char):02x}" for char in text
    )
