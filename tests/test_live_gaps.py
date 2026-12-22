"""Live checks say what they did not check, and probes stay within their limits."""

import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client
from typer.testing import CliRunner

from stackdoctor import cli, github
from stackdoctor.discovery import RunResult, parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.live import LiveUnavailableError, collect
from stackdoctor.mcp_server import create_server
from stackdoctor.models import ComposeProject, ValidationReport
from stackdoctor.probes import run_probe
from stackdoctor.validation import validate_project
from test_live import NOW, FakeConnector, container

SENTINEL = "SD_FAKE_SENTINEL_GAPS_1401"
NET = {"networks": {"net": None}}


def compose(**services: dict[str, Any]) -> ComposeProject:
    return parse_compose_config(
        {
            "name": "shop",
            "services": {name: {**NET, **spec} for name, spec in services.items()},
            "networks": {"net": {"name": "shop_net"}},
        }
    )


def running(service: str, **state: Any) -> dict[str, Any]:
    return container(service, **{"networks": ["shop_net"], **state})


class Docker:
    """A fake Docker CLI. ``results`` replaces the answer of a subcommand."""

    def __init__(self, *containers: dict[str, Any], **results: Any) -> None:
        from test_live import FakeDocker

        self.fake = FakeDocker(*containers)
        self.results = results
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append((list(args), timeout))
        result = self.results.get(args[1])
        if isinstance(result, BaseException):
            raise result
        if result is not None:
            return result if isinstance(result, RunResult) else result(args)
        if args[1] in ("run", "rm"):
            return RunResult(0, "", "")
        return self.fake(args, cwd=cwd, timeout=timeout)

    def runs(self) -> list[list[str]]:
        return [args for args, _ in self.calls if args[1] == "run"]


def check(project: ComposeProject, docker: Docker, **options: Any) -> ValidationReport:
    snapshot = collect(
        project, runner=docker, connect=FakeConnector(), clock=lambda: NOW, **options
    )
    report = validate_project(project, live=snapshot)
    check_report(report)
    return report


def notes(report: ValidationReport, kind: str) -> list[str]:
    return [notice.message for notice in report.notices if notice.kind == kind]


API = {"environment": {"DATABASE_URL": f"mysql://app:{SENTINEL}@db:3306/app"}}


# --- Services that are not running ----------------------------------------------------------


@pytest.mark.parametrize(
    ("db", "phrase"),
    [
        (running("db", status="exited"), "exited with code 0"),
        (running("db", status="created"), "was created but never started"),
        (running("db", status="paused"), "is paused"),
        (None, "has no container"),
    ],
)
def test_a_service_that_a_running_one_needs(db: dict[str, Any] | None, phrase: str) -> None:
    containers = [running("api"), *([db] if db else [])]

    report = check(compose(api=API, db={}), Docker(*containers))

    (finding,) = report.findings
    assert (finding.rule_id, finding.severity.value, finding.service) == ("SD201", "warning", "db")
    assert phrase in finding.message
    assert "api connects to it (DATABASE_URL)" in finding.message


def test_a_service_that_nothing_needs_is_only_noted() -> None:
    project = compose(api={}, db={}, tool={}, job={})
    docker = Docker(running("api"), running("db", status="paused"), running("job", status="exited"))

    report = check(project, docker)

    assert report.findings == ()
    assert notes(report, "services_not_running") == [
        "Not running: db (paused), job (exited with code 0), tool (no container)."
    ]


def test_a_finished_job_is_normal() -> None:
    api = {**API, "depends_on": {"db": {"condition": "service_completed_successfully"}}}
    docker = Docker(running("api"), running("db", status="exited"))

    report = check(compose(api=api, db={}), docker)

    assert (report.findings, notes(report, "services_not_running")) == ((), [])


def test_a_stopped_client_needs_nothing() -> None:
    report = check(compose(api=API, db={}), Docker(running("api", status="paused")))

    assert report.findings == ()


def test_more_copies_of_a_service_are_noted() -> None:
    docker = Docker(*(running("web", id=f"web{i}") for i in range(3)), running("api"))

    report = check(compose(web={}, api={}), docker)

    assert notes(report, "replicas") == [
        "Only one container of each service was checked. There are more of: web (3)."
    ]


# --- What the report says -------------------------------------------------------------------


def test_nothing_running_is_explained() -> None:
    report = check(compose(api={}), Docker(ps=RunResult(0, "", "")))
    text = cli.format_report(report)
    summary = github.summary(report)

    assert "No problems found in what could be checked." in text
    for output in (text, summary.replace("\\", "")):
        assert "no containers of this project exist" in output
        assert "shop" in output and "docker compose ls" in output
    (line,) = github.annotations(report, None)
    assert line.startswith("::warning title=StackDoctor::")


def test_an_unreadable_log_is_noted() -> None:
    db = {"image": "postgres:17", "environment": {"POSTGRES_PASSWORD": SENTINEL}}
    failed = RunResult(1, "", f"no logs with driver none, password={SENTINEL}")

    report = check(compose(db=db), Docker(running("db"), logs=failed))

    (note,) = notes(report, "log_unreadable")
    assert note.startswith("The log of db could not be read: no logs with driver none")
    assert SENTINEL not in report.model_dump_json()
    assert "in what could be checked" in cli.format_report(report)


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (RunResult(125, "", "docker: no route to registry\nRun 'docker run --help'"), "no route"),
        (RunResult(1, "", ""), "exit code 1"),
        (subprocess.TimeoutExpired("docker", 1), "did not finish in time"),
    ],
)
def test_a_failed_probe_gives_its_reason(result: Any, reason: str) -> None:
    docker = Docker(running("api"), running("db"), run=result)

    report = check(compose(api=API, db={}), docker, probe=True)

    (note,) = notes(report, "probe_failed")
    assert note.startswith("Probes could not run for api: ") and reason in note
    assert "--help" not in note
    assert "in what could be checked" in cli.format_report(report)


def test_stopping_early_is_not_a_clean_result() -> None:
    report = check(compose(api={}), Docker(running("api")))
    assert report.live is not None
    stopped = report.live.model_copy(update={"complete": False})
    report = report.model_copy(update={"live": stopped})

    assert "No problems found in what could be checked." in cli.format_report(report)
    assert "stopped early" in github.summary(report)


# --- Docker is not available ----------------------------------------------------------------


@pytest.mark.parametrize("option", ["--json", "--github", None])
def test_the_configuration_report_survives(
    option: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = compose(api={"environment": {"A_URL": "redis://cachee"}}, cache={})
    monkeypatch.setattr(cli, "discover", lambda *args, **kwargs: project)

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise LiveUnavailableError("docker ps failed with exit code 1.")

    monkeypatch.setattr(cli, "collect", unavailable)
    file = tmp_path / "report.json"

    result = CliRunner().invoke(
        cli.app,
        ["validate", "--live", f"--json-file={file}", *([option] if option else [])],
    )

    assert result.exit_code == 4
    assert "SD101" in result.stdout
    # In GitHub Actions, errors are annotations on stdout.
    errors = result.stdout if option == "--github" else result.stderr
    assert "docker ps failed" in errors
    assert "Start Docker, or run without --live." in errors
    report = ValidationReport.model_validate_json(file.read_text(encoding="utf-8"))
    assert report.live is not None
    assert (report.live.status, report.live.reason) == (
        "unavailable",
        "docker ps failed with exit code 1.",
    )


def test_a_docker_that_cannot_be_started_is_unavailable() -> None:
    with pytest.raises(LiveUnavailableError, match="could not be started"):
        check(compose(api={}), Docker(ps=PermissionError("denied")))


# --- What is probed -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "target", "port"),
    [
        ("udp://db:9000", {}, "-"),
        ("http://db:9000", {"ports": [{"target": 9000, "protocol": "udp"}]}, "-"),
        ("http://db:9000", {"expose": ["9000/udp"]}, "-"),
        ("http://db:9000", {"expose": ["9000/udp", "9000"]}, "9000"),
        ("statsd://db:8125", {}, "-"),
        ("tcp://db:8125", {}, "8125"),
        ("http://db:9000", {}, "9000"),
    ],
)
def test_udp_ports_are_not_tested_with_tcp(url: str, target: dict[str, Any], port: str) -> None:
    docker = Docker(running("api"), running("db"))

    check(compose(api={"environment": {"A_URL": url}}, db=target), docker, probe=True)

    assert docker.runs()[0][-2:] == ["db", port]


def test_a_link_alias_is_probed_by_the_service_name() -> None:
    api = {"environment": {"A_URL": "redis://store:6379"}, "links": ["db:store"]}
    answer = RunResult(0, "dns db ok\ntcp db 6379 fail\n", "")
    docker = Docker(running("api"), running("db", health="starting"), run=answer)

    report = check(compose(api=api, db={}), docker, probe=True)

    assert docker.runs()[0][-2:] == ["db", "6379"]
    assert [(f.rule_id, f.severity.value) for f in report.findings] == [("SD206", "warning")]


@pytest.mark.parametrize("image", ["--volume=/:/postgres", "-v/postgres", "a b/postgres"])
def test_an_image_name_cannot_add_options(image: str) -> None:
    api = {"environment": {"A_URL": "tcp://db"}}
    docker = Docker(running("api"), running("db"))

    report = check(compose(api=api, db={"image": image}), docker, probe=True)

    assert not any("pg_isready" in run for run in docker.runs())
    assert "image name" in notes(report, "probe_failed")[0]


@pytest.mark.parametrize("name", ["host", "none", "container:abc"])
def test_a_probe_never_joins_a_special_network(name: str) -> None:
    config = {
        "name": "shop",
        "services": {"api": {**NET, **API}, "db": NET},
        "networks": {"net": {"name": name}},
    }
    docker = Docker(running("api"), running("db"))

    report = check(parse_compose_config(config), docker, probe=True)

    assert docker.runs() == []
    assert "network" in notes(report, "probe_failed")[0]


# --- Limits ---------------------------------------------------------------------------------


def test_every_command_gets_only_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr("stackdoctor.live.time.monotonic", lambda: now[0])
    db = {"image": "postgres:17"}
    docker = Docker(running("api"), running("db"))
    original = docker.__call__

    def slow(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        now[0] += 2
        return original(args, cwd=cwd, timeout=timeout)

    collect(compose(api=API, db=db), runner=slow, connect=FakeConnector(), budget=7, probe=True)

    assert [timeout for _, timeout in docker.calls] == [7, 5, 3, 1]


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(1)])
def test_an_interrupted_probe_is_removed(error: BaseException) -> None:
    docker = Docker(run=error)

    with pytest.raises(type(error)):
        run_probe(docker, ["docker", "run", "x"], "sdprobe-1", timeout=5)

    assert docker.calls[-1][0] == ["docker", "rm", "-f", "sdprobe-1"]


# --- Hints and labels -----------------------------------------------------------------------


def test_the_health_hint_does_not_print_secrets() -> None:
    (finding,) = check(compose(api={}), Docker(running("api", health="unhealthy"))).findings

    assert finding.hint == (
        "See the health check output: docker inspect --format '{{json .State.Health}}' "
        "$(docker compose ps -q api)"
    )


@pytest.mark.parametrize("probes", [True, False])
def test_the_mcp_tool_says_whether_it_creates_something(probes: bool, tmp_path: Path) -> None:
    async def tools() -> tuple[Any, str]:
        async with Client(create_server([tmp_path], allow_probes=probes)) as client:
            listed = (await client.list_tools()).tools
            tool = next(tool for tool in listed if tool.name == "inspect_compose_runtime")
            return tool.annotations, client.instructions or ""

    run: Callable[..., Any] = anyio.run
    hints, instructions = run(tools)

    assert hints.read_only_hint is not probes
    assert hints.idempotent_hint is not probes
    assert hints.open_world_hint is probes
    assert hints.destructive_hint is False
    assert ("probe containers" in instructions) is probes


@pytest.mark.parametrize("command", ["validate", "diagnose", "mcp"])
def test_help_says_that_probes_download_an_image(command: str) -> None:
    result = CliRunner().invoke(cli.app, [command, "--help"], env={"COLUMNS": "300"})

    assert "downloads the busybox image" in " ".join(result.output.replace("│", " ").split())
