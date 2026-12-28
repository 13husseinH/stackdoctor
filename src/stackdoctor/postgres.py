"""PostgreSQL configuration rules (SD106-SD108 and SD113).

They model the official `postgres` image: on first start, with an empty data
directory, its entrypoint creates the superuser ``POSTGRES_USER`` (default
``postgres``) with ``POSTGRES_PASSWORD`` and the database ``POSTGRES_DB``
(default: the user name). These variables are ignored once the data directory
is initialized, so a configuration that matches can still fail at runtime
when an existing volume was created with other values. The live checks catch
that case from the server's own log messages.

Clients are found in two forms:

- a connection URL to a PostgreSQL service
  (``postgres://user:password@db:5432/name``);
- a ``<P>_HOST`` variable naming a PostgreSQL service, with optional
  ``<P>_USER`` / ``<P>_PASSWORD`` / ``<P>_NAME`` siblings
  (``DB_HOST=db``, ``DB_PASSWORD=...``).

Passwords are compared only through `Service.secret_labels`, which discovery
assigns before redaction; no rule ever sees a password.

Another image, a command of its own or init scripts can create other users and
databases. A login that does not match such a server is listed as one that
couldn't be checked, not reported as a problem.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from stackdoctor.dependencies import (
    PASSWORD_SUFFIXES,
    USER_SUFFIXES,
    declared_ports,
    find_host_references,
)
from stackdoctor.evidence import make_evidence
from stackdoctor.models import (
    ComposeProject,
    EvidenceRef,
    Finding,
    Service,
    Severity,
    UncheckedConnection,
)

POSTGRES_IMAGE = re.compile(r"(^|/)postgres([:@]|$)")
DEFAULT_USER = "postgres"
POSTGRES_DEFAULT_PORT = 5432

# The official image, also through a mirror of Docker Hub. Images that only have
# the same name may create other users and databases.
_OFFICIAL_IMAGE = re.compile(r"^(?:docker\.io/|(?:.+/)?library/)?postgres([:@]|$)")
_MAJOR_VERSION = re.compile(r"(?:^|/)postgres:(\d+)")
# Every server has these.
_BUILT_IN_DATABASES = frozenset({"postgres", "template1"})
_URL_SCHEMES = frozenset({"postgres", "postgresql"})
_HOST_SUFFIX = re.compile(r"_(?:HOST|ADDR|ADDRESS)$", re.IGNORECASE)
_DATABASE_SUFFIXES = ("NAME", "DB", "DATABASE", "DBNAME")


def is_postgres(service: Service) -> bool:
    """Whether the service runs a PostgreSQL image (by name)."""
    return bool(service.image and POSTGRES_IMAGE.search(service.image))


def container_ports(service: Service) -> set[int]:
    """The ports the service probably listens on."""
    ports = declared_ports(service)
    if is_postgres(service):
        ports.add(service.command_port or POSTGRES_DEFAULT_PORT)
        pgport = service.environment.get("PGPORT")
        if pgport and pgport.isdigit():
            ports.add(int(pgport))
    return ports


def customization(service: Service) -> tuple[str, str] | None:
    """What may make a PostgreSQL service behave differently from the official image.

    Returns the field that shows it and a description, or None.
    """
    if service.has_build:
        return "has_build", "builds its own image"
    if not _OFFICIAL_IMAGE.match(service.image or ""):
        return "image", "uses an image that is not the official postgres image"
    if service.runs_other_program:
        return "runs_other_program", "has its own command or entrypoint"
    return None


@dataclass(frozen=True)
class Client:
    """How one service connects to one PostgreSQL service."""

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


@dataclass(frozen=True)
class Server:
    """What the PostgreSQL service is configured to create."""

    service: Service

    @property
    def user(self) -> str | None:
        """None if it is in a file, which is not read."""
        if self.service.environment.get("POSTGRES_USER_FILE"):
            return None
        return self.service.environment.get("POSTGRES_USER") or DEFAULT_USER

    @property
    def database(self) -> str | None:
        """None if it is in a file, or is named like such a user."""
        if self.service.environment.get("POSTGRES_DB_FILE"):
            return None
        return self.service.environment.get("POSTGRES_DB") or self.user

    def has(self, variable: str) -> bool:
        return self.service.environment.get(variable) is not None

    @property
    def password_label(self) -> str | None:
        return self.service.secret_labels.get("POSTGRES_PASSWORD")

    @property
    def sets_auth_method(self) -> bool:
        # The value (trust, md5, ...) is redacted, because the key contains
        # "auth"; any value means the default password check may not apply.
        return bool(self.service.environment.get("POSTGRES_HOST_AUTH_METHOD"))


def find_clients(project: ComposeProject) -> list[Client]:
    """Every connection from a service to a PostgreSQL service."""
    services = {service.name: service for service in project.services}
    clients = []
    for ref in find_host_references(project.services):
        target = services.get(ref.target or "")
        if target is None or ref.target == ref.source or not is_postgres(target):
            continue
        source = services[ref.source]
        value = source.environment.get(ref.variable) or ""
        # SQLAlchemy adds the driver, as in `postgresql+asyncpg`.
        scheme = (ref.scheme or "").partition("+")[0]
        if scheme in _URL_SCHEMES and not value.lower().startswith("jdbc:"):
            # A label belongs to the first URL of a value.
            has_label = ref.variable in source.secret_labels and value.count("://") == 1
            clients.append(
                Client(
                    source=ref.source,
                    target=target.name,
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
                    target=target.name,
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


@dataclass(frozen=True)
class Logins:
    """The names that services are configured to use on one PostgreSQL service."""

    users: frozenset[str]
    databases: frozenset[str]
    has_hidden_user: bool  # redacted, because it may be a token


def configured_logins(project: ComposeProject, target: str) -> Logins:
    """What the clients of ``target`` log in with, whatever driver their URLs name."""
    refs = [ref for ref in find_host_references(project.services) if ref.target == target]
    clients = [client for client in find_clients(project) if client.target == target]
    # A `*_HOST` reference has no names itself, but its client does.
    logins = {(ref.user, ref.database) for ref in refs if ref.scheme}
    logins |= {(client.user, client.database) for client in clients}
    # Without a database, PostgreSQL uses the one named like the user.
    databases = {database or user for user, database in logins}
    hidden = any(ref.scheme and ref.has_login and not ref.user for ref in refs)
    return Logins(
        users=frozenset(user for user, _ in logins if user),
        databases=frozenset(database for database in databases if database),
        has_hidden_user=hidden,
    )


# --- SD106 -------------------------------------------------------------------------


def credential_mismatch(project: ComposeProject) -> Iterable[Finding]:
    """SD106: a client's user or password differs from what PostgreSQL creates."""
    services = {service.name: service for service in project.services}
    for client in find_clients(project):
        server = Server(services[client.target])
        if _unjudged(client, server):
            continue
        if _is_other_user(client, server):
            yield Finding(
                rule_id="SD106",
                severity=Severity.WARNING,
                title=f"{client.source} logs in to {client.target} as an unknown user",
                message=(
                    f'{client.source} connects to {client.target} as "{client.user}", but '
                    f'{client.target} only creates the user "{server.user}". The login fails '
                    "unless an init script or an earlier setup created that user."
                ),
                service=client.source,
                hint=f'Use the user "{server.user}", or set POSTGRES_USER on {client.target}.',
                evidence=(
                    _client_evidence(project, client, client.user_variable),
                    _server_evidence(project, server, "POSTGRES_USER"),
                ),
            )
            continue
        password_variable = client.password_variable
        if password_variable is None or not _is_other_password(client, server):
            continue
        # Without a user, the client may log in as one with another password.
        known_user = client.user is not None and server.user is not None
        yield Finding(
            rule_id="SD106",
            severity=Severity.ERROR if known_user else Severity.WARNING,
            title=f"{client.source} uses a different password than {client.target}",
            message=(
                f"{password_variable} in {client.source} and POSTGRES_PASSWORD in "
                f"{client.target} hold different values (compared without revealing them), "
                f"so logging in as {_quoted_user(server)} fails with "
                '"password authentication failed".'
            ),
            service=client.source,
            hint=(
                f"Use the same value in both places, for example one variable from an "
                f"env_file. Note that {client.target} only applies POSTGRES_PASSWORD when its "
                "data directory is first initialized."
                + (
                    ""
                    if known_user
                    else f" Ignore this if {client.source} logs in as another user."
                )
            ),
            evidence=_password_evidence(project, client),
        )


# --- SD107 -------------------------------------------------------------------------


def missing_superuser_password(project: ComposeProject) -> Iterable[Finding]:
    """SD107: the postgres image has no password and no alternative, so it cannot initialize."""
    for service in project.services:
        if not is_postgres(service) or customization(service):
            continue
        password = service.environment.get("POSTGRES_PASSWORD")
        if _has_password(service):
            continue
        empty = password == ""
        declared = "POSTGRES_PASSWORD" in service.environment
        yield Finding(
            rule_id="SD107",
            severity=Severity.WARNING,
            title=f"{service.name} has {'an empty' if empty else 'no'} superuser password",
            message=(
                f"POSTGRES_PASSWORD is {'empty' if empty else 'not set'} on {service.name}. "
                "With an empty data directory, the postgres image refuses to initialize "
                '("superuser password is not specified") and the container exits. An '
                "already-initialized data volume still starts."
            ),
            service=service.name,
            hint=(
                "Set POSTGRES_PASSWORD (check that the variable it is interpolated from is set), "
                "or use POSTGRES_PASSWORD_FILE."
            ),
            evidence=(
                make_evidence(project, "services", service.name, "environment", "POSTGRES_PASSWORD")
                if declared
                else make_evidence(project, "services", service.name, "environment"),
            ),
        )


# --- SD108 -------------------------------------------------------------------------


def database_mismatch(project: ComposeProject) -> Iterable[Finding]:
    """SD108: a client asks for a database PostgreSQL does not create."""
    services = {service.name: service for service in project.services}
    for client in find_clients(project):
        server = Server(services[client.target])
        if _unjudged(client, server) or not _is_other_database(client, server):
            continue
        if _is_other_user(client, server):
            continue  # SD106 already reports the unknown user
        yield Finding(
            rule_id="SD108",
            severity=Severity.WARNING,
            title=f'{client.target} does not create the database "{client.database}"',
            message=(
                f'{client.source} connects to the database "{client.database}", but '
                f'{client.target} only creates "{server.database}". The connection fails '
                '("database does not exist") unless an init script creates it.'
            ),
            service=client.source,
            hint=(f'Use the database "{server.database}", or set POSTGRES_DB on {client.target}.'),
            evidence=(
                _client_evidence(project, client, client.database_variable),
                _server_evidence(project, server, "POSTGRES_DB"),
            ),
        )


# --- SD113 -------------------------------------------------------------------------


def volume_at_old_path(project: ComposeProject) -> Iterable[Finding]:
    """SD113: PostgreSQL 18 or later with a volume where older images keep the data."""
    for service in project.services:
        version = _MAJOR_VERSION.search(service.image or "")
        if version is None or int(version[1]) < 18 or customization(service):
            continue  # without a version in the tag, it may be an older one
        if not service.mounts_old_postgres_path or service.scale == 0:
            continue
        if "PGDATA" in service.environment:
            continue
        yield Finding(
            rule_id="SD113",
            severity=Severity.ERROR,
            title=f"PostgreSQL {version[1]} does not start with this volume",
            message=(
                f"{service.name} has a volume at /var/lib/postgresql/data. From version 18, the "
                "postgres image keeps its data in another folder, and stops when something is "
                "mounted at the old one."
            ),
            service=service.name,
            hint=(
                "For a new volume, mount it at /var/lib/postgresql. If it already has data from "
                "an older version, go back to that version and make a backup first: another path "
                "does not upgrade the data."
            ),
            evidence=(
                make_evidence(project, "services", service.name, "image"),
                make_evidence(project, "services", service.name, "mounts_old_postgres_path"),
            ),
        )


# --- What is not judged ------------------------------------------------------------


def unchecked_logins(project: ComposeProject) -> Iterable[UncheckedConnection]:
    """Logins that do not match a server which may have been set up differently."""
    services = {service.name: service for service in project.services}
    for client in find_clients(project):
        server = Server(services[client.target])
        cause = _unjudged(client, server)
        if cause is None:
            continue
        field, description = cause
        rule_id: Literal["SD106", "SD108"] = "SD106"
        evidence: tuple[EvidenceRef, ...]
        if _is_other_user(client, server):
            what = f'logs in to {client.target} as "{client.user}"'
            evidence = (_client_evidence(project, client, client.user_variable),)
        elif _is_other_database(client, server):
            rule_id = "SD108"
            what = f'uses the database "{client.database}" on {client.target}'
            evidence = (_client_evidence(project, client, client.database_variable),)
        else:
            what = f"uses a different password than POSTGRES_PASSWORD on {client.target}"
            evidence = _password_evidence(project, client)
        yield UncheckedConnection(
            service=client.source,
            variable=client.via,
            host=client.host,
            port=client.port,
            rule_id=rule_id,
            reason="customized_postgres",
            message=f"{client.source} {what}. {client.target} {description}, so that may be right.",
            hint=f"Check it against what {client.target} creates.",
            evidence=(*evidence, make_evidence(project, "services", client.target, field)),
        )


def unjudged_servers(project: ComposeProject) -> tuple[str, ...]:
    """PostgreSQL services without a password whose image may not need one."""
    return tuple(
        service.name
        for service in project.services
        if is_postgres(service)
        and not service.runs_other_program
        and customization(service)
        and not _has_password(service)
    )


RULES = (
    credential_mismatch,
    missing_superuser_password,
    database_mismatch,
    volume_at_old_path,
)


# --- Helpers -----------------------------------------------------------------------


def _has_password(service: Service) -> bool:
    """Whether the server has a password, or a setting that replaces it."""
    names = ("POSTGRES_PASSWORD", "POSTGRES_PASSWORD_FILE", "POSTGRES_HOST_AUTH_METHOD")
    return any(service.environment.get(name) for name in names)


def _is_other_user(client: Client, server: Server) -> bool:
    return bool(client.user and server.user and client.user != server.user)


def _is_other_database(client: Client, server: Server) -> bool:
    return bool(
        client.database
        and server.database
        and client.database != server.database
        and client.database not in _BUILT_IN_DATABASES
    )


def _is_other_password(client: Client, server: Server) -> bool:
    if server.sets_auth_method or server.has("POSTGRES_PASSWORD_FILE"):
        return False  # another auth method, or the password is not visible
    return bool(
        client.password_label
        and server.password_label
        and client.password_label != server.password_label
    )


def _unjudged(client: Client, server: Server) -> tuple[str, str] | None:
    """Why a login that does not match may be right: a field of the server, and a text."""
    other_name = _is_other_user(client, server) or _is_other_database(client, server)
    if other_name or _is_other_password(client, server):
        cause = customization(server.service)
        if cause:
            return cause
    # Scripts add users and databases. They hardly ever change the first password.
    if other_name and server.service.has_init_scripts:
        return "has_init_scripts", "has init scripts"
    return None


def _quoted_user(server: Server) -> str:
    return "the user in POSTGRES_USER_FILE" if server.user is None else f'"{server.user}"'


def _sibling(service: Service, prefix: str, suffixes: tuple[str, ...]) -> str | None:
    """The `<prefix>_<suffix>` variable of the service, in any case."""
    wanted = {f"{prefix}_{suffix}".upper() for suffix in suffixes}
    return next((name for name in sorted(service.environment) if name.upper() in wanted), None)


def _client_evidence(project: ComposeProject, client: Client, variable: str | None) -> EvidenceRef:
    # The value is in the URL itself, or in the sibling variable.
    return make_evidence(project, "services", client.source, "environment", variable or client.via)


def _password_evidence(project: ComposeProject, client: Client) -> tuple[EvidenceRef, ...]:
    # The labels, never the values.
    variable = client.password_variable or client.via
    return (
        make_evidence(project, "services", client.source, "secret_labels", variable),
        make_evidence(project, "services", client.target, "secret_labels", "POSTGRES_PASSWORD"),
    )


def _server_evidence(project: ComposeProject, server: Server, variable: str) -> EvidenceRef:
    # The default applies when the variable is not set; cite the whole
    # environment, which shows that it is missing.
    name = server.service.name
    if server.has(variable):
        return make_evidence(project, "services", name, "environment", variable)
    return make_evidence(project, "services", name, "environment")
