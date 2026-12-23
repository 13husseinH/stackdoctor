"""Findings that were wrong on working projects: remote Docker, slow DNS, a stop, custom DNS."""

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from stackdoctor.discovery import RunResult, parse_compose_config
from stackdoctor.models import ComposeProject, ValidationReport
from stackdoctor.probes import DNS_TCP_SCRIPT, Target, parse_dns_tcp
from stackdoctor.validation import result_line, validate_project
from test_live import container, published
from test_live_gaps import Docker, check, notes

API = {"environment": {"CACHE_URL": "redis://cachee:6379"}}


def compose(**services: dict[str, Any]) -> ComposeProject:
    services = {
        name: {"image": "example/app", "networks": {"default": None}, **spec}
        for name, spec in services.items()
    }
    return parse_compose_config(
        {"name": "shop", "services": services, "networks": {"default": {"name": "shop_default"}}}
    )


def running(service: str, **state: Any) -> dict[str, Any]:
    return container(service, networks=["shop_default", None], **state)


def rules(report: ValidationReport) -> list[tuple[str, str, str | None]]:
    return [(f.rule_id, f.severity.value, f.service) for f in report.findings]


# --- Docker on another machine -------------------------------------------------------------


def check_ports(context: object) -> tuple[ValidationReport, Docker]:
    docker = Docker(running("web", ports=published(80, "8080")), context=context)
    return check(compose(web={}), docker), docker


@pytest.mark.parametrize(
    "endpoint",
    ["ssh://build@remote.example", "tcp://docker:2375", "tcp://10.0.0.5:2376", "tcp://[fd00::5]:1"],
)
def test_ports_of_a_remote_docker_are_not_checked_here(endpoint: str) -> None:
    report, _ = check_ports(RunResult(0, endpoint + "\n", ""))

    assert report.live is not None and report.live.host_checks == 0
    assert notes(report, "remote_docker") == [
        "Published ports were not checked, because Docker runs on another machine."
    ]
    assert result_line(report) == "No problems found in what could be checked."
    assert endpoint not in report.model_dump_json()  # it can name a user and a server


@pytest.mark.parametrize(
    "answer",
    [
        RunResult(0, "unix:///var/run/docker.sock\n", ""),
        RunResult(0, "npipe:////./pipe/docker_engine\n", ""),
        RunResult(0, "tcp://localhost:2375\n", ""),
        RunResult(0, "tcp://127.0.0.1:2375\n", ""),
        RunResult(0, "tcp://[::1]:2375\n", ""),
        RunResult(0, "\n", ""),
        RunResult(0, "tcp://[broken\n", ""),
        RunResult(1, "", "unknown command"),
        subprocess.TimeoutExpired("docker", 1),
    ],
)
def test_ports_of_a_local_or_unknown_docker_are_checked(answer: object) -> None:
    report, _ = check_ports(answer)

    assert report.live is not None and report.live.host_checks == 1
    assert notes(report, "remote_docker") == []


def test_docker_is_only_asked_where_it_runs_if_a_port_is_published() -> None:
    docker = Docker(running("web"), context=RunResult(0, "ssh://remote\n", ""))
    report = check(compose(web={}), docker)

    assert not [args for args, _ in docker.calls if args[1] == "context"]
    assert notes(report, "remote_docker") == []


# --- A lookup that takes too long ----------------------------------------------------------


def test_a_slow_lookup_is_not_a_missing_name() -> None:
    docker = Docker(running("api"), run=RunResult(0, "dns cachee timeout\n", ""))
    report = check(compose(api=API), docker, probe=True)

    assert "SD205" not in {finding.rule_id for finding in report.findings}
    [note] = notes(report, "probe_failed")
    assert 'looking up "cachee" took too long' in note


def test_other_names_of_the_same_probe_keep_their_result() -> None:
    api = {"environment": {"CACHE_URL": "redis://cachee:6379", "MAIL_URL": "smtp://maill:25"}}
    answer = RunResult(0, "dns cachee timeout\ndns maill fail\n", "")
    report = check(compose(api=api), Docker(running("api"), run=answer), probe=True)

    assert [f.title for f in report.findings if f.rule_id == "SD205"] == [
        '"maill" does not resolve for api'
    ]


def run_script(tmp_path: Path, nslookup: str, *arguments: str) -> str:
    """Run the probe's script with a fake `nslookup` and `timeout`."""
    for name, body in (("nslookup", nslookup), ("timeout", 'shift; "$@"'), ("nc", "exit 0")):
        program = tmp_path / name
        program.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        program.chmod(0o755)
    command: Sequence[str] = ["/bin/sh", "-c", DNS_TCP_SCRIPT, "sh", *arguments]
    environment = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    return subprocess.run(
        command, capture_output=True, text=True, check=True, timeout=30, env=environment
    ).stdout


@pytest.mark.skipif(not Path("/bin/sh").exists(), reason="needs a shell")
@pytest.mark.parametrize(
    ("nslookup", "expected"),
    [
        ("exit 0", "dns db ok\ntcp db 5432 open\n"),
        ("exit 1", "dns db fail\n"),
        ("exit 143", "dns db timeout\n"),  # what busybox's `timeout` leaves behind
        ("exit 124", "dns db timeout\n"),  # what GNU's does
        ('echo ";; connection timed out; no servers"; exit 1', "dns db timeout\n"),
        ('echo "** server can\'t find $1: NXDOMAIN"; exit 1', "dns db fail\n"),
        ('[ "$1" = db ]', "dns db ok\ntcp db 5432 open\n"),
        ('[ "$1" = db. ] && exit 143; exit 1', "dns db timeout\n"),
        ('[ "$1" = db. ] && exit 143; exit 0', "dns db ok\ntcp db 5432 open\n"),
    ],
)
def test_the_script_tells_a_timeout_from_a_missing_name(
    tmp_path: Path, nslookup: str, expected: str
) -> None:
    assert run_script(tmp_path, nslookup, "db", "5432") == expected


def test_a_timeout_line_is_read() -> None:
    [result] = parse_dns_tcp("dns db timeout\n", [Target("db", 5432)])
    assert (result["dns"], result["tcp"]) == ("timeout", None)


# --- `docker compose stop` -----------------------------------------------------------------


@pytest.mark.parametrize("code", [137, 143])
def test_a_stopped_container_is_a_warning(code: int) -> None:
    report = check(compose(web={}), Docker(running("web", status="exited", exit_code=code)))

    assert rules(report) == [("SD201", "warning", "web")]
    assert f"was stopped (exit code {code})" in report.findings[0].message
    assert "docker compose stop" in report.findings[0].message


@pytest.mark.parametrize(
    "state",
    [
        {"exit_code": 1},
        {"exit_code": 139},
        {"exit_code": 137, "oom_killed": True},
        {"exit_code": 143, "status": "restarting"},
        {"exit_code": 137, "start_error": "port is already allocated"},
    ],
)
def test_a_crash_stays_an_error(state: dict[str, Any]) -> None:
    report = check(compose(web={}), Docker(running("web", **{"status": "exited", **state})))

    assert rules(report) == [("SD201", "error", "web")]


# --- A DNS server of the project's own -----------------------------------------------------


@pytest.mark.parametrize("dns", [{"dns": ["192.168.1.1"]}, {"dns_search": ["home.lan"]}])
def test_a_name_may_come_from_the_services_own_dns(dns: dict[str, Any]) -> None:
    project = compose(api={"environment": {"NAS_URL": "http://nas:8080"}, **dns})
    report = validate_project(project)

    assert report.findings == ()
    [item] = report.unchecked
    assert (item.host, item.reason) == ("nas", "custom_dns")
    assert "192.168.1.1" not in report.model_dump_json()


def test_a_sidecar_uses_the_dns_of_the_network_it_shares() -> None:
    project = compose(
        vpn={"dns": ["10.0.0.1"]},
        api={
            "environment": {"NAS_URL": "http://nas:8080"},
            "networks": None,
            "network_mode": "service:vpn",
        },
    )
    assert [item.reason for item in validate_project(project).unchecked] == ["custom_dns"]


@pytest.mark.parametrize("dns", [{}, {"dns": []}, {"dns": None, "dns_search": []}])
def test_without_its_own_dns_an_unknown_name_stays_an_error(dns: dict[str, Any]) -> None:
    project = compose(api={"environment": {"NAS_URL": "http://nas:8080"}, **dns})

    assert rules(validate_project(project)) == [("SD101", "error", "api")]


def test_a_known_service_is_still_checked() -> None:
    project = compose(
        api={"environment": {"DB_URL": "postgres://db:5433/app"}, "dns": ["10.0.0.1"]},
        db={"image": "mysql", "ports": [{"target": 3306, "published": "5433"}]},
    )
    assert [finding.rule_id for finding in validate_project(project).findings] == ["SD103"]
