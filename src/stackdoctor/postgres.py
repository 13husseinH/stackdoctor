"""PostgreSQL configuration rules (SD106-SD108).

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
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from stackdoctor.dependencies import find_host_references
from stackdoctor.evidence import make_evidence
from stackdoctor.models import ComposeProject, EvidenceRef, Finding, Service, Severity
from stackdoctor.redaction import REDACTED

POSTGRES_IMAGE = re.compile(r"(^|/)postgres([:@]|$)")
DEFAULT_USER = "postgres"

_URL_PARTS = re.compile(
    r"^(?P<scheme>postgres(?:ql)?)://(?:(?P<user>[^:@/\s]*)(?::[^@/\s]*)?@)?"
    r"[^/?#\s]*(?:/(?P<database>[^/?#\s]*))?",
    re.IGNORECASE,
)
_HOST_SUFFIX = re.compile(r"_(?:HOST|ADDR|ADDRESS)$", re.IGNORECASE)
_USER_SUFFIXES = ("USER", "USERNAME")
_PASSWORD_SUFFIXES = ("PASSWORD", "PASS", "PASSWD", "PWD")
_DATABASE_SUFFIXES = ("NAME", "DB", "DATABASE", "DBNAME")


def is_postgres(service: Service) -> bool:
    """Whether the service runs the official PostgreSQL image (by name)."""
    return bool(service.image and POSTGRES_IMAGE.search(service.image))


@dataclass(frozen=True)
class Client:
    """How one service connects to one PostgreSQL service."""

    source: str
    target: str
    via: str  # the URL or *_HOST variable
    user: str | None
    user_variable: str | None  # None when the user is part of the URL
    password_variable: str | None
    database: str | None
    database_variable: str | None


@dataclass(frozen=True)
class Server:
    """What the PostgreSQL service is configured to create."""

    service: Service

    @property
    def user(self) -> str:
        return self.service.environment.get("POSTGRES_USER") or DEFAULT_USER

    @property
    def database(self) -> str:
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
        url = _URL_PARTS.match(value)
        if url:
            clients.append(
                Client(
                    source=ref.source,
                    target=target.name,
                    via=ref.variable,
                    # Redaction removes a user given without a password (it may
                    # be a token); the user is then unknown.
                    user=url["user"] if url["user"] and url["user"] != REDACTED else None,
                    user_variable=None,
                    password_variable=ref.variable
                    if ref.variable in source.secret_labels
                    else None,
                    database=url["database"] or None,
                    database_variable=None,
                )
            )
        elif ref.scheme is None and _HOST_SUFFIX.search(ref.variable):
            prefix = _HOST_SUFFIX.sub("", ref.variable)
            user_variable = _sibling(source, prefix, _USER_SUFFIXES)
            database_variable = _sibling(source, prefix, _DATABASE_SUFFIXES)
            clients.append(
                Client(
                    source=ref.source,
                    target=target.name,
                    via=ref.variable,
                    user=source.environment.get(user_variable) if user_variable else None,
                    user_variable=user_variable,
                    password_variable=_sibling(source, prefix, _PASSWORD_SUFFIXES),
                    database=source.environment.get(database_variable)
                    if database_variable
                    else None,
                    database_variable=database_variable,
                )
            )
    return clients


# --- SD106 -------------------------------------------------------------------------


def credential_mismatch(project: ComposeProject) -> Iterable[Finding]:
    """SD106: a client's user or password differs from what PostgreSQL creates."""
    services = {service.name: service for service in project.services}
    for client in find_clients(project):
        server = Server(services[client.target])
        if client.user and client.user != server.user:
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
        if server.sets_auth_method or server.has("POSTGRES_PASSWORD_FILE"):
            continue  # another auth method, or the password is not visible
        password_variable = client.password_variable
        if password_variable is None:
            continue
        client_label = services[client.source].secret_labels.get(password_variable)
        server_label = server.password_label
        if client_label is None or server_label is None or client_label == server_label:
            continue
        yield Finding(
            rule_id="SD106",
            severity=Severity.ERROR,
            title=f"{client.source} uses a different password than {client.target}",
            message=(
                f"{password_variable} in {client.source} and POSTGRES_PASSWORD in "
                f"{client.target} hold different values (compared without revealing them), "
                f'so logging in as "{server.user}" fails with "password authentication '
                'failed".'
            ),
            service=client.source,
            hint=(
                f"Use the same value in both places, for example one variable from an "
                f"env_file. Note that {client.target} only applies POSTGRES_PASSWORD when its "
                "data directory is first initialized."
            ),
            evidence=(
                make_evidence(
                    project, "services", client.source, "secret_labels", password_variable
                ),
                make_evidence(
                    project, "services", client.target, "secret_labels", "POSTGRES_PASSWORD"
                ),
            ),
        )


# --- SD107 -------------------------------------------------------------------------


def missing_superuser_password(project: ComposeProject) -> Iterable[Finding]:
    """SD107: the postgres image has no password and no alternative, so it cannot initialize."""
    for service in project.services:
        if not is_postgres(service):
            continue
        password = service.environment.get("POSTGRES_PASSWORD")
        alternatives = ("POSTGRES_PASSWORD_FILE", "POSTGRES_HOST_AUTH_METHOD")
        if password or any(service.environment.get(v) for v in alternatives):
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
        if not client.database or client.database == server.database:
            continue
        if client.user and client.user != server.user:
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


RULES = (credential_mismatch, missing_superuser_password, database_mismatch)


# --- Helpers -----------------------------------------------------------------------


def _sibling(service: Service, prefix: str, suffixes: tuple[str, ...]) -> str | None:
    """The `<prefix>_<suffix>` variable of the service, in any case."""
    wanted = {f"{prefix}_{suffix}".upper() for suffix in suffixes}
    return next((name for name in sorted(service.environment) if name.upper() in wanted), None)


def _client_evidence(project: ComposeProject, client: Client, variable: str | None) -> EvidenceRef:
    # The value is in the URL itself, or in the sibling variable.
    return make_evidence(project, "services", client.source, "environment", variable or client.via)


def _server_evidence(project: ComposeProject, server: Server, variable: str) -> EvidenceRef:
    # The default applies when the variable is not set; cite the whole
    # environment, which shows that it is missing.
    name = server.service.name
    if server.has(variable):
        return make_evidence(project, "services", name, "environment", variable)
    return make_evidence(project, "services", name, "environment")
