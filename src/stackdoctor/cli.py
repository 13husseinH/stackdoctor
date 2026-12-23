"""Command-line interface for StackDoctor."""

import asyncio
import io
import sys
import traceback
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from stackdoctor import __version__, github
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
    check_docker,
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
from stackdoctor.scope import format_checked, format_live
from stackdoctor.validation import (
    count_connections,
    fails,
    format_connection,
    result_line,
    validate_project,
)

if TYPE_CHECKING:
    # Only for annotations: `scan`, `validate` and `mcp` never import the agent.
    from stackdoctor.agent.diagnosis import AIFinding, Diagnosis
    from stackdoctor.agent.loop import Limits
    from stackdoctor.agent.providers import ProviderSpec
    from stackdoctor.agent.providers.base import LLMProvider

app = typer.Typer(
    name="stackdoctor",
    help=(
        "Finds broken connections between the services of a Docker Compose project. No AI needed."
    ),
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
EXIT_LIVE_UNAVAILABLE = 4  # validate/diagnose --live: Docker could not be reached
EXIT_NO_DIAGNOSIS = 5  # diagnose: no supported diagnosis (a limit, invalid output, unsupported)
EXIT_PROVIDER_UNAVAILABLE = 6  # diagnose: provider not installed or configured, or it failed
EXIT_INTERNAL_ERROR = 70  # a bug in StackDoctor (EX_SOFTWARE in sysexits.h)
# (2 is Typer's exit code for invalid command-line usage.)


ISSUES_URL = "https://github.com/13husseinH/stackdoctor/issues"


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


# Providers a --fallback may name. openai-compatible needs its own --base-url.
FALLBACK_PROVIDERS = ("gemini", "groq", "anthropic", "ollama")


def _parse_fallback(value: str) -> tuple[str, str]:
    """``provider:model``, split at the first colon (Ollama model names contain colons)."""
    name, _, model = value.partition(":")
    name = name.strip().lower()
    if name not in FALLBACK_PROVIDERS or not model.strip():
        raise typer.BadParameter(
            f"{_printable(value)!r} is not PROVIDER:MODEL with a provider from "
            f"{', '.join(FALLBACK_PROVIDERS)}.",
            param_hint="--fallback",
        )
    return name, model.strip()


def _files_inside(path: Path, files: list[Path] | None) -> list[Path]:
    """The Compose files, resolved, after checking each is inside the project directory.

    A relative path is relative to the project directory, as it is for
    `scan` and `validate` (Compose runs there). The agent's MCP server only
    allows the project directory, so a file outside it is refused here,
    before anything runs (exit code 2).
    """
    directory = path.resolve()
    resolved = []
    for file in files or ():
        full = (directory / file).resolve()
        if not full.is_relative_to(directory):
            raise typer.BadParameter(
                f"{_printable(str(file))} is not inside the project directory {directory}.",
                param_hint="--file",
            )
        resolved.append(full)
    return resolved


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
    report = validate_project(project, live=snapshot, live_error=live_error)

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


class ProviderName(StrEnum):
    GEMINI = "gemini"
    GROQ = "groq"
    ANTHROPIC = "anthropic"
    OLLAMA = "ollama"
    OPENAI_COMPATIBLE = "openai-compatible"


class ThinkingLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@app.command()
def diagnose(
    path: ProjectPath = Path("."),
    files: ComposeFiles = None,
    provider: Annotated[
        ProviderName, typer.Option("--provider", case_sensitive=False, help="LLM provider.")
    ] = ProviderName.GEMINI,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            envvar="STACKDOCTOR_MODEL",
            help=(
                "Model ID. Defaults: gemini-3.5-flash-lite (gemini), openai/gpt-oss-120b (groq), "
                "claude-haiku-5-5 (anthropic). "
                "Required for ollama and openai-compatible."
            ),
            show_default=False,
        ),
    ] = None,
    base_url: Annotated[
        str | None,
        typer.Option(
            "--base-url",
            help=(
                "Endpoint of an OpenAI-compatible API (required for openai-compatible; "
                "overrides the ollama and groq address). https, or http on this machine only."
            ),
            show_default=False,
        ),
    ] = None,
    api_key_env: Annotated[
        str | None,
        typer.Option(
            "--api-key-env",
            metavar="NAME",
            help=(
                "With openai-compatible: the environment variable holding the API key. "
                "The key itself is never given on the command line."
            ),
            show_default=False,
        ),
    ] = None,
    fallback: Annotated[
        list[str] | None,
        typer.Option(
            "--fallback",
            metavar="PROVIDER:MODEL",
            help=(
                "A model to try next if the current one fails with overload, server "
                "errors, rate limits after retries, an exhausted quota or a request too "
                "large (repeatable, tried in order; never for invalid output). Providers: "
                "gemini, groq, anthropic, ollama. Every limit covers the whole run."
            ),
            show_default=False,
        ),
    ] = None,
    max_request_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-request-tokens",
            min=1000,
            help=(
                "With an OpenAI-compatible provider: the largest request it accepts, in "
                "tokens. Tool results are shortened to fit; every evidence ID and path "
                "stays. Defaults to 6000 for groq, no limit otherwise."
            ),
            show_default=False,
        ),
    ] = None,
    max_output_tokens: Annotated[
        int | None,
        typer.Option(
            "--max-output-tokens",
            min=100,
            help=(
                "The most tokens one reply may use (thinking included where the provider "
                "counts it), for every model in the run. Off by default. On Groq, set it "
                "below a model's output tokens per minute, or Groq rejects requests as "
                "too large."
            ),
            show_default=False,
        ),
    ] = None,
    thinking_level: Annotated[
        ThinkingLevel,
        typer.Option(
            "--thinking-level",
            case_sensitive=False,
            help="How much the model thinks first. Thinking tokens are billed as output.",
        ),
    ] = ThinkingLevel.LOW,
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help=(
                "Also let the agent inspect the running containers (read-only), as validate "
                "--live does."
            ),
        ),
    ] = False,
    probe: Annotated[
        bool,
        typer.Option(
            "--probe",
            help=(
                "With --live: also let it run short-lived, hardened probe containers. "
                "If needed, this downloads the busybox image from Docker Hub, and keeps it."
            ),
        ),
    ] = False,
    json_output: JsonOutput = False,
    timeout: Annotated[
        float,
        typer.Option(
            min=1.0, max=MAX_TIMEOUT_SECONDS, help="Seconds allowed for each Docker command."
        ),
    ] = DEFAULT_TIMEOUT_SECONDS,
    max_tool_calls: Annotated[
        int, typer.Option(min=1, help="Most tool calls the agent may make.")
    ] = 10,
    max_time: Annotated[
        float | None,
        typer.Option(
            min=1.0,
            help=(
                "Wall-clock seconds for the whole investigation. Defaults to 120, "
                "or 600 for groq (slow on the free tier) and ollama."
            ),
            show_default=False,
        ),
    ] = None,
    max_tokens: Annotated[
        int, typer.Option(min=1, help="Token budget: input, output and thinking tokens.")
    ] = 150_000,
    max_retries: Annotated[
        int, typer.Option(min=0, max=10, help="Retries for rate limits and server errors.")
    ] = 3,
    max_cost: Annotated[
        float, typer.Option(min=0.0, help="Cost cap in USD, from the model's published price.")
    ] = 0.10,
    no_cost_cap: Annotated[
        bool, typer.Option("--no-cost-cap", help="Run without a cost cap.")
    ] = False,
    price_input: Annotated[
        float | None,
        typer.Option(min=0.0, help="USD per million input tokens, for a model without a price."),
    ] = None,
    price_output: Annotated[
        float | None,
        typer.Option(min=0.0, help="USD per million output tokens, for a model without a price."),
    ] = None,
) -> None:
    r"""Investigate a Compose project with an AI agent and explain the root cause.

    The agent uses StackDoctor's own read-only MCP tools (the same ones
    external agents see) and cites the evidence they return. Every citation
    is checked against the collected evidence, which does not prove the
    diagnosis: check it. What StackDoctor's own rules found is always shown
    next to it. Nothing is changed; a suggested fix is only text.

    Providers: gemini (STACKDOCTOR_GEMINI_API_KEY, gemini extra), groq
    (STACKDOCTOR_GROQ_API_KEY, openai extra), anthropic (ANTHROPIC_API_KEY,
    anthropic extra), ollama (a local server, openai extra) and
    openai-compatible (--base-url, optional --api-key-env, openai extra).
    Install an extra with the command: uv tool install
    "stackdoctor-cli\[gemini]" (StackDoctor's PyPI package; "stackdoctor"
    there is a different project), or in a clone: uv sync --extra gemini
    (likewise for the other extras). Data is redacted before it is sent, but it is sent
    to the provider (Google, Groq, Anthropic, or the server at --base-url);
    with ollama it stays on this machine. On the Gemini API free tier,
    Google may use what it receives to improve its products.

    Exit codes: 0 a diagnosis (or no problem found), 2 invalid usage, 3 the
    project could not be discovered, 4 live checks could not run, 5 no
    supported diagnosis (a limit was reached, or the answer was invalid or
    unsupported), 6 the provider is not installed or configured, or it failed.
    """
    if probe and not live:
        raise typer.BadParameter("--probe requires --live.", param_hint="--probe")
    if api_key_env is not None and provider is not ProviderName.OPENAI_COMPATIBLE:
        raise typer.BadParameter(
            "--api-key-env is only for --provider openai-compatible.", param_hint="--api-key-env"
        )
    if base_url is not None and provider in (ProviderName.GEMINI, ProviderName.ANTHROPIC):
        raise typer.BadParameter(
            "--base-url is only for OpenAI-compatible providers.", param_hint="--base-url"
        )
    if max_request_tokens is not None and provider in (
        ProviderName.GEMINI,
        ProviderName.ANTHROPIC,
    ):
        raise typer.BadParameter(
            "--max-request-tokens is only for OpenAI-compatible providers.",
            param_hint="--max-request-tokens",
        )
    chain = [_parse_fallback(value) for value in fallback or ()]
    if (price_input is None) != (price_output is None):
        raise typer.BadParameter(
            "Give both --price-input and --price-output.", param_hint="--price-input"
        )
    compose_files = _files_inside(path, files)
    # Imported here so other commands never load the agent or the MCP client.
    from stackdoctor.agent import loop, providers
    from stackdoctor.agent.providers.base import Price, ProviderUnavailableError

    # The run's time and backoff defaults suit the slowest provider in the chain.
    specs = [providers.provider_spec(name) for name in (provider.value, *(n for n, _ in chain))]
    try:
        limits = loop.Limits(
            max_tool_calls=max_tool_calls,
            timeout_seconds=(
                max(spec.max_time_seconds for spec in specs) if max_time is None else max_time
            ),
            max_tokens=max_tokens,
            max_retries=max_retries,
            max_cost_usd=None if no_cost_cap else max_cost,
            max_backoff_seconds=max(spec.max_backoff_seconds for spec in specs),
        )
    except loop.AgentConfigError as error:
        raise typer.BadParameter(str(error)) from None

    # Discovery runs first, without the model: a project that cannot be
    # discovered costs no tokens.
    project = _discover_or_exit(path, compose_files, timeout)
    if live:
        try:
            check_docker(project, timeout=timeout)
        except LiveUnavailableError as error:
            _print_error(f"live checks could not run: {error}")
            raise typer.Exit(code=EXIT_LIVE_UNAVAILABLE) from None

    price = None
    if price_input is not None and price_output is not None:
        price = Price(input_per_million=price_input, output_per_million=price_output)
    try:
        llm = providers.create_provider(
            provider.value,
            model=model,
            thinking_level=thinking_level.value,
            price=price,
            base_url=base_url,
            api_key_variable=api_key_env,
            max_request_tokens=max_request_tokens,
            max_output_tokens=max_output_tokens,
        )
        # Every fallback is created now, so a missing key or SDK shows up
        # before any tokens are spent, not when the first model fails.
        fallbacks = [
            providers.create_provider(
                name,
                model=chosen,
                thinking_level=thinking_level.value,
                max_output_tokens=max_output_tokens,
            )
            for name, chosen in chain
        ]
    except ProviderUnavailableError as error:
        _print_error(str(error))
        raise typer.Exit(code=EXIT_PROVIDER_UNAVAILABLE) from None

    directory = path.resolve()
    try:
        chain_used = list(zip(specs, [llm, *fallbacks], strict=True))
        loop.check_prices([model_used for _, model_used in chain_used], limits)
        for line in _run_notice(chain_used, limits, live=live):
            typer.echo(_printable(line), err=True)
        diagnosis = asyncio.run(
            loop.run_agent(
                llm,
                loop.server_parameters(
                    directory,
                    live=live,
                    probe=probe,
                    timeout=timeout,
                    key_variables=[api_key_env] if api_key_env else [],
                ),
                fallbacks=fallbacks,
                project_dir=str(directory),
                compose_files=[str(file) for file in compose_files],
                secret_variables=[api_key_env] if api_key_env else [],
                live=live,
                limits=limits,
                checks=validate_project(project),
                progress=lambda line: typer.echo(f"  {_printable(line)}", err=True),
            )
        )
    except loop.AgentConfigError as error:
        typer.echo(
            f"Error: {_printable(str(error))} Use --price-input and --price-output, "
            "or --no-cost-cap.",
            err=True,
        )
        raise typer.Exit(code=2) from None

    if json_output:
        typer.echo(diagnosis.model_dump_json(indent=2))
    else:
        typer.echo(format_diagnosis(diagnosis))
    if diagnosis.run.stop_reason == "provider_error":
        raise typer.Exit(code=EXIT_PROVIDER_UNAVAILABLE)
    if diagnosis.status not in ("diagnosed", "no_problem_found"):
        raise typer.Exit(code=EXIT_NO_DIAGNOSIS)


def _run_notice(
    chain: "Sequence[tuple[ProviderSpec, LLMProvider]]", limits: "Limits", *, live: bool
) -> list[str]:
    """What is about to be sent, to whom, and the run's limits."""
    data = "the redacted configuration" + (", container state and log events" if live else "")
    (first, *others) = [_recipient(spec, model) for spec, model in chain]
    local = chain[0][0].local and "base_url" not in chain[0][1].settings
    lines = [f"Using {first}" if local else f"Sending {data} to {first}"]
    if others:
        lines.append(f"If that fails: {', then '.join(others)}")
    if any(spec.name == ProviderName.GEMINI.value for spec, _ in chain):
        lines.append(
            "On the Gemini API free tier, Google may use what it receives to improve its products."
        )
    cost = "no cost cap" if limits.max_cost_usd is None else f"${limits.max_cost_usd:g}"
    lines.append(f"Limits: {limits.timeout_seconds:g} s, {limits.max_tokens} tokens, {cost}")
    return lines


def _recipient(spec: "ProviderSpec", model: "LLMProvider") -> str:
    address = model.settings.get("base_url")
    where = f" at {address}" if address else " on this machine" if spec.local else ""
    return f"{spec.recipient} ({model.model}){where}"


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


_DIAGNOSIS_STATUS = {
    "diagnosed": "the AI's most likely cause; check the citations",
    "no_problem_found": "the agent found no problem",
    "unsupported": "no root cause is supported by collected evidence",
    "incomplete": "stopped before an answer",
}


def format_diagnosis(diagnosis: "Diagnosis") -> str:
    """Render an agent diagnosis as plain, human-readable text."""
    status = _DIAGNOSIS_STATUS[diagnosis.status]
    if diagnosis.status == "no_problem_found" and diagnosis.checks and diagnosis.checks.findings:
        status = "the AI found no problem, but StackDoctor's own checks did"
    lines = [
        f"Project: {diagnosis.project or '(not discovered)'}",
        f"Diagnosis: {status}",
    ]
    if diagnosis.root_cause is not None:
        lines += ["", "Root cause", *_paragraph(diagnosis.root_cause.summary, "  ")]
        lines += [
            f"  evidence: {format_ref(ref)} = {ref.excerpt}"
            for ref in diagnosis.root_cause.evidence
        ]
    if diagnosis.findings:
        lines += ["", "Findings"]
        for finding in diagnosis.findings:
            lines += _format_ai_finding(finding)
    if diagnosis.unsupported:
        lines += ["", "Unsupported claims (their citations or services do not exist)"]
        for claim in diagnosis.unsupported:
            lines.append(f"  - {claim.title}:")
            lines += _paragraph(claim.explanation, "    ")
            lines += [f"    problem: {problem}" for problem in claim.problems]
    if diagnosis.suggested_fix:
        lines += ["", "Suggested fix (not applied)"]
        lines += _paragraph(diagnosis.suggested_fix, "  ")
    if diagnosis.checks is not None:
        checks = [
            *_format_outcome(diagnosis.checks),
            *(f"Note: {notice.message}" for notice in diagnosis.checks.notices),
        ]
        lines += ["", "StackDoctor's own checks (no AI)"]
        lines += [f"  {line}" if line else "" for line in checks]
    lines += ["", *_format_run(diagnosis)]
    return "\n".join(_printable(line) for line in lines)


def _format_ai_finding(finding: "AIFinding") -> list[str]:
    service = f" ({finding.service})" if finding.service else ""
    lines = [f"  - {finding.title}{service}", *_paragraph(finding.explanation, "    ")]
    lines += [f"    evidence: {format_ref(ref)} = {ref.excerpt}" for ref in finding.evidence]
    return lines


def _format_run(diagnosis: "Diagnosis") -> list[str]:
    run = diagnosis.run
    settings = ", ".join(f"{key} {value}" for key, value in run.settings.items())
    cost = "unknown" if run.estimated_cost_usd is None else f"${run.estimated_cost_usd:.4f}"
    stopped = run.stop_reason + (f" ({run.stop_detail})" if run.stop_detail else "")
    return [
        f"Run: {run.provider} {run.model}" + (f" ({settings})" if settings else ""),
        f"  {_count(run.tool_calls, 'tool call')}, {_count(run.model_calls, 'model call')}, "
        f"{_count(run.retries, 'retry', 'retries')}, {run.duration_seconds:.1f}s",
        f"  tokens: {run.input_tokens} input, {run.output_tokens} output, "
        f"{run.thinking_tokens} thinking; estimated cost {cost}",
        f"  stopped: {stopped}",
        *_format_attempts(diagnosis),
    ]


def _format_attempts(diagnosis: "Diagnosis") -> list[str]:
    """Every model tried, when more than one was: which one answered, and why others stopped."""
    attempts = diagnosis.run.attempts
    if len(attempts) < 2:
        return []
    lines = ["  models tried, in order:"]
    for attempt in attempts:
        stopped = attempt.stop_reason + (f" ({attempt.stop_detail})" if attempt.stop_detail else "")
        lines.append(
            f"    {attempt.provider} {attempt.model}: "
            f"{_count(attempt.model_calls, 'model call')}, stopped: {stopped}"
        )
    return lines


def _count(number: int, singular: str, plural: str | None = None) -> str:
    return f"{number} {singular if number == 1 else plural or singular + 's'}"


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


def _paragraph(text: str, indent: str) -> list[str]:
    """The AI's text, which may have several lines, all of them indented."""
    return [f"{indent}{line}" for line in text.splitlines()]
