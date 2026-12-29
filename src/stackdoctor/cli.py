"""Command-line interface for StackDoctor."""

import io
import sys
import traceback
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from stackdoctor import __version__, github
from stackdoctor.appenv import check_app_env
from stackdoctor.discovery import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    DiscoveryError,
    discover,
)
from stackdoctor.evidence import format_ref
from stackdoctor.live import (
    DEFAULT_BUDGET_SECONDS,
    LiveUnavailableError,
    collect,
)
from stackdoctor.models import (
    ComposeProject,
    Dependency,
    Finding,
    PortMapping,
    Service,
    Severity,
    UncheckedConnection,
    ValidationReport,
)
from stackdoctor.scope import format_checked, format_env_files, format_live
from stackdoctor.validation import (
    count_connections,
    fails,
    format_connection,
    result_line,
    validate_project,
)
from stackdoctor.why import explain, format_explanation

app = typer.Typer(
    name="stackdoctor",
    help=("Careful, offline checks for Docker Compose projects. No AI, no API key."),
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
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


def run() -> None:
    """The `stackdoctor` command: a crash never exits with 1, which means findings."""
    try:
        app(prog_name="stackdoctor")
    except Exception as error:
        # Neither the message nor the source lines: they can hold configuration data.
        frame = traceback.extract_tb(error.__traceback__)[-1]
        text = (
            f"internal error ({type(error).__name__} in {Path(frame.filename).name}:"
            f"{frame.lineno}). This is a bug in StackDoctor {__version__}. "
            f"Please report this line at {ISSUES_URL}"
        )
        _print_error(text, github_output="--github" in sys.argv)
        sys.exit(EXIT_INTERNAL_ERROR)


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
EXIT_INTERNAL_ERROR = 70  # a bug in StackDoctor (EX_SOFTWARE in sysexits.h)
# (2 is Typer's exit code for invalid command-line usage.)


ISSUES_URL = "https://github.com/13husseinH/stackdoctor/issues"

DIAGNOSE_REMOVED = (
    "Error: `stackdoctor diagnose` was removed in 2.0.\n"
    "Use `stackdoctor validate` to check a project, or `stackdoctor mcp` to give your own "
    "AI app the same checks."
)


class McpLogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


ProjectPath = Annotated[Path, typer.Argument(help="Directory of the Compose project.")]
ComposeFiles = Annotated[
    list[Path] | None,
    typer.Option(
        "--file",
        "-f",
        metavar="FILE",
        help=(
            "Compose file to use (repeatable), relative to the project directory. "
            "Defaults to Compose's own lookup."
        ),
    ),
]
JsonOutput = Annotated[bool, typer.Option("--json", help="Print the result as JSON.")]
Timeout = Annotated[
    float,
    typer.Option(
        min=1.0, max=MAX_TIMEOUT_SECONDS, help="Seconds to wait for `docker compose config`."
    ),
]


def _print_error(text: str, *, github_output: bool = False) -> None:
    """Print an error: an annotation in GitHub Actions, otherwise a line on stderr.

    The text can come from the project, so in GitHub Actions it is only printed
    escaped: no line of it may be read as a workflow command.
    """
    if github_output:
        typer.echo(github.message("error", _printable_lines(text)))
    else:
        typer.echo(f"Error: {_printable_lines(text)}", err=True)


def _write_summary(text: str) -> None:
    try:
        github.write_summary(text)
    except OSError as error:
        reason = error.strerror or type(error).__name__
        typer.echo(github.message("warning", f"The job summary could not be written ({reason})."))


def _discover_or_exit(
    path: Path, files: list[Path] | None, timeout: float, *, github_output: bool = False
) -> ComposeProject:
    try:
        return discover(path, files or (), timeout=timeout)
    except DiscoveryError as error:
        _print_error(str(error), github_output=github_output)
        if github_output:
            _write_summary(github.failure_summary(str(error)))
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
                "networks, whether published ports answer on the host, and known errors "
                "in the 500 newest log lines of PostgreSQL containers."
            ),
        ),
    ] = False,
    live_timeout: Annotated[
        float,
        typer.Option(
            min=1.0, max=MAX_TIMEOUT_SECONDS, help="Total seconds allowed for the live checks."
        ),
    ] = DEFAULT_BUDGET_SECONDS,
    probe: Annotated[
        bool,
        typer.Option(
            "--probe",
            help=(
                "With --live: also run short-lived, hardened probe containers on the "
                "project's networks to check names, ports and PostgreSQL readiness. "
                "If needed, this downloads the busybox image from Docker Hub, and keeps it."
            ),
        ),
    ] = False,
    github_output: Annotated[
        bool,
        typer.Option(
            "--github",
            help=(
                "For GitHub Actions: print each finding as an annotation, then the report "
                "with workflow commands turned off, and add a summary to the job summary."
            ),
        ),
    ] = False,
    json_file: Annotated[
        Path | None,
        typer.Option(
            "--json-file",
            metavar="FILE",
            dir_okay=False,
            help="Also write the report as JSON to FILE (overwritten).",
            show_default=False,
        ),
    ] = None,
    app_env: Annotated[
        list[Path] | None,
        typer.Option(
            "--app-env",
            metavar="FILE",
            help=(
                "Also compare this .env file of an app that runs outside Docker (repeatable), "
                "relative to the project directory. Usual names are found without it."
            ),
            show_default=False,
        ),
    ] = None,
    no_app_env: Annotated[
        bool,
        typer.Option("--no-app-env", help="Do not look for .env files of apps outside Docker."),
    ] = False,
) -> None:
    """Check a Compose project's configuration for integration problems.

    Read-only: no containers are started or changed and no AI is used. With
    --live, the project's running containers are inspected too.
    Exit codes: 0 no findings at or above --fail-on, 1 such findings,
    2 invalid usage, or the JSON file could not be written, 3 the project
    could not be discovered, 4 live checks could not run (for example, the
    Docker daemon is not reachable; the configuration is still reported),
    70 an internal error. --probe is the only option that creates
    anything: probe containers that are removed when they finish, and the image
    they need.
    """
    if probe and not live:
        raise typer.BadParameter("--probe requires --live.", param_hint="--probe")
    if github_output and json_output:
        raise typer.BadParameter(
            "--github prints annotations; use --json-file for JSON.", param_hint="--github"
        )
    project = _discover_or_exit(path, files, timeout, github_output=github_output)
    env = None
    if app_env or not no_app_env:
        try:
            env = check_app_env(
                path, files or (), given=app_env or (), search=not no_app_env, timeout=timeout
            )
        except DiscoveryError as error:
            _print_error(str(error), github_output=github_output)
            if github_output:
                _write_summary(github.failure_summary(str(error)))
            raise typer.Exit(code=EXIT_DISCOVERY_FAILED) from None
    snapshot = None
    live_error = None
    if live:
        try:
            snapshot = collect(
                project, timeout=timeout, budget=live_timeout, probe=probe, error_lines=True
            )
        except LiveUnavailableError as error:
            live_error = str(error)
    # Without Docker, the configuration findings are still worth showing.
    report = validate_project(project, live=snapshot, live_error=live_error, app_env=env)

    if github_output:
        file = github.annotation_file(path, files or (), github.workspace())
        for line in github.annotations(report, file):
            typer.echo(line)
        # The report shows configuration values: no line of it may be read
        # as a workflow command.
        for line in github.without_commands(format_report(report), github.stop_commands_token()):
            typer.echo(line)
        _write_summary(github.summary(report))
    elif json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_report(report))
    if json_file is not None:
        try:
            json_file.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
        except OSError as error:
            reason = error.strerror or type(error).__name__
            _print_error(
                f"the report could not be written to {json_file} ({reason}).",
                github_output=github_output,
            )
            raise typer.Exit(code=2) from None
    if live_error is not None:
        _print_error(
            f"live checks could not run: {live_error}\nStart Docker, or run without --live.",
            github_output=github_output,
        )
        raise typer.Exit(code=EXIT_LIVE_UNAVAILABLE)
    if fails(report, fail_on):
        raise typer.Exit(code=EXIT_FINDINGS)


@app.command()
def why(
    path: ProjectPath = Path("."),
    files: ComposeFiles = None,
    timeout: Timeout = DEFAULT_TIMEOUT_SECONDS,
    live_timeout: Annotated[
        float,
        typer.Option(
            min=1.0,
            max=MAX_TIMEOUT_SECONDS,
            help="Total seconds allowed for reading the containers and their logs.",
        ),
    ] = DEFAULT_BUDGET_SECONDS,
) -> None:
    """Experimental: show what probably broke first in a running project.

    Read-only and offline. Reads the state and the newest log lines of all of the
    project's containers, and shows the likely first failure with its evidence.
    Recognized secrets are hidden. Exits with 0 whatever it finds, 3 if the project could
    not be discovered, and 4 if Docker could not be reached.
    """
    project = _discover_or_exit(path, files, timeout)
    try:
        result = explain(project, timeout=timeout, budget=live_timeout)
    except LiveUnavailableError as error:
        _print_error(str(error))
        raise typer.Exit(code=EXIT_LIVE_UNAVAILABLE) from None
    for line in format_explanation(result):
        typer.echo(_printable(line))


# `--help` is not special here: it gets the same message as everything else.
@app.command(
    hidden=True,
    add_help_option=False,
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
def diagnose() -> None:
    """Removed in 2.0: only says so, whatever the arguments."""
    typer.echo(DIAGNOSE_REMOVED, err=True)
    raise typer.Exit(code=2)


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
        typer.Option(
            min=1.0, max=MAX_TIMEOUT_SECONDS, help="Seconds allowed for each Docker command."
        ),
    ] = DEFAULT_TIMEOUT_SECONDS,
    allow_probes: Annotated[
        bool,
        typer.Option(
            "--allow-probes",
            help=(
                "Let inspect_compose_runtime run probe containers (like validate --live "
                "--probe). If needed, this downloads the busybox image from Docker Hub, and "
                "keeps it. Off by default; clients cannot turn it on."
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
    log_level: Annotated[
        McpLogLevel,
        typer.Option("--log-level", case_sensitive=False, help="Log level for stderr."),
    ] = McpLogLevel.INFO,
) -> None:
    """Run the StackDoctor MCP server over stdio.

    Offers three read-only tools to clients such as Claude or HolmesGPT:
    discover_compose_project (like scan), validate_compose_project (like
    validate) and inspect_compose_runtime (like validate --live). Clients can
    only reach projects inside the allowed roots.
    """
    # Imported here so other commands do not pay for loading the MCP SDK.
    from stackdoctor.mcp_server import LOG_LEVELS, create_server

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
        root_paths,
        timeout=timeout,
        allow_probes=allow_probes,
        live_tools=not no_live_tools,
        log_level=next(level for level in LOG_LEVELS if level == log_level.value),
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
    lines = [f"Project: {report.project}", *_format_outcome(report)]
    lines += ["", *format_dependencies(report.dependencies)]
    if report.checked is not None:
        lines += ["", f"Checked: {format_checked(report.checked)}"]
        env_files = format_env_files(report.checked)
        lines += [env_files] if env_files else []
        lines += [f"Note: {notice.message}" for notice in report.notices]
    return "\n".join(_printable(line) for line in lines)


def _format_outcome(report: ValidationReport) -> list[str]:
    """The result, the findings, what could not be checked, and the live checks."""
    errors = f"{report.error_count} error{'' if report.error_count == 1 else 's'}"
    warnings = f"{report.warning_count} warning{'' if report.warning_count == 1 else 's'}"
    lines = [result_line(report) or f"Findings: {errors}, {warnings}"]
    if report.findings and report.unchecked:
        lines.append(f"Not checked: {count_connections(report)}")
    for finding in report.findings:
        lines += ["", *_format_finding(finding)]
    for item in report.unchecked:
        lines += ["", *_format_unchecked(item)]
    live = format_live(report)
    if live is not None:
        lines.append(live)
    return lines


def _format_finding(finding: Finding) -> list[str]:
    service = f"  {finding.service}" if finding.service else ""
    return [
        f"{finding.severity.value:<8}{finding.rule_id}{service}  {finding.title}",
        *_format_details(finding),
    ]


def _format_unchecked(item: UncheckedConnection) -> list[str]:
    return [f"unchecked  {item.service}  {format_connection(item)}", *_format_details(item)]


def _format_details(entry: Finding | UncheckedConnection) -> list[str]:
    lines = [f"  {entry.message}"]
    if entry.hint:
        lines.append(f"  hint: {entry.hint}")
    lines += [f"  evidence: {format_ref(ref)} = {ref.excerpt}" for ref in entry.evidence]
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
    # cannot inject terminal escape sequences (colors, cursor moves, titles), or
    # a line of its own that looks like StackDoctor's.
    return "".join(
        char if char.isprintable() else "\\n" if char == "\n" else f"\\x{ord(char):02x}"
        for char in text
    )


def _printable_lines(text: str) -> str:
    """Text that may have several lines, such as a Compose error, indented after the first."""
    return "\n  ".join(_printable(line) for line in text.splitlines())
