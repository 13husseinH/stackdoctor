"""Logins to MySQL, MariaDB and RabbitMQ (SD115).

On their first start, the official images create the users that their variables name. What
those are was tried on real containers:

- MySQL and MariaDB create `root`, and `MYSQL_USER` if `MYSQL_PASSWORD` is set too. MariaDB
  also reads `MARIADB_USER` and so on, which win over the names of MySQL.
- RabbitMQ creates one user. Its name and password are `guest` where they are not set.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from stackdoctor.clients import (
    Client,
    client_evidence,
    find_clients,
    official_image,
    password_evidence,
    server_evidence,
)
from stackdoctor.evidence import make_evidence
from stackdoctor.models import (
    ComposeProject,
    Finding,
    Service,
    Severity,
    UncheckedConnection,
)

_DATABASES = frozenset({"mysql", "mariadb"})
_SCHEMES = {
    "mysql": frozenset({"mysql", "mysql2", "mariadb"}),
    "mariadb": frozenset({"mysql", "mysql2", "mariadb"}),
    "rabbitmq": frozenset({"amqp", "amqps", "pyamqp"}),
}
# Files that these name can set other users.
_RABBITMQ_CONFIGURATION = (
    "RABBITMQ_CONFIG_FILE",
    "RABBITMQ_CONFIG_FILES",
    "RABBITMQ_CONF_ENV_FILE",
)


@dataclass(frozen=True)
class _Server:
    """What the image creates."""

    # The variable with the password of each user, or None if it cannot be compared.
    users: dict[str, str | None]
    user_variable: str
    password_variable: str
    # Whether these are all users. Not if a name is in a file, which is not read.
    complete: bool = True


def rejected_login(project: ComposeProject) -> Iterable[Finding]:
    """SD115: a client's user or password differs from what the server creates."""
    services = {service.name: service for service in project.services}
    for client, server in _mismatches(project):
        service = services[client.target]
        if _customization(client, server, service):
            continue
        if client.user in server.users:
            yield _other_password(project, client, server)
        else:
            yield _unknown_user(project, client, server, service)


def unchecked_server_logins(project: ComposeProject) -> Iterable[UncheckedConnection]:
    """Logins that do not match a server which may have been set up differently."""
    services = {service.name: service for service in project.services}
    for client, server in _mismatches(project):
        cause = _customization(client, server, services[client.target])
        if cause is None:
            continue
        path, description = cause
        variable = server.users.get(client.user or "")
        if variable:
            what = f"uses a different password than {variable} on {client.target}"
            evidence = password_evidence(project, client, variable)
        else:
            what = f'logs in to {client.target} as "{client.user}"'
            evidence = (client_evidence(project, client, client.user_variable),)
        yield UncheckedConnection(
            service=client.source,
            variable=client.via,
            host=client.host,
            port=client.port,
            rule_id="SD115",
            reason="customized_server",
            message=f"{client.source} {what}. {client.target} {description}, so that may be right.",
            hint=f"Check it against the users that {client.target} creates.",
            evidence=(*evidence, make_evidence(project, "services", client.target, *path)),
        )


def password_variable(service: Service, user: str) -> str | None:
    """The variable with the password of a user that the image creates. None if unsure."""
    image = official_image(service)
    if image not in _SCHEMES or _own_setup(service):
        return None
    server = _rabbitmq(service) if image == "rabbitmq" else _database(service, image)
    return server.users.get(user)


def _mismatches(project: ComposeProject) -> Iterable[tuple[Client, _Server]]:
    """Every client whose user or password is not one that its server creates."""
    services = {service.name: service for service in project.services}
    for image, schemes in _SCHEMES.items():
        servers = {name for name, s in services.items() if official_image(s) == image}
        for client in find_clients(project, servers, schemes):
            if not client.user:
                continue  # it may be any user
            service = services[client.target]
            server = _rabbitmq(service) if image == "rabbitmq" else _database(service, image)
            if client.user not in server.users:
                if server.complete:
                    yield client, server
                continue
            variable = server.users[client.user]
            label = service.secret_labels.get(variable or "")
            if label and client.password_label and label != client.password_label:
                yield client, server


def _rabbitmq(service: Service) -> _Server:
    user, password = "RABBITMQ_DEFAULT_USER", "RABBITMQ_DEFAULT_PASS"
    return _Server(
        users={service.environment.get(user) or "guest": password},
        user_variable=user,
        password_variable=password,
        complete=not service.environment.get(f"{user}_FILE"),
    )


def _database(service: Service, image: str) -> _Server:
    prefixes = ("MARIADB", "MYSQL") if image == "mariadb" else ("MYSQL",)

    def is_set(*names: str) -> bool:
        return any(service.environment.get(f"{p}_{name}") for p in prefixes for name in names)

    def variable(name: str) -> str:
        """The variable that the image reads. The first one, if none is set."""
        names = [f"{prefix}_{name}" for prefix in prefixes]
        return next((n for n in names if service.environment.get(n)), names[0])

    # With these, the password is unknown, or root cannot log in from another container.
    root_differs = is_set("ROOT_PASSWORD_FILE", "ROOT_PASSWORD_HASH", "ROOT_PASSWORD_HASH_FILE")
    root_differs |= is_set("RANDOM_ROOT_PASSWORD", "ROOT_HOST_FILE")
    root_differs |= (service.environment.get(variable("ROOT_HOST")) or "%") != "%"
    users = {"root": None if root_differs else variable("ROOT_PASSWORD")}

    name = service.environment.get(variable("USER"))
    from_elsewhere = is_set("PASSWORD_FILE", "PASSWORD_HASH", "PASSWORD_HASH_FILE")
    if name and (from_elsewhere or is_set("PASSWORD")):
        users.setdefault(name, None if from_elsewhere else variable("PASSWORD"))
    return _Server(
        users=users,
        user_variable=variable("USER"),
        password_variable=variable("PASSWORD"),
        complete=not is_set("USER_FILE", "REPLICATION_USER", "REPLICATION_USER_FILE"),
    )


def _customization(
    client: Client, server: _Server, service: Service
) -> tuple[tuple[str, ...], str] | None:
    """Why a login that does not match may be right: what shows it, and a text."""
    # Scripts add users. They hardly ever change the first password.
    if (
        official_image(service) in _DATABASES
        and service.has_init_scripts
        and client.user not in server.users
    ):
        return _own_setup(service) or (("has_init_scripts",), "has init scripts")
    return _own_setup(service)


def _own_setup(service: Service) -> tuple[tuple[str, ...], str] | None:
    """What may make the server ignore its variables: what shows it, and a text."""
    if service.has_build:
        return ("has_build",), "builds its own image"
    if service.runs_other_program:
        return ("runs_other_program",), "has its own command or entrypoint"
    if official_image(service) == "rabbitmq":
        if service.mounts_rabbitmq_config:
            return ("mounts_rabbitmq_config",), "has its own configuration"
        for variable in _RABBITMQ_CONFIGURATION:
            if service.environment.get(variable):
                return ("environment", variable), "has its own configuration"
    return None


def _unknown_user(
    project: ComposeProject, client: Client, server: _Server, service: Service
) -> Finding:
    names = " and ".join(f'"{user}"' for user in server.users)
    created = f"the user{'s' if len(server.users) > 1 else ''} {names}"
    is_database = official_image(service) in _DATABASES
    if client.user == service.environment.get(server.user_variable):
        why = f"{server.user_variable} has no effect without {server.password_variable}. "
        hint = f"Set {server.password_variable} on {client.target}."
    else:
        why = ""
        both = f"{server.user_variable} and {server.password_variable}"
        setting = both if is_database else server.user_variable
        choice = "one of the users" if len(server.users) > 1 else "the user"
        hint = f"Use {choice} {names}, or set {setting} on {client.target}."
    other = "an init script or an earlier setup" if is_database else "an earlier setup"
    return Finding(
        rule_id="SD115",
        severity=Severity.WARNING,
        title=f"{client.source} logs in to {client.target} as an unknown user",
        message=(
            f'{client.source} connects to {client.target} as "{client.user}", but '
            f"{client.target} only creates {created}. {why}The login fails unless {other} "
            "created that user."
        ),
        service=client.source,
        hint=f"{hint} {_first_start(client)}",
        evidence=(
            client_evidence(project, client, client.user_variable),
            server_evidence(project, service, server.user_variable),
        ),
    )


def _other_password(project: ComposeProject, client: Client, server: _Server) -> Finding:
    variable = server.users[client.user or ""] or ""
    return Finding(
        rule_id="SD115",
        severity=Severity.ERROR,
        title=f"{client.source} uses a different password than {client.target}",
        message=(
            f"{client.password_variable} in {client.source} and {variable} in {client.target} "
            "hold different values (compared without revealing them), so logging in as "
            f'"{client.user}" fails.'
        ),
        service=client.source,
        hint=(
            "Use the same value in both places, for example one variable from an env_file. "
            + _first_start(client)
        ),
        evidence=password_evidence(project, client, variable),
    )


def _first_start(client: Client) -> str:
    return (
        f"Note that {client.target} only applies these variables when its data directory is "
        "first initialized."
    )
