"""Tests for the discovery data models."""

from typing import Any

import pytest
from pydantic import ValidationError

from stackdoctor.models import (
    ComposeProject,
    Healthcheck,
    Network,
    PortMapping,
    Service,
    ServiceDependency,
)
from stackdoctor.redaction import REDACTED

SENTINEL_PASSWORD = "SD_FAKE_SENTINEL_PASSWORD_0003"
SENTINEL_TOKEN = "SD_FAKE_SENTINEL_TOKEN_0004"


def make_project() -> ComposeProject:
    return ComposeProject(
        name="demo",
        services=(
            Service(
                name="api",
                image="example/api:1.0",
                ports=(PortMapping(target=8000, published="8000"),),
                networks=("backend",),
                depends_on=(ServiceDependency(service="db", condition="service_healthy"),),
                environment={
                    "DB_PASS": SENTINEL_PASSWORD,
                    "DATABASE_URL": f"postgres://app:{SENTINEL_PASSWORD}@db:5432/app",
                    "API_TOKEN": SENTINEL_TOKEN,
                    "LOG_LEVEL": "info",
                    "UNSET": None,
                },
                restart="unless-stopped",
            ),
            Service(
                name="db",
                image="postgres:17",
                networks=("backend",),
                healthcheck=Healthcheck(interval="5s", timeout="3s", retries=5),
            ),
        ),
        networks=(Network(name="backend", driver="bridge"),),
    )


def test_environment_is_redacted_on_construction() -> None:
    api = make_project().services[0]

    assert api.environment == {
        "DB_PASS": REDACTED,
        "DATABASE_URL": f"postgres://app:{REDACTED}@db:5432/app",
        "API_TOKEN": REDACTED,
        "LOG_LEVEL": "info",
        "UNSET": None,
    }


def test_environment_is_redacted_when_validated_from_json() -> None:
    raw = f'{{"name": "api", "environment": {{"SMTP_PASS": "{SENTINEL_PASSWORD}"}}}}'

    service = Service.model_validate_json(raw)

    assert service.environment == {"SMTP_PASS": REDACTED}


def test_serialized_project_contains_no_sentinels() -> None:
    dumped = make_project().model_dump_json()

    assert SENTINEL_PASSWORD not in dumped
    assert SENTINEL_TOKEN not in dumped


def test_json_round_trip_is_lossless() -> None:
    project = make_project()

    assert ComposeProject.model_validate_json(project.model_dump_json()) == project


def test_defaults() -> None:
    service = Service(name="worker")

    assert service.image is None
    assert not service.has_build
    assert service.ports == ()
    assert service.networks == ()
    assert service.depends_on == ()
    assert service.environment == {}
    assert service.healthcheck is None
    assert PortMapping(target=80).protocol == "tcp"
    assert ServiceDependency(service="db").condition == "service_started"
    assert ServiceDependency(service="db").required


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (Service, {"name": "api", "command": ["run", f"--password={SENTINEL_PASSWORD}"]}),
        (Service, {"name": "api", "labels": {"owner": "team"}}),
        # The healthcheck test command is deliberately not part of the model.
        (Healthcheck, {"interval": "5s", "test": ["CMD", "mysqladmin", "ping", "-pX"]}),
        (ComposeProject, {"name": "demo", "services": [], "volumes": {}}),
    ],
)
def test_unknown_fields_are_rejected(model: type[Any], data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        model.model_validate(data)


def test_models_are_immutable() -> None:
    service = Service(name="api")

    with pytest.raises(ValidationError, match="frozen"):
        service.name = "other"  # type: ignore[misc]  # assigning is the point of the test
