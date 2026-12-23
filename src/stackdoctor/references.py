"""Decide what can be said about hosts that match no service, and localhost.

A host name in a setting is not always a mistake when no service answers to
it: it may be known to the container alone, live outside the project, or not
be a connection at all. `assess_references` gives each such reference one
verdict, and every other part of StackDoctor uses it: SD101 and SD104 report
the problems, `unchecked_connections` lists what could not be judged, and the
live probes check only what can be.

The order of the checks matters: the first one that applies wins.
"""

import difflib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from stackdoctor.dependencies import (
    WEB_SCHEMES,
    HostReference,
    declared_ports,
    find_host_references,
    is_listen_variable,
    link_names,
    listens_on,
    names_only_outside_hosts,
    network_owner,
)
from stackdoctor.evidence import make_evidence
from stackdoctor.models import (
    ComposeProject,
    InactiveService,
    Service,
    UncheckedConnection,
    UncheckedReason,
)
from stackdoctor.postgres import container_ports
from stackdoctor.redaction import REDACTED, redact_environment, redact_text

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
        "plaintext",
        "ssl",
        "zookeeper",
        "etcd",
        "pulsar",
        "elasticsearch",
        "influxdb",
        "couchdb",
        "ecto",
        "tds",
        "mssql",
        "oracle",
        "stomp",
        "rtsp",
    ]
)
# In these, the "host" is a bucket or a path, unless there is a port or login.
STORAGE_SCHEMES = frozenset({"s3", "s3a", "gs", "az", "abfs", "abfss", "file"})

# An address that redaction hid as a whole, not only its login.
_HIDDEN_URL = re.compile(r"://\[REDACTED\](?!@)")
_URL_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9.\-]*)(?:\+[A-Za-z0-9+.\-]*)?://")

# Names with fewer letters are easily similar by accident (`mail` and `main`).
SHORT_NAME = 5
# The usual image for a URL type, where it has another name.
_IMAGE_OF_SCHEME = {
    "amqp": "rabbitmq",
    "mongodb": "mongo",
    "postgresql": "postgres",
    "rediss": "redis",
}

Outcome = Literal["problem", "unchecked", "fine"]


@dataclass(frozen=True)
class Assessment:
    """The verdict on one reference to an unknown, loopback or empty host, or to a
    service that is out of reach."""

    reference: HostReference
    outcome: Outcome
    clear: bool  # whether the value is clearly a connection
    reason: UncheckedReason | None = None  # set exactly when outcome == "unchecked"


def assess_references(project: ComposeProject) -> tuple[Assessment, ...]:
    """Judge every reference that matches no service, in reference order.

    One to a service is only in the result if it cannot be judged.
    """
    services = {service.name: service for service in project.services}
    references = find_host_references(project.services)
    assessments = []
    for ref in references:
        verdict: tuple[Outcome, UncheckedReason | None]
        if ref.category == "unknown":
            verdict = _unknown_host(project, services, ref)
            if verdict[0] == "problem" and not _is_used(project, references, ref):
                verdict = "unchecked", "shared_variable"
        elif ref.category == "loopback":
            verdict = _loopback_host(services, ref)
        elif ref.category == "empty":
            verdict = "unchecked", "empty_host"
        elif out_of_reach(services, ref) and not _is_used(project, references, ref):
            verdict = "unchecked", "shared_variable"
        else:
            continue
        outcome, reason = verdict
        assessments.append(Assessment(ref, outcome, _is_clear(ref), reason))
    return tuple(assessments)


def unchecked_references(project: ComposeProject) -> set[HostReference]:
    return {item.reference for item in assess_references(project) if item.outcome == "unchecked"}


def checked_connections(project: ComposeProject) -> int:
    """The number of different connections in the project that were judged."""
    unchecked = unchecked_references(project)
    return len(
        {
            (ref.source, ref.variable, ref.host, ref.port)
            for ref in find_host_references(project.services)
            if ref.category in ("service", "unknown", "loopback")
            and ref not in unchecked
            and (ref.category == "service" or not _is_storage(ref))
        }
    )


def hidden_addresses(environment: Mapping[str, object]) -> tuple[str, ...]:
    """The variables with an address that redaction hides, from the original values.

    Without a note, a mistake in such an address would go unnoticed.
    """
    return tuple(
        variable
        for variable, value in sorted(environment.items())
        if isinstance(value, str)
        and "://" in value
        and not is_listen_variable(variable)
        and _hides_address(variable, value)
    )


def _hides_address(variable: str, value: str) -> bool:
    shown = redact_environment({variable: value})[variable] or ""
    if shown != REDACTED:
        return _HIDDEN_URL.search(shown) is not None
    if {scheme.lower() for scheme in _URL_SCHEME.findall(value)} <= STORAGE_SCHEMES:
        return False
    return not names_only_outside_hosts(variable, redact_text(value, one_value=True))


def needs_profiles(project: ComposeProject) -> bool:
    """Whether knowing the services behind inactive profiles could change a verdict."""
    return any(
        item.reference.category == "unknown" and item.outcome != "fine"
        for item in assess_references(project)
    )


def unchecked_connections(project: ComposeProject) -> tuple[UncheckedConnection, ...]:
    """The connections that could not be judged, sorted, without duplicates."""
    items = {
        _describe(project, item.reference, item.reason): None
        for item in assess_references(project)
        if item.reason is not None
    }
    for service in project.services:
        for variable in service.hidden_addresses:
            items[_describe_hidden(project, service, variable)] = None
    return tuple(sorted(items, key=lambda i: (i.service, i.variable, i.host or "", i.port or 0)))


def close_name(project: ComposeProject, host: str) -> str | None:
    """The name in this project that ``host`` is probably a typo of, if any."""
    names: set[str] = set()
    for service in project.services:
        names.update(
            name for name in (service.name, service.container_name, service.hostname) if name
        )
        for aliases in service.network_aliases.values():
            names.update(aliases)
    for inactive in project.inactive_services:
        names.update((inactive.name, *inactive.names))
    scores = {name: _similarity(host.lower(), name.lower()) for name in sorted(names)}
    best = max(scores, key=lambda name: scores[name], default=None)
    return best if best is not None and scores[best] > 0 else None


def _similarity(host: str, name: str) -> float:
    """How similar two names are, from 0 (or too different) to 1."""
    matcher = difflib.SequenceMatcher(None, name, host)
    if sorted(host) == sorted(name):
        return 1.0  # the same letters in another order
    if min(len(host), len(name)) < SHORT_NAME:
        return matcher.ratio() if matcher.ratio() >= 0.8 else 0
    # A shared prefix, often the project's name, says nothing about the rest.
    start = 0
    for index, (a, b) in enumerate(zip(host, name, strict=False)):
        if a != b:
            break
        if a in "-_":
            start = index + 1
    rest = difflib.SequenceMatcher(None, name[start:], host[start:]).ratio()
    return matcher.ratio() if min(matcher.ratio(), rest) >= 0.6 else 0


def similar_name_hint(project: ComposeProject, host: str) -> str | None:
    """A question about a name that ``host`` may be a typo of, if there is one."""
    close = close_name(project, host)
    if close is None:
        return None
    inactive = next((s for s in project.inactive_services if close in (s.name, *s.names)), None)
    if inactive is None:
        return f'Did you mean "{close}"?'
    names = " or ".join(f'"{profile}"' for profile in inactive.profiles)
    return f'Did you mean "{close}"? It only runs with the profile {names}, which is not active.'


def likely_service(project: ComposeProject, ref: HostReference) -> str | None:
    """The only other service with the port or, failing that, the kind of the reference."""
    others = [service for service in project.services if service.name != ref.source]
    matches = [service.name for service in others if ref.port in container_ports(service)]
    if not matches:
        scheme = _scheme(ref)
        kinds = {ref.host, _IMAGE_OF_SCHEME.get(scheme, scheme)} - {""}
        matches = [service.name for service in others if _image_name(service) in kinds]
    return matches[0] if len(matches) == 1 else None


def address(host: str, port: int | None) -> str:
    return f"{host}:{port}" if port else host


def _image_name(service: Service) -> str:
    """`redis` for `registry.example.com/library/redis:8@sha256:...`."""
    return re.split("[:@]", (service.image or "").rpartition("/")[2])[0]


def inactive_match(project: ComposeProject, host: str) -> InactiveService | None:
    """The service behind an inactive profile that would answer to ``host``."""
    for service in project.inactive_services:
        names = {name.lower() for name in (service.name, *service.names)}
        if host in names or _is_default_container_name(project, service.name, host):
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
    # A service that uses another one's network also has its hosts file and DNS.
    for service in (services[ref.source], services[network_owner(services, ref.source)]):
        aliases = {link.rpartition(":")[2].lower() for link in service.links}
        if ref.host in {*service.extra_hosts, *service.external_links, *aliases}:
            return "fine", None
    if any(
        not service.container_name and _is_default_container_name(project, service.name, ref.host)
        for service in project.services
    ):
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
    if networked[0] == "compose" and services[network_owner(services, ref.source)].custom_dns:
        return "unchecked", "custom_dns"
    if not _is_clear(ref):
        return "unchecked", "unclear_connection"
    if project.profile_lookup == "unreadable":
        return "unchecked", "profiles_unreadable"
    return "problem", None


def out_of_reach(services: Mapping[str, Service], ref: HostReference) -> bool:
    """Whether ``ref`` names another service, but the name does not work from its source."""
    if ref.target is None or ref.target == ref.source or ref.mapped:
        return False
    source, target = networking(services, ref.source), networking(services, ref.target)
    if source is None or target is None:
        return False  # a network mode StackDoctor does not model
    return "compose" not in (source[0], target[0]) or source[1].isdisjoint(target[1])


def _sharing(project: ComposeProject, ref: HostReference) -> list[str]:
    """The services that have the same variable with the same value."""
    values = {service.name: service.environment.get(ref.variable) for service in project.services}
    return [name for name, value in values.items() if value == values[ref.source]]


def _is_used(
    project: ComposeProject, references: Sequence[HostReference], ref: HostReference
) -> bool:
    """Whether the service probably uses an address, and does not only have it.

    Compose copies all variables of an `env_file` into each service that has it. Then
    only a service that needs the one that is meant counts as using the address.
    """
    sharing = _sharing(project, ref)
    if len(sharing) == 1:
        return True
    if ref.target is None and any(
        other.host == ref.host and (other.target or other.mapped)
        for other in references
        if other.variable == ref.variable and other.source in sharing
    ):
        return False  # the name is right for another service
    source = next(service for service in project.services if service.name == ref.source)
    needed = {dependency.service for dependency in source.depends_on}
    needed.update(link_names(source).values())
    return (ref.target or _meant_service(project, ref)) in needed


def _meant_service(project: ComposeProject, ref: HostReference) -> str | None:
    close = close_name(project, ref.host)
    for service in project.services:
        aliases = (alias for names in service.network_aliases.values() for alias in names)
        if close and close in (service.name, service.container_name, service.hostname, *aliases):
            return service.name
    return likely_service(project, ref)


def _is_default_container_name(project: ComposeProject, service: str, host: str) -> bool:
    """Whether ``host`` is a name Compose gives this service's containers.

    That is ``<project>-<service>-<number>``, with ``_`` in older versions.
    """
    names = "[-_]".join(re.escape(name.lower()) for name in (project.name, service))
    return re.fullmatch(rf"{names}[-_]\d+", host) is not None


def _loopback_host(
    services: Mapping[str, Service], ref: HostReference
) -> tuple[Outcome, UncheckedReason | None]:
    mode = services[ref.source].network_mode or ""
    # With host networking, or a shared network namespace (a sidecar),
    # localhost really is the other process.
    if mode == "host" or mode.startswith(("service:", "container:")):
        return "fine", None
    if _scheme(ref) in WEB_SCHEMES:
        return "unchecked", "browser_or_container"
    if _is_storage(ref):
        return "fine", None
    if not _is_clear(ref):
        return "unchecked", "unclear_connection"
    listening = [name for name, service in services.items() if ref.port in declared_ports(service)]
    if listening == [ref.source] or listens_on(services[ref.source], ref.port):
        return "fine", None  # the service itself, and no other one is meant
    if ref.form == "brokers":  # a broker's own tools also use such a variable
        if ref.port in declared_ports(services[ref.source]):
            return "fine", None
        if ref.source in listening or len(listening) != 1:
            return "unchecked", "unclear_connection"
    return "problem", None


def _describe(
    project: ComposeProject, ref: HostReference, reason: UncheckedReason
) -> UncheckedConnection:
    """Put one unjudged reference into words, with its evidence."""
    message, hint, cause = _explain(project, ref, reason)
    rule_id: Literal["SD101", "SD102", "SD104"] = "SD101"
    if ref.category in ("loopback", "service"):
        rule_id = "SD104" if ref.category == "loopback" else "SD102"
    evidence = [make_evidence(project, "services", ref.source, "environment", ref.variable)]
    if cause:
        evidence.append(make_evidence(project, *cause))
    return UncheckedConnection(
        service=ref.source,
        variable=ref.variable,
        host=ref.host,
        port=ref.port,
        rule_id=rule_id,
        reason=reason,
        message=message,
        hint=hint,
        evidence=tuple(evidence),
    )


def _describe_hidden(
    project: ComposeProject, service: Service, variable: str
) -> UncheckedConnection:
    if service.environment.get(variable) == REDACTED:
        why = "because variables with this name often hold secrets"
        hint = "Check its host and port yourself."
    else:
        why = "because a part of it may be a password"
        hint = (
            "Check its host and port yourself. If it has a password with special characters, "
            "percent-encode them, for example / as %2F."
        )
    return UncheckedConnection(
        service=service.name,
        variable=variable,
        host=None,
        rule_id="SD101",
        reason="hidden_address",
        message=f"{variable} holds an address that StackDoctor hides, {why}.",
        hint=hint,
        evidence=(make_evidence(project, "services", service.name, "environment", variable),),
    )


def _explain(
    project: ComposeProject, ref: HostReference, reason: UncheckedReason
) -> tuple[str, str | None, tuple[str, ...]]:
    """The message, the hint, and the evidence path of the cause (empty if none)."""
    if reason == "empty_host":
        return (
            f"The address in {ref.variable} has a login and a port, but no host.",
            "If the host comes from a variable, check that the variable is set.",
            (),
        )
    if reason == "shared_variable":
        having = _sharing(project, ref)
        problem = (
            f"{ref.source} shares no network with {ref.target}."
            if ref.target
            else f'no service here answers to "{ref.host}".'
        )
        return (
            f"{ref.variable} has the same value in {', '.join(having[:-1])} and {having[-1]}, so "
            f"it may come from a shared file. If {ref.source} uses it: {problem}",
            None if ref.target else similar_name_hint(project, ref.host),
            (),
        )
    meant = likely_service(project, ref) if ref.category == "loopback" else None
    if reason == "browser_or_container":
        return (
            f"{ref.variable} points at {ref.host}. That is right if a browser on your machine "
            f"uses it, or if {ref.source} means itself. It is wrong if {ref.source} should "
            "reach another container.",
            "Keep it in the first two cases. "
            + (
                f"If you meant {meant}, use {address(meant, ref.port)}."
                if meant
                else "Otherwise, use the target service's name."
            ),
            (),
        )

    inactive = inactive_match(project, ref.host)
    if reason == "inactive_profile" and inactive:
        names = ", ".join(f'"{profile}"' for profile in inactive.profiles)
        return (
            f'{ref.variable} points at "{ref.host}", '
            + ("" if ref.host == inactive.name.lower() else f'which is "{inactive.name}", ')
            + "a service that only runs with "
            + (
                f"the profile {names}, which is not active."
                if len(inactive.profiles) == 1
                else f"one of the profiles {names}, none of which is active."
            ),
            f'If this service needs it, add the profile "{inactive.profiles[0]}" to the ones '
            "you use, for example in COMPOSE_PROFILES.",
            ("inactive_services", inactive.name, "profiles"),
        )

    hint = similar_name_hint(project, ref.host)
    if reason == "external_network":
        network = external_network(project, ref.source) or ""
        return (
            f'{ref.source} is on the external network "{network}", so "{ref.host}" may run in '
            "another project.",
            hint,
            ("networks", network, "external"),
        )
    if reason == "network_mode":
        mode = next(s.network_mode for s in project.services if s.name == ref.source)
        return (
            f'{ref.source} uses network_mode: {mode}, so "{ref.host}" is looked up outside '
            "this project.",
            hint,
            ("services", ref.source, "network_mode"),
        )
    if reason == "custom_dns":
        owner = network_owner({service.name: service for service in project.services}, ref.source)
        return (
            f'{owner} has a DNS server or search domain of its own, which may know "{ref.host}".',
            hint,
            ("services", owner, "custom_dns"),
        )
    if reason == "profiles_unreadable":
        return (
            "This project uses profiles, but Compose could not list the services behind them, "
            f'so "{ref.host}" may be one of them.',
            hint,
            (),
        )
    if ref.category == "loopback":
        hint = (
            f"If this is a connection to {meant}, use {address(meant, ref.port)}."
            if meant
            else f"If this is a connection, use the target service's name instead of {ref.host}."
        )
    return (
        f"{ref.variable} may not be a connection: "
        + (
            "it can also mean something else."
            if ref.form != "plain"
            else "it has no matching user or password setting."
            if ref.scheme is None
            else f'"{ref.scheme}" is not a connection type StackDoctor knows.'
        ),
        hint,
        (),
    )


def _is_clear(ref: HostReference) -> bool:
    """Whether the setting is clearly a connection.

    For a bare host, a port is not enough: `VIRTUAL_HOST` often comes with
    `VIRTUAL_PORT`, and names the site a proxy should serve. For an unknown URL
    type, a port or a login is not enough either: `docker://node:16` is an image,
    and `discord://token@123` is a chat.
    """
    if ref.form != "plain":
        return ref.form != "guess"
    if ref.scheme is None:
        return ref.has_login
    if _scheme(ref) in STORAGE_SCHEMES:
        return ref.port is not None or ref.has_login
    return _scheme(ref) in CONNECTION_SCHEMES


def _is_storage(ref: HostReference) -> bool:
    return _scheme(ref) in STORAGE_SCHEMES and not _is_clear(ref)


def _scheme(ref: HostReference) -> str:
    return (ref.scheme or "").partition("+")[0]
