"""Live, read-only checks of a running Compose project (`validate --live`).

Opt-in and read-only: StackDoctor lists and inspects the project's containers
and opens (and immediately closes) TCP connections to the ports it publishes on
the host. It never starts, stops, changes or executes anything in a container.

Secrets: `docker inspect` output includes the container's full environment
(`Config.Env`) and the output of its health checks, which can both contain
credentials. StackDoctor never asks for them. A Go template makes Docker
return only allowlisted fields (`INSPECT_TEMPLATE`), so the raw environment
never reaches this process. Docker's error output is redacted and truncated
before it is shown, like discovery's.

Bounds: every Docker command has the per-command timeout, the whole collection
has a total budget, and the number of host checks is capped. There are no
retries; a check that does not answer within its timeout is reported as such.
"""

import json
import socket
import subprocess
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from stackdoctor.discovery import (
    DEFAULT_TIMEOUT_SECONDS,
    ComposeRunner,
    safe_stderr,
    subprocess_runner,
)
from stackdoctor.evidence import config_item, make_item_evidence
from stackdoctor.models import ComposeProject, EvidenceItem, Finding, LiveSummary, Severity

DEFAULT_BUDGET_SECONDS = 60.0
TCP_TIMEOUT_SECONDS = 3.0
PEER_WAIT_SECONDS = 1.0
MAX_HOST_CHECKS = 50
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"

# Only these fields leave Docker. Network names are listed without their
# settings (addresses, endpoint IDs). A trailing null keeps the list valid JSON.
INSPECT_TEMPLATE = (
    "{"
    '"id":{{json .Id}},'
    '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    '"oneoff":{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '"status":{{json .State.Status}},'
    '"exit_code":{{.State.ExitCode}},'
    '"oom_killed":{{.State.OOMKilled}},'
    '"restart_count":{{.RestartCount}},'
    '"health":{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}},'
    '"networks":[{{range $name, $_ := .NetworkSettings.Networks}}{{json $name}},{{end}}null],'
    '"ports":{{json .NetworkSettings.Ports}}'
    "}"
)

TcpResult = Literal["open", "closed", "refused", "timeout", "error"]
Connector = Callable[[str, int, float], TcpResult]
Clock = Callable[[], datetime]


class LiveUnavailableError(Exception):
    """Live checks could not run (for example, the Docker daemon is unreachable).

    The message is already redacted and safe to show.
    """


@dataclass(frozen=True)
class Container:
    """The allowlisted state of one service container."""

    service: str
    status: str
    exit_code: int
    oom_killed: bool
    restart_count: int
    health: str | None
    networks: tuple[str, ...]
    published: tuple[
        tuple[int, str, str, str], ...
    ]  # (container port, protocol, host ip, host port)


@dataclass
class Snapshot:
    """Everything one live collection found, with the evidence items to cite."""

    project: str
    containers: dict[str, Container] = field(default_factory=dict)
    items: dict[str, EvidenceItem] = field(default_factory=dict)
    host_checks: list[tuple[str, EvidenceItem]] = field(default_factory=list)  # (service, item)
    complete: bool = True

    def summary(self) -> LiveSummary:
        return LiveSummary(
            status="checked" if self.containers else "not_running",
            containers=len(self.containers),
            host_checks=len(self.host_checks),
            complete=self.complete,
        )

    def evidence(self) -> tuple[EvidenceItem, ...]:
        return (*self.items.values(), *(item for _, item in self.host_checks))


def tcp_connect(host: str, port: int, timeout: float) -> TcpResult:
    """Connect over TCP, wait briefly for the peer, and close. Sends nothing.

    Docker's port proxy accepts a host connection even when nothing listens
    inside the container, then closes it at once. So an accepted connection
    is followed by a short read: a peer that hangs up immediately is
    ``closed``; one that waits (most servers wait for the client) or sends a
    greeting is ``open``.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout) as connection:
            connection.settimeout(PEER_WAIT_SECONDS)
            try:
                return "open" if connection.recv(1) else "closed"
            except TimeoutError:
                return "open"
            except ConnectionResetError:
                return "closed"
    except ConnectionRefusedError:
        return "refused"
    except TimeoutError:
        return "timeout"
    except OSError:
        return "error"


def collect(
    project: ComposeProject,
    *,
    runner: ComposeRunner = subprocess_runner,
    connect: Connector = tcp_connect,
    clock: Clock = lambda: datetime.now(UTC),
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    budget: float = DEFAULT_BUDGET_SECONDS,
) -> Snapshot:
    """Inspect the running containers of ``project`` and check published ports.

    Raises:
        LiveUnavailableError: if Docker cannot be reached or answers unexpectedly.
    """
    deadline = time.monotonic() + budget
    snapshot = Snapshot(project.name)
    cwd = Path.cwd()

    listing = _docker(
        runner,
        [
            "docker",
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"label={COMPOSE_PROJECT_LABEL}={project.name}",
            "--filter",
            "label=com.docker.compose.oneoff=False",
            "--format",
            "{{.ID}}",
        ],
        cwd=cwd,
        timeout=timeout,
    )
    ids = listing.split()
    if not ids:
        return snapshot

    inspected = _docker(
        runner, ["docker", "inspect", "--format", INSPECT_TEMPLATE, *ids], cwd=cwd, timeout=timeout
    )
    now = clock()
    known = {service.name for service in project.services}
    for line in inspected.splitlines():
        if not line.strip():
            continue
        container = _parse_container(line)
        if container.service not in known or container.service in snapshot.containers:
            continue  # not in the configuration (orphan), or a scaled replica
        snapshot.containers[container.service] = container
        snapshot.items[container.service] = EvidenceItem(
            id=f"inspect:{container.service}",
            source="container_inspect",
            subject=container.service,
            description=f"docker inspect {container.service} (allowlisted state fields)",
            collected_at=now,
            data=_container_data(container),
        )

    for service, container in sorted(snapshot.containers.items()):
        if container.status != "running":
            continue
        for target, protocol, host_ip, host_port in container.published:
            if protocol != "tcp" or not host_port.isdigit():
                continue
            if len(snapshot.host_checks) >= MAX_HOST_CHECKS or time.monotonic() > deadline:
                snapshot.complete = False
                return snapshot
            address = _reachable_address(host_ip)
            started = time.monotonic()
            result = connect(address, int(host_port), TCP_TIMEOUT_SECONDS)
            elapsed_ms = round((time.monotonic() - started) * 1000)
            snapshot.host_checks.append(
                (
                    service,
                    EvidenceItem(
                        id=f"host:{service}:{host_port}",
                        source="host_probe",
                        subject=service,
                        description=f"TCP connect from the host to {address}:{host_port}",
                        collected_at=clock(),
                        data={
                            "address": address,
                            "port": int(host_port),
                            "container_port": target,
                            "result": result,
                            "elapsed_ms": elapsed_ms,
                        },
                    ),
                )
            )
    return snapshot


# --- Live rules --------------------------------------------------------------------


def container_not_running(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD201: a service's container exited with an error, is restarting, or is dead."""
    for service, container in sorted(snapshot.containers.items()):
        item = snapshot.items[service]
        if container.status == "restarting":
            problem = f"is restarting (restarted {container.restart_count} times)"
        elif container.status == "exited" and (container.exit_code != 0 or container.oom_killed):
            reason = "was killed for running out of memory" if container.oom_killed else ""
            problem = f"exited with code {container.exit_code}" + (
                f" and {reason}" if reason else ""
            )
        elif container.status == "dead":
            problem = "is dead"
        else:
            continue
        yield Finding(
            rule_id="SD201",
            severity=Severity.ERROR,
            title=f"{service} is not running",
            message=f"The container of {service} {problem}.",
            service=service,
            hint=f"Check its logs: docker compose logs {service}",
            evidence=(
                make_item_evidence(item, "status"),
                make_item_evidence(item, "exit_code"),
                make_item_evidence(item, "restart_count"),
            ),
        )


def container_unhealthy(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD202: a running container's health check reports unhealthy."""
    for service, container in sorted(snapshot.containers.items()):
        if container.status != "running" or container.health != "unhealthy":
            continue
        yield Finding(
            rule_id="SD202",
            severity=Severity.ERROR,
            title=f"{service} is unhealthy",
            message=f"{service} is running, but its health check reports it unhealthy.",
            service=service,
            hint=f"See the health check output: docker compose ps {service}, then docker inspect.",
            evidence=(make_item_evidence(snapshot.items[service], "health"),),
        )


def stale_networks(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD203: a running container is not on a network its configuration lists."""
    resources = {
        network.name: network.resource_name or network.name for network in project.networks
    }
    for service in project.services:
        container = snapshot.containers.get(service.name)
        if container is None or container.status != "running" or service.network_mode:
            continue
        missing = sorted(
            name for name in service.networks if resources.get(name, name) not in container.networks
        )
        if not missing:
            continue
        yield Finding(
            rule_id="SD203",
            severity=Severity.ERROR,
            title=f"{service.name} is not on {', '.join(missing)}",
            message=(
                f"The configuration attaches {service.name} to {', '.join(missing)}, but its "
                "running container is not on it. The container was probably created from an "
                "older version of the configuration, so names on that network do not resolve."
            ),
            service=service.name,
            hint="Recreate it: docker compose up -d " + service.name,
            evidence=(
                make_item_evidence(config_item(project), "services", service.name, "networks"),
                make_item_evidence(snapshot.items[service.name], "networks"),
            ),
        )


def host_port_unreachable(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD204: a published port does not accept connections from the host."""
    for service, item in snapshot.host_checks:
        if item.data["result"] == "open":
            continue
        address, port, result = item.data["address"], item.data["port"], item.data["result"]
        target = item.data["container_port"]
        if result == "closed":
            cause = (
                f"the connection was accepted and closed at once, which is what Docker does "
                f"when nothing listens on port {target} inside the container"
            )
        else:
            cause = f"the connection failed ({result})"
        yield Finding(
            rule_id="SD204",
            severity=Severity.WARNING,
            title=f"{address}:{port} does not answer",
            message=(
                f"{service} publishes container port {target} on the host as {port}, but "
                f"{cause}. The process may listen on another port, or only on its own "
                "localhost."
            ),
            service=service,
            hint=f"Check that {service} listens on 0.0.0.0:{target} inside the container.",
            evidence=(make_item_evidence(item, "result"),),
        )


LIVE_RULES: tuple[Callable[[ComposeProject, Snapshot], Iterable[Finding]], ...] = (
    container_not_running,
    container_unhealthy,
    stale_networks,
    host_port_unreachable,
)


def live_findings(project: ComposeProject, snapshot: Snapshot) -> list[Finding]:
    return [finding for rule in LIVE_RULES for finding in rule(project, snapshot)]


# --- Helpers -----------------------------------------------------------------------


def _docker(runner: ComposeRunner, args: Sequence[str], *, cwd: Path, timeout: float) -> str:
    try:
        result = runner(args, cwd=cwd, timeout=timeout)
    except FileNotFoundError:
        raise LiveUnavailableError("Docker CLI not found on PATH.") from None
    except subprocess.TimeoutExpired:
        raise LiveUnavailableError(
            f"{args[0]} {args[1]} did not finish within {timeout:g} seconds."
        ) from None
    if result.returncode != 0:
        detail = safe_stderr(result.stderr)
        message = f"{args[0]} {args[1]} failed with exit code {result.returncode}"
        raise LiveUnavailableError(f"{message}: {detail}" if detail else f"{message}.")
    return result.stdout


def _parse_container(line: str) -> Container:
    try:
        data: dict[str, Any] = json.loads(line)
        ports: dict[str, list[dict[str, str]] | None] = data["ports"] or {}
        published = tuple(
            (
                int(spec.partition("/")[0]),
                spec.partition("/")[2] or "tcp",
                binding["HostIp"],
                binding["HostPort"],
            )
            for spec, bindings in sorted(ports.items())
            for binding in bindings or ()
        )
        return Container(
            service=str(data["service"]),
            status=str(data["status"]),
            exit_code=int(data["exit_code"]),
            oom_killed=bool(data["oom_killed"]),
            restart_count=int(data["restart_count"]),
            health=data["health"],
            networks=tuple(sorted(name for name in data["networks"] if name)),
            published=published,
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        # Never echo the line: it is Docker output about the user's containers.
        raise LiveUnavailableError(
            "docker inspect returned output StackDoctor cannot read."
        ) from None


def _container_data(container: Container) -> dict[str, Any]:
    return {
        "status": container.status,
        "exit_code": container.exit_code,
        "oom_killed": container.oom_killed,
        "restart_count": container.restart_count,
        "health": container.health,
        "networks": list(container.networks),
        "published": [
            {
                "container_port": target,
                "protocol": protocol,
                "host_ip": host_ip,
                "host_port": host_port,
            }
            for target, protocol, host_ip, host_port in container.published
        ],
    }


def _reachable_address(host_ip: str) -> str:
    # A port bound to all interfaces is reached through the loopback address.
    if host_ip in ("", "0.0.0.0"):
        return "127.0.0.1"
    if host_ip == "::":
        return "::1"
    return host_ip
