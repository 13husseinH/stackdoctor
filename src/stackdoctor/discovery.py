"""Discover Docker Compose projects with `docker compose config --format json`.

Compose itself resolves file merging, profiles, interpolation and the short and
long syntax forms; StackDoctor only reads its normalized output. The command is
read-only and does not need a running Docker daemon.

Secrets: the resolved output can contain real credentials, so

- results are built only from allowlisted fields into the redacting models in
  `stackdoctor.models`;
- error messages never include stdout (only its size), and stderr is redacted
  and truncated before it is put into a message;
- original exceptions are dropped (`raise ... from None`) because some of them,
  such as `json.JSONDecodeError`, `subprocess.TimeoutExpired` and Pydantic's
  `ValidationError`, carry the raw output.

Known limit: stderr redaction uses key patterns, URL credentials and the values
of sensitive-named variables in the current environment. A secret that exists
only in a `.env` file, under a key that does not look sensitive, cannot be
recognized if Compose echoes it. Compose errors normally name variables rather
than print their values.
"""

import json
import re
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from stackdoctor.dependencies import map_dependencies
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
    is_sensitive_key,
    redact_text,
    sensitive_environment_values,
    url_passwords,
)

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_STDERR_CHARS = 2000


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
    if not directory.is_dir():
        raise DiscoveryError(f"Project directory not found: {directory}")

    args = ["docker", "compose"]
    for compose_file in compose_files:
        args += ["-f", str(compose_file)]
    args += ["config", "--format", "json"]

    try:
        result = runner(args, cwd=directory, timeout=timeout)
    except FileNotFoundError:
        raise DockerNotFoundError(
            "Docker CLI not found on PATH. Install Docker with the Compose plugin."
        ) from None
    except subprocess.TimeoutExpired:
        raise ComposeTimeoutError(
            f"docker compose config did not finish within {timeout:g} seconds."
        ) from None

    if result.returncode != 0:
        raise ComposeConfigError(_config_error_message(result), result.returncode)

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        size = len(result.stdout.encode("utf-8"))
        raise ComposeOutputError(f"Compose returned invalid JSON ({size} bytes).") from None

    return parse_compose_config(data)


def parse_compose_config(
    data: object,
    *,
    inactive_services: Sequence[InactiveService] = (),
    profile_lookup: ProfileLookup = "not_needed",
) -> ComposeProject:
    """Build a redacted `ComposeProject` from parsed `docker compose config` JSON.

    Services behind inactive profiles are not in that JSON; what is known about
    them is passed in.
    """
    root = _mapping(data, "the top level")
    services = _mapping(root.get("services"), "services")
    networks = _mapping(root.get("networks"), "networks", allow_missing=True)

    specs = {name: _mapping(spec, f"services.{name}") for name, spec in sorted(services.items())}
    labels = _secret_labels(specs)
    service_models = tuple(_parse_service(name, spec, labels[name]) for name, spec in specs.items())
    network_models = tuple(
        _parse_network(name, _mapping(spec, where, allow_missing=True), where)
        for name, spec in sorted(networks.items())
        for where in [f"networks.{name}"]
    )
    with _validating("the top level"):
        return ComposeProject(
            name=_required(root, "name", "the top level"),
            services=service_models,
            networks=network_models,
            dependencies=map_dependencies(service_models),
            inactive_services=tuple(inactive_services),
            profile_lookup=profile_lookup,
        )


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
            elif is_sensitive_key(variable) and not variable.upper().endswith("_FILE"):
                secret = value
            else:
                continue
            labels[name][variable] = assigned.setdefault(secret, f"secret-{len(assigned) + 1}")
    return labels


def _parse_service(name: str, spec: Mapping[str, Any], secret_labels: dict[str, str]) -> Service:
    where = f"services.{name}"
    ports = _sequence(spec.get("ports"), f"{where}.ports")
    depends_on = _mapping(spec.get("depends_on"), f"{where}.depends_on", allow_missing=True)
    networks = _mapping(spec.get("networks"), f"{where}.networks", allow_missing=True)
    environment = _mapping(spec.get("environment"), f"{where}.environment", allow_missing=True)
    healthcheck = _mapping(spec.get("healthcheck"), f"{where}.healthcheck", allow_missing=True)
    expose = _sequence(spec.get("expose"), f"{where}.expose")
    links = _sequence(spec.get("links"), f"{where}.links")
    network_aliases = {
        network: tuple(
            _sequence(
                _mapping(options, f"{where}.networks.{network}", allow_missing=True).get("aliases"),
                f"{where}.networks.{network}.aliases",
            )
        )
        for network, options in sorted(networks.items())
    }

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
    healthcheck_model = _parse_healthcheck(healthcheck, f"{where}.healthcheck")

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
            network_mode=spec.get("network_mode"),
            links=tuple(links),
            extra_hosts=_extra_hosts(spec.get("extra_hosts"), f"{where}.extra_hosts"),
            external_links=_external_links(spec.get("external_links"), f"{where}.external_links"),
            secret_labels=secret_labels,
        )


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


def _parse_healthcheck(spec: Mapping[str, Any], where: str) -> Healthcheck | None:
    # Only timing is kept; the test command is never read (it can carry
    # inline secrets). A disabled healthcheck counts as no healthcheck.
    if not spec or spec.get("disable") or spec.get("test") == ["NONE"]:
        return None
    with _validating(where):
        return Healthcheck(
            interval=spec.get("interval"),
            timeout=spec.get("timeout"),
            retries=spec.get("retries"),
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


def safe_stderr(stderr: str) -> str:
    """Redact, then truncate, a command's error output so it is safe to show."""
    known_secrets = sensitive_environment_values()
    # Redact first, then truncate, so a cut can never leave part of a secret
    # that the redaction patterns would no longer recognize.
    text = redact_text(stderr.strip(), known_values=known_secrets)
    if len(text) > MAX_STDERR_CHARS:
        text = text[:MAX_STDERR_CHARS] + " [truncated]"
    return text


def _config_error_message(result: RunResult) -> str:
    stderr = safe_stderr(result.stderr)
    message = f"docker compose config failed with exit code {result.returncode}"
    return f"{message}: {stderr}" if stderr else f"{message}."
