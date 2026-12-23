"""Tests for probe containers, PostgreSQL log events, and SD205-SD210 (no Docker)."""

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import cli
from stackdoctor.discovery import RunResult, parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.live import Snapshot, collect
from stackdoctor.models import ComposeProject, InactiveService, ValidationReport
from stackdoctor.pglog import LogEvent, parse_events
from stackdoctor.probes import (
    BUSYBOX_IMAGE,
    DNS_TCP_SCRIPT,
    HARDENING,
    MAX_PROBE_CONTAINERS,
    Target,
    can_probe,
    dns_tcp_command,
    parse_dns_tcp,
    pg_isready_command,
    pg_result,
    run_probe,
)
from stackdoctor.validation import validate_project

SENTINEL = "SD_FAKE_SENTINEL_PROBE_1001"


# --- PostgreSQL log events -------------------------------------------------------------------


def test_known_fatal_events_are_counted_with_the_last_timestamp() -> None:
    lines = [
        '2026-11-26 10:00:00.100 UTC [80] FATAL:  password authentication failed for user "app"',
        '2026-11-26 10:00:00.100 UTC [80] DETAIL:  Connection matched file "pg_hba.conf"',
        '2026-11-26 10:05:00.200 UTC [81] FATAL:  password authentication failed for user "app"',
        '2026-11-26 10:06:00.300 UTC [82] FATAL:  database "orders" does not exist',
        'FATAL:  role "ghost" does not exist',
        "LOG:  database system is ready to accept connections",
        f"some client printed {SENTINEL}",
    ]

    assert parse_events(lines) == [
        LogEvent("auth_failed", "app", 2, "2026-11-26 10:05:00.200 UTC"),
        LogEvent("database_missing", "orders", 1, "2026-11-26 10:06:00.300 UTC"),
        LogEvent("role_missing", "ghost", 1, None),
    ]


def test_identifiers_longer_than_postgres_allows_are_ignored() -> None:
    name = "x" * 64
    assert parse_events([f'FATAL:  role "{name}" does not exist']) == []


# --- Probe commands --------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["db", "my-db", "db_1", "api.internal", "10.0.0.5"])
def test_dns_names_can_be_probed(host: str) -> None:
    assert can_probe(host)


@pytest.mark.parametrize(
    "host", ["-p", "db;id", "$(id)", "db name", "../etc", "", "a" * 300, "db`id`", "-"]
)
def test_anything_else_is_never_probed(host: str) -> None:
    assert not can_probe(host)


def test_dns_tcp_command_is_hardened_and_passes_hosts_as_arguments() -> None:
    args = dns_tcp_command(
        "sdprobe-1",
        ["shop_backend", "shop_frontend"],
        [
            Target("db", 5432),
            Target("cache", None),
        ],
    )

    assert args[:6] == ["docker", "run", "--name", "sdprobe-1", "--pull", "missing"]
    assert tuple(args[6 : 6 + len(HARDENING)]) == HARDENING
    assert {"--rm", "--read-only", "ALL", "no-new-privileges", "65534:65534"} <= set(HARDENING)
    rest = args[6 + len(HARDENING) :]
    assert rest[:4] == ["--network", "shop_backend", "--network", "shop_frontend"]
    assert rest[4:8] == [BUSYBOX_IMAGE, "sh", "-c", DNS_TCP_SCRIPT]
    # The script is fixed; hosts and ports only ever appear as separate arguments.
    assert rest[8:] == ["sh", "db", "5432", "cache", "-"]
    assert "-e" not in args and "--env" not in args and "-v" not in args and "-p" not in args


def test_dns_lookup_tries_the_absolute_name_before_the_search_list() -> None:
    # A host DNS search domain makes busybox `nslookup db` exit 1 even when "db"
    # resolves; the live runtime tests cover this on a real engine.
    absolute = DNS_TCP_SCRIPT.index('nslookup "$h."')
    plain = DNS_TCP_SCRIPT.index('nslookup "$h" ')
    assert absolute < plain


def test_pg_isready_command_uses_the_service_image_without_pulling() -> None:
    args = pg_isready_command("sdprobe-2", ["shop_backend"], "postgres:17", "db", 5433)

    assert args[4:6] == ["--pull", "never"]
    assert args[-12:] == [
        "--network",
        "shop_backend",
        "--entrypoint",
        "pg_isready",
        "postgres:17",
        "-h",
        "db",
        "-p",
        "5433",
        "-t",
        "3",
        "-q",
    ]
    assert "PGPASSWORD" not in " ".join(args)


def test_probe_output_is_parsed_strictly() -> None:
    targets = [Target("db", 5432), Target("cache", 6379), Target("ghost", None), Target("x", 1)]
    stdout = "\n".join(
        [
            "dns db ok",
            "tcp db 5432 open",
            "dns cache ok",
            "tcp cache 6379 fail",
            "dns ghost fail",
            f"injected {SENTINEL}",
            "tcp db 99999999 open",
        ]
    )

    assert parse_dns_tcp(stdout, targets) == [
        {"host": "db", "port": 5432, "dns": "ok", "tcp": "open"},
        {"host": "cache", "port": 6379, "dns": "ok", "tcp": "fail"},
        {"host": "ghost", "port": None, "dns": "fail", "tcp": None},
        {"host": "x", "port": 1, "dns": "unknown", "tcp": None},
    ]


@pytest.mark.parametrize(
    ("code", "result"),
    [(0, "accepting"), (1, "rejecting"), (2, "no_response"), (3, "no_attempt"), (125, "unknown")],
)
def test_pg_isready_exit_codes(code: int, result: str) -> None:
    assert pg_result(code) == result


def test_a_probe_that_times_out_is_force_removed() -> None:
    calls: list[list[str]] = []

    def runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        calls.append(list(args))
        if args[1] == "run":
            raise subprocess.TimeoutExpired(list(args), timeout)
        return RunResult(0, "", "")

    assert run_probe(runner, ["docker", "run", "x"], "sdprobe-9") is None
    assert calls[-1] == ["docker", "rm", "-f", "sdprobe-9"]


# --- Probing a project -------------------------------------------------------------------------


def project(api_network_mode: str | None = None) -> ComposeProject:
    api: dict[str, Any] = {
        "image": "example/api:1.0",
        "environment": {
            "DATABASE_URL": f"postgres://app:{SENTINEL}@db:5432/app",
            "CACHE_URL": "redis://cachee",  # a typo: no such service
            "EVIL_HOST": "db;id",  # never probed
            "READ_URL": f"postgres://app:{SENTINEL}@db:5432/app",  # same target, one check
            "STRIPE_URL": "https://api.stripe.com/v1",  # external: never probed
        },
    }
    if api_network_mode:
        api["network_mode"] = api_network_mode
    else:
        api["networks"] = {"backend": None}
    return parse_compose_config(
        {
            "name": "shop",
            "services": {
                "api": api,
                "db": {
                    "image": "postgres:17",
                    "networks": {"backend": None},
                    "environment": {"POSTGRES_USER": "app", "POSTGRES_PASSWORD": SENTINEL},
                },
            },
            "networks": {"backend": {"name": "shop_backend"}},
        }
    )


def running(service: str, status: str = "running") -> str:
    return (
        f'{{"id": "{service}01", "service": "{service}", "oneoff": "False", "status": "{status}", '
        '"exit_code": 0, "oom_killed": false, "restart_count": 0, "health": null, '
        '"networks": ["shop_backend", null], "ports": {}}'
    )


class Docker:
    """A fake Docker CLI with configurable probe results."""

    def __init__(
        self,
        *containers: str,
        probe_stdout: str = "dns db ok\ntcp db 5432 open\ndns cachee fail\n",
        probe_code: int = 0,
        pg_code: int = 0,
        logs: str = "",
    ) -> None:
        self.containers = containers
        self.probe_stdout = probe_stdout
        self.probe_code = probe_code
        self.pg_code = pg_code
        self.logs = logs
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append(list(args))
        command = args[1]
        if command == "ps":
            return RunResult(0, "".join(f"{c}\n" for c in self.containers), "")
        if command == "inspect":
            return RunResult(0, "\n".join(self.containers) + "\n", "")
        if command == "logs":
            return RunResult(0, "", self.logs)
        assert command == "run"
        if "pg_isready" in args:
            return RunResult(self.pg_code, "", "")
        return RunResult(self.probe_code, self.probe_stdout, "")

    def runs(self) -> list[list[str]]:
        return [call for call in self.calls if call[1] == "run"]


def probe(docker: Docker, compose: ComposeProject | None = None, **kwargs: Any) -> Snapshot:
    return collect(
        compose or project(), runner=docker, connect=lambda *a: "open", probe=True, **kwargs
    )


def findings(
    docker: Docker, compose: ComposeProject | None = None
) -> list[tuple[str, str, str | None]]:
    compose = compose or project()
    report = validate_project(compose, live=probe(docker, compose))
    check_report(report)
    return [(f.rule_id, f.severity.value, f.service) for f in report.findings if f.rule_id >= "SD2"]


def test_probes_check_references_from_the_source_networks() -> None:
    docker = Docker(running("api"), running("db"))

    snap = probe(docker)

    busybox, pg = docker.runs()
    assert busybox[busybox.index("--network") + 1] == "shop_backend"
    assert busybox[-4:] == ["cachee", "-", "db", "5432"]
    assert "db;id" not in busybox
    assert not any("stripe" in arg for run in docker.runs() for arg in run)
    names = ["-U", "app", "-d", "app"]
    assert pg[-12:] == ["postgres:17", "-h", "db", "-p", "5432", "-t", "3", "-q", *names]
    assert snap.summary().probes == 2
    assert [item.id for _, item in snap.probes] == ["probe:api"]
    assert [item.id for _, _, item in snap.pg_checks] == ["pg:api:db:5432"]


def test_unknown_host_does_not_resolve() -> None:
    # SD101's typo, confirmed live; the static rule reports it too.
    assert findings(Docker(running("api"), running("db"))) == [("SD205", "error", "api")]


def test_port_refused_after_name_resolves() -> None:
    docker = Docker(running("api"), running("db"), probe_stdout="dns db ok\ntcp db 5432 fail\n")

    assert findings(docker) == [("SD206", "error", "api")]


@pytest.mark.parametrize(
    ("pg_code", "expected"),
    [(0, []), (1, [("SD207", "warning", "api")]), (2, [("SD207", "error", "api")])],
)
def test_postgres_readiness(pg_code: int, expected: list[Any]) -> None:
    docker = Docker(
        running("api"), running("db"), probe_stdout="dns db ok\ntcp db 5432 open\n", pg_code=pg_code
    )

    assert findings(docker) == expected


def test_targets_that_are_not_running_are_not_probed() -> None:
    docker = Docker(running("api"), running("db", status="exited"))

    probe(docker)

    (busybox,) = docker.runs()  # no pg_isready either
    assert busybox[-2:] == ["cachee", "-"]


def test_shared_network_namespaces_are_not_probed() -> None:
    docker = Docker(running("db"))

    probe(docker, project(api_network_mode="host"))

    assert docker.runs() == []


def test_probes_that_docker_cannot_run_are_counted() -> None:
    docker = Docker(running("api"), running("db"), probe_code=125, pg_code=125)

    snap = probe(docker)

    assert (snap.probes, snap.pg_checks, snap.probe_errors) == ([], [], 2)
    assert "2 probe(s) could not run" in cli.format_report(validate_project(project(), live=snap))


def test_probe_containers_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("stackdoctor.live.MAX_PROBE_CONTAINERS", 1)
    docker = Docker(running("api"), running("db"))

    snap = probe(docker)

    assert len(docker.runs()) == 1
    assert snap.complete is False
    assert MAX_PROBE_CONTAINERS == 20


def test_without_probe_nothing_is_run() -> None:
    docker = Docker(running("api"), running("db"))

    collect(project(), runner=docker, connect=lambda *a: "open")

    assert docker.runs() == []


# --- Connections that couldn't be checked ---------------------------------------------------


def one_service(
    environment: dict[str, str], network: dict[str, Any], *, extra_hosts: Any = None, **facts: Any
) -> ComposeProject:
    api = {"environment": environment, "networks": {"net": None}, "extra_hosts": extra_hosts}
    config = {"name": "shop", "services": {"api": api}, "networks": {"net": network}}
    return parse_compose_config(config, **facts)


def check(
    compose: ComposeProject, stdout: str = "", code: int = 0, *, with_probe: bool = True
) -> tuple[Docker, ValidationReport]:
    container = running("api").replace("shop_backend", "shared")
    docker = Docker(container, probe_stdout=stdout, probe_code=code)
    live = collect(compose, runner=docker, connect=lambda *a: "open", probe=with_probe)
    report = validate_project(compose, live=live)
    check_report(report)
    return docker, report


INTERNAL = {"name": "shared"}
EXTERNAL = {"name": "shared", "external": True}
REDIS = {"REDIS_URL": "redis://redis:6379"}


def test_extra_hosts_are_not_probed() -> None:
    # A probe container does not have the service's extra_hosts.
    compose = one_service({"A_URL": "redis://nas"}, INTERNAL, extra_hosts=["nas=192.168.1.20"])

    docker, report = check(compose, "dns nas fail\n")

    assert docker.runs() == []
    assert (report.findings, report.unchecked) == ((), ())


@pytest.mark.parametrize("network", [INTERNAL, EXTERNAL], ids=["internal", "external"])
def test_unclear_hosts_are_not_probed(network: dict[str, Any]) -> None:
    compose = one_service({"VIRTUAL_HOST": "myapp"}, network)

    docker, report = check(compose, "dns myapp fail\n")

    assert docker.runs() == []
    assert report.findings == ()
    assert [item.host for item in report.unchecked] == ["myapp"]


def test_inactive_profile_hosts_are_not_probed() -> None:
    inactive = [InactiveService(name="redis", profiles=("full",))]
    compose = one_service(REDIS, INTERNAL, inactive_services=inactive, profile_lookup="read")

    docker, report = check(compose, "dns redis fail\n")

    assert docker.runs() == []
    assert report.findings == ()
    assert [item.reason for item in report.unchecked] == ["inactive_profile"]


def test_unreadable_profiles_are_not_probed() -> None:
    docker, report = check(
        one_service(REDIS, INTERNAL, profile_lookup="unreadable"), "dns redis fail\n"
    )

    assert docker.runs() == []
    assert report.findings == ()
    assert [item.reason for item in report.unchecked] == ["profiles_unreadable"]


def test_clear_external_host_that_resolves() -> None:
    docker, report = check(one_service(REDIS, EXTERNAL), "dns redis ok\ntcp redis 6379 open\n")

    assert docker.runs()[0][-2:] == ["redis", "6379"]
    assert (report.findings, report.unchecked, report.unchecked_count) == ((), (), 0)


def test_clear_external_host_that_does_not_resolve() -> None:
    _, report = check(one_service(REDIS, EXTERNAL), "dns redis fail\n")

    assert [(f.rule_id, f.severity.value) for f in report.findings] == [("SD205", "error")]
    assert report.unchecked == ()


@pytest.mark.parametrize(("stdout", "code"), [("", 125), ("nothing useful\n", 0)])
def test_external_host_stays_unchecked_without_an_answer(stdout: str, code: int) -> None:
    _, report = check(one_service(REDIS, EXTERNAL), stdout, code)

    assert report.findings == ()
    assert [item.reason for item in report.unchecked] == ["external_network"]


def test_external_host_stays_unchecked_with_live_only() -> None:
    docker, report = check(one_service(REDIS, EXTERNAL), with_probe=False)

    assert docker.runs() == []
    assert [item.reason for item in report.unchecked] == ["external_network"]


# --- Log rules ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "rule_id", "phrase"),
    [
        ('FATAL:  password authentication failed for user "app"', "SD208", "initialized"),
        ('FATAL:  database "orders" does not exist', "SD209", "Create the database"),
        ('FATAL:  role "ghost" does not exist', "SD210", "Create the role"),
    ],
)
def test_postgres_log_errors(line: str, rule_id: str, phrase: str) -> None:
    docker = Docker(running("db"), logs=f"2026-11-26 10:00:00 UTC [1] {line}\n")

    report = validate_project(
        project(), live=collect(project(), runner=docker, connect=lambda *a: "open")
    )

    check_report(report)
    # The project also has a static SD101 (CACHE_URL); only live ones here.
    (finding,) = [f for f in report.findings if f.rule_id.startswith("SD2")]
    assert (finding.rule_id, finding.service) == (rule_id, "db")
    assert phrase in (finding.hint or "")
    assert "last at 2026-11-26 10:00:00 UTC" in finding.message
    assert [ref.path for ref in finding.evidence] == [
        ("events", 0, "name"),
        ("events", 0, "count"),
    ]


def test_log_read_failures_are_skipped_or_marked_incomplete() -> None:
    class Failing(Docker):
        def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            if args[1] == "logs" and self.logs == "timeout":
                raise subprocess.TimeoutExpired(list(args), timeout)
            if args[1] == "logs":
                return RunResult(1, "", "no such container")
            return super().__call__(args, cwd=cwd, timeout=timeout)

    failed = collect(project(), runner=Failing(running("db")), connect=lambda *a: "open")
    timed_out = collect(
        project(), runner=Failing(running("db"), logs="timeout"), connect=lambda *a: "open"
    )

    assert (failed.logs, failed.complete) == ({}, True)
    assert (timed_out.logs, timed_out.complete) == ({}, False)


def test_exhausted_budget_skips_logs_and_probes() -> None:
    docker = Docker(running("api"), running("db"))

    snap = probe(docker, budget=-1)

    assert [call[1] for call in docker.calls] == ["ps", "inspect"]
    assert snap.complete is False


# --- CLI ------------------------------------------------------------------------------------------


def test_probe_requires_live() -> None:
    # Plain terminal, as in test_cli.py: otherwise Rich styles and wraps the
    # usage error when CI forces color, and the message is split by escapes.
    plain = {"TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "200", "LINES": "50"}
    result = CliRunner(env=plain).invoke(cli.app, ["validate", "--probe"])

    assert result.exit_code == 2
    assert "--probe requires --live" in result.output


def test_an_address_that_a_service_may_not_use_is_not_probed() -> None:
    shared = {"CACHE_URL": "redis://db:6379"}
    compose = parse_compose_config(
        {
            "name": "shop",
            "services": {
                "api": {"environment": shared, "networks": {"backend": None, "frontend": None}},
                "web": {"environment": shared, "networks": {"frontend": None}},
                "db": {"image": "redis:8", "networks": {"backend": None}},
            },
            "networks": {name: {"name": f"shop_{name}"} for name in ("backend", "frontend")},
        }
    )
    docker = Docker(running("api"), running("web"), running("db"))

    assert [source for source, _ in probe(docker, compose).probes] == ["api"]
