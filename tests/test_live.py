"""Tests for the live, read-only checks (`validate --live`), without Docker."""

import json
import socket
import struct
import subprocess
import threading
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import cli
from stackdoctor.discovery import RunResult, parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.live import (
    INSPECT_TEMPLATE,
    MAX_HOST_CHECKS,
    LiveUnavailableError,
    Snapshot,
    TcpResult,
    check_docker,
    collect,
    tcp_connect,
)
from stackdoctor.models import ComposeProject, Finding, LiveSummary
from stackdoctor.validation import validate_project

SENTINEL = "SD_FAKE_SENTINEL_LIVE_0901"
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def project() -> ComposeProject:
    return parse_compose_config(
        {
            "name": "shop",
            "services": {
                "api": {
                    "image": "example/api:1.0",
                    "networks": {"frontend": None, "backend": None},
                },
                "db": {
                    "image": "postgres:17",
                    "networks": {"backend": None},
                    "environment": {"POSTGRES_PASSWORD": SENTINEL},
                },
            },
            "networks": {
                "frontend": {"name": "shop_frontend"},
                "backend": {"name": "shop_backend"},
            },
        }
    )


def container(service: str, **state: Any) -> dict[str, Any]:
    """One line of `docker inspect --format INSPECT_TEMPLATE` output."""
    line: dict[str, Any] = {
        "id": f"{service}0001",
        "service": service,
        "oneoff": "False",
        "status": "running",
        "exit_code": 0,
        "oom_killed": False,
        "restart_count": 0,
        "health": None,
        "networks": [
            f"shop_{n}" for n in (["backend"] if service == "db" else ["backend", "frontend"])
        ]
        + [None],
        "ports": {},
    }
    line.update(state)
    return line


class FakeDocker:
    """Answers `docker ps`, `inspect` and `logs` like the Docker CLI would."""

    def __init__(
        self, *containers: dict[str, Any], ps: RunResult | None = None, logs: str = ""
    ) -> None:
        self.containers = containers
        self.ps = ps
        self.logs = logs
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append(list(args))
        if args[1] == "logs":
            return RunResult(0, "", self.logs)  # PostgreSQL logs to stderr
        if args[1] == "ps":
            if self.ps is not None:
                return self.ps
            return RunResult(0, "".join(f"{c['id']}\n" for c in self.containers), "")
        assert args[1] == "inspect"
        return RunResult(0, "".join(json.dumps(c) + "\n" for c in self.containers), "")


class FakeConnector:
    def __init__(self, result: TcpResult = "open") -> None:
        self.result = result
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host: str, port: int, timeout: float) -> TcpResult:
        self.calls.append((host, port))
        return self.result


def snapshot(*containers: dict[str, Any], tcp: TcpResult = "open", **kwargs: Any) -> Snapshot:
    return collect(
        project(),
        runner=FakeDocker(*containers),
        connect=FakeConnector(tcp),
        clock=lambda: NOW,
        **kwargs,
    )


def live_ids(snap: Snapshot) -> list[tuple[str, str, str | None]]:
    report = validate_project(project(), live=snap)
    check_report(report)
    return [(f.rule_id, f.severity.value, f.service) for f in report.findings]


def published(port: int, host_port: str, host_ip: str = "0.0.0.0") -> dict[str, Any]:
    return {f"{port}/tcp": [{"HostIp": host_ip, "HostPort": host_port}]}


# --- Collection ----------------------------------------------------------------------------


def test_project_without_containers_is_not_running() -> None:
    snap = snapshot()
    report = validate_project(project(), live=snap)

    assert report.live == LiveSummary(status="not_running")
    assert [item.id for item in report.evidence] == ["config"]


def test_healthy_project_has_no_live_findings_and_carries_evidence() -> None:
    snap = snapshot(container("api", ports=published(8000, "8080")), container("db"))
    report = validate_project(project(), live=snap)

    check_report(report)
    assert report.findings == ()
    assert report.live == LiveSummary(status="checked", containers=2, host_checks=1, logs=1)
    assert [item.id for item in report.evidence] == [
        "config",
        "inspect:api",
        "inspect:db",
        "host:api:8080",
        "log:db",
    ]
    inspect_api = report.evidence[1]
    assert (inspect_api.source, inspect_api.collected_at) == ("container_inspect", NOW)
    assert inspect_api.data["networks"] == ["shop_backend", "shop_frontend"]


def test_only_read_only_docker_commands_are_run() -> None:
    docker = FakeDocker(container("db"))

    collect(project(), runner=docker, connect=FakeConnector())

    # ps, inspect and logs only read; without --probe nothing is created.
    assert [call[1] for call in docker.calls] == ["ps", "inspect", "logs"]
    assert docker.calls[2][2:] == ["--timestamps", "--tail", "500", "db0001"]
    ps = docker.calls[0]
    assert "label=com.docker.compose.project=shop" in ps
    assert "label=com.docker.compose.oneoff=False" in ps


def test_inspect_template_never_asks_for_the_environment_or_health_output() -> None:
    assert "Env" not in INSPECT_TEMPLATE
    assert "Log" not in INSPECT_TEMPLATE
    assert "Cmd" not in INSPECT_TEMPLATE and "Entrypoint" not in INSPECT_TEMPLATE


def test_blank_inspect_lines_are_ignored() -> None:
    class Padded(FakeDocker):
        def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            result = super().__call__(args, cwd=cwd, timeout=timeout)
            blank = "\n"
            return RunResult(0, blank + result.stdout + blank * 2, "")

    snap = collect(project(), runner=Padded(container("db")), connect=FakeConnector())

    assert sorted(snap.containers) == ["db"]


def test_orphans_and_replicas_are_skipped() -> None:
    snap = snapshot(container("db"), container("db", id="db0002"), container("old-worker"))

    assert sorted(snap.containers) == ["db"]


@pytest.mark.parametrize(
    ("host_ip", "address"),
    [("0.0.0.0", "127.0.0.1"), ("", "127.0.0.1"), ("::", "::1"), ("127.0.0.1", "127.0.0.1")],
)
def test_host_checks_use_a_reachable_address(host_ip: str, address: str) -> None:
    connector = FakeConnector()

    collect(
        project(),
        runner=FakeDocker(container("api", ports=published(8000, "8080", host_ip))),
        connect=connector,
    )

    assert connector.calls == [(address, 8080)]


def test_unpublished_udp_and_stopped_ports_are_not_probed() -> None:
    connector = FakeConnector()
    ports = {
        "8000/tcp": None,
        "53/udp": [{"HostIp": "0.0.0.0", "HostPort": "5353"}],
    }

    collect(
        project(),
        runner=FakeDocker(
            container("api", ports=ports),
            container("db", status="exited", exit_code=1, ports=published(5432, "5433")),
        ),
        connect=connector,
    )

    assert connector.calls == []


def test_host_checks_are_capped() -> None:
    ports = {
        f"{8000 + n}/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(9000 + n)}]
        for n in range(MAX_HOST_CHECKS + 5)
    }

    snap = snapshot(container("api", ports=ports))

    assert len(snap.host_checks) == MAX_HOST_CHECKS
    assert snap.summary().complete is False


def test_exhausted_budget_stops_collection() -> None:
    snap = snapshot(container("api", ports=published(8000, "8080")), budget=-1)

    assert snap.host_checks == []
    assert snap.summary().complete is False


# --- Errors ----------------------------------------------------------------------------------


def test_unreachable_daemon_is_reported_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SD_TEST_API_TOKEN", SENTINEL)
    ps = RunResult(1, "", f"failed to connect to the docker API (token {SENTINEL})")

    with pytest.raises(LiveUnavailableError, match="docker ps failed with exit code 1") as error:
        collect(project(), runner=FakeDocker(ps=ps), connect=FakeConnector())

    assert SENTINEL not in str(error.value)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (FileNotFoundError(), "Docker CLI not found"),
        (subprocess.TimeoutExpired(["docker"], 5), "did not finish within 5 seconds"),
    ],
)
def test_docker_failures(error: Exception, message: str) -> None:
    def runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        raise error

    with pytest.raises(LiveUnavailableError, match=message):
        collect(project(), runner=runner, timeout=5)


def test_unreadable_inspect_output_is_never_echoed() -> None:
    class Garbled(FakeDocker):
        def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            result = super().__call__(args, cwd=cwd, timeout=timeout)
            return result if args[1] == "ps" else RunResult(0, f"{{{SENTINEL}", "")

    with pytest.raises(LiveUnavailableError, match="cannot read") as error:
        collect(project(), runner=Garbled(container("db")), connect=FakeConnector())

    assert SENTINEL not in str(error.value)


# --- Live rules ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"status": "exited", "exit_code": 1}, [("SD201", "error", "db")]),
        ({"status": "exited", "exit_code": 137, "oom_killed": True}, [("SD201", "error", "db")]),
        ({"status": "restarting", "restart_count": 4}, [("SD201", "error", "db")]),
        ({"status": "dead"}, [("SD201", "error", "db")]),
        ({"status": "exited", "exit_code": 0}, []),  # a finished one-shot job
        ({"status": "created"}, []),
        ({"health": "unhealthy"}, [("SD202", "error", "db")]),
        ({"health": "starting"}, []),
    ],
)
def test_container_state_rules(state: dict[str, Any], expected: list[Any]) -> None:
    assert live_ids(snapshot(container("db", **state))) == expected


def test_not_running_message_and_evidence() -> None:
    snap = snapshot(container("db", status="exited", exit_code=137, oom_killed=True))

    (finding,) = validate_project(project(), live=snap).findings

    assert "exited with code 137 and was killed for running out of memory" in finding.message
    assert [(ref.item, ref.path, ref.excerpt) for ref in finding.evidence] == [
        ("inspect:db", ("status",), "exited"),
        ("inspect:db", ("exit_code",), "137"),
        ("inspect:db", ("restart_count",), "0"),
    ]


def test_stale_network_cites_config_and_container() -> None:
    snap = snapshot(container("api", networks=["shop_frontend", None]), container("db"))

    report = validate_project(project(), live=snap)
    (finding,) = report.findings

    assert (finding.rule_id, finding.service, finding.title) == (
        "SD203",
        "api",
        "api is not on backend",
    )
    assert [(ref.item, ref.path) for ref in finding.evidence] == [
        ("config", ("services", "api", "networks")),
        ("inspect:api", ("networks",)),
    ]
    check_report(report)


@pytest.mark.parametrize(
    ("result", "phrase"),
    [
        ("closed", "accepted and closed at once"),
        ("refused", "the connection failed (refused)"),
        ("timeout", "the connection failed (timeout)"),
    ],
)
def test_unreachable_host_port(result: TcpResult, phrase: str) -> None:
    snap = snapshot(container("api", ports=published(8000, "8080")), tcp=result)

    findings: tuple[Finding, ...] = validate_project(project(), live=snap).findings

    (finding,) = findings
    assert (finding.rule_id, finding.severity.value) == ("SD204", "warning")
    assert phrase in finding.message
    assert finding.evidence[0].item == "host:api:8080"


# --- tcp_connect against real local sockets --------------------------------------------------


@pytest.fixture
def server() -> Iterator[tuple[socket.socket, list[str]]]:
    listener = socket.create_server(("127.0.0.1", 0))
    modes: list[str] = []

    def serve() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            if modes and modes[0] == "close":
                connection.close()
            elif modes and modes[0] == "reset":
                # SO_LINGER with a zero timeout makes close() send a reset.
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                connection.close()
            elif modes and modes[0] == "greet":
                connection.sendall(b"220 hello\r\n")
                threading.Timer(2.0, connection.close).start()
            else:
                threading.Timer(2.0, connection.close).start()  # wait, like a real server

    threading.Thread(target=serve, daemon=True).start()
    yield listener, modes
    listener.close()


def test_tcp_connect_sees_a_waiting_server_as_open(server: tuple[socket.socket, list[str]]) -> None:
    listener, _ = server
    assert tcp_connect("127.0.0.1", listener.getsockname()[1], 2.0) == "open"


def test_tcp_connect_sees_an_immediate_close_as_closed(
    server: tuple[socket.socket, list[str]],
) -> None:
    listener, modes = server
    modes.append("close")
    assert tcp_connect("127.0.0.1", listener.getsockname()[1], 2.0) == "closed"


@pytest.mark.parametrize(("mode", "expected"), [("greet", "open"), ("reset", "closed")])
def test_tcp_connect_greeting_and_reset(
    server: tuple[socket.socket, list[str]], mode: str, expected: TcpResult
) -> None:
    listener, modes = server
    modes.append(mode)
    assert tcp_connect("127.0.0.1", listener.getsockname()[1], 2.0) == expected


class ResettingSocket:
    """A connected socket whose peer has reset the connection."""

    def __enter__(self) -> "ResettingSocket":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def settimeout(self, timeout: float) -> None:
        return None

    def recv(self, size: int) -> bytes:
        raise ConnectionResetError


@pytest.mark.parametrize("where", ["connect", "recv"])
def test_tcp_connect_reset_is_closed_wherever_it_surfaces(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    # The reset in test_tcp_connect_greeting_and_reset[reset-closed] races the
    # client: on Linux it sometimes arrives before connect() has finished, and
    # create_connection raises ConnectionResetError instead of recv. Each path
    # is forced here, so both are checked on every run and platform.
    def connect(*args: Any, **kwargs: Any) -> ResettingSocket:
        if where == "connect":
            raise ConnectionResetError
        return ResettingSocket()

    monkeypatch.setattr(socket, "create_connection", connect)
    assert tcp_connect("127.0.0.1", 5432, 2.0) == "closed"


def test_tcp_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*args: Any, **kwargs: Any) -> socket.socket:
        raise TimeoutError

    monkeypatch.setattr(socket, "create_connection", slow)
    assert tcp_connect("192.0.2.1", 80, 0.1) == "timeout"


def test_tcp_connect_refused_port() -> None:
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    # Windows retries a refused localhost connection for about 2 s before giving up.
    assert tcp_connect("127.0.0.1", port, 10.0) == "refused"


def test_tcp_connect_other_errors() -> None:
    assert tcp_connect("256.0.0.1", 80, 1.0) == "error"


# --- CLI ---------------------------------------------------------------------------------------


@pytest.fixture
def cli_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "discover", lambda *args, **kwargs: project())


def test_validate_live_prints_the_summary(
    cli_project: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "collect", lambda *args, **kwargs: snapshot(container("db")))

    result = CliRunner().invoke(cli.app, ["validate", "--live"])

    assert result.exit_code == 0, result.output
    assert (
        "Live: 1 container inspected, 0 host port checks, 1 PostgreSQL log read." in result.output
    )


@pytest.mark.parametrize(
    ("summary", "text"),
    [
        (LiveSummary(status="not_running"), "no containers of this project exist"),
        (
            LiveSummary(status="checked", containers=2, host_checks=1, complete=False),
            "2 containers inspected, 1 host port check (stopped early",
        ),
    ],
)
def test_live_summary_texts(summary: LiveSummary, text: str) -> None:
    report = validate_project(project()).model_copy(update={"live": summary})
    assert text in cli.format_report(report)


def test_validate_live_exits_4_when_docker_is_unreachable(
    cli_project: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> Snapshot:
        raise LiveUnavailableError("docker ps failed with exit code 1.")

    monkeypatch.setattr(cli, "collect", unavailable)

    result = CliRunner().invoke(cli.app, ["validate", "--live"])

    assert result.exit_code == cli.EXIT_LIVE_UNAVAILABLE == 4
    assert "live checks could not run: docker ps failed" in result.output


def test_live_findings_count_toward_fail_on(
    cli_project: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    exited = snapshot(container("db", status="exited", exit_code=1))
    monkeypatch.setattr(cli, "collect", lambda *args, **kwargs: exited)

    result = CliRunner().invoke(cli.app, ["validate", "--live", "--json"])

    assert result.exit_code == cli.EXIT_FINDINGS
    assert json.loads(result.output)["findings"][0]["rule_id"] == "SD201"


def test_validate_without_live_does_not_touch_docker(
    cli_project: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Snapshot:
        raise AssertionError("collect must not run without --live")

    monkeypatch.setattr(cli, "collect", forbidden)

    result = CliRunner().invoke(cli.app, ["validate", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output)["live"] is None


def test_check_docker_runs_only_read_only_commands() -> None:
    docker = FakeDocker(container("db"))

    check_docker(project(), runner=docker)

    assert [call[1] for call in docker.calls] == ["ps", "inspect"]


def test_check_docker_reports_an_unreachable_daemon() -> None:
    docker = FakeDocker(ps=RunResult(1, "", "Cannot connect to the Docker daemon"))

    with pytest.raises(LiveUnavailableError, match="docker ps failed"):
        check_docker(project(), runner=docker)
