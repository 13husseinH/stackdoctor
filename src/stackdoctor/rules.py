"""Validation rules.

A rule is a plain function that takes a discovered, redacted project and
returns findings. Each finding must cite evidence created with
`stackdoctor.evidence.make_evidence`. Rules are registered in `ALL_RULES`.

Every rule targets a configuration that `docker compose config` accepts but
that breaks at runtime. See docs/fault-scenarios.md for the catalog. The
PostgreSQL rules (SD106-SD108) live in `stackdoctor.postgres`.
Rules stay conservative: when the configuration does not say enough to be
sure, they report a warning or nothing, rather than guess. Whether an unknown or
localhost address can be judged at all is decided in `stackdoctor.references`.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence

from stackdoctor.dependencies import (
    HostReference,
    find_host_references,
    listens_on,
    names_its_listeners,
    network_owner,
)
from stackdoctor.evidence import make_evidence
from stackdoctor.logins import rejected_login
from stackdoctor.models import (
    ComposeProject,
    EvidenceRef,
    Finding,
    PortMapping,
    Service,
    Severity,
)
from stackdoctor.mysql import missing_root_password
from stackdoctor.postgres import (
    POSTGRES_DEFAULT_PORT,
    container_ports,
    customization,
    is_postgres,
)
from stackdoctor.postgres import RULES as POSTGRES_RULES
from stackdoctor.references import (
    SHORT_NAME,
    address,
    assess_references,
    external_network,
    likely_service,
    networking,
    similar_name_hint,
    unchecked_references,
)

Rule = Callable[[ComposeProject], Iterable[Finding]]

MAX_NAMES_IN_HINT = 5


# --- SD101 -------------------------------------------------------------------------


def unknown_host(project: ComposeProject) -> Iterable[Finding]:
    """SD101: a single-label host that no service, alias or container name answers to."""
    services = {service.name: service for service in project.services}
    for item in assess_references(project):
        ref = item.reference
        if item.outcome != "problem" or ref.category != "unknown":
            continue
        close = similar_name_hint(project, ref.host)
        hints = [close or _services_hint(project, ref)]
        # Docker takes extra_hosts only on the service that owns the network.
        owner = network_owner(services, ref.source)
        # A short name is easily similar to another one by accident.
        if services[owner].network_mode != "none" and (not close or len(ref.host) < SHORT_NAME):
            hints.append(
                f'If "{ref.host}" is a device outside this project, add it to extra_hosts '
                f'on {owner}, for example "{ref.host}:192.168.1.20".'
            )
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
            hint=" ".join(hint for hint in hints if hint) or None,
            evidence=(_env_evidence(project, ref),),
        )


def _services_hint(project: ComposeProject, ref: HostReference) -> str | None:
    """The service that is probably meant, or the names there are."""
    meant = likely_service(project, ref)
    if meant:
        return f"If you meant {meant}, use {address(meant, ref.port)}."
    services = {service.name: service for service in project.services}
    own = {ref.source, network_owner(services, ref.source)}
    names = sorted(services.keys() - own)
    if not names:
        return None
    if len(names) == 1:
        return f"The other service here is {names[0]}."
    shown = names[:MAX_NAMES_IN_HINT]
    last = f"{len(names) - len(shown)} more" if len(names) > len(shown) else shown.pop()
    return f"The other services here are {', '.join(shown)} and {last}."


# --- SD102 -------------------------------------------------------------------------


def no_shared_network(project: ComposeProject) -> Iterable[Finding]:
    """SD102: a service refers to another one it shares no network with."""
    services = {service.name: service for service in project.services}
    by_pair: dict[tuple[str, str], list[HostReference]] = {}
    unchecked = unchecked_references(project)
    for ref in find_host_references(project.services):
        if ref in unchecked or ref.form == "guess":
            continue
        if ref.target and ref.target != ref.source and not ref.mapped:
            by_pair.setdefault((ref.source, ref.target), []).append(ref)

    for (source, target), refs in sorted(by_pair.items()):
        source_net = networking(services, source)
        target_net = networking(services, target)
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
            hint=_network_hint(services, refs, source_mode, target_mode),
            evidence=(
                *(_env_evidence(project, ref) for ref in refs),
                _network_evidence(project, services[source]),
                _network_evidence(project, services[target]),
            ),
        )


def _network_hint(
    services: Mapping[str, Service], refs: Sequence[HostReference], source_mode: str, mode: str
) -> str:
    """What makes the target reachable. Compose refuses `networks` with `network_mode`."""
    ref = refs[0]
    target = services[ref.target or ""]
    # Networks, ports and extra_hosts belong to the service that owns the network.
    owner, target_owner = network_owner(services, ref.source), network_owner(services, target.name)
    for name, its_mode in ((owner, source_mode), (target_owner, mode)):
        if its_mode == "none":
            return f"Remove network_mode: none from {name}."
    if mode == "host":
        if source_mode == "host":
            return f"Use {address('127.0.0.1', ref.port)}."
        return (
            f'Use host.docker.internal instead of "{ref.host}", and add '
            f'"host.docker.internal:host-gateway" to extra_hosts on {owner}.'
        )
    if source_mode == "host":
        for port in services[target_owner].ports:
            if port.published and port.target == ref.port:
                ip = port.host_ip if port.host_ip not in (None, "", "0.0.0.0", "::") else None
                return (
                    f"Use {ip or '127.0.0.1'}:{port.published}, where {target.name} is published "
                    "on the host."
                )
        what = f"port {ref.port}" if ref.port else "the port"
        return (
            f"Publish {what} of {target_owner} on the host, and use 127.0.0.1 with the "
            "published port."
        )
    return f"Attach {owner} and {target_owner} to a shared network."


# --- SD103 -------------------------------------------------------------------------


def host_port_used_internally(project: ComposeProject) -> Iterable[Finding]:
    """SD103: a reference uses a port the target does not listen on inside the network."""
    services = {service.name: service for service in project.services}
    for ref in find_host_references(project.services):
        if ref.target is None or ref.port is None:
            continue
        if ref.target == ref.source or ref.mapped or ref.form == "guess":
            continue  # its own public address, a port on the host, or no connection
        target = services[ref.target]
        known_ports = container_ports(target)
        if ref.port in known_ports or listens_on(target, ref.port):
            continue
        if ref.form == "brokers" and not names_its_listeners(target):
            continue  # Kafka has more listeners than ports, often set in the command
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
        elif is_postgres(target) and not customization(target):
            default_port = target.command_port or POSTGRES_DEFAULT_PORT
            yield Finding(
                rule_id="SD103",
                severity=Severity.WARNING,
                title=f"{ref.target} probably does not listen on {ref.port}",
                message=(
                    f"{ref.variable} connects to {ref.target}:{ref.port}, but {ref.target} runs "
                    f"PostgreSQL, which listens on {default_port} unless configured "
                    "otherwise, and the Compose file declares no other port for it."
                ),
                service=ref.source,
                hint=f"Use {ref.target}:{default_port}, or declare the port it uses.",
                evidence=(
                    _env_evidence(project, ref),
                    make_evidence(project, "services", ref.target, "image"),
                ),
            )


# --- SD104 -------------------------------------------------------------------------


def localhost_reference(project: ComposeProject) -> Iterable[Finding]:
    """SD104: a service connects to localhost, which inside a container is itself."""
    for item in assess_references(project):
        ref = item.reference
        if item.outcome != "problem" or ref.category != "loopback":
            continue
        meant = likely_service(project, ref)
        hint = (
            f"If you meant {meant}, use {address(meant, ref.port)}."
            if meant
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


# --- SD109 -------------------------------------------------------------------------

_PORT = re.compile(r"[1-9][0-9]{0,4}")
# A port on the host: service, index in its `ports`, and the mapping.
_HostPort = tuple[str, int, PortMapping]


def host_port_used_twice(project: ComposeProject) -> Iterable[Finding]:
    """SD109: two containers that run together publish the same port on the host."""
    jobs = finished_jobs(project)
    by_port: dict[tuple[int, str], list[_HostPort]] = {}
    for service in project.services:
        if service.network_mode or service.scale == 0 or service.name in jobs:
            continue
        for index, mapping in enumerate(service.ports):
            # From a range such as "8000-8010", Docker chooses a free port.
            if mapping.published and _PORT.fullmatch(mapping.published):
                key = (int(mapping.published), mapping.protocol)
                by_port.setdefault(key, []).append((service.name, index, mapping))
    for (port, protocol), users in sorted(by_port.items()):
        clashing = [
            user for user in users if any(_clash(user, other) for other in users if other != user)
        ]
        if not clashing:
            continue
        names = list(dict.fromkeys(name for name, _, _ in clashing))
        label = f"{port}/{protocol}" if protocol != "tcp" else str(port)
        who = f"{names[0]} publishes" if len(names) == 1 else f"{_and(names)} publish"
        yield Finding(
            rule_id="SD109",
            severity=Severity.WARNING,
            title=f"Host port {label} is used twice",
            message=(
                f"{who} port {label} on the host more than once. Only one container can have "
                "it, so another one does not start (port is already allocated)."
                if len(names) == 1
                else f"{who} the same port on the host, {label}. Only one container can have "
                "it, so another one does not start (port is already allocated)."
            ),
            service=names[-1],
            hint=(
                "Give each a different host port, the number before the colon. Other "
                "containers don't need it: they use the container port."
            ),
            evidence=tuple(
                make_evidence(project, "services", name, "ports", index)
                for name, index, _ in clashing
            ),
        )


def _clash(one: _HostPort, other: _HostPort) -> bool:
    if one[0] == other[0] and one[2].target == other[2].target:
        return False  # one port, listed twice
    first, second = one[2].host_ip or "", other[2].host_ip or ""
    # No address means all of them, IPv4 and IPv6. An IPv6 address next to that is
    # fine with some versions of Docker, and is left out.
    if not first or not second:
        return ":" not in first + second or "::" in (first, second)
    if (":" in first) != (":" in second):
        return False
    return first == second or not {"0.0.0.0", "::"}.isdisjoint((first, second))


def finished_jobs(project: ComposeProject) -> set[str]:
    """Services that another one waits for to finish."""
    return {
        dependency.service
        for service in project.services
        for dependency in service.depends_on
        if dependency.condition == "service_completed_successfully"
    }


# --- SD110 -------------------------------------------------------------------------


def quotes_in_value(project: ComposeProject) -> Iterable[Finding]:
    """SD110: an address, number or boolean with quotes that are part of the value."""
    for service in project.services:
        for index, variable in enumerate(service.quoted_variables):
            yield Finding(
                rule_id="SD110",
                severity=Severity.WARNING,
                title=f"{variable} has quotes in its value",
                message=(
                    f"{service.name} receives {variable} with quotes around it, as part of the "
                    "address, number or boolean. In a list, Compose keeps the quotes that come "
                    f'after the = (- {variable}="value").'
                ),
                service=service.name,
                hint=(
                    f"If they are not meant, leave them out: - {variable}=value in a list, or "
                    f"{variable}: value."
                ),
                evidence=(
                    make_evidence(project, "services", service.name, "environment", variable),
                    make_evidence(project, "services", service.name, "quoted_variables", index),
                ),
            )


# --- SD111 -------------------------------------------------------------------------


def variable_without_shell(project: ComposeProject) -> Iterable[Finding]:
    """SD111: a health check without a shell receives `$NAME` instead of its value."""
    for service in project.services:
        for index, name in enumerate(service.healthcheck.unexpanded if service.healthcheck else ()):
            yield Finding(
                rule_id="SD111",
                severity=Severity.WARNING,
                title=f"The health check of {service.name} does not read {name}",
                message=(
                    f"The health check of {service.name} is a CMD list, which runs without a "
                    f"shell. Its program receives the text ${name}, not the value of the variable."
                ),
                service=service.name,
                hint=(
                    'Run it in a shell: test: ["CMD-SHELL", "..."], with the whole command as '
                    f"one text and $${name} in it."
                ),
                evidence=(
                    make_evidence(
                        project, "services", service.name, "healthcheck", "unexpanded", index
                    ),
                ),
            )


# --- SD112 -------------------------------------------------------------------------


def shared_network(project: ComposeProject) -> Iterable[Finding]:
    """SD112: a service in another one's network has ports of its own, or is called by name."""
    services = {service.name: service for service in project.services}
    for service in project.services:
        owner = network_owner(services, service.name)
        if owner == service.name or not service.ports or service.scale == 0:
            continue
        yield Finding(
            rule_id="SD112",
            severity=Severity.ERROR,
            title=f"{service.name} cannot publish ports",
            message=(
                f"{service.name} uses the network of {owner} (network_mode) and has ports of "
                "its own. Docker does not create such a container."
            ),
            service=service.name,
            hint=f"Move the ports of {service.name} to {owner}.",
            evidence=(
                make_evidence(project, "services", service.name, "network_mode"),
                make_evidence(project, "services", service.name, "ports"),
            ),
        )
    for ref in find_host_references(project.services):
        if not ref.target or ref.target == ref.source or ref.mapped:
            continue
        owner = network_owner(services, ref.target)
        source_net = networking(services, ref.source)
        target_net = networking(services, ref.target)
        if owner == ref.target or source_net is None or target_net is None:
            continue
        if source_net[0] != "compose" or source_net[1].isdisjoint(target_net[1]):
            continue  # SD102 reports that
        if external_network(project, ref.source):
            continue  # a container outside the project can have the name
        same = network_owner(services, ref.source) == owner
        yield Finding(
            rule_id="SD112",
            severity=Severity.ERROR,
            title=f'"{ref.host}" has no name on the network',
            message=(
                f'{ref.variable} points at "{ref.host}", but {ref.target} uses the network of '
                f"{owner} (network_mode). Only {owner} has a name there, so the lookup fails."
            ),
            service=ref.source,
            hint=f"Use {address('localhost' if same else owner, ref.port)}.",
            evidence=(
                _env_evidence(project, ref),
                make_evidence(project, "services", ref.target, "network_mode"),
            ),
        )


ALL_RULES: tuple[Rule, ...] = (
    unknown_host,
    no_shared_network,
    host_port_used_internally,
    localhost_reference,
    healthy_without_healthcheck,
    *POSTGRES_RULES,
    missing_root_password,
    rejected_login,
    host_port_used_twice,
    quotes_in_value,
    variable_without_shell,
    shared_network,
)


# --- Helpers -----------------------------------------------------------------------


def _and(names: Sequence[str]) -> str:
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _env_evidence(project: ComposeProject, ref: HostReference) -> EvidenceRef:
    return make_evidence(project, "services", ref.source, "environment", ref.variable)


def _network_evidence(project: ComposeProject, service: Service) -> EvidenceRef:
    field = "network_mode" if service.network_mode else "networks"
    return make_evidence(project, "services", service.name, field)
