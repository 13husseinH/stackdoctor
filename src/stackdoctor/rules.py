"""Validation rules.

A rule is a plain function that takes a discovered, redacted project and
returns findings. Each finding must cite evidence created with
`stackdoctor.evidence.make_evidence`. Rules are registered in `ALL_RULES`.

Every rule targets a configuration that `docker compose config` accepts but
that breaks at runtime. See docs/fault-scenarios.md for the catalog. The
PostgreSQL rules (SD106-SD108) live in `stackdoctor.postgres`.
Rules stay conservative: when the configuration does not say enough to be
sure, they report a warning or nothing, rather than guess.
"""

import difflib
import re
from collections.abc import Callable, Iterable

from stackdoctor.dependencies import HostReference, find_host_references
from stackdoctor.evidence import make_evidence
from stackdoctor.models import ComposeProject, EvidenceRef, Finding, Service, Severity
from stackdoctor.postgres import RULES as POSTGRES_RULES
from stackdoctor.postgres import is_postgres

Rule = Callable[[ComposeProject], Iterable[Finding]]

POSTGRES_DEFAULT_PORT = 5432
_PORT_SPEC = re.compile(r"^(?P<start>\d{1,5})(?:-(?P<end>\d{1,5}))?(?:/\w+)?$")


# --- SD101 -------------------------------------------------------------------------


def unknown_host(project: ComposeProject) -> Iterable[Finding]:
    """SD101: a single-label host that no service, alias or container name answers to."""
    names = sorted(_dns_names(project))
    for ref in find_host_references(project.services):
        if ref.category != "unknown":
            continue
        close = difflib.get_close_matches(ref.host, names, n=1, cutoff=0.6)
        yield Finding(
            rule_id="SD101",
            severity=Severity.ERROR,
            title=f'Unknown host "{ref.host}"',
            message=(
                f'{ref.variable} points at "{ref.host}", but no service, network alias or '
                "container name in this project answers to that name, so the lookup fails "
                "inside the container."
            ),
            service=ref.source,
            hint=f'Did you mean "{close[0]}"?' if close else None,
            evidence=(_env_evidence(project, ref),),
        )


# --- SD102 -------------------------------------------------------------------------


def no_shared_network(project: ComposeProject) -> Iterable[Finding]:
    """SD102: a service refers to another one it shares no network with."""
    services = {service.name: service for service in project.services}
    by_pair: dict[tuple[str, str], list[HostReference]] = {}
    for ref in find_host_references(project.services):
        if ref.category == "service" and ref.target and ref.target != ref.source:
            by_pair.setdefault((ref.source, ref.target), []).append(ref)

    for (source, target), refs in sorted(by_pair.items()):
        source_net = _networking(services, source)
        target_net = _networking(services, target)
        if source_net is None or target_net is None:
            continue  # a network mode StackDoctor does not model
        (source_mode, source_networks), (target_mode, target_networks) = source_net, target_net
        if source_mode == "host":
            reason = f"{source} uses network_mode: host, so it cannot resolve service names"
        elif target_mode != "compose":
            reason = f"{target} uses network_mode: {target_mode}, so it has no service name"
        elif source_mode == "none":
            reason = f"{source} uses network_mode: none, so it has no network at all"
        elif source_networks & target_networks:
            continue
        else:
            reason = f"{source} and {target} are not attached to any common network"
        yield Finding(
            rule_id="SD102",
            severity=Severity.ERROR,
            title=f"{source} cannot reach {target}",
            message=(
                f"{source} refers to {target} ({', '.join(r.variable for r in refs)}), "
                f"but {reason}. The name will not resolve."
            ),
            service=source,
            hint=f"Attach {source} and {target} to a shared network.",
            evidence=(
                *(_env_evidence(project, ref) for ref in refs),
                _network_evidence(project, services[source]),
                _network_evidence(project, services[target]),
            ),
        )


# --- SD103 -------------------------------------------------------------------------


def host_port_used_internally(project: ComposeProject) -> Iterable[Finding]:
    """SD103: a reference uses a port the target does not listen on inside the network."""
    services = {service.name: service for service in project.services}
    for ref in find_host_references(project.services):
        if ref.category != "service" or ref.target is None or ref.port is None:
            continue
        target = services[ref.target]
        container_ports = _container_ports(target)
        if ref.port in container_ports:
            continue
        published = [
            index
            for index, mapping in enumerate(target.ports)
            if mapping.published == str(ref.port)
        ]
        if published:
            mapping = target.ports[published[0]]
            yield Finding(
                rule_id="SD103",
                severity=Severity.ERROR,
                title=f"{ref.target}:{ref.port} is a host port",
                message=(
                    f"{ref.variable} connects to {ref.target}:{ref.port}, but {ref.port} is the "
                    f"port {ref.target} publishes on the host. Other containers reach "
                    f"{ref.target} directly on its container port, {mapping.target}."
                ),
                service=ref.source,
                hint=f"Use {ref.target}:{mapping.target}.",
                evidence=(
                    _env_evidence(project, ref),
                    make_evidence(project, "services", ref.target, "ports", published[0]),
                ),
            )
        elif is_postgres(target):
            yield Finding(
                rule_id="SD103",
                severity=Severity.WARNING,
                title=f"{ref.target} probably does not listen on {ref.port}",
                message=(
                    f"{ref.variable} connects to {ref.target}:{ref.port}, but {ref.target} runs "
                    f"PostgreSQL, which listens on {POSTGRES_DEFAULT_PORT} unless configured "
                    "otherwise, and the Compose file declares no other port for it."
                ),
                service=ref.source,
                hint=f"Use {ref.target}:{POSTGRES_DEFAULT_PORT}, or declare the port it uses.",
                evidence=(
                    _env_evidence(project, ref),
                    make_evidence(project, "services", ref.target, "image"),
                ),
            )


# --- SD104 -------------------------------------------------------------------------


def localhost_reference(project: ComposeProject) -> Iterable[Finding]:
    """SD104: a service connects to localhost, which inside a container is itself."""
    services = {service.name: service for service in project.services}
    for ref in find_host_references(project.services):
        if ref.category != "loopback":
            continue
        mode = services[ref.source].network_mode or ""
        # With host networking, or a shared network namespace (a sidecar),
        # localhost really is the other process.
        if mode == "host" or mode.startswith(("service:", "container:")):
            continue
        candidates = (
            sorted(
                service.name
                for service in project.services
                if service.name != ref.source and ref.port in _container_ports(service)
            )
            if ref.port is not None
            else []
        )
        hint = (
            f"If you meant {candidates[0]}, use {candidates[0]}:{ref.port}."
            if len(candidates) == 1
            else "Use the target service's name instead of localhost."
        )
        yield Finding(
            rule_id="SD104",
            severity=Severity.WARNING,
            title=f"{ref.source} connects to {ref.host}",
            message=(
                f"{ref.variable} points at {ref.host}. Inside the {ref.source} container that "
                f"is {ref.source} itself, not another service."
            ),
            service=ref.source,
            hint=hint,
            evidence=(_env_evidence(project, ref),),
        )


# --- SD105 -------------------------------------------------------------------------


def healthy_without_healthcheck(project: ComposeProject) -> Iterable[Finding]:
    """SD105: depends_on waits for service_healthy, but the target has no healthcheck."""
    services = {service.name: service for service in project.services}
    for service in project.services:
        for dependency in service.depends_on:
            target = services.get(dependency.service)
            if dependency.condition != "service_healthy" or target is None:
                continue
            if target.healthcheck is not None:
                continue
            yield Finding(
                rule_id="SD105",
                severity=Severity.WARNING,
                title=f"{dependency.service} has no healthcheck",
                message=(
                    f"{service.name} waits for {dependency.service} to become healthy, but "
                    f"{dependency.service} has no healthcheck in the Compose file. Unless its "
                    f"image defines one, {service.name} will not start."
                ),
                service=service.name,
                hint=(
                    f"Add a healthcheck to {dependency.service}, or use condition: service_started."
                ),
                evidence=(
                    make_evidence(
                        project,
                        "services",
                        service.name,
                        "depends_on",
                        dependency.service,
                        "condition",
                    ),
                    make_evidence(project, "services", dependency.service, "healthcheck"),
                ),
            )


ALL_RULES: tuple[Rule, ...] = (
    unknown_host,
    no_shared_network,
    host_port_used_internally,
    localhost_reference,
    healthy_without_healthcheck,
    *POSTGRES_RULES,
)


# --- Helpers -----------------------------------------------------------------------


def _env_evidence(project: ComposeProject, ref: HostReference) -> EvidenceRef:
    return make_evidence(project, "services", ref.source, "environment", ref.variable)


def _network_evidence(project: ComposeProject, service: Service) -> EvidenceRef:
    field = "network_mode" if service.network_mode else "networks"
    return make_evidence(project, "services", service.name, field)


def _dns_names(project: ComposeProject) -> set[str]:
    names: set[str] = set()
    for service in project.services:
        names.add(service.name)
        if service.container_name:
            names.add(service.container_name)
        for aliases in service.network_aliases.values():
            names.update(aliases)
    return names


def _networking(services: dict[str, Service], name: str) -> tuple[str, frozenset[str]] | None:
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


def _container_ports(service: Service) -> set[int]:
    ports = {mapping.target for mapping in service.ports}
    for spec in service.expose:
        match = _PORT_SPEC.match(spec)
        if match:
            start = int(match["start"])
            ports.update(range(start, int(match["end"] or start) + 1))
    if is_postgres(service):
        ports.add(POSTGRES_DEFAULT_PORT)
        pgport = service.environment.get("PGPORT")
        if pgport and pgport.isdigit():
            ports.add(int(pgport))
    return ports
