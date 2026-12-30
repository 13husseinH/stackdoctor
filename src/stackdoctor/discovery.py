"""Discover Docker Compose projects with `docker compose config --format json`.

Compose itself resolves file merging, profiles, interpolation and the short and
long syntax forms; StackDoctor only reads its normalized output. The command is
read-only and does not need a running Docker daemon.

That output leaves out services behind inactive profiles. A second `config`
command lists the profiles, and when a host matches nothing, another one asks
whether it is one of those services.

Secrets: the resolved output can contain real credentials, so

- results are built only from allowlisted fields into the redacting models in
  `stackdoctor.models`;
- error messages never include stdout (only its size), and stderr is redacted
  and truncated before it is put into a message;
- original exceptions are dropped (`raise ... from None`) because some of them,
  such as `json.JSONDecodeError`, `subprocess.TimeoutExpired` and Pydantic's
  `ValidationError`, carry the raw output.

Known limit: when Compose quotes a value in an error, it does not say which
variable it is from. The messages known to do that are cut. In any other message,
a secret is recognized only by its form, or if it is the value of a
sensitive-named variable in the current environment.
"""

import ipaddress
import json
import re
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote

from pydantic import ValidationError

from stackdoctor.dependencies import map_dependencies
from stackdoctor.literals import quoted_variables, unexpanded_variables
from stackdoctor.models import (
    ComposeProject,
    Healthcheck,
    InactiveService,
    Network,
    PortMapping,
    ProfileLookup,
    Service,
    ServiceDependency,
)
from stackdoctor.redaction import (
    REDACTED,
    KnownSecrets,
    distinctive_secrets,
    is_sensitive_key,
    redact_text,
    secrets_in_config,
    sensitive_environment_values,
    url_passwords,
)
from stackdoctor.references import hidden_addresses, needs_profiles

DEFAULT_TIMEOUT_SECONDS = 30.0
# Longest time limit a user may set. `inf` would make subprocess crash.
MAX_TIMEOUT_SECONDS = 3600.0
MAX_STDERR_CHARS = 2000
_CONFIG_JSON = ("config", "--format", "json")
# What Compose allows as a profile name.
_PROFILE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_INIT_SCRIPTS = "/docker-entrypoint-initdb.d/"
_SERVERS = ("postgres", "mysqld", "mariadbd", "rabbitmq-server")
# `--init-file=x.sql` in a `mysqld` command. MySQL accepts `_` for `-`.
_INIT_FILE = re.compile(r"--init[-_]file(?:=|$)")
_RABBITMQ_FOLDER = "/etc/rabbitmq"
_POSTGRES_FOLDER = "/var/lib/postgresql"
# `-p 5433`, `-c port=5433` or `--port=5433` in a `postgres` command.
_POSTGRES_PORT = re.compile(r"(?:^| )(?:-p ?|(?:-c ?|--)port ?= ?)(\d{1,5})(?= |$)")
# `The "NAME" variable is not set.`, a warning that Compose prints on success.
_UNSET_VARIABLE = re.compile(r'The \\?"([A-Za-z_][A-Za-z0-9_]*)\\?" variable is not set')
_USUAL_NAME = re.compile(r"[A-Z]+|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")


class DiscoveryError(Exception):
    """Discovery failed. The message is already redacted and safe to show."""


class DockerNotFoundError(DiscoveryError):
    """The `docker` executable is not on PATH."""


class ComposeTimeoutError(DiscoveryError):
    """`docker compose config` did not finish in time."""


class ComposeConfigError(DiscoveryError):
    """`docker compose config` exited with an error (for example an invalid file)."""

    def __init__(self, message: str, returncode: int) -> None:
        super().__init__(message)
        self.returncode = returncode


class ComposeOutputError(DiscoveryError):
    """Compose produced output StackDoctor cannot interpret."""


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str


class ComposeRunner(Protocol):
    """Runs a command. Swappable so tests do not need Docker."""

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult: ...


def subprocess_runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
    """Run a command without a shell and capture its output as text."""
    completed = subprocess.run(
        list(args),
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return RunResult(completed.returncode, completed.stdout, completed.stderr)


def discover(
    project_dir: Path | str = ".",
    compose_files: Sequence[Path | str] = (),
    *,
    runner: ComposeRunner = subprocess_runner,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> ComposeProject:
    """Discover the Compose project in ``project_dir`` and return a redacted model.

    ``compose_files`` are passed to Compose as ``-f`` options; when empty,
    Compose applies its own default file lookup.

    Raises:
        DiscoveryError: or one of its subclasses, with a redacted message.
    """
    directory = Path(project_dir)
    if directory.is_file():
        raise DiscoveryError(
            f"{directory} is a file. Give its directory, and the file with -f: "
            f"{directory.parent} -f {directory.name}"
        )
    if not directory.is_dir():
        raise DiscoveryError(f"Project directory not found: {directory}")

    compose = ["docker", "compose"]
    for compose_file in compose_files:
        if not (directory / compose_file).exists() and Path(compose_file).is_file():
            raise DiscoveryError(
                f"Compose file not found: {compose_file} is relative to the project directory "
                f"({directory}), not to the current one."
            )
        compose += ["-f", str(compose_file)]

    data, stderr = read_config([*compose, *_CONFIG_JSON], directory, runner, timeout)

    def run(*args: str) -> RunResult | None:
        """The result of one more Compose command, or None if it did not run."""
        try:
            return runner([*compose, *args], cwd=directory, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return None

    known_secrets = sensitive_environment_values()
    profiles = _list_profiles(run)
    parse = partial(
        parse_compose_config,
        data,
        known_secrets=known_secrets,
        profiles=profiles or (),
        unset_variables=set(_UNSET_VARIABLE.findall(stderr)),
    )
    project = parse()
    if not needs_profiles(project):
        return project

    active = {service.name for service in project.services}
    profile_lookup, inactive_services = _look_up_profiles(run, profiles, active, known_secrets)
    return parse(inactive_services=inactive_services, profile_lookup=profile_lookup)


def read_config(
    args: Sequence[str], directory: Path, runner: ComposeRunner, timeout: float
) -> tuple[Any, str]:
    """The JSON that a `docker compose config` command prints, and its error output.

    Neither is redacted.

    Raises:
        DiscoveryError: or one of its subclasses, with a redacted message.
    """
    try:
        result = runner(args, cwd=directory, timeout=timeout)
    except FileNotFoundError:
        raise DockerNotFoundError(
            "Docker CLI not found on PATH. Install Docker with the Compose plugin."
        ) from None
    except OSError as error:
        raise DiscoveryError(
            f"The Docker CLI could not be started ({error.strerror or type(error).__name__}). "
            "Check the docker command on PATH."
        ) from None
    except subprocess.TimeoutExpired:
        raise ComposeTimeoutError(
            f"docker compose config did not finish within {timeout:g} seconds."
        ) from None

    if result.returncode != 0:
        raise ComposeConfigError(_config_error_message(result), result.returncode)

    try:
        return json.loads(result.stdout), result.stderr
    except json.JSONDecodeError:
        size = len(result.stdout.encode("utf-8"))
        raise ComposeOutputError(f"Compose returned invalid JSON ({size} bytes).") from None


def _list_profiles(run: Callable[..., RunResult | None]) -> tuple[str, ...] | None:
    """The names of the project's profiles, or None if Compose could not list them."""
    listing = run("config", "--profiles")
    if listing is None or listing.returncode != 0:
        return None
    profiles = tuple(line.strip() for line in listing.stdout.splitlines() if line.strip())
    return profiles if all(_PROFILE_NAME.fullmatch(name) for name in profiles) else None


def _look_up_profiles(
    run: Callable[..., RunResult | None],
    profiles: Sequence[str] | None,
    active: Set[str],
    known_secrets: Iterable[str],
) -> tuple[ProfileLookup, tuple[InactiveService, ...]]:
    """Find the services behind inactive profiles. Never fails and reports no details."""
    if profiles is None:
        return "unlisted", ()
    if not profiles:
        return "no_profiles", ()

    everything = run("--profile", "*", *_CONFIG_JSON)
    if everything and everything.returncode != 0 and "unknown flag" not in everything.stderr:
        # Services for alternative profiles may share a container name, which Compose
        # refuses. Only names are read here, so that does not matter.
        everything = run("--profile", "*", *_CONFIG_JSON, "--no-consistency")
    if everything is None or everything.returncode != 0:
        return "unreadable", ()
    try:
        output = _mapping(json.loads(everything.stdout), "the top level")
        specs = {
            name: _mapping(spec, f"services.{name}")
            for name, spec in sorted(_mapping(output.get("services"), "services").items())
        }
        used = {
            profile
            for name, spec in specs.items()
            for profile in _strings(spec.get("profiles"), f"services.{name}.profiles")
        }
        if not used.issuperset(profiles):
            return "unreadable", ()  # Compose ignored the option
        specs = _hide(specs, distinctive_secrets(known_secrets, specs))
        return "read", tuple(
            _parse_inactive_service(name, spec)
            for name, spec in specs.items()
            if name not in active
        )
    except (json.JSONDecodeError, ComposeOutputError):
        return "unreadable", ()


def parse_compose_config(
    data: object,
    *,
    inactive_services: Sequence[InactiveService] = (),
    profile_lookup: ProfileLookup = "not_needed",
    known_secrets: Iterable[str] = (),
    profiles: Iterable[str] = (),
    unset_variables: Set[str] = frozenset(),
) -> ComposeProject:
    """Build a redacted `ComposeProject` from parsed `docker compose config` JSON.

    Services behind inactive profiles are not in that JSON; what is known about
    them is passed in.

    ``known_secrets`` are values from the caller's environment. Compose puts them
    wherever a project says `${NAME}`, so they are hidden in every setting.
    ``profiles`` are all profiles of the project, and ``unset_variables`` the ones
    Compose replaced with an empty value.
    """
    root = _mapping(data, "the top level")
    services = _mapping(root.get("services"), "services")
    networks = _mapping(root.get("networks"), "networks", allow_missing=True)

    specs = {name: _mapping(spec, f"services.{name}") for name, spec in sorted(services.items())}
    labels = _secret_labels(specs)
    secrets = _known_secrets(root, known_secrets)
    # Only now: the labels compare the original values.
    hidden = distinctive_secrets(known_secrets, specs)
    root, specs, networks = (_hide(part, hidden) for part in (root, specs, networks))
    # A label such as `secret-1` is no secret, even if a password is spelled like one.
    labels = {
        _hide(name, hidden): {_hide(variable, hidden): label for variable, label in own.items()}
        for name, own in labels.items()
    }
    service_models = tuple(_parse_service(name, spec, labels[name]) for name, spec in specs.items())
    network_models = tuple(
        _parse_network(name, _mapping(spec, where, allow_missing=True), where)
        for name, spec in sorted(networks.items())
        for where in [f"networks.{name}"]
    )
    active_profiles = {
        profile
        for name, spec in specs.items()
        for profile in _strings(spec.get("profiles"), f"services.{name}.profiles")
    }
    # In `pa$word`, an unescaped password, Compose reads a variable `word`. Only
    # names written the way variables usually are cannot be such a fragment.
    usual_names = {name for name in unset_variables if _USUAL_NAME.fullmatch(name)}
    with _validating("the top level"):
        project = ComposeProject(
            name=_required(root, "name", "the top level"),
            services=service_models,
            networks=network_models,
            dependencies=map_dependencies(service_models),
            inactive_services=tuple(inactive_services),
            profile_lookup=profile_lookup,
            inactive_profiles=tuple(sorted({*_hide([*profiles], hidden)} - active_profiles)),
            unset_variables=tuple(sorted(usual_names)),
            unnamed_unset_variables=len(unset_variables - usual_names),
            jobs=_length(root.get("jobs")),
            pre_start_steps=sum(_length(spec.get("pre_start")) for spec in specs.values()),
        )
    project.remember_secrets(secrets)
    return project


def _known_secrets(root: Mapping[str, Any], more: Iterable[str]) -> KnownSecrets:
    """The secrets in the original configuration, to hide them in logs later."""
    files = root.get("secrets")
    contents = [
        file["content"]
        for file in (files.values() if isinstance(files, dict) else ())
        if isinstance(file, dict) and isinstance(file.get("content"), str)
    ]
    return KnownSecrets.of([*more, *contents, *secrets_in_config(root)])


def _length(value: object) -> int:
    return len(value) if isinstance(value, dict | list) else 0


def _hide(value: Any, secrets: Sequence[str]) -> Any:
    """Replace ``secrets`` in every string and key of a JSON-like value."""
    if not secrets:
        return value
    if isinstance(value, str):
        for secret in sorted(secrets, key=len, reverse=True):
            value = value.replace(secret, REDACTED)
        return value
    if isinstance(value, dict):
        return {_hide(key, secrets): _hide(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_hide(item, secrets) for item in value]
    return value


def _secret_labels(specs: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    """Label secret values so rules can compare them without seeing them.

    This is the only place that compares raw secrets, and it runs before the
    models redact them. A variable gets a label when its value is a secret: the
    password in a connection URL, or the whole value of a sensitive key (except
    `*_FILE` variables, which hold a path). Equal secrets anywhere in the
    project get the same label. Empty values get none, so a missing label on a
    sensitive variable means it is empty.
    """
    labels: dict[str, dict[str, str]] = {name: {} for name in specs}
    whole_values = {
        value
        for spec in specs.values()
        if isinstance(spec.get("environment"), dict)
        for variable, value in spec["environment"].items()
        if isinstance(value, str) and is_sensitive_key(variable)
    }
    assigned: dict[str, str] = {}
    for name, spec in specs.items():
        environment = spec.get("environment")
        if not isinstance(environment, dict):
            continue  # reported by _parse_service
        for variable, value in sorted(environment.items()):
            if not isinstance(value, str) or not value:
                continue
            passwords = url_passwords(value)
            if passwords:
                secret = passwords[0]
                # Special characters are encoded in a URL, but not elsewhere. A
                # password with a `%` that was never encoded stays as it is.
                decoded = unquote(secret)
                if decoded in whole_values or secret not in whole_values:
                    secret = decoded
            elif is_sensitive_key(variable) and not variable.upper().endswith("_FILE"):
                secret = value
            else:
                continue
            labels[name][variable] = assigned.setdefault(secret, f"secret-{len(assigned) + 1}")
    return labels


def _parse_inactive_service(name: str, spec: Mapping[str, Any]) -> InactiveService:
    # Only names are read: this service's settings can hold secrets.
    where = f"services.{name}"
    names = {alias for aliases in _network_aliases(spec, where).values() for alias in aliases}
    names.update(spec[key] for key in ("container_name", "hostname") if spec.get(key))
    with _validating(where):
        return InactiveService(
            name=name,
            names=tuple(sorted(names, key=str)),
            profiles=tuple(sorted(_strings(spec.get("profiles"), f"{where}.profiles"))),
        )


def _network_aliases(spec: Mapping[str, Any], where: str) -> dict[str, tuple[str, ...]]:
    networks = _mapping(spec.get("networks"), f"{where}.networks", allow_missing=True)
    return {
        network: tuple(
            _strings(
                _mapping(options, f"{where}.networks.{network}", allow_missing=True).get("aliases"),
                f"{where}.networks.{network}.aliases",
            )
        )
        for network, options in sorted(networks.items())
    }


def _parse_service(name: str, spec: Mapping[str, Any], secret_labels: dict[str, str]) -> Service:
    where = f"services.{name}"
    ports = _sequence(spec.get("ports"), f"{where}.ports")
    depends_on = _mapping(spec.get("depends_on"), f"{where}.depends_on", allow_missing=True)
    networks = _mapping(spec.get("networks"), f"{where}.networks", allow_missing=True)
    environment = _mapping(spec.get("environment"), f"{where}.environment", allow_missing=True)
    healthcheck = _mapping(spec.get("healthcheck"), f"{where}.healthcheck", allow_missing=True)
    expose = _sequence(spec.get("expose"), f"{where}.expose")
    links = _sequence(spec.get("links"), f"{where}.links")
    network_aliases = _network_aliases(spec, where)

    port_models = tuple(
        _parse_port(_mapping(port, port_where), port_where)
        for index, port in enumerate(ports)
        for port_where in [f"{where}.ports[{index}]"]
    )
    dependency_models = tuple(
        _parse_dependency(
            dependency,
            _mapping(dependency_spec, dependency_where, allow_missing=True),
            dependency_where,
        )
        for dependency, dependency_spec in sorted(depends_on.items())
        for dependency_where in [f"{where}.depends_on.{dependency}"]
    )
    healthcheck_model = _parse_healthcheck(healthcheck, environment, f"{where}.healthcheck")

    with _validating(where):
        return Service(
            name=name,
            image=spec.get("image"),
            has_build=spec.get("build") is not None,
            ports=port_models,
            networks=tuple(sorted(networks)),
            depends_on=dependency_models,
            environment=dict(environment),
            restart=spec.get("restart"),
            healthcheck=healthcheck_model,
            expose=tuple(str(port) for port in expose),
            network_aliases={net: aliases for net, aliases in network_aliases.items() if aliases},
            container_name=spec.get("container_name"),
            hostname=spec.get("hostname"),
            network_mode=spec.get("network_mode"),
            links=tuple(links),
            extra_hosts=_extra_hosts(spec.get("extra_hosts"), f"{where}.extra_hosts"),
            external_links=_external_links(spec.get("external_links"), f"{where}.external_links"),
            custom_dns=_has_custom_dns(spec),
            secret_labels=secret_labels,
            hidden_addresses=hidden_addresses(environment),
            has_init_scripts=_has_init_scripts(spec),
            mounts_rabbitmq_config=_mounts_rabbitmq_config(spec),
            mounts_old_postgres_path=_mounts_old_postgres_path(spec),
            scale=_scale(spec),
            quoted_variables=quoted_variables(environment),
            **_command_facts(spec),
        )


def _scale(spec: Mapping[str, Any]) -> int | None:
    deploy = spec.get("deploy")
    replicas = deploy.get("replicas") if isinstance(deploy, dict) else None
    scale = spec.get("scale")
    return replicas if scale is None else scale


def _has_custom_dns(spec: Mapping[str, Any]) -> bool:
    """Whether its `dns` or `dns_search` can know names that are not in this project.

    Public servers know no name without a domain, 127.0.0.11 is Docker's own server, and
    the search domain `.` means none.
    """
    if any(domain not in ("", ".") for domain in _one_or_more(spec.get("dns_search"))):
        return True
    for server in _one_or_more(spec.get("dns")):
        try:
            address = ipaddress.ip_address(server)
        except ValueError:
            return True
        if not address.is_global and str(address) != "127.0.0.11":
            return True
    return False


def _one_or_more(value: object) -> list[str]:
    """A setting that is one text or a list of them."""
    return [str(item) for item in (value if isinstance(value, list) else [value]) if item]


def _has_init_scripts(spec: Mapping[str, Any]) -> bool:
    """Whether scripts are mounted where database images look for them, or given to `mysqld`."""
    command = spec.get("command")
    words = command if isinstance(command, list) else []
    return any(f"{target}/".startswith(_INIT_SCRIPTS) for target in _file_targets(spec)) or any(
        _INIT_FILE.match(str(word)) for word in words
    )


def _mounts_rabbitmq_config(spec: Mapping[str, Any]) -> bool:
    """Whether files of the rabbitmq image are replaced that can set its users."""
    return any(
        f"{target}/".startswith(f"{_RABBITMQ_FOLDER}/")
        and target != f"{_RABBITMQ_FOLDER}/enabled_plugins"
        for target in _file_targets(spec)
    )


def _file_targets(spec: Mapping[str, Any]) -> Iterable[str]:
    """Where files and folders are mounted."""
    for key in ("volumes", "configs", "secrets"):
        mounts = spec.get(key)
        for mount in mounts if isinstance(mounts, list) else []:
            target = mount.get("target") if isinstance(mount, dict) else None
            if isinstance(target, str):
                yield target


def _mounts_old_postgres_path(spec: Mapping[str, Any]) -> bool:
    """Whether the old data folder of the postgres image is mounted, and nothing next to it."""
    mounts = spec.get("volumes")
    targets = [
        str(mount.get("target")).rstrip("/")
        for mount in (mounts if isinstance(mounts, list) else [])
        if isinstance(mount, dict)
    ]
    targets += [mount.partition(":")[0].rstrip("/") for mount in _one_or_more(spec.get("tmpfs"))]
    inside = {path for path in targets if f"{path}/".startswith(f"{_POSTGRES_FOLDER}/")}
    return inside == {f"{_POSTGRES_FOLDER}/data"}


def _command_facts(spec: Mapping[str, Any]) -> dict[str, Any]:
    """What the database rules need from the command, which itself is not kept."""
    command = spec.get("command")
    words = [str(word) for word in command] if isinstance(command, list) else []
    # The entrypoints of the images add the server's name in front of options.
    is_server = not words or words[0] in _SERVERS or words[0].startswith("-")
    port = _POSTGRES_PORT.search(" ".join(words)) if is_server else None
    return {
        "runs_other_program": bool(spec.get("entrypoint")) or not is_server,
        "command_port": int(port[1]) if port else None,
    }


def _extra_hosts(value: object, where: str) -> tuple[str, ...]:
    """The host names in `extra_hosts`, without their addresses.

    Depending on its version, Compose prints ``name=address``,
    ``name:address`` or a mapping. Addresses can be IPv6, so only the first
    separator counts.
    """
    entries = list(value) if isinstance(value, dict) else _strings(value, where)
    return tuple(sorted({re.split("[=:]", entry, maxsplit=1)[0].lower() for entry in entries}))


def _external_links(value: object, where: str) -> tuple[str, ...]:
    """The names `external_links` give containers outside the project."""
    return tuple(sorted({link.rpartition(":")[2].lower() for link in _strings(value, where)}))


def _parse_port(spec: Mapping[str, Any], where: str) -> PortMapping:
    published = spec.get("published")
    with _validating(where):
        return PortMapping(
            target=_required(spec, "target", where),
            published=None if published is None else str(published),
            protocol=spec.get("protocol") or "tcp",
            host_ip=spec.get("host_ip"),
        )


def _parse_dependency(service: str, spec: Mapping[str, Any], where: str) -> ServiceDependency:
    with _validating(where):
        return ServiceDependency(
            service=service,
            condition=spec.get("condition") or "service_started",
            required=spec.get("required", True),
        )


def _parse_healthcheck(
    spec: Mapping[str, Any], environment: Mapping[str, Any], where: str
) -> Healthcheck | None:
    # The test command can carry inline secrets, so of it only names of variables
    # are kept. A disabled healthcheck counts as no healthcheck.
    if not spec or spec.get("disable") or spec.get("test") == ["NONE"]:
        return None
    with _validating(where):
        return Healthcheck(
            interval=spec.get("interval"),
            timeout=spec.get("timeout"),
            retries=spec.get("retries"),
            unexpanded=unexpanded_variables(spec.get("test"), environment),
        )


def _parse_network(name: str, spec: Mapping[str, Any], where: str) -> Network:
    with _validating(where):
        return Network(
            name=name,
            driver=spec.get("driver"),
            external=bool(spec.get("external", False)),
            resource_name=spec.get("name"),
        )


@contextmanager
def _validating(where: str) -> Iterator[None]:
    """Turn a Pydantic `ValidationError` into a safe `ComposeOutputError`."""
    try:
        yield
    except ValidationError as error:
        raise ComposeOutputError(_describe_validation_error(error, where)) from None


def _mapping(value: object, where: str, *, allow_missing: bool = False) -> dict[str, Any]:
    if value is None and allow_missing:
        return {}
    if not isinstance(value, dict):
        raise ComposeOutputError(f"Compose output has an unexpected shape at {where}.")
    return value


def _required(spec: Mapping[str, Any], key: str, where: str) -> Any:
    # Returns Any on purpose: the model then validates the value's type.
    if spec.get(key) is None:
        raise ComposeOutputError(f"Compose output is missing '{key}' at {where}.")
    return spec[key]


def _sequence(value: object, where: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ComposeOutputError(f"Compose output has an unexpected shape at {where}.")
    return value


def _strings(value: object, where: str) -> list[str]:
    entries = _sequence(value, where)
    if not all(isinstance(entry, str) for entry in entries):
        raise ComposeOutputError(f"Compose output has an unexpected shape at {where}.")
    return entries


def _describe_validation_error(error: ValidationError, where: str) -> str:
    # Pydantic's own message includes the offending input values, which can be
    # secrets. Report only field locations and error types.
    problems = [
        f"{'.'.join(str(part) for part in detail['loc'])} ({detail['type']})"
        for detail in error.errors(include_input=False, include_url=False)
    ]
    shown = "; ".join(problems[:3])
    more = f" and {len(problems) - 3} more" if len(problems) > 3 else ""
    return f"Compose output has unexpected values at {where}: {shown}{more}."


# Compose errors that end with the value they are about.
_REST_IS_A_VALUE = re.compile(
    r"""(?P<message>unterminated\ quoted\ value|\ in\ variable\ name|Invalid\ template:
        |invalid\ interpolation\ format\ for\ \S+
         (?:\s+You\ may\ need\ to\ escape\ any\ \$\ with\ another\ \$\.)?)
        \s.*""",
    re.VERBOSE | re.DOTALL,
)
_COMPOSE_WARNING = re.compile(r"\blevel=warning\b|^WARN\[")
_NO_COMPOSE_PLUGIN = re.compile(r"unknown flag: --format|is not a docker command")
# Compose 2.2.3 and older refuse the `name` in a Compose file.
_OLD_COMPOSE = re.compile(r"\(root\) Additional property name is not allowed")
_VALUE_IN_BACKTICKS = re.compile(r"(?P<message>cannot unmarshal !!\w+ )`[^`]*`")


def safe_stderr(stderr: str) -> str:
    """Redact, then truncate, a command's error output so it is safe to show."""
    known_secrets = sensitive_environment_values()
    text = _REST_IS_A_VALUE.sub(rf"\g<message> {REDACTED}", stderr.strip())
    text = _VALUE_IN_BACKTICKS.sub(rf"\g<message>`{REDACTED}`", text)
    # Redact first, then truncate, so a cut can never leave part of a secret
    # that the redaction patterns would no longer recognize.
    text = redact_text(text, known_values=known_secrets)
    # Compose prints its warnings first and the error last.
    lines = text.splitlines()
    others = [line for line in lines if not _COMPOSE_WARNING.search(line)]
    hidden = len(lines) - len(others)
    if hidden and any(line.strip() for line in others):
        text = "\n".join(others).strip()
    else:
        hidden = 0
    if len(text) > MAX_STDERR_CHARS:
        text = "[truncated] " + text[-MAX_STDERR_CHARS:]
    if hidden:
        text += f" ({hidden} warning{'' if hidden == 1 else 's'} not shown)"
    return text


def _config_error_message(result: RunResult) -> str:
    if _NO_COMPOSE_PLUGIN.search(result.stderr):
        return (
            "The Docker Compose plugin was not found. Install it "
            "(https://docs.docker.com/compose/install/) and check it with: docker compose version"
        )
    if _OLD_COMPOSE.search(result.stderr):
        return (
            "This version of Docker Compose is too old. StackDoctor needs "
            "Docker Compose 2.3.4 or later; check yours with: docker compose version"
        )
    stderr = safe_stderr(result.stderr)
    message = f"docker compose config failed with exit code {result.returncode}"
    return f"{message}: {stderr}" if stderr else f"{message}."
