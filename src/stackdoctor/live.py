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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from stackdoctor.dependencies import HostReference, find_host_references, link_names
from stackdoctor.discovery import (
    DEFAULT_TIMEOUT_SECONDS,
    ComposeRunner,
    RunResult,
    safe_stderr,
    subprocess_runner,
)
from stackdoctor.evidence import config_item, make_item_evidence
from stackdoctor.models import (
    ComposeProject,
    EvidenceItem,
    Finding,
    LiveSummary,
    Notice,
    Service,
    Severity,
)
from stackdoctor.pglog import LOG_TAIL_LINES, parse_events
from stackdoctor.postgres import (
    POSTGRES_DEFAULT_PORT,
    Server,
    configured_logins,
    is_postgres,
)
from stackdoctor.probes import (
    MAX_PROBE_CONTAINERS,
    PROBE_TIMEOUT_SECONDS,
    Target,
    can_join,
    can_probe,
    dns_tcp_command,
    is_image_name,
    is_plain_name,
    parse_dns_tcp,
    pg_isready_command,
    pg_result,
    probe_name,
    run_probe,
)
from stackdoctor.references import assess_references

DEFAULT_BUDGET_SECONDS = 60.0
TCP_TIMEOUT_SECONDS = 3.0
PEER_WAIT_SECONDS = 1.0
MAX_HOST_CHECKS = 50
MAX_REASON_CHARS = 200
NOT_IN_TIME = "it did not finish in time"
# Usually UDP: TFTP, NTP, SNMP, syslog, Jaeger agents, StatsD and GELF.
UDP_PORTS = frozenset({69, 123, 161, 162, 514, 6831, 6832, 8125, 12201})
# Older log lines are about a problem that may already be fixed.
RECENT_LOG_MINUTES = 15
# How long a container without a health check counts as starting.
STARTUP_SECONDS = 30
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
    '"started_at":{{json .State.StartedAt}},'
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

    id: str
    service: str
    status: str
    exit_code: int
    oom_killed: bool
    restart_count: int
    health: str | None
    starting: bool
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
    logs: dict[str, EvidenceItem] = field(default_factory=dict)  # PostgreSQL services
    probes: list[tuple[str, EvidenceItem]] = field(default_factory=list)  # (source, item)
    pg_checks: list[tuple[str, str, EvidenceItem]] = field(default_factory=list)  # (source, target)
    probe_errors: int = 0
    # Why something was not checked, per service.
    replicas: dict[str, int] = field(default_factory=dict)
    unread_logs: dict[str, str] = field(default_factory=dict)
    failed_probes: dict[str, str] = field(default_factory=dict)
    complete: bool = True

    def probe_failed(self, source: str, reason: str) -> None:
        self.probe_errors += 1
        self.failed_probes.setdefault(source, reason)

    def summary(self) -> LiveSummary:
        return LiveSummary(
            status="checked" if self.containers else "not_running",
            containers=len(self.containers),
            host_checks=len(self.host_checks),
            logs=len(self.logs),
            probes=len(self.probes) + len(self.pg_checks),
            probe_errors=self.probe_errors,
            complete=self.complete,
        )

    def evidence(self) -> tuple[EvidenceItem, ...]:
        return (
            *self.items.values(),
            *(item for _, item in self.host_checks),
            *self.logs.values(),
            *(item for _, item in self.probes),
            *(item for _, _, item in self.pg_checks),
        )


def tcp_connect(host: str, port: int, timeout: float) -> TcpResult:
    """Connect over TCP, wait briefly for the peer, and close. Sends nothing.

    Docker's port proxy accepts a host connection even when nothing listens
    inside the container, then closes it at once. So an accepted connection
    is followed by a short read: a peer that hangs up immediately is
    ``closed``; one that waits (most servers wait for the client) or sends a
    greeting is ``open``.

    A peer that accepts and resets at once is ``closed`` too, wherever the
    reset surfaces. Usually ``recv`` reports it, but on Linux it can arrive
    before ``connect`` has finished: with a timeout, CPython connects
    without blocking and then reads the result with ``getsockopt(SO_ERROR)``,
    which is then ECONNRESET, so `create_connection` itself raises
    `ConnectionResetError`. (A reset in answer to the connection request is
    ECONNREFUSED, ``refused``.)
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
    probe: bool = False,
) -> Snapshot:
    """Inspect the running containers of ``project`` and check published ports.

    Also reads the newest log lines of PostgreSQL containers for known errors.
    With ``probe``, runs short-lived probe containers on the project's networks
    (`stackdoctor.probes`). All steps share one time budget.

    Raises:
        LiveUnavailableError: if Docker cannot be reached or answers unexpectedly.
    """
    deadline = time.monotonic() + budget
    snapshot = _inspect(project, runner=runner, clock=clock, timeout=timeout, deadline=deadline)
    if not snapshot.containers:
        return snapshot
    _check_host_ports(snapshot, connect=connect, clock=clock, deadline=deadline)
    _read_postgres_logs(
        project, snapshot, runner=runner, clock=clock, timeout=timeout, deadline=deadline
    )
    if probe:
        _run_probes(project, snapshot, runner=runner, clock=clock, deadline=deadline)
    return snapshot


def check_docker(
    project: ComposeProject,
    *,
    runner: ComposeRunner = subprocess_runner,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Check, read-only, that Docker answers for ``project`` (`docker ps`, `docker inspect`).

    A cheap pre-flight for callers that run live checks later, such as
    `stackdoctor diagnose --live`.

    Raises:
        LiveUnavailableError: if Docker cannot be reached or answers unexpectedly.
    """
    deadline = time.monotonic() + DEFAULT_BUDGET_SECONDS
    _inspect(
        project,
        runner=runner,
        clock=lambda: datetime.now(UTC),
        timeout=timeout,
        deadline=deadline,
    )


def _inspect(
    project: ComposeProject,
    *,
    runner: ComposeRunner,
    clock: Clock,
    timeout: float,
    deadline: float,
) -> Snapshot:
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
        timeout=_time_left(deadline, timeout),
    )
    ids = listing.split()
    if not ids:
        return snapshot

    inspected = _docker(
        runner,
        ["docker", "inspect", "--format", INSPECT_TEMPLATE, *ids],
        cwd=cwd,
        timeout=_time_left(deadline, timeout),
    )
    now = clock()
    known = {service.name for service in project.services}
    for line in inspected.splitlines():
        if not line.strip():
            continue
        container = _parse_container(line, now)
        if container.service not in known:
            continue  # not in the configuration (an orphan)
        snapshot.replicas[container.service] = snapshot.replicas.get(container.service, 0) + 1
        if container.service in snapshot.containers:
            continue  # one more copy of a scaled service
        snapshot.containers[container.service] = container
        snapshot.items[container.service] = EvidenceItem(
            id=f"inspect:{container.service}",
            source="container_inspect",
            subject=container.service,
            description=f"docker inspect {container.service} (allowlisted state fields)",
            collected_at=now,
            data=_container_data(container),
        )
    return snapshot


def _check_host_ports(
    snapshot: Snapshot, *, connect: Connector, clock: Clock, deadline: float
) -> None:
    for service, container in sorted(snapshot.containers.items()):
        if container.status != "running":
            continue
        checked: set[str] = set()
        # Docker lists a port once for IPv4 and once for IPv6. One check is enough.
        for target, protocol, host_ip, host_port in sorted(
            container.published, key=lambda port: ":" in port[2]
        ):
            if protocol != "tcp" or not host_port.isdigit() or host_port in checked:
                continue
            checked.add(host_port)
            if len(snapshot.host_checks) >= MAX_HOST_CHECKS or time.monotonic() > deadline:
                snapshot.complete = False
                return
            address = _reachable_address(host_ip)
            started = time.monotonic()
            result = connect(address, int(host_port), _time_left(deadline, TCP_TIMEOUT_SECONDS))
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


def _read_postgres_logs(
    project: ComposeProject,
    snapshot: Snapshot,
    *,
    runner: ComposeRunner,
    clock: Clock,
    timeout: float,
    deadline: float,
) -> None:
    """Count known FATAL events in the newest log lines of PostgreSQL containers."""
    for service in project.services:
        container = snapshot.containers.get(service.name)
        if container is None or not is_postgres(service):
            continue
        if time.monotonic() > deadline:
            snapshot.complete = False
            return
        args = ["docker", "logs", "--timestamps", "--tail", str(LOG_TAIL_LINES), container.id]
        try:
            result = runner(args, cwd=Path.cwd(), timeout=_time_left(deadline, timeout))
        except subprocess.TimeoutExpired:
            snapshot.complete = False
            snapshot.unread_logs[service.name] = NOT_IN_TIME
            continue
        if result.returncode != 0:
            snapshot.unread_logs[service.name] = _failure(result)
            continue
        # The server logs to stderr; the raw lines are not kept.
        # `splitlines` would also split at characters that a client can send.
        lines = [line for line in (result.stdout + "\n" + result.stderr).split("\n") if line]
        logins = configured_logins(project, service.name)
        server = Server(service)
        known = {*logins.users, *logins.databases, server.user or "", server.database or ""}
        events = parse_events(lines, known=known, hide_others=logins.has_hidden_user)
        now = clock()
        snapshot.logs[service.name] = EvidenceItem(
            id=f"log:{service.name}",
            source="container_log",
            subject=service.name,
            description=(
                f"docker logs --tail {LOG_TAIL_LINES} {service.name} "
                "(known PostgreSQL errors only; no raw lines)"
            ),
            collected_at=now,
            data={
                "lines_read": min(len(lines), LOG_TAIL_LINES),
                "events": [
                    {
                        "kind": event.kind,
                        "name": event.name,
                        "count": event.count,
                        "last_seen": event.last_seen,
                        "recent": _is_recent(event.last_seen, now),
                        "configured": event.name
                        in (logins.databases if event.kind == "database_missing" else logins.users),
                    }
                    for event in events
                ],
            },
        )


def _is_recent(last_seen: str | None, now: datetime) -> bool:
    """Also true if the time is unknown."""
    try:
        seen = datetime.strptime((last_seen or "")[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return True
    if not (last_seen or "").endswith(" UTC"):
        return True
    return now - seen <= timedelta(minutes=RECENT_LOG_MINUTES)


def dns_answers(snapshot: Snapshot) -> frozenset[tuple[str, str]]:
    """The (service, host) pairs whose lookup a probe could complete."""
    return frozenset(
        (source, str(check["host"]))
        for source, item in snapshot.probes
        for check in _checks(item)
        if check["dns"] in ("ok", "fail")
    )


def _run_probes(
    project: ComposeProject,
    snapshot: Snapshot,
    *,
    runner: ComposeRunner,
    clock: Clock,
    deadline: float,
) -> None:
    """Probe each service's references from its own networks."""
    services = {service.name: service for service in project.services}
    resources = {
        network.name: network.resource_name or network.name for network in project.networks
    }
    by_source: dict[str, list[HostReference]] = {}
    # Hosts that match a service, plus those that match nothing but can be judged
    # from here. The others would look like failures: a probe does not have the
    # service's extra_hosts, for example.
    judged = {
        item.reference
        for item in assess_references(project)
        if item.reference.category == "unknown"
        and (item.outcome == "problem" or (item.reason == "external_network" and item.clear))
    }
    for ref in find_host_references(project.services):
        # A probe does not have the names the service maps itself.
        host = _probed_host(services[ref.source], ref)
        if (ref.category == "service" or ref in judged) and not ref.mapped and can_probe(host):
            by_source.setdefault(ref.source, []).append(ref)

    def budget_left() -> bool:
        if (
            time.monotonic() > deadline
            or len(snapshot.probes) + len(snapshot.pg_checks) >= MAX_PROBE_CONTAINERS
        ):
            snapshot.complete = False
            return False
        return True

    for source, refs in sorted(by_source.items()):
        service = services[source]
        if service.network_mode or not service.networks:
            continue  # host/none/shared namespaces are not modeled
        networks = [resources.get(name, name) for name in service.networks]
        if not all(can_join(network) for network in networks):
            snapshot.probe_failed(source, "a probe cannot join its network")
            continue
        targets: list[Target] = []
        for ref in refs:
            # A service that is not running cannot answer; that is SD201's job.
            if ref.category == "service" and not _running(snapshot, ref.target):
                continue
            port = None if _is_udp(ref, services.get(ref.target or "")) else ref.port
            target = Target(_probed_host(service, ref), port)
            if target not in targets:
                targets.append(target)
        if targets and budget_left():
            name = probe_name()
            outcome = run_probe(
                runner,
                dns_tcp_command(name, networks, targets),
                name,
                timeout=_time_left(deadline, PROBE_TIMEOUT_SECONDS),
            )
            if outcome is None or outcome.returncode != 0:
                snapshot.probe_failed(source, _failure(outcome))
            else:
                snapshot.probes.append(
                    (
                        source,
                        EvidenceItem(
                            id=f"probe:{source}",
                            source="network_probe",
                            subject=source,
                            description=(
                                f"DNS and TCP checks from a probe container on {source}'s "
                                f"networks ({', '.join(networks)})"
                            ),
                            collected_at=clock(),
                            data=_probe_data(networks, parse_dns_tcp(outcome.stdout, targets)),
                        ),
                    )
                )

        checked: set[tuple[str, int]] = set()
        for ref in refs:
            target_service = services.get(ref.target or "")
            if target_service is None or not is_postgres(target_service):
                continue
            port = ref.port or POSTGRES_DEFAULT_PORT
            if (
                not _running(snapshot, target_service.name)
                or (target_service.name, port) in checked
            ):
                continue
            checked.add((target_service.name, port))
            if not target_service.image or not budget_left():
                continue
            if not is_image_name(target_service.image):
                snapshot.probe_failed(source, f"the image name of {target_service.name} is unusual")
                continue
            host = _probed_host(service, ref)
            name = probe_name()
            server = Server(target_service)
            command = pg_isready_command(
                name,
                networks,
                target_service.image,
                host,
                port,
                user=server.user,
                database=server.database,
            )
            outcome = run_probe(
                runner, command, name, timeout=_time_left(deadline, PROBE_TIMEOUT_SECONDS)
            )
            result = "timeout" if outcome is None else pg_result(outcome.returncode)
            if result == "unknown":
                # Docker could not run it (for example, no image).
                snapshot.probe_failed(source, _failure(outcome))
                continue
            snapshot.pg_checks.append(
                (
                    source,
                    target_service.name,
                    EvidenceItem(
                        id=f"pg:{source}:{target_service.name}:{port}",
                        source="network_probe",
                        subject=source,
                        description=(
                            f"pg_isready -h {host} -p {port} from a probe container on "
                            f"{source}'s networks (no credentials sent)"
                        ),
                        collected_at=clock(),
                        data={"host": host, "port": port, "result": result},
                    ),
                )
            )


def _time_left(deadline: float, limit: float) -> float:
    """At most ``limit`` seconds, and no more than the budget has left."""
    return max(0.1, min(limit, deadline - time.monotonic()))


def _failure(result: RunResult | None) -> str:
    """Why a command failed: the first line of its error, redacted."""
    if result is None:
        return NOT_IN_TIME
    lines = [line.strip() for line in safe_stderr(result.stderr).splitlines() if line.strip()]
    if not lines:
        return f"exit code {result.returncode}"
    return lines[0].removeprefix("docker: ")[:MAX_REASON_CHARS]


def _probed_host(source: Service, ref: HostReference) -> str:
    """A `links` alias only exists in the container that has the link."""
    return link_names(source).get(ref.host, ref.host)


def _is_udp(ref: HostReference, target: Service | None) -> bool:
    """Whether a TCP check of the port would say nothing."""
    scheme = (ref.scheme or "").partition("+")[0]
    if scheme in ("udp", "tcp") or ref.port is None:
        return scheme == "udp"
    protocols = set()
    if target is not None:
        protocols = {port.protocol for port in target.ports if port.target == ref.port}
        for exposed in target.expose:
            ports, _, protocol = exposed.partition("/")
            if ports == str(ref.port):
                protocols.add(protocol or "tcp")
    return "tcp" not in protocols if protocols else ref.port in UDP_PORTS


def _probe_data(networks: list[str], checks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"networks": networks, "checks": checks}


def _starting(snapshot: Snapshot, service: str | None) -> bool:
    container = snapshot.containers.get(service or "")
    return container is not None and container.starting


STILL_STARTING = "{} is still starting, so this may be temporary. Run the check again in a moment."


def _running(snapshot: Snapshot, service: str | None) -> bool:
    container = snapshot.containers.get(service or "")
    return container is not None and container.status == "running"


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


def needed_service_not_running(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD201 as a warning: a running service connects to one that is not running."""
    needed: dict[str, list[HostReference]] = {}
    for ref in find_host_references(project.services):
        if (
            ref.target
            and ref.target != ref.source
            and not ref.mapped
            and _running(snapshot, ref.source)
        ):
            needed.setdefault(ref.target, []).append(ref)
    for service, state in sorted(_not_running(project, snapshot).items()):
        refs = needed.get(service)
        if not refs:
            continue
        variables = ", ".join(
            sorted({ref.variable for ref in refs if ref.source == refs[0].source})
        )
        ref = refs[0]
        # Without a container there is only the one that needs it to cite.
        item = snapshot.items.get(service, snapshot.items[ref.source])
        yield Finding(
            rule_id="SD201",
            severity=Severity.WARNING,
            title=f"{service} is not running",
            message=(
                f"{service} {_STATES.get(state, state)}, but {ref.source} connects to it "
                f"({variables})."
            ),
            service=service,
            hint=f"Start it: docker compose up -d {service}",
            evidence=(
                make_item_evidence(
                    config_item(project), "services", ref.source, "environment", ref.variable
                ),
                make_item_evidence(item, "status"),
            ),
        )


_STATES = {
    "no container": "has no container",
    "created": "was created but never started",
    "paused": "is paused",
}


def _not_running(project: ComposeProject, snapshot: Snapshot) -> dict[str, str]:
    """Services that are not running without an error, and why.

    A finished job that another service waits for is as it should be.
    """
    jobs = {
        dependency.service
        for service in project.services
        for dependency in service.depends_on
        if dependency.condition == "service_completed_successfully"
    }
    states = {}
    for service in project.services:
        container = snapshot.containers.get(service.name)
        if container is None:
            states[service.name] = "no container"
        elif container.status in ("created", "paused"):
            states[service.name] = container.status
        elif (
            container.status == "exited"
            and not (container.exit_code or container.oom_killed)
            and service.name not in jobs
        ):
            states[service.name] = "exited with code 0"
    return states


def live_notices(project: ComposeProject, snapshot: Snapshot) -> Iterable[Notice]:
    """What the live checks did not look at."""
    if not snapshot.containers:
        return
    states = _not_running(project, snapshot)
    if states:
        listed = ", ".join(f"{name} ({state})" for name, state in sorted(states.items()))
        yield Notice(
            kind="services_not_running",
            message=f"Not running: {listed}.",
            names=tuple(sorted(states)),
        )
    copies = {name: count for name, count in sorted(snapshot.replicas.items()) if count > 1}
    if copies:
        listed = ", ".join(f"{name} ({count})" for name, count in copies.items())
        yield Notice(
            kind="replicas",
            message=f"Only one container of each service was checked. There are more of: {listed}.",
            names=tuple(copies),
        )
    for name, reason in sorted(snapshot.unread_logs.items()):
        yield Notice(
            kind="log_unreadable",
            message=f"The log of {name} could not be read: {reason.rstrip('.')}.",
            names=(name,),
        )
    by_reason: dict[str, list[str]] = {}
    for name, reason in sorted(snapshot.failed_probes.items()):
        by_reason.setdefault(reason, []).append(name)
    for reason, names in by_reason.items():
        yield Notice(
            kind="probe_failed",
            message=f"Probes could not run for {', '.join(names)}: {reason.rstrip('.')}.",
            names=tuple(names),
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
            # Plain `docker inspect` would print the environment, with all secrets.
            hint=(
                "See the health check output: docker inspect --format '{{json .State.Health}}' "
                f"$(docker compose ps -q {service})"
            ),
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
                f"{cause}. "
                + (
                    STILL_STARTING.format(service)
                    if _starting(snapshot, service)
                    else "The process may listen on another port, or only on its own localhost."
                )
            ),
            service=service,
            hint=f"Check that {service} listens on 0.0.0.0:{target} inside the container.",
            evidence=(make_item_evidence(item, "result"),),
        )


def name_does_not_resolve(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD205: a host a service connects to does not resolve on that service's networks."""
    for source, item in snapshot.probes:
        for index, check in enumerate(_checks(item)):
            if check["dns"] != "fail":
                continue
            networks = ", ".join(str(n) for n in _list(item.data["networks"]))
            yield Finding(
                rule_id="SD205",
                severity=Severity.ERROR,
                title=f'"{check["host"]}" does not resolve for {source}',
                message=(
                    f"A probe on {source}'s networks ({networks}) could not resolve "
                    f'"{check["host"]}", so {source} cannot reach it by that name.'
                ),
                service=source,
                hint="Check the name, and that both services share a network.",
                evidence=(make_item_evidence(item, "checks", index, "dns"),),
            )


def port_unreachable(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD206: a host resolves, but nothing accepts connections on the port used."""
    services = {service.name: service for service in project.services}
    targets = {
        (ref.source, _probed_host(services[ref.source], ref)): ref.target
        for ref in find_host_references(project.services)
    }
    for source, item in snapshot.probes:
        for index, check in enumerate(_checks(item)):
            if check["dns"] != "ok" or check["tcp"] != "fail":
                continue
            target = targets.get((source, check["host"]))
            starting = _starting(snapshot, target)
            yield Finding(
                rule_id="SD206",
                severity=Severity.WARNING if starting else Severity.ERROR,
                title=f"{check['host']}:{check['port']} refuses connections from {source}",
                message=(
                    f"{check['host']} resolves on {source}'s networks, but a TCP connection "
                    f"to port {check['port']} failed. "
                    + (
                        STILL_STARTING.format(target)
                        if starting
                        else "Nothing listens on that port, or the service only listens on its "
                        "own localhost."
                    )
                ),
                service=source,
                hint="Use the port the service listens on inside the container.",
                evidence=(
                    make_item_evidence(item, "checks", index, "dns"),
                    make_item_evidence(item, "checks", index, "tcp"),
                ),
            )


def postgres_not_accepting(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD207: PostgreSQL does not accept connections (pg_isready from the client's networks)."""
    for source, target, item in snapshot.pg_checks:
        result = item.data["result"]
        if result == "accepting":
            continue
        rejecting = result == "rejecting"
        starting = _starting(snapshot, target)
        yield Finding(
            rule_id="SD207",
            severity=Severity.WARNING if rejecting or starting else Severity.ERROR,
            title=f"{target} does not accept connections from {source}",
            message=(
                f"pg_isready from {source}'s networks reports {result} for "
                f"{item.data['host']}:{item.data['port']}"
                + (
                    " (the server is up but refuses connections, for example while it starts)."
                    if rejecting
                    else "."
                )
                + (f" {STILL_STARTING.format(target)}" if starting else "")
            ),
            service=source,
            hint=f"Check the logs of {target}: docker compose logs {target}",
            evidence=(make_item_evidence(item, "result"),),
        )


_LOG_RULES = {
    "auth_failed": (
        "SD208",
        'password authentication failed for user "{name}"',
        "A client's password does not match the user's. If the configured passwords "
        "match, the data volume was probably initialized with an older POSTGRES_PASSWORD, "
        "which only applies to an empty data directory. To keep the data, change the password "
        "in the database (ALTER ROLE ... PASSWORD). Removing the volume deletes the data.",
    ),
    "database_missing": (
        "SD209",
        'database "{name}" does not exist',
        "Create the database (an init script, or POSTGRES_DB on an empty data directory), "
        "or connect to an existing one.",
    ),
    "role_missing": (
        "SD210",
        'role "{name}" does not exist',
        "Create the role, or connect as an existing user. POSTGRES_USER only applies to an "
        "empty data directory.",
    ),
}


def postgres_log_errors(project: ComposeProject, snapshot: Snapshot) -> Iterable[Finding]:
    """SD208-SD210: connection errors PostgreSQL itself logged.

    Errors if they are recent and about a name that a service is configured to
    use. Others are warnings: health checks and other programs cause them too.
    """
    services = {service.name: service for service in project.services}
    for service, item in sorted(snapshot.logs.items()):
        for index, event in enumerate(_dicts(item.data["events"])):
            rule_id, text, hint = _LOG_RULES[str(event["kind"])]
            error = text.format(name=event["name"])
            seen = f", last at {event['last_seen']}" if event["last_seen"] else ""
            hints = [hint]
            if not event["configured"]:
                hints.insert(0, _unused_name_hint(services[service], rule_id))
            if not event["recent"]:
                hints.insert(
                    0, f"This is over {RECENT_LOG_MINUTES} minutes old, and may already be fixed."
                )
            yield Finding(
                rule_id=rule_id,
                severity=Severity.ERROR if len(hints) == 1 else Severity.WARNING,
                title=f"{service}: {error}",
                message=(
                    f'{service} logged "FATAL: {error}" {event["count"]} time(s) in its '
                    f"newest {LOG_TAIL_LINES} log lines{seen}."
                ),
                service=service,
                hint=" ".join(hints),
                evidence=(
                    make_item_evidence(item, "events", index, "name"),
                    make_item_evidence(item, "events", index, "count"),
                ),
            )


def _unused_name_hint(service: Service, rule_id: str) -> str:
    if rule_id == "SD208":
        return "No service here is configured to use this name. Another program probably did."
    server = Server(service)
    user, database = (
        name if name and is_plain_name(name) else placeholder
        for name, placeholder in ((server.user, "USER"), (server.database, "DATABASE"))
    )
    return (
        "No service here is configured to use this name. A health check that runs pg_isready "
        f"without a user or database often causes this: use pg_isready -U {user} -d {database}. "
        "Otherwise:"
    )


LIVE_RULES: tuple[Callable[[ComposeProject, Snapshot], Iterable[Finding]], ...] = (
    container_not_running,
    needed_service_not_running,
    container_unhealthy,
    stale_networks,
    host_port_unreachable,
    name_does_not_resolve,
    port_unreachable,
    postgres_not_accepting,
    postgres_log_errors,
)


def _checks(item: EvidenceItem) -> list[dict[str, Any]]:
    return _dicts(item.data["checks"])


def _dicts(value: Any) -> list[dict[str, Any]]:
    # Evidence data is typed as JSON; the collectors above only write dicts here.
    return [entry for entry in _list(value) if isinstance(entry, dict)]


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def live_findings(project: ComposeProject, snapshot: Snapshot) -> list[Finding]:
    return [finding for rule in LIVE_RULES for finding in rule(project, snapshot)]


# --- Helpers -----------------------------------------------------------------------


def _docker(runner: ComposeRunner, args: Sequence[str], *, cwd: Path, timeout: float) -> str:
    try:
        result = runner(args, cwd=cwd, timeout=timeout)
    except FileNotFoundError:
        raise LiveUnavailableError("Docker CLI not found on PATH.") from None
    except OSError:
        raise LiveUnavailableError("The Docker CLI could not be started.") from None
    except subprocess.TimeoutExpired:
        raise LiveUnavailableError(
            f"{args[0]} {args[1]} did not finish within {timeout:g} seconds."
        ) from None
    if result.returncode != 0:
        detail = safe_stderr(result.stderr)
        message = f"{args[0]} {args[1]} failed with exit code {result.returncode}"
        raise LiveUnavailableError(f"{message}: {detail}" if detail else f"{message}.")
    return result.stdout


def _parse_container(line: str, now: datetime) -> Container:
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
            id=str(data["id"]),
            service=str(data["service"]),
            status=str(data["status"]),
            exit_code=int(data["exit_code"]),
            oom_killed=bool(data["oom_killed"]),
            restart_count=int(data["restart_count"]),
            health=data["health"],
            starting=data["status"] == "running"
            and (
                data["health"] == "starting"
                or (data["health"] is None and _is_new(data.get("started_at"), now))
            ),
            networks=tuple(sorted(name for name in data["networks"] if name)),
            published=published,
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        # Never echo the line: it is Docker output about the user's containers.
        raise LiveUnavailableError(
            "docker inspect returned output StackDoctor cannot read."
        ) from None


def _is_new(started_at: object, now: datetime) -> bool:
    try:
        # Docker gives nanoseconds, which Python cannot read.
        started = datetime.strptime(str(started_at)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return False
    return now - started < timedelta(seconds=STARTUP_SECONDS)


def _container_data(container: Container) -> dict[str, Any]:
    return {
        "status": container.status,
        "exit_code": container.exit_code,
        "oom_killed": container.oom_killed,
        "restart_count": container.restart_count,
        "health": container.health,
        "starting": container.starting,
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
