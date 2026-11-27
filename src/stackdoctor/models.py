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

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from stackdoctor.redaction import redact_environment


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
    # "host", "none", "service:<name>", ... ; None means Compose networking.
    network_mode: str | None = None
    # Legacy `links:` entries ("db" or "db:alias").
    links: tuple[str, ...] = ()

    @field_validator("environment")
    @classmethod
    def _redact_environment(cls, value: dict[str, str | None]) -> dict[str, str | None]:
        return redact_environment(value)


class Network(_Model):
    """A network declared in the Compose project."""

    name: str
    driver: str | None = None
    external: bool = False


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


class ComposeProject(_Model):
    """The redacted result of discovering one Compose project."""

    name: str
    services: tuple[Service, ...]
    networks: tuple[Network, ...] = ()
    dependencies: tuple[Dependency, ...] = ()


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


class EvidenceRef(_Model):
    """A pointer to the collected data that supports a finding.

    ``path`` addresses the discovered Compose configuration by key, for example
    ``("services", "api", "environment", "DATABASE_URL")``. It is a tuple rather
    than a dotted string because service names may contain dots. ``excerpt`` is
    the (already-redacted) value found at that path, rendered as text.
    """

    source: Literal["compose_config"] = "compose_config"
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


class ValidationReport(_Model):
    """The result of validating one Compose project."""

    project: str
    dependencies: tuple[Dependency, ...] = ()
    findings: tuple[Finding, ...] = ()
    error_count: int = 0
    warning_count: int = 0
