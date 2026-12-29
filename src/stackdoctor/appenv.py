"""Compare the .env files of an app that runs outside Docker with Compose (SD116, SD117).

In many projects, only the database runs in Compose. The app runs on the same computer and
connects to `localhost:5432`, with an address and a password from its own `.env` file, which
Compose never sees.

Compose itself fills in its file from a `.env`, so a file is compared with Compose as the
settings that it belongs to set it up: an example with the examples, for instance. Where more
than one setup is possible, only a problem that all of them have is reported.

Secrets: the settings of a file join Compose's output as one more service, before
`parse_compose_config` redacts it. So passwords are only compared there, through equality
labels. What leaves this module has names, ports, redacted addresses and whether two
passwords are equal.
"""

import os
import re
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from stackdoctor import logins, postgres
from stackdoctor.clients import official_image, read_client
from stackdoctor.dependencies import HostReference, find_host_references
from stackdoctor.discovery import (
    DEFAULT_TIMEOUT_SECONDS,
    ComposeConfigError,
    ComposeRunner,
    DiscoveryError,
    parse_compose_config,
    read_config,
    subprocess_runner,
)
from stackdoctor.evidence import make_item_evidence
from stackdoctor.models import (
    ComposeProject,
    EvidenceItem,
    Finding,
    Notice,
    PortMapping,
    Service,
    Severity,
)
from stackdoctor.redaction import sensitive_environment_values, url_passwords

MAX_FILES = 30
MAX_BYTES = 100_000
MAX_EXPANDED = 2 * MAX_BYTES  # characters of all values of a file, with variables filled in
MAX_DEPTH = 4  # folders below the project directory
MAX_FOLDERS = 5000

# --- Finding files ----------------------------------------------------------------------

_ENV_FILE = re.compile(r"\.env(?:\.[\w.\-]+)?")
_FOR_TESTS = frozenset({"test", "testing", "e2e", "integration"})
_EXAMPLE = frozenset({"example", "sample", "template", "dist", "tpl"})
# Settings for other computers, old copies, and templates that a generator fills in.
_NOT_LOCAL = frozenset(
    {"production", "prod", "preprod", "staging", "stage", "uat", "ci", "vault"}
    | {"bak", "backup", "old", "orig", "save", "swp"}
    | {"hbs", "mustache", "j2", "jinja", "jinja2", "njk", "ejs", "erb", "liquid"}
)
_SKIPPED_FOLDERS = frozenset(
    {"node_modules", "vendor", "venv", "env", "dist", "build", "target", "__pycache__"}
)
_DEFAULT_COMPOSE_FILE = re.compile(r"(?:docker-)?compose(?:\.override)?\.ya?ml")
_COMPOSE_FILE = re.compile(r"(?:docker-)?compose.*\.ya?ml|.*\.compose\.ya?ml")


@dataclass
class _Search:
    """What was found, as paths relative to the project directory."""

    env_files: list[str] = field(default_factory=list)
    compose_files: list[str] = field(default_factory=list)
    complete: bool = True


def find_env_files(directory: Path) -> tuple[str, ...]:
    """The `.env` files that apps in ``directory`` probably use during development."""
    return tuple(_search(directory, {"."}).env_files)


def _search(directory: Path, bases: Iterable[str]) -> _Search:
    """Look for files, level by level. Links are not followed.

    A folder with a Compose file of its own is another project, unless it is in ``bases``.
    """
    found = _Search()
    own = {os.path.normpath(base) for base in bases}
    level = ["."]
    visited = 0
    for _ in range(MAX_DEPTH + 1):
        below: list[str] = []
        for folder in level:
            visited += 1
            if visited > MAX_FOLDERS:
                found.complete = False
                return found
            files, folders = _entries(directory / folder)
            paths = {name: Path(folder, name).as_posix() for name in files}
            found.compose_files += [paths[n] for n in files if _COMPOSE_FILE.fullmatch(n)]
            has_project = any(_COMPOSE_FILE.fullmatch(name) for name in files)
            if has_project and folder != "." and folder not in own:
                continue
            found.env_files += [paths[name] for name in files if _is_local(name)]
            below += [os.path.normpath(os.path.join(folder, name)) for name in folders]
        level = below
    return found


def _entries(folder: Path) -> tuple[list[str], list[str]]:
    """The names of the files and of the folders to look into."""
    files, folders = [], []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    files.append(entry.name)
                elif entry.name.startswith(".") or entry.name in _SKIPPED_FOLDERS:
                    continue
                elif entry.is_dir(follow_symlinks=False):
                    folders.append(entry.name)
    except OSError:
        pass  # a folder that cannot be read has no settings to compare
    return sorted(files), sorted(folders)


def _words(name: str) -> set[str]:
    return set(re.split(r"[.\-_]", name.lower()))


def _is_local(name: str) -> bool:
    return bool(_ENV_FILE.fullmatch(name)) and _words(name).isdisjoint(_NOT_LOCAL)


def _is_example(file: str) -> bool:
    return not _words(Path(file).name).isdisjoint(_EXAMPLE)


# --- Reading a file ---------------------------------------------------------------------

_LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][\w.\-]*)[ \t]*=(.*)")
# Text up to the quote that ends it, which has no backslash before it.
_CLOSED = {quote: re.compile(rf"(?:[^\\{quote}]|\\.)*{quote}") for quote in ("'", '"', "`")}
_VARIABLE = re.compile(r"\$\{(\w+)(?:(:?-)([^{}$]*))?\}|\$([A-Za-z_]\w*)")


def read_env(text: str) -> tuple[dict[str, str], tuple[str, ...]]:
    """The settings in a `.env` file, and the names of those that were not read.

    There is no standard for these files. A value that the usual readers do not agree on is
    left out: with a `$` that is no known variable, a `#` or quote inside, a backslash, or
    more than one line.
    """
    values: dict[str, str | None] = {}
    lines = re.split(r"\r\n|\n|\r", text.removeprefix("\ufeff"))
    index = 0
    room = MAX_EXPANDED
    while index < len(lines):
        match = _LINE.fullmatch(lines[index])
        index += 1
        if match is None:
            continue
        raw = match[2].strip()
        quote = raw[:1]
        if quote in _CLOSED and not _CLOSED[quote].match(raw, 1):
            # The value goes on until a line with the other quote, if there is one.
            values[match[1]] = None
            rest = range(index, len(lines))
            index = next((n + 1 for n in rest if _CLOSED[quote].match(lines[n])), index)
            continue
        values.pop(match[1], None)
        value = _value(raw, values, room)
        room -= len(value or "")
        values[match[1]] = value
    read = {name: value for name, value in values.items() if value is not None}
    return read, tuple(name for name in values if name not in read)


def _value(raw: str, known: Mapping[str, str | None], room: int) -> str | None:
    quote = raw[:1]
    if quote in ("'", '"', "`"):
        value, _, rest = raw[1:].partition(quote)
        if quote == "`" or (rest.strip() and not rest.lstrip().startswith("#")):
            return None
        if quote == "'":
            return value
        return None if "\\" in value else _expand(value, known, room)
    value = re.split(r"\s#", f" {raw}", maxsplit=1)[0].strip()
    return None if re.search(r"""[#\\"'`]""", value) else _expand(value, known, room)


def _expand(value: str, known: Mapping[str, str | None], room: int) -> str | None:
    """The value with its variables filled in. None if one is not known, or it gets too long."""
    unknown = "$" in _VARIABLE.sub("", value)

    def fill(match: re.Match[str]) -> str:
        nonlocal unknown, room
        name, operator, default = match[1] or match[4], match[2], match[3]
        found = known.get(name)
        if operator and (name not in known or (operator == ":-" and found == "")):
            return default
        room -= len(found or "")
        if found is None or room < 0:
            unknown = True
            return ""
        return found

    filled = _VARIABLE.sub(fill, value)
    return None if unknown else filled


# --- Addresses ----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Kind:
    """A kind of server, with what tells that an address or an image is one."""

    port: int
    schemes: frozenset[str]
    images: frozenset[str]
    variable: re.Pattern[str]


_KINDS = {
    "postgres": _Kind(
        5432,
        frozenset({"postgres", "postgresql"}),
        frozenset({"postgres", "postgresql", "postgis", "pgvector", "timescaledb"}),
        re.compile(r"POSTGRES|(?:^|_)PG(?:_|$)"),
    ),
    "mysql": _Kind(
        3306,
        frozenset({"mysql", "mysql2", "mariadb"}),
        frozenset({"mysql", "mariadb", "mysql-server", "percona"}),
        re.compile(r"MYSQL|MARIADB"),
    ),
    "redis": _Kind(
        6379,
        frozenset({"redis", "rediss", "valkey"}),
        frozenset({"redis", "valkey", "redis-stack", "redis-stack-server", "keydb"}),
        re.compile(r"REDIS|VALKEY"),
    ),
    "mongodb": _Kind(
        27017,
        frozenset({"mongodb"}),
        frozenset({"mongo", "mongodb", "mongodb-community-server"}),
        re.compile(r"MONGO"),
    ),
    "rabbitmq": _Kind(
        5672,
        frozenset({"amqp", "amqps", "pyamqp"}),
        frozenset({"rabbitmq"}),
        re.compile(r"RABBIT|AMQP"),
    ),
}
# Names of settings that a comparison needs.
_NEEDED = re.compile(
    r"(?:^|_)(?:URL|URI|DSN|HOST|ADDR|ADDRESS|PORT|USER|USERNAME|PASS|PASSWORD|PASSWD|PWD)(?:_|$)",
    re.IGNORECASE,
)
# A URL of a server on this computer, in a value that is hidden as a whole.
_LOCAL_SERVER = re.compile(
    rf"(?:{'|'.join(sorted(s for kind in _KINDS.values() for s in kind.schemes))})"
    r"(?:\+\w+)?://(?:[^/\s]*@)?(?:localhost|127\.0\.0\.1|\[::1\])",
    re.IGNORECASE,
)
_PLACEHOLDER = re.compile(
    r"[<\[{].*[>\]}]|[x*.\-_]+|.*(?:your|change|replace|placeholder|insert|todo).*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _Address:
    """A server on this computer that a setting names."""

    ref: HostReference
    port: int
    kind: str | None  # None if nothing tells

    @property
    def variable(self) -> str:
        return self.ref.variable


def _kind_of_image(service: Service) -> str | None:
    name = (service.image or "").rpartition("/")[2].partition("@")[0].partition(":")[0]
    return next((kind for kind, known in _KINDS.items() if name in known.images), None)


def _addresses(project: ComposeProject, source: str) -> tuple[_Address, ...]:
    """The local addresses in the settings of ``source``."""
    found: dict[str, list[HostReference]] = {}
    for ref in find_host_references(project.services):
        if ref.source == source:
            found.setdefault(ref.variable, []).append(ref)
    addresses = []
    for refs in found.values():
        ref = refs[0]
        # With several hosts in one setting, one of them being another is no mistake.
        if len(refs) > 1 or ref.category != "loopback":
            continue
        if ref.scheme is not None:
            scheme = ref.scheme.partition("+")[0]
            kind = next((k for k, known in _KINDS.items() if scheme in known.schemes), None)
            if kind is not None:
                addresses.append(_Address(ref, ref.port or _KINDS[kind].port, kind))
        elif ref.port is not None:
            # Without a port, the app's code decides.
            name = ref.variable.upper()
            by_name = [k for k, known in _KINDS.items() if known.variable.search(name)]
            by_port = [k for k, known in _KINDS.items() if known.port == ref.port]
            kind = next(iter([*by_name, *by_port]), None)
            addresses.append(_Address(ref, ref.port, kind))
    return tuple(addresses)


# --- Comparing ----------------------------------------------------------------------------


@dataclass(frozen=True)
class AppEnv:
    """What was found in the `.env` files. Redacted."""

    files: tuple[str, ...] = ()
    # Addresses that were compared with a server of the project.
    addresses: int = 0
    findings: tuple[Finding, ...] = ()
    notices: tuple[Notice, ...] = ()
    evidence: tuple[EvidenceItem, ...] = ()


@dataclass(frozen=True)
class _File:
    name: str
    values: dict[str, str] = field(repr=False)

    @property
    def service(self) -> str:
        # With a space, it cannot be the name of a real service.
        return "the file"


@dataclass(frozen=True)
class _Setup:
    """Compose's settings with some env files. None: the ones it chooses itself."""

    env_files: tuple[str, ...] | None
    data: Any = field(repr=False)


@dataclass(frozen=True)
class _WrongPort:
    address: _Address
    # The servers that are probably meant, with their ports on this computer.
    servers: dict[str, tuple[int, ...]]


@dataclass(frozen=True)
class _WrongPassword:
    address: _Address
    server: str
    user: str
    app_variable: str
    server_variable: str
    # Why the file may be for another server. None makes it an error.
    doubt: str | None


_Problem = _WrongPort | _WrongPassword


class _OutOfTimeError(Exception):
    pass


def check_app_env(
    project_dir: Path | str = ".",
    compose_files: Sequence[Path | str] = (),
    *,
    given: Sequence[Path | str] = (),
    search: bool = True,
    runner: ComposeRunner = subprocess_runner,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> AppEnv:
    """Compare the local addresses in `.env` files with the project's servers.

    ``given`` files are read whatever they are called. ``timeout`` is for everything together.

    Raises:
        DiscoveryError: if a given file does not exist.
    """
    directory = Path(project_dir)
    for file in given:
        if not (directory / file).is_file():
            raise DiscoveryError(f"File not found: {file} (relative to the project directory).")
    return _Check(directory, compose_files, runner, timeout).run(given, search)


class _Check:
    def __init__(
        self,
        directory: Path,
        compose_files: Sequence[Path | str],
        runner: ComposeRunner,
        timeout: float,
    ) -> None:
        self.directory = directory
        self.runner = runner
        self.deadline = time.monotonic() + timeout
        self.command = ["docker", "compose"]
        for file in compose_files:
            self.command += ["-f", str(file)]
        self.compose_files = {os.path.normpath(file) for file in compose_files}
        # Where Compose looks for `.env`.
        first = Path(compose_files[0]).parent.as_posix() if compose_files else "."
        self.bases = tuple(dict.fromkeys((".", os.path.normpath(first))))
        self.beside = [
            Path(base, name).as_posix()
            for base in self.bases
            for name in _entries(directory / base)[0]
            if _is_local(name)
        ]
        self.setups: dict[tuple[str, ...] | None, _Setup | None] = {}
        self.known_secrets = sensitive_environment_values()

    def run(self, given: Sequence[Path | str], search: bool) -> AppEnv:
        found = _search(self.directory, self.bases)
        self.other_compose_files = [
            file for file in found.compose_files if not self._is_in_use(file)
        ]
        names = [Path(file).as_posix() for file in given]
        names = list(dict.fromkeys([*names, *(found.env_files if search else ())]))
        notices = []
        if len(names) > MAX_FILES:
            more = tuple(names[MAX_FILES:])
            text = f"Only the first {MAX_FILES} .env files were read, not {_list(more)}."
            notices.append(_not_compared(text, more))
        if search and not found.complete:
            text = f"Only the first {MAX_FOLDERS} folders were searched for .env files."
            notices.append(_not_compared(text))

        files, unread = [], []
        for name in names[:MAX_FILES]:
            values, left_out = self._read(name)
            if values is None:
                unread.append(name)
                continue
            files.append(_File(name, values))
            unread += [f"{name}: {variable}" for variable in left_out]
        if unread:
            notices.append(
                Notice(
                    kind="env_file_unread",
                    message=f"Not read, because unclear, hidden or too long: {_list(unread)}.",
                    names=tuple(unread),
                )
            )

        findings: list[Finding] = []
        evidence: list[EvidenceItem] = []
        compared = 0
        # Files that were not compared, by the reason.
        left: dict[str, list[str]] = {}
        for file in files:
            if not _addresses(self._parse({}, file), file.service):
                continue
            wanted = self._wanted(file.name)
            if not wanted:
                left.setdefault(_NO_EXAMPLE, []).append(file.name)
                continue
            try:
                setups = [setup for w in wanted if (setup := self._setup(w)) is not None]
            except _OutOfTimeError:
                left.setdefault(_NO_TIME, []).append(file.name)
                continue
            if not setups:
                left.setdefault(_NO_SETUP, []).append(file.name)
                continue
            count, item, found_here = self._compare(file, setups)
            compared += count
            if item is not None:
                evidence.append(item)
                findings += found_here
        for reason, names_left in left.items():
            text = reason.format(files=_list(names_left))
            notices.append(_not_compared(text, tuple(names_left)))
        return AppEnv(
            files=tuple(file.name for file in files),
            addresses=compared,
            findings=tuple(findings),
            notices=tuple(notices),
            evidence=tuple(evidence),
        )

    def _is_in_use(self, file: str) -> bool:
        if self.compose_files:
            return os.path.normpath(file) in self.compose_files
        return bool(_DEFAULT_COMPOSE_FILE.fullmatch(file))

    def _read(self, name: str) -> tuple[dict[str, str] | None, list[str]]:
        """The settings of a file, or None, and the names of those that were left out."""
        text = _read_text(self.directory / name)
        if text is None:
            return None, []
        values, unread = read_env(text)
        left_out = [variable for variable in unread if _NEEDED.search(variable)]
        project = self._parse({}, _File(name, values))
        for variable in project.services[0].hidden_addresses:
            if _LOCAL_SERVER.search(values.get(variable, "")):
                left_out.append(variable)
        return values, left_out

    def _wanted(self, name: str) -> list[tuple[str, ...] | None]:
        """The env files to run Compose with, for a comparison with this file."""
        base, own_name = os.path.split(os.path.normpath(name))
        is_beside = (base or ".") in self.bases
        examples: list[tuple[str, ...] | None] = [(f,) for f in self.beside if _is_example(f)]
        has_env = any(Path(file).name == ".env" for file in self.beside)
        if _is_example(name):
            if is_beside:
                return [(name,)]
            return examples or ([] if has_env else [None])
        if own_name == ".env" and is_beside:
            return [None]
        same_name = [file for file in self.beside if Path(file).name == own_name != ".env"]
        wanted: list[tuple[str, ...] | None] = [None, *((file,) for file in same_name)]
        return wanted if has_env or is_beside else [*wanted, *examples]

    def _setup(self, env_files: tuple[str, ...] | None) -> _Setup | None:
        """Compose's output with these env files, or None if it does not accept them."""
        if env_files not in self.setups:
            options = [option for file in env_files or () for option in ("--env-file", file)]
            command = [*self.command[:2], *options, *self.command[2:], "--profile", "*"]
            command += ["config", "--format", "json"]
            data = None
            # Services of different profiles may share a name, which Compose refuses.
            for more in ([], ["--no-consistency"]):
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise _OutOfTimeError
                try:
                    data, _ = read_config([*command, *more], self.directory, self.runner, remaining)
                    self._parse(data)
                    break
                except ComposeConfigError:
                    continue
                except DiscoveryError:
                    raise _OutOfTimeError from None
            self.setups[env_files] = None if data is None else _Setup(env_files, data)
        return self.setups[env_files]

    def _parse(self, data: Any, file: _File | None = None) -> ComposeProject:
        """Compose's output, redacted, with the settings of the file as one more service."""
        root = data or {"name": "none", "services": {}}
        secrets = [*self.known_secrets]
        if file is not None:
            # Compose prints `$$` for a `$`.
            values = {name: value.replace("$", "$$") for name, value in file.values.items()}
            root = {**root, "services": {**root["services"], file.service: {"environment": values}}}
            in_urls = [password for value in values.values() for password in url_passwords(value)]
            hidden = [*sensitive_environment_values(values), *in_urls, *map(unquote, in_urls)]
            # A name of a service is no secret, and the rules need it whole.
            secrets += [value for value in hidden if not any(value in s for s in root["services"])]
        return parse_compose_config(root, known_secrets=secrets)

    def _compare(
        self, file: _File, setups: Sequence[_Setup]
    ) -> tuple[int, EvidenceItem | None, list[Finding]]:
        """How many addresses were compared, and the problems that all setups have."""
        results = [self._problems(file, setup) for setup in setups]
        compared = {variable for judged, _ in results for variable in judged}
        problems: list[_Problem] = []
        for key, problem in results[0][1].items():
            same = [found[key] for _, found in results if key in found]
            if len(same) < len(results):
                continue
            doubts = [p.doubt for p in same if isinstance(p, _WrongPassword) and p.doubt]
            if isinstance(problem, _WrongPassword) and doubts:
                problem = replace(problem, doubt=doubts[0])
            problems.append(problem)
        if not problems:
            return len(compared), None, []
        project = self._parse(setups[0].data, file)
        source = next(s for s in project.services if s.name == file.service)
        item = _evidence_item(file.name, source, problems, setups[0].env_files)
        findings = [_finding(file.name, source, problem, item) for problem in problems]
        return len(compared), item, findings

    def _problems(
        self, file: _File, setup: _Setup
    ) -> tuple[set[str], dict[tuple[str, str], _Problem]]:
        """The variables that were compared, and the problems by rule and variable."""
        project = self._parse(setup.data, file)
        services = {
            service.name: service
            for service in project.services
            if service.name != file.service and service.scale != 0
        }
        used = {
            dependency.target
            for dependency in project.dependencies
            if dependency.source in services and dependency.source != dependency.target
        }
        source = next(s for s in project.services if s.name == file.service)
        compared: set[str] = set()
        problems: dict[tuple[str, str], _Problem] = {}
        addresses = _addresses(project, file.service)
        owners_of = {
            address: [s for s in services.values() if _publishes(s, address.port)]
            for address in addresses
        }
        uses_compose = any(
            _kind_of_image(owner) in _KINDS for owners in owners_of.values() for owner in owners
        )
        for address, owners in owners_of.items():
            if owners:
                # Another kind of server there may lead to the right one, like a proxy.
                kind = _kind_of_image(owners[0])
                if len(owners) > 1 or kind is None or address.kind not in (None, kind):
                    continue
                compared.add(address.variable)
                password = self._wrong_password(file, setup, source, address, owners[0], used)
                if password is not None:
                    problems["SD117", address.variable] = password
                continue
            servers = [s for s in services.values() if address.kind == _kind_of_image(s)]
            if address.kind is None or not servers:
                continue
            compared.add(address.variable)
            port = self._wrong_port(address, servers)
            # All of the app may run in Compose, or all of it outside, with other servers.
            if not uses_compose and any(server.name in used for server in servers):
                continue
            if port is not None:
                problems["SD116", address.variable] = port
        return compared, problems

    def _wrong_port(self, address: _Address, servers: Sequence[Service]) -> _WrongPort | None:
        ports: dict[str, tuple[int, ...]] = {}
        for service in servers:
            found = _host_ports(service, _KINDS[_kind_of_image(service) or ""])
            if found is None:
                return None
            ports[service.name] = found
        published = {name: numbers for name, numbers in ports.items() if numbers}
        if self._another_file_publishes(address.port):
            return None
        return _WrongPort(address, published or ports)

    def _another_file_publishes(self, port: int) -> bool:
        """Whether a Compose file that is not in use has this port on the host."""
        mapping = re.compile(rf"(?<!\d){port}\}}?:\d|published:\s*[\"']?{port}(?!\d)")
        texts = (_read_text(self.directory / file) for file in self.other_compose_files)
        # What cannot be read may have it.
        return any(text is None or mapping.search(text) for text in texts)

    def _is_like_an_example(self, file: _File) -> bool:
        """Whether this is an example, or a copy of one beside it that nobody has edited."""
        if _is_example(file.name):
            return True
        folder = self.directory / Path(file.name).parent
        names = [name for name in _entries(folder)[0] if _ENV_FILE.fullmatch(name)]
        texts = (_read_text(folder / name) for name in names if _is_example(name))
        return any(text is not None and read_env(text)[0] == file.values for text in texts)

    @staticmethod
    def _raw(setup: _Setup, service: str, variable: str) -> object:
        return setup.data["services"].get(service, {}).get("environment", {}).get(variable)

    def _wrong_password(
        self,
        file: _File,
        setup: _Setup,
        source: Service,
        address: _Address,
        server: Service,
        used: set[str],
    ) -> _WrongPassword | None:
        schemes = _KINDS[_kind_of_image(server) or ""].schemes
        client = read_client(source, address.ref, server.name, schemes)
        if client is None or not client.user or not client.password_variable:
            return None
        variable = _password_variable(server, client.user)
        label = server.secret_labels.get(variable or "")
        if variable is None or not label or client.password_label in (None, label):
            return None
        if self._is_like_an_example(file):
            raw = file.values.get(client.password_variable, "")
            passwords = [
                *(url_passwords(raw)[:1] or [raw]),
                str(self._raw(setup, server.name, variable)),
            ]
            if any(_PLACEHOLDER.fullmatch(password) for password in passwords):
                return None
        doubt = None
        if server.name in used:
            doubt = f"Services in Compose use {server.name} too"
        elif not _words(Path(file.name).name).isdisjoint(_FOR_TESTS):
            doubt = "Tests often have a server of their own"
        return _WrongPassword(
            address=address,
            server=server.name,
            user=client.user,
            app_variable=client.password_variable,
            server_variable=variable,
            doubt=doubt,
        )


def _read_text(path: Path) -> str | None:
    """The text of a file, or None if it is too long, is no text or cannot be read."""
    try:
        with path.open("rb") as stream:
            content = stream.read(MAX_BYTES + 1)
        text = content.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return None if len(content) > MAX_BYTES or "\0" in text else text


def _published_range(port: PortMapping) -> range | None:
    """The ports on the host, or None if Docker chooses."""
    first, _, last = (port.published or "").partition("-")
    if not first.isdigit() or int(first) == 0:
        return None
    return range(int(first), int(last if last.isdigit() else first) + 1)


def _is_on_localhost(port: PortMapping) -> bool:
    return port.host_ip in (None, "", "0.0.0.0", "::", "127.0.0.1", "::1")


def _publishes(service: Service, port: int) -> bool:
    on_localhost = (p for p in service.ports if p.protocol == "tcp" and _is_on_localhost(p))
    ranges = (_published_range(p) for p in on_localhost)
    return any(found is not None and port in found for found in ranges)


def _host_ports(service: Service, kind: _Kind) -> tuple[int, ...] | None:
    """The ports of a server on this computer. None if they are not known."""
    if service.network_mode not in (None, "bridge", "default"):
        return None
    own = {kind.port, *([service.command_port] if service.command_port else [])}
    if kind is _KINDS["postgres"]:
        pgport = service.environment.get("PGPORT") or ""
        own |= {int(pgport)} if pgport.isdigit() else set()
    tcp = [port for port in service.ports if port.protocol == "tcp"]
    found = [_published_range(p) for p in tcp if p.target in own and _is_on_localhost(p)]
    # Next to a fixed port, a random one does not matter: no file can name it.
    fixed = [ports for ports in found if ports is not None]
    if (tcp and not fixed) or any(len(ports) > 1 for ports in fixed):
        return None
    return tuple(sorted({ports[0] for ports in fixed}))


def _password_variable(server: Service, user: str) -> str | None:
    """The variable with the password that the official image gives this user."""
    if official_image(server) != "postgres":
        return logins.password_variable(server, user)
    setup = postgres.Server(server)
    if postgres.customization(server) or setup.sets_auth_method or setup.user != user:
        return None
    return "POSTGRES_PASSWORD"


# --- Reporting ------------------------------------------------------------------------------

_NO_EXAMPLE = (
    "Not compared: {files}. There is no example next to the Compose file, and your own .env can "
    "differ from one."
)
_NO_TIME = "Not compared: {files}. Compose did not answer in the time allowed, or not as expected."
_NO_SETUP = "Not compared: {files}. Compose does not accept the settings that belong to it."


def _not_compared(message: str, names: tuple[str, ...] = ()) -> Notice:
    return Notice(kind="env_file_not_compared", message=message, names=names)


def _list(names: Sequence[str]) -> str:
    more = len(names) - 10
    return ", ".join(names[:10]) + (f" and {more} more" if more > 0 else "")


def _shown_variables(source: Service, address: _Address) -> Iterator[str]:
    """The variables that hold the address."""
    yield address.variable
    value = source.environment.get(address.variable) or ""
    if address.ref.scheme is None and str(address.port) not in value:
        port = re.sub(r"_[A-Z]+$", "_PORT", address.variable.upper())
        yield from (name for name in source.environment if name.upper() == port)


def _evidence_item(
    file: str,
    source: Service,
    problems: Sequence[_Problem],
    env_files: tuple[str, ...] | None,
) -> EvidenceItem:
    shown = [name for p in problems for name in _shown_variables(source, p.address)]
    published: dict[str, list[str]] = {}
    for problem in problems:
        if isinstance(problem, _WrongPort):
            published |= {name: [str(p) for p in ports] for name, ports in problem.servers.items()}
    compose = f" --env-file {' '.join(env_files)}" if env_files else ""
    return EvidenceItem(
        id=f"env:{file}",
        source="env_file",
        subject=file,
        description=f"{file}, compared with docker compose{compose} config (redacted)",
        data={
            "environment": {name: source.environment[name] for name in shown},
            "published": {name: [*ports] for name, ports in published.items()},
            "compared": [_comparison(p) for p in problems if isinstance(p, _WrongPassword)],
        },
    )


def _comparison(problem: _WrongPassword) -> dict[str, Any]:
    return {
        "variable": problem.app_variable,
        "service": problem.server,
        "service_variable": problem.server_variable,
        "equal": False,
    }


def _finding(file: str, source: Service, problem: _Problem, item: EvidenceItem) -> Finding:
    shown = tuple(
        make_item_evidence(item, "environment", name)
        for name in _shown_variables(source, problem.address)
    )
    where = f"localhost:{problem.address.port}"
    if isinstance(problem, _WrongPassword):
        comparisons = item.data["compared"]
        assert isinstance(comparisons, list)
        index = comparisons.index(_comparison(problem))
        doubt = f" {problem.doubt}, so {file} may be for another one." if problem.doubt else ""
        return Finding(
            rule_id="SD117",
            severity=Severity.WARNING if problem.doubt else Severity.ERROR,
            title=f"{file} has a different password than {problem.server}",
            message=(
                f"{problem.app_variable} in {file} and {problem.server_variable} of "
                f"{problem.server} hold different passwords (compared without revealing them), "
                f'so logging in to {where} as "{problem.user}" fails.{doubt}'
            ),
            service=problem.server,
            hint=(
                f"Use the same password in both places. Note that {problem.server} only applies "
                "its variables when its data directory is first initialized."
            ),
            evidence=(*shown, make_item_evidence(item, "compared", index)),
        )
    return _wrong_port_finding(file, problem, item, shown, where)


def _wrong_port_finding(
    file: str, problem: _WrongPort, item: EvidenceItem, shown: tuple[Any, ...], where: str
) -> Finding:
    port, servers = problem.address.port, problem.servers
    first = next(iter(servers))
    if servers[first]:
        ports = " and ".join(
            f"{name} is on {' and '.join(map(str, numbers))}" for name, numbers in servers.items()
        )
        title = f"{file} uses port {port}, but {ports}"
        message = (
            f"{problem.address.variable} in {file} names {where}, but no service in Compose has "
            f"port {port} on this computer: {ports}."
        )
        hint = (
            f"Use localhost:{servers[first][0]} for {first}. If the address is for a server "
            "outside Compose, it is right."
        )
    else:
        names = " and ".join(servers)
        verb = "has" if len(servers) == 1 else "have"
        title = f"{file} uses port {port}, but {names} {verb} no port outside Docker"
        message = (
            f"{problem.address.variable} in {file} names {where}, but {names} {verb} no ports in "
            "Compose, so an app outside Docker cannot connect."
        )
        hint = (
            f'Add ports to {first}, for example "127.0.0.1:{port}:'
            f'{_KINDS[problem.address.kind or ""].port}". If the address is for a server outside '
            "Compose, it is right."
        )
    return Finding(
        rule_id="SD116",
        severity=Severity.WARNING,
        title=title,
        message=message,
        service=first,
        hint=hint,
        evidence=(*shown, *(make_item_evidence(item, "published", name) for name in servers)),
    )
