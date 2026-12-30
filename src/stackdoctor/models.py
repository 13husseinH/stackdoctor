"""Data models for discovered Docker Compose projects.

These models are the only shape in which discovery results leave the engine:
the CLI prints them and the MCP server will return them. They hold an
allowlist of diagnostic fields, never the raw `docker compose config` output.
Commands, entrypoints, labels, volumes, file paths and healthcheck test
commands are deliberately absent, because they can carry secrets that pattern
matching cannot reliably catch (for example `mysqladmin ping -pSECRET`).

All models are immutable and reject unknown fields, so a field can only be
exposed by adding it here on purpose. `Service.environment` is redacted when a
model is validated, so an unredacted `Service` cannot be created by accident.
Pydantic's `model_construct()` and `model_copy(update=...)` skip validation,
so engine code must not use them on these models.
"""

import json
import re
from enum import StrEnum
from typing import Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    field_validator,
    model_validator,
)

from stackdoctor.redaction import KnownSecrets, redact_environment, redact_json

# Version of the `ValidationReport` JSON shape (docs/schema/). Bump it when a
# field is removed or changes meaning; adding an optional field does not.
REPORT_SCHEMA_VERSION = 1

# The ID of the evidence item that holds the discovered Compose configuration.
CONFIG_EVIDENCE_ID = "config"

# What an equality label for a secret value looks like (Service.secret_labels).
SECRET_LABEL = re.compile(r"secret-[1-9][0-9]*")


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PortMapping(_Model):
    """A container port, optionally published on the host."""

    target: int
    published: str | None = None
    protocol: str = "tcp"
    host_ip: str | None = None


class ServiceDependency(_Model):
    """A `depends_on` entry: which service must reach which state first."""

    service: str
    condition: str = "service_started"
    required: bool = True


class Healthcheck(_Model):
    """Timing of a service's healthcheck.

    The test command is intentionally not stored. Durations are kept as the
    strings Compose reports (for example "10s").
    """

    interval: str | None = None
    timeout: str | None = None
    retries: int | None = None
    # Variables of the service that the test receives as text (`$NAME`), because it
    # runs without a shell. See `stackdoctor.literals`.
    unexpanded: tuple[str, ...] = ()


class Service(_Model):
    """One Compose service, limited to allowlisted diagnostic fields."""

    name: str
    image: str | None = None
    has_build: bool = False
    ports: tuple[PortMapping, ...] = ()
    networks: tuple[str, ...] = ()
    depends_on: tuple[ServiceDependency, ...] = ()
    environment: dict[str, str | None] = Field(default_factory=dict)
    restart: str | None = None
    healthcheck: Healthcheck | None = None
    # Container ports declared with `expose:` (strings such as "8000", "9000/udp").
    expose: tuple[str, ...] = ()
    # Extra DNS names per network, from `networks: <name>: aliases:`.
    network_aliases: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    container_name: str | None = None
    # Docker's DNS answers to it, like to the service's name.
    hostname: str | None = None
    # "host", "none", "service:<name>", ... ; None means Compose networking.
    network_mode: str | None = None
    # Legacy `links:` entries ("db" or "db:alias").
    links: tuple[str, ...] = ()
    # Names this service can resolve without a Compose service behind them: from
    # `extra_hosts` (never the addresses) and `external_links` (the alias, if any).
    extra_hosts: tuple[str, ...] = ()
    external_links: tuple[str, ...] = ()
    # Whether it has `dns` or `dns_search`, so names can come from another DNS server.
    custom_dns: bool = False
    # Equality labels for secret values, per environment variable: equal values
    # share a label within one project ("secret-1", "secret-2", ...). Only the
    # labels are kept, never the values or hashes of them, so they reveal which
    # credentials match and nothing else. See `stackdoctor.discovery`.
    secret_labels: dict[str, str] = Field(default_factory=dict)
    # Variables holding an address that redaction hides, so it is not checked.
    hidden_addresses: tuple[str, ...] = ()
    # What the database rules need to know about settings that are not kept:
    # files mounted into /docker-entrypoint-initdb.d or given to `mysqld`, a command or
    # entrypoint that starts something else than the server, and the port in a `postgres`
    # command.
    has_init_scripts: bool = False
    # Whether its only PostgreSQL volume is at /var/lib/postgresql/data, where images
    # before version 18 keep the data.
    mounts_old_postgres_path: bool = False
    # Whether files in /etc/rabbitmq can set other users than its variables do.
    mounts_rabbitmq_config: bool = False
    runs_other_program: bool = False
    command_port: int | None = None
    # How many containers the project asks for. None if it does not say.
    scale: int | None = None
    # Variables whose value has quotes around it that are part of the value.
    quoted_variables: tuple[str, ...] = ()

    @field_validator("environment")
    @classmethod
    def _redact_environment(cls, value: dict[str, str | None]) -> dict[str, str | None]:
        return redact_environment(value)

    @field_validator("secret_labels")
    @classmethod
    def _labels_only(cls, value: dict[str, str]) -> dict[str, str]:
        # Defense in depth: nothing but a label can ever be stored here.
        if any(not SECRET_LABEL.fullmatch(label) for label in value.values()):
            raise ValueError("secret_labels may only hold labels such as secret-1")
        return value


class Network(_Model):
    """A network declared in the Compose project."""

    name: str
    driver: str | None = None
    external: bool = False
    # The Docker network's actual name, for example "myproject_default".
    resource_name: str | None = None


class Dependency(_Model):
    """One reason why ``source`` depends on ``target``.

    ``declared`` dependencies come from the Compose file's own relationships
    (`depends_on`, `links`, `network_mode: service:<name>`). ``inferred`` ones
    come from environment variables that name another service, such as a
    connection URL. A pair of services can have several records, one per
    reason. Only names, ports and schemes are stored, never values.
    """

    source: str
    target: str
    kind: Literal["declared", "inferred"]
    via: Literal["depends_on", "links", "network_mode", "environment"]
    condition: str | None = None
    variable: str | None = None
    scheme: str | None = None
    port: int | None = None


# What is known about services behind inactive profiles, which Compose leaves
# out of its output (`stackdoctor.discovery`):
# - not_needed: no host reference made it worth asking;
# - no_profiles: the project uses no profiles;
# - read: `inactive_services` lists them;
# - unreadable: the project has profiles, but the services could not be read;
# - unlisted: Compose could not say whether the project has profiles.
ProfileLookup = Literal["not_needed", "no_profiles", "read", "unreadable", "unlisted"]


# Why a connection could not be judged (`stackdoctor.references`).
UncheckedReason = Literal[
    "inactive_profile",
    "external_network",
    "network_mode",
    "unclear_connection",
    "profiles_unreadable",
    "browser_or_container",
    "hidden_address",
    "empty_host",
    "customized_postgres",
    "customized_server",
    "shared_variable",
    "custom_dns",
]


class InactiveService(_Model):
    """A service that is not running because none of its profiles is active.

    Only names are kept. ``names`` holds its other DNS names: the container
    name, the hostname and network aliases.
    """

    name: str
    names: tuple[str, ...] = ()
    profiles: tuple[str, ...] = Field(min_length=1)


class ComposeProject(_Model):
    """The redacted result of discovering one Compose project."""

    name: str
    services: tuple[Service, ...]
    networks: tuple[Network, ...] = ()
    dependencies: tuple[Dependency, ...] = ()
    inactive_services: tuple[InactiveService, ...] = ()
    profile_lookup: ProfileLookup = "not_needed"
    # Profiles that no active service has.
    inactive_profiles: tuple[str, ...] = ()
    # Variables Compose replaced with an empty value because they are not set,
    # and how many more there are whose name may be part of a password.
    unset_variables: tuple[str, ...] = ()
    unnamed_unset_variables: int = 0
    # Containers StackDoctor does not read.
    jobs: int = 0
    pre_start_steps: int = 0
    # To hide the project's secrets in text from its containers. Private: it is in no
    # output, and does not show what it holds.
    _known_secrets: KnownSecrets = PrivateAttr(default_factory=KnownSecrets)

    @property
    def known_secrets(self) -> KnownSecrets:
        return self._known_secrets

    def remember_secrets(self, secrets: KnownSecrets) -> None:
        self._known_secrets = secrets


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


EvidenceSource = Literal[
    "compose_config",  # `docker compose config`, as the redacted ComposeProject
    "container_inspect",  # allowlisted fields of `docker inspect` / `docker compose ps`
    "host_probe",  # a check run from the host, such as a TCP connect to a published port
    "network_probe",  # a check run from a probe container inside a project network
    # normalized events matched in container logs, or one redacted error line of a
    # container that stopped (`stackdoctor.errorlog`)
    "container_log",
    "env_file",  # addresses in an app's .env file, and how they compare with Compose
]


class EvidenceItem(_Model):
    """One piece of collected data that findings can cite.

    ``data`` holds only allowlisted, already-redacted fields. Every string in it
    is passed through `redact_text` again on validation, as a last line of
    defense. ``description`` says how the data was collected, in a fixed form
    that never includes values (for example ``docker inspect api (state)``).
    ``collected_at`` is ``None`` for data that does not depend on time, such as
    the Compose configuration.
    """

    id: str = Field(min_length=1)
    source: EvidenceSource
    subject: str | None = None
    description: str
    collected_at: AwareDatetime | None = None
    data: dict[str, JsonValue]

    @field_validator("data")
    @classmethod
    def _redact_data(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        redacted: dict[str, JsonValue] = redact_json(value)
        return redacted


class EvidenceRef(_Model):
    """A pointer from a finding to the data that supports it.

    ``item`` is the ID of an `EvidenceItem` in the same report, and ``path``
    addresses a value inside that item's data by key, for example
    ``("services", "api", "environment", "DATABASE_URL")`` in the ``config``
    item. The path is a tuple rather than a dotted string because service names
    may contain dots. ``excerpt`` is the (already-redacted) value found there,
    rendered as text.
    """

    item: str = CONFIG_EVIDENCE_ID
    path: tuple[str | int, ...]
    excerpt: str


class Finding(_Model):
    """One problem found by a validation rule, backed by evidence."""

    rule_id: str
    severity: Severity
    title: str
    message: str
    service: str | None = None
    hint: str | None = None
    evidence: tuple[EvidenceRef, ...] = Field(min_length=1)


class UncheckedConnection(_Model):
    """A connection that could not be judged, and why.

    Not a problem: it never affects the exit code. ``rule_id`` is the rule that
    would have judged it, and ``evidence`` shows the setting and, where there is
    one, the cause.
    """

    service: str
    variable: str
    host: str | None  # None if redaction hides it, empty if the address has none
    port: int | None = None
    rule_id: Literal["SD101", "SD102", "SD104", "SD106", "SD108", "SD115"]
    reason: UncheckedReason
    message: str
    hint: str | None = None
    evidence: tuple[EvidenceRef, ...] = Field(min_length=1)


class Checked(_Model):
    """How much `validate` looked at.

    ``connections`` counts the hosts in environment variables that were judged:
    not the unchecked ones, and not hosts outside the project. ``env_files`` are the
    `.env` files of apps outside Docker that were read, and ``env_addresses`` counts the
    addresses in them that were compared with a service.
    """

    services: int
    connections: int
    env_files: tuple[str, ...] = ()
    env_addresses: int = 0


class Notice(_Model):
    """Something the user should know about what was not checked.

    Not a problem: it never affects the exit code. ``names`` are the variables,
    profiles or services it is about, if any.
    """

    kind: Literal[
        "no_services",
        "no_connections",
        "inactive_profiles",
        "unread_containers",
        "unset_variables",
        "customized_postgres",
        "services_not_running",
        "replicas",
        "log_unreadable",
        "probe_failed",
        "remote_docker",
        "env_file_unread",
        "env_file_not_compared",
    ]
    message: str
    names: tuple[str, ...] = ()


class LiveSummary(_Model):
    """What `validate --live` checked."""

    # "not_running": the project has no containers, so no live check ran.
    # "unavailable": Docker could not be asked; ``reason`` says why.
    status: Literal["checked", "not_running", "unavailable"]
    reason: str | None = None
    containers: int = 0
    host_checks: int = 0
    # PostgreSQL containers whose logs were read for known errors.
    logs: int = 0
    # Probe containers that ran (`--probe`), and probes Docker could not run.
    probes: int = 0
    probe_errors: int = 0
    # False when the time budget or the check limit stopped collection early.
    complete: bool = True


class ValidationReport(_Model):
    """The result of validating one Compose project.

    ``evidence`` holds every item the findings and unchecked connections cite,
    so a report can be checked on its own: each reference must name an item in
    it (enforced here) and resolve to its excerpt (checked by
    `stackdoctor.evidence.check_report`).
    """

    schema_version: int = REPORT_SCHEMA_VERSION
    project: str
    dependencies: tuple[Dependency, ...] = ()
    findings: tuple[Finding, ...] = ()
    error_count: int = 0
    warning_count: int = 0
    unchecked: tuple[UncheckedConnection, ...] = ()
    unchecked_count: int = 0
    checked: Checked | None = None
    notices: tuple[Notice, ...] = ()
    evidence: tuple[EvidenceItem, ...] = ()
    # Present only when live checks ran (`validate --live`).
    live: LiveSummary | None = None

    @model_validator(mode="after")
    def _check_evidence_items(self) -> Self:
        ids = [item.id for item in self.evidence]
        if len(ids) != len(set(ids)):
            raise ValueError("evidence item IDs must be unique")
        entries: tuple[Finding | UncheckedConnection, ...] = (*self.findings, *self.unchecked)
        cited = {ref.item for entry in entries for ref in entry.evidence}
        missing = sorted(cited - set(ids))
        if missing:
            raise ValueError(f"findings cite evidence items not in the report: {missing}")
        if self.unchecked_count != len(self.unchecked):
            raise ValueError("unchecked_count must be the number of unchecked connections")
        return self


def report_json_schema() -> str:
    """The JSON Schema of `ValidationReport`, as committed in docs/schema/."""
    schema = ValidationReport.model_json_schema(mode="serialization")
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"
