"""How services log in to a database or a message broker of the project.

A client has a connection URL to the server, or a `<P>_HOST` variable that names it, with
its login in matching variables such as `<P>_USER` and `<P>_PASSWORD`.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass

from stackdoctor.dependencies import PASSWORD_SUFFIXES, USER_SUFFIXES, find_host_references
from stackdoctor.evidence import make_evidence
from stackdoctor.models import ComposeProject, EvidenceRef, Service

# An official image, also through a mirror of Docker Hub. Other images with the same name
# may create other users and databases.
_OFFICIAL_IMAGE = re.compile(r"^(?:docker\.io/|(?:.+/)?library/)?([a-z0-9._-]+)(?:[:@]|$)")
_HOST_SUFFIX = re.compile(r"_(?:HOST|ADDR|ADDRESS)$", re.IGNORECASE)
_DATABASE_SUFFIXES = ("NAME", "DB", "DATABASE", "DBNAME")


def official_image(service: Service) -> str | None:
    """The name of the official image that the service runs, without the tag."""
    match = _OFFICIAL_IMAGE.match(service.image or "")
    return match[1] if match else None


@dataclass(frozen=True)
class Client:
    """How one service connects to one server."""

    source: str
    target: str
    via: str  # the URL or *_HOST variable
    host: str
    port: int | None
    user: str | None
    user_variable: str | None  # None when the user is part of the URL
    password_variable: str | None
    password_label: str | None
    database: str | None
    database_variable: str | None


def find_clients(
    project: ComposeProject, servers: Collection[str], schemes: frozenset[str]
) -> list[Client]:
    """Every connection from a service to one of ``servers``, in URLs with one of ``schemes``."""
    services = {service.name: service for service in project.services}
    clients = []
    for ref in find_host_references(project.services):
        target = ref.target
        if target is None or target == ref.source or target not in servers:
            continue
        source = services[ref.source]
        value = source.environment.get(ref.variable) or ""
        # SQLAlchemy adds the driver, as in `postgresql+asyncpg`.
        scheme = (ref.scheme or "").partition("+")[0]
        if scheme in schemes and not value.lower().startswith("jdbc:"):
            # A label belongs to the first URL of a value.
            has_label = ref.variable in source.secret_labels and value.count("://") == 1
            clients.append(
                Client(
                    source=ref.source,
                    target=target,
                    via=ref.variable,
                    host=ref.host,
                    port=ref.port,
                    user=ref.user,
                    user_variable=None,
                    password_variable=ref.variable if has_label else None,
                    password_label=source.secret_labels[ref.variable] if has_label else None,
                    database=ref.database,
                    database_variable=None,
                )
            )
        elif ref.scheme is None and _HOST_SUFFIX.search(ref.variable):
            prefix = _HOST_SUFFIX.sub("", ref.variable)
            user_variable = _sibling(source, prefix, USER_SUFFIXES)
            database_variable = _sibling(source, prefix, _DATABASE_SUFFIXES)
            password_variable = _sibling(source, prefix, PASSWORD_SUFFIXES)
            clients.append(
                Client(
                    source=ref.source,
                    target=target,
                    via=ref.variable,
                    host=ref.host,
                    port=ref.port,
                    user=source.environment.get(user_variable) if user_variable else None,
                    user_variable=user_variable,
                    password_variable=password_variable,
                    password_label=source.secret_labels.get(password_variable or ""),
                    database=source.environment.get(database_variable)
                    if database_variable
                    else None,
                    database_variable=database_variable,
                )
            )
    return list(dict.fromkeys(clients))


def client_evidence(project: ComposeProject, client: Client, variable: str | None) -> EvidenceRef:
    # The value is in the URL itself, or in the sibling variable.
    return make_evidence(project, "services", client.source, "environment", variable or client.via)


def password_evidence(
    project: ComposeProject, client: Client, server_variable: str
) -> tuple[EvidenceRef, ...]:
    # The labels, never the values.
    variable = client.password_variable or client.via
    return (
        make_evidence(project, "services", client.source, "secret_labels", variable),
        make_evidence(project, "services", client.target, "secret_labels", server_variable),
    )


def server_evidence(project: ComposeProject, service: Service, variable: str) -> EvidenceRef:
    # The default applies when the variable is not set; cite the whole
    # environment, which shows that it is missing.
    if service.environment.get(variable) is not None:
        return make_evidence(project, "services", service.name, "environment", variable)
    return make_evidence(project, "services", service.name, "environment")


def _sibling(service: Service, prefix: str, suffixes: tuple[str, ...]) -> str | None:
    """The `<prefix>_<suffix>` variable of the service, in any case."""
    wanted = {f"{prefix}_{suffix}".upper() for suffix in suffixes}
    return next((name for name in sorted(service.environment) if name.upper() in wanted), None)
