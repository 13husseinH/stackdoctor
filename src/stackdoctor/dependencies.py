"""Dependency mapping for discovered Compose projects.

Declared dependencies come from Compose relationships (`depends_on`, `links`,
`network_mode: service:<name>`). Inferred dependencies come from environment
variables that name another service: connection URLs anywhere in a value,
connection strings (`Host=db;Port=5432`), lists of Kafka brokers, and `*_HOST`,
`*_ADDR` and similar variables (with an optional matching `*_PORT`).

Everything here works on the already-redacted model. Redaction keeps URL hosts
and ports, so most references survive; a value that was fully redacted (for
example under a `*_DSN` key) is simply not analyzed.

`find_host_references` is also the input for the validation rules: it reports
every host a service refers to, including hosts that match no service.
"""

import ipaddress
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, NamedTuple
from urllib.parse import unquote

from stackdoctor.models import Dependency, Service
from stackdoctor.redaction import REDACTED

# "empty": a URL with a login and a port, but no host.
HostCategory = Literal["service", "loopback", "ip", "external", "unknown", "empty"]

# scheme://[userinfo@]host[:port]. Hosts are parsed by hand because
# urllib.parse treats "[REDACTED]" in the userinfo as a malformed IPv6 address.
# Every part is possessive (`+`): the user name before a missing host must never
# be tried as the host itself. Neither is a name followed by a hidden value.
# A host in a template (`http://{name}`) is not a name. Further hosts follow
# after commas, as in `mongodb://a:27017,b:27017/x`.
_HOST_IN_URL = r"""(?:\[[0-9A-Fa-f:.]+\]|[^:/\s?#@\[\],;"'`<>(){}]++)(?![{<(])"""
_URL = re.compile(
    rf"""(?P<scheme>(?<![A-Za-z0-9_+.\-])[A-Za-z][A-Za-z0-9+.\-]*+)://
        (?P<login>[^/\s?\#]*@)?+
        (?P<host>{_HOST_IN_URL})
        (?::(?P<port>\d{{1,5}}))?+(?!:?\[REDACTED)
        (?P<more>(?:,(?![A-Za-z][A-Za-z0-9+.\-]*://){_HOST_IN_URL}(?::\d{{1,5}})?+)*+)""",
    re.VERBOSE,
)
# A login and a port with nothing between them, as in `redis://u:p@${UNSET}:6379`.
_URL_WITHOUT_HOST = re.compile(
    r"(?P<scheme>(?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]*+)://[^/\s?#]*@:(?P<port>\d{1,5})(?=[/?#\s]|$)"
)
# In a list of web addresses (`http://a,b`), what follows a comma can be anything.
WEB_SCHEMES = frozenset({"http", "https", "ws", "wss"})
# A bare "host" or "host:port" value.
_HOST_PORT = re.compile(r"(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_.\-]+)(?::(?P<port>\d{1,5}))?")
# The first part of a URL's path: for PostgreSQL, the database.
_URL_PATH = re.compile(r"/([^/?#\s,;\"'`<>]+)")
# The hosts after the first one in a URL.
_HOST_AND_PORT = re.compile(r",(\[[0-9A-Fa-f:.]+\]|[^:,]+)(?::(\d{1,5}))?")
_PORT_SPEC = re.compile(r"^(?P<start>\d{1,5})(?:-(?P<end>\d{1,5}))?(?:/\w+)?$")
# Keys whose value is a host or host:port. A bare `HOST`, and keys that name a
# bind or listen address, describe where a server listens, not what it calls.
# `MARIADB_ROOT_HOST` says from where root may log in.
_HOST_KEY = re.compile(r"^(?P<prefix>.+)(?<!_ROOT)_(?:HOST|ADDR|ADDRESS)$")
# Names that can be a host only with a login next to it, and that are surely one only
# for a database, a mail server or a broker: `APP_SERVER=gunicorn` is a program, and a
# `*_HOSTNAME` is often the service's own name.
_KNOWN_SERVER = re.compile(
    r"DB(?![A-Z])|DATABASE|SQL|MARIA|POSTGRES|MONGO|REDIS|SMTP|MAIL|LDAP|MQTT|AMQP|RABBIT"
)
_SERVER_KEY = re.compile(r"^(?P<prefix>.+)_(?P<kind>SERVER|BROKER|HOSTNAME)$")
# Addresses to start from, always with a port, as in `kafka-1:9092,kafka-2:9092`.
_BROKERS_KEY = re.compile(
    r"(?:^|[_.\-])(?:BOOTSTRAP[_.\-]?SERVERS?|BROKERS?|BROKER_?LIST|BROKER_?CONNECT"
    r"|ZOOKEEPER_?CONNECT)$"
)
# The ports have four digits or more: `rabbitmq:3` is an image.
_BROKERS = re.compile(r"[\w.\-]+:\d{4,5}(?:\s*,\s*[\w.\-]+:\d{4,5})*(?:/[\w./\-]*)?")
# Settings in a connection string for .NET (`Host=db;Database=x`) or PostgreSQL
# (`host=db dbname=x`). It needs a host and one of the others.
_HOST_SETTINGS = frozenset({"host", "server", "data source", "datasource"})
_OTHER_SETTINGS = frozenset(
    {"port", "database", "dbname", "initial catalog", "user", "username", "user id", "userid"}
    | {"uid", "password", "pwd", "integrated security", "trusted_connection"}
)
# `Data Source=x` can also be a file (SQLite) or a name in an Oracle file. With one
# of these, it is SQL Server.
_SQL_SERVER_SETTINGS = frozenset(
    {"initial catalog", "integrated security", "trusted_connection", "encrypt"}
    | {"trustservercertificate", "multipleactiveresultsets"}
)
_FILE_SETTINGS = frozenset({"mode", "cache"})
_SPACED_SETTING = re.compile(r"\s*(\w+)\s*=\s*('(?:[^'\\]|\\.)*+'|[^\s';]*+)(?=\s|$)")
_SETTING_HOST = re.compile(r"(?:tcp:)?([^:\\]+)(?:\\[^:]*)?(?::(\d{1,5}))?")
MAX_CONNECTION_STRING = 2000
_BIND_WORDS = ("BIND", "LISTEN", "ADVERTISED")
# Variables next to `<prefix>_HOST` that hold its login: `<prefix>_USER`, ...
USER_SUFFIXES = ("USER", "USERNAME")
PASSWORD_SUFFIXES = ("PASSWORD", "PASS", "PASSWD", "PWD")
# Variables known to hold the server's own listen URLs, not targets it calls.
_LISTEN_URL_VARIABLES = frozenset(
    {"ASPNETCORE_URLS", "ASPNETCORE_HTTP_URLS", "ASPNETCORE_HTTPS_URLS"}
)
# What a host must look like to be a DNS name. Wildcard listen hosts such as
# `+` and `*` (http://+:8000 in ASP.NET) are not names of anything.
_DNS_NAME = re.compile(r"^[a-z0-9_](?:[a-z0-9_.\-]*[a-z0-9_])?$")
# Values of a bare `*_HOST` that are settings (`TRUST_HOST=true`), not hosts.
_NOT_A_HOST = re.compile(r"true|false|yes|no|on|off|none|null|\d+|0x[0-9a-f]+", re.IGNORECASE)
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


# How a host was written. "plain": a URL or a `*_HOST`. "string": a connection string.
# "brokers": a list of brokers. "guess": something that is often no host at all, so no
# rule reports it.
HostForm = Literal["plain", "string", "brokers", "guess"]


@dataclass(frozen=True)
class HostReference:
    """A host named in one environment variable of one service."""

    source: str
    variable: str
    host: str
    port: int | None
    scheme: str | None
    category: HostCategory
    target: str | None = None  # the matching service, when category == "service"
    # Whether a user or password comes with it: in the URL, or in a matching
    # variable such as DB_USER for DB_HOST.
    has_login: bool = False
    # Whether the service maps the name itself (`extra_hosts`, `external_links`), so
    # it does not ask Compose's DNS for it.
    mapped: bool = False
    # From a URL, decoded. None if not given, or if redaction hides the user.
    user: str | None = None
    database: str | None = None
    form: HostForm = "plain"


class _Host(NamedTuple):
    """A host as it is written in a value."""

    host: str
    port: int | None
    scheme: str | None = None
    has_login: bool = False
    user: str | None = None
    database: str | None = None
    form: HostForm = "plain"


def find_host_references(services: Sequence[Service]) -> tuple[HostReference, ...]:
    """Return every host referenced from the services' environment variables."""
    by_name = {service.name: service for service in services}
    known = _service_names(services)
    references: list[HostReference] = []
    for service in services:
        owner = by_name[network_owner(by_name, service.name)]
        links = link_names(service)
        mapped = {name for s in (service, owner) for name in (*s.extra_hosts, *s.external_links)}
        for variable, value in sorted(service.environment.items()):
            if not value or value == REDACTED:
                continue
            for found in _hosts_in(variable, value, service.environment):
                host = found.host
                target = links.get(host) or _answering(known.get(host, ()), owner)
                references.append(
                    HostReference(
                        source=service.name,
                        variable=variable,
                        host=host,
                        port=found.port,
                        scheme=found.scheme,
                        category="service" if target else _classify(host),
                        target=target,
                        has_login=found.has_login,
                        mapped=host in mapped,
                        user=found.user,
                        database=found.database,
                        form=found.form,
                    )
                )
    return tuple(references)


def network_owner(services: Mapping[str, Service], name: str) -> str:
    """The service whose network ``name`` uses: its own, or the one that a chain
    of `network_mode: service:<x>` ends at."""
    seen: set[str] = set()
    while name not in seen:
        seen.add(name)
        target = (services[name].network_mode or "").partition("service:")[2]
        if target in services:
            name = target
    return name


def declared_ports(service: Service) -> set[int]:
    """The container ports in a service's `ports` and `expose`."""
    ports = {mapping.target for mapping in service.ports}
    for spec in service.expose:
        match = _PORT_SPEC.match(spec)
        if match:
            start = int(match["start"])
            ports.update(range(start, int(match["end"] or start) + 1))
    return ports


def listens_on(service: Service, port: int | None) -> bool:
    """Whether a variable such as `KAFKA_LISTENERS` says that the service listens on a port."""
    return port is not None and any(
        value and is_listen_variable(variable) and re.search(rf":{port}(?!\d)", value)
        for variable, value in service.environment.items()
    )


def names_its_listeners(service: Service) -> bool:
    """Whether a variable says on which ports the service listens."""
    return any(
        value and is_listen_variable(variable) and re.search(r":\d", value)
        for variable, value in service.environment.items()
    )


def names_only_outside_hosts(variable: str, value: str) -> bool | None:
    """Whether every host in a value is outside the project. None if there is no host."""
    categories = {_classify(host) for host, *_ in _hosts_in(variable, value, {})}
    return categories <= {"external", "ip"} if categories else None


def names_a_host(variable: str, value: str) -> bool:
    """Whether a value has a host in it that `find_host_references` would read."""
    return any(True for _ in _hosts_in(variable, value, {}))


def is_listen_variable(variable: str) -> bool:
    """Whether a variable says where the service itself listens, not what it calls."""
    upper = variable.upper()
    return upper in _LISTEN_URL_VARIABLES or any(word in upper for word in _BIND_WORDS)


def map_dependencies(services: Sequence[Service]) -> tuple[Dependency, ...]:
    """Build the declared and inferred dependencies between services."""
    known = {service.name for service in services}
    found: set[Dependency] = set()
    for service in services:
        for dependency in service.depends_on:
            found.add(
                Dependency(
                    source=service.name,
                    target=dependency.service,
                    kind="declared",
                    via="depends_on",
                    condition=dependency.condition,
                )
            )
        for link in service.links:
            target = link.partition(":")[0]
            if target in known:
                found.add(
                    Dependency(source=service.name, target=target, kind="declared", via="links")
                )
        shared = _network_mode_service(service)
        if shared in known:
            found.add(
                Dependency(source=service.name, target=shared, kind="declared", via="network_mode")
            )
    for reference in find_host_references(services):
        if reference.target is not None and reference.target != reference.source:
            found.add(
                Dependency(
                    source=reference.source,
                    target=reference.target,
                    kind="inferred",
                    via="environment",
                    variable=reference.variable,
                    scheme=reference.scheme,
                    port=reference.port,
                )
            )
    return tuple(
        sorted(
            found, key=lambda d: (d.source, d.target, d.kind, d.via, d.variable or "", d.port or 0)
        )
    )


def _network_mode_service(service: Service) -> str | None:
    mode = service.network_mode or ""
    return mode.removeprefix("service:") if mode.startswith("service:") else None


# A service that answers to a name, and the networks where it does.
_Answer = tuple[str, frozenset[str]]


def _service_names(services: Sequence[Service]) -> dict[str, list[_Answer]]:
    """Map every DNS name (lowercased) to the services that answer to it."""
    names: dict[str, list[_Answer]] = {}
    for service in services:
        everywhere = frozenset(service.networks)
        answers = [
            (name, everywhere) for name in (service.name, service.container_name, service.hostname)
        ]
        for network, aliases in service.network_aliases.items():
            answers += [(alias, frozenset({network})) for alias in aliases]
        for name, networks in answers:
            if name:
                names.setdefault(name.lower(), []).append((service.name, networks))
    return names


def _answering(answers: Sequence[_Answer], source: Service) -> str | None:
    """The service that answers ``source``: one on a common network if there is any."""
    shared = [name for name, networks in answers if not networks.isdisjoint(source.networks)]
    return next(iter([*shared, *(name for name, _ in answers)]), None)


def link_names(service: Service) -> dict[str, str]:
    names: dict[str, str] = {}
    for link in service.links:
        target, _, alias = link.partition(":")
        names[(alias or target).lower()] = target
    return names


def _hosts_in(variable: str, value: str, environment: Mapping[str, str | None]) -> Iterable[_Host]:
    """Yield each host named in one variable.

    Variables that configure where the service itself listens (bind/listen
    variables, `ASPNETCORE_URLS`) are skipped, and so are hosts that cannot be
    DNS names or IP addresses, such as the wildcard `+`.
    """
    if is_listen_variable(variable):
        return
    urls = list(_URL.finditer(value))
    for match in urls:
        scheme = match["scheme"].lower()
        more = "" if scheme in WEB_SCHEMES else match["more"]
        first = (match["host"], match["port"])
        for name, port in (first, *_HOST_AND_PORT.findall(more)):
            host = _clean_host(name)
            if _is_host(host):
                user = (match["login"] or "")[:-1].partition(":")[0]
                path = _URL_PATH.match(value, match.end())
                yield _Host(
                    host,
                    _port(port),
                    scheme,
                    has_login=bool(match["login"]),
                    user=_decoded(user) if user and user != REDACTED else None,
                    database=_decoded(path[1]) if path else None,
                )
    empty = list(_URL_WITHOUT_HOST.finditer(value))
    for match in empty:
        yield _Host("", _port(match["port"]), match["scheme"].lower(), has_login=True)
    if urls or empty:
        return
    others = [*_connection_string(value), *_brokers(variable, value)]
    if others:
        yield from others
        return
    server = _SERVER_KEY.match(variable.upper())
    key = server or _HOST_KEY.match(variable.upper())
    if key is None:
        return
    bare = _HOST_PORT.fullmatch(value.strip())
    if bare is None or _NOT_A_HOST.fullmatch(bare[0]):
        return
    port = _port(bare["port"])
    if port is None:
        # The matching port variable, in whatever case the host variable used.
        port_key = f"{key['prefix']}_PORT"
        port = next(
            (_port(v) for k, v in environment.items() if k.upper() == port_key),
            None,
        )
    # `KEYCLOAK_HOSTNAME` is Keycloak's own name, and `KEYCLOAK_ADMIN_USER` its first user.
    has_admin = server is not None and server["kind"] != "HOSTNAME"
    logins = {
        f"{key['prefix']}_{role}{suffix}"
        for role in (("", "ADMIN", "ADMIN_", "ROOT", "ROOT_") if has_admin else ("",))
        for suffix in (*USER_SUFFIXES, *PASSWORD_SUFFIXES)
    }
    has_login = any(value and name.upper() in logins for name, value in environment.items())
    host = _clean_host(bare["host"])
    if server and not has_login:
        return
    is_sure = server is None or (has_admin and _KNOWN_SERVER.search(key["prefix"]))
    yield _Host(host, port, has_login=has_login, form="plain" if is_sure else "guess")


def _brokers(variable: str, value: str) -> Iterable[_Host]:
    if _BROKERS_KEY.search(variable.upper()) and _BROKERS.fullmatch(value.strip()):
        for item in value.partition("/")[0].split(","):
            name, _, port = item.strip().partition(":")
            if _is_host(_clean_host(name)):
                yield _Host(_clean_host(name), _port(port), form="brokers")


def _connection_string(value: str) -> Iterable[_Host]:
    settings = _settings(value)
    key = next((name for name in settings if name in _HOST_SETTINGS), "")
    host = settings.get(key, "")
    if not host or REDACTED in host or settings.keys().isdisjoint(_OTHER_SETTINGS):
        return
    form: HostForm = "string"
    if key not in ("host", "server"):
        if not settings.keys().isdisjoint(_FILE_SETTINGS):
            return
        if not re.search(r"[:,\\]", host) and settings.keys().isdisjoint(_SQL_SERVER_SETTINGS):
            form = "guess"
    name, _, port = host.partition(",")
    if port.strip().isdigit():  # SQL Server: `db,1433`
        host = f"{name}:{port.strip()}"
    for item in host.split(","):
        match = _SETTING_HOST.fullmatch(item.strip())
        if match and _is_host(_clean_host(match[1])) and not match[1].isdigit():
            port_of_item = _port(match[2] or settings.get("port"))
            yield _Host(_clean_host(match[1]), port_of_item, form=form)


def _settings(value: str) -> dict[str, str]:
    """The settings of a connection string, with names in lower case. Empty if it is none."""
    if "=" not in value or len(value) > MAX_CONNECTION_STRING:
        return {}
    if ";" in value:
        parts = [part.partition("=") for part in value.split(";") if part.strip()]
        if not all(separator for _, separator, _ in parts):
            return {}
        return {name.strip().lower(): text.strip(" '\"") for name, _, text in parts}
    settings, end = {}, 0
    while end < len(value.rstrip()):
        setting = _SPACED_SETTING.match(value, end)
        if setting is None:
            return {}
        settings[setting[1].lower()] = setting[2].strip("'")
        end = setting.end()
    return settings


def _decoded(text: str) -> str:
    """A part of a URL without its encoding.

    It is printed, so an encoded control character stays encoded.
    """
    decoded = unquote(text)
    return decoded if decoded.isprintable() else text


def _is_host(host: str) -> bool:
    if _DNS_NAME.match(host):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _clean_host(host: str) -> str:
    return host.strip("[]").lower()


def _port(text: str | None) -> int | None:
    if text is None or not text.strip().isdigit():
        return None
    number = int(text)
    return number if 0 < number < 65536 else None


def _classify(host: str) -> HostCategory:
    """The category of a host that no service answers to."""
    if not host:
        return "empty"
    if host in _LOOPBACK_NAMES:
        return "loopback"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "external" if "." in host else "unknown"
    # Wildcard addresses such as 0.0.0.0 are not loopback; they land in "ip".
    return "loopback" if address.is_loopback else "ip"
