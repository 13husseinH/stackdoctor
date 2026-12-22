"""Decide what can be said about hosts that match no service, and localhost.

A host name in a setting is not always a mistake when no service answers to
it: it may be known to the container alone, live outside the project, or not
be a connection at all. `assess_references` gives each such reference one
verdict, and every other part of StackDoctor uses it: SD101 and SD104 report
the problems, and the live probes check only what can be judged.

The order of the checks matters: the first one that applies wins.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from stackdoctor.dependencies import HostReference, find_host_references
from stackdoctor.models import ComposeProject, InactiveService, Service, UncheckedReason

# URL types that always mean a network connection. Only the part before a `+`
# is compared, so `postgresql+asyncpg` counts.
CONNECTION_SCHEMES = frozenset(
    [
        "http",
        "https",
        "ws",
        "wss",
        "postgres",
        "postgresql",
        "mysql",
        "mariadb",
        "mongodb",
        "redis",
        "rediss",
        "valkey",
        "amqp",
        "amqps",
        "kafka",
        "nats",
        "mqtt",
        "mqtts",
        "memcached",
        "clickhouse",
        "sqlserver",
        "cassandra",
        "neo4j",
        "bolt",
        "ldap",
        "ldaps",
        "smtp",
        "smtps",
        "ftp",
        "sftp",
        "ssh",
        "grpc",
        "tcp",
        "udp",
    ]
)
# In these, the "host" is a bucket or a path, unless there is a port or login.
STORAGE_SCHEMES = frozenset({"s3", "s3a", "gs", "az", "abfs", "abfss", "file"})
# URL types a browser uses too, where localhost means the user's machine.
BROWSER_SCHEMES = frozenset({"http", "https", "ws", "wss"})

Outcome = Literal["problem", "unchecked", "fine"]


@dataclass(frozen=True)
class Assessment:
    """The verdict on one reference to an unknown or loopback host."""

    reference: HostReference
    outcome: Outcome
    clear: bool  # whether the value is clearly a connection
    reason: UncheckedReason | None = None  # set exactly when outcome == "unchecked"


def assess_references(project: ComposeProject) -> tuple[Assessment, ...]:
    """Judge every reference to an unknown or loopback host, in reference order."""
    services = {service.name: service for service in project.services}
    assessments = []
    for ref in find_host_references(project.services):
        if ref.category == "unknown":
            verdict = _unknown_host(project, services, ref)
        elif ref.category == "loopback":
            verdict = _loopback_host(services[ref.source], ref)
        else:
            continue
        outcome, reason = verdict
        assessments.append(Assessment(ref, outcome, _is_clear(ref), reason))
    return tuple(assessments)


def needs_profiles(project: ComposeProject) -> bool:
    """Whether knowing the services behind inactive profiles could change a verdict."""
    return any(
        item.reference.category == "unknown" and item.outcome != "fine"
        for item in assess_references(project)
    )


def inactive_match(project: ComposeProject, host: str) -> InactiveService | None:
    """The service behind an inactive profile that would answer to ``host``."""
    for service in project.inactive_services:
        if host in {name.lower() for name in (service.name, *service.names)}:
            return service
    return None


def external_network(project: ComposeProject, source: str) -> str | None:
    """The first external network ``source`` is on, if any."""
    networked = networking({service.name: service for service in project.services}, source)
    if networked is None:
        return None
    return next(
        (net.name for net in project.networks if net.external and net.name in networked[1]), None
    )


def networking(services: Mapping[str, Service], name: str) -> tuple[str, frozenset[str]] | None:
    """How a service is networked, following `network_mode: service:<x>`.

    Returns ("compose", networks) for normal Compose networking, ("host", {})
    or ("none", {}) for those modes, and None for anything not modeled (for
    example `container:<id>`, or a `service:` loop).
    """
    seen: set[str] = set()
    while name in services and name not in seen:
        seen.add(name)
        mode = services[name].network_mode
        if mode is None:
            return "compose", frozenset(services[name].networks)
        if mode in ("host", "none"):
            return mode, frozenset()
        if not mode.startswith("service:"):
            return None
        name = mode.removeprefix("service:")
    return None


def _unknown_host(
    project: ComposeProject, services: Mapping[str, Service], ref: HostReference
) -> tuple[Outcome, UncheckedReason | None]:
    source = services[ref.source]
    if ref.host in source.extra_hosts or ref.host in source.external_links:
        return "fine", None
    if _is_storage(ref):
        return "fine", None
    if inactive_match(project, ref.host):
        return "unchecked", "inactive_profile"
    if external_network(project, ref.source):
        return "unchecked", "external_network"
    networked = networking(services, ref.source)
    if networked is None or networked[0] == "host":
        return "unchecked", "network_mode"
    if not _is_clear(ref):
        return "unchecked", "unclear_connection"
    if project.profile_lookup == "unreadable":
        return "unchecked", "profiles_unreadable"
    return "problem", None


def _loopback_host(source: Service, ref: HostReference) -> tuple[Outcome, UncheckedReason | None]:
    mode = source.network_mode or ""
    # With host networking, or a shared network namespace (a sidecar),
    # localhost really is the other process.
    if mode == "host" or mode.startswith(("service:", "container:")):
        return "fine", None
    if _scheme(ref) in BROWSER_SCHEMES:
        return "unchecked", "browser_or_container"
    if _is_storage(ref):
        return "fine", None
    if not _is_clear(ref):
        return "unchecked", "unclear_connection"
    return "problem", None


def _is_clear(ref: HostReference) -> bool:
    """Whether the setting is clearly a connection.

    For a bare host, a port is not enough: `VIRTUAL_HOST` often comes with
    `VIRTUAL_PORT`, and names the site a proxy should serve.
    """
    if ref.scheme is None:
        return ref.has_login
    return _scheme(ref) in CONNECTION_SCHEMES or ref.port is not None or ref.has_login


def _is_storage(ref: HostReference) -> bool:
    return _scheme(ref) in STORAGE_SCHEMES and not _is_clear(ref)


def _scheme(ref: HostReference) -> str:
    return (ref.scheme or "").partition("+")[0]
