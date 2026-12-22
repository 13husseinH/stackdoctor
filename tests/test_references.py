"""Tests for the verdict on hosts that match no service, and on localhost."""

from typing import Any

import pytest

from stackdoctor.discovery import parse_compose_config
from stackdoctor.models import ComposeProject, InactiveService, ProfileLookup
from stackdoctor.references import Assessment, assess_references, needs_profiles

CACHE = {"REDIS_URL": "redis://Cache:6379"}  # mixed case on purpose
EXTERNAL = {"shared": {"external": True}, "internal": {}}


PORT = {"target": 3000, "published": "3001"}


def build(
    environment: dict[str, str],
    service: dict[str, Any] | None = None,
    networks: dict[str, Any] | None = None,
    postgres: dict[str, Any] | None = None,
    inactive: tuple[InactiveService, ...] = (),
    lookup: ProfileLookup = "not_needed",
) -> ComposeProject:
    return parse_compose_config(
        {
            "name": "demo",
            "services": {
                "api": {"environment": environment, **(service or {})},
                "postgres": postgres or {},
            },
            "networks": networks,
        },
        inactive_services=inactive,
        profile_lookup=lookup,
    )


def assess(environment: dict[str, str], *args: Any, **kwargs: Any) -> Assessment:
    (assessment,) = assess_references(build(environment, *args, **kwargs))
    assert (assessment.reason is not None) == (assessment.outcome == "unchecked")
    return assessment


def verdict(environment: dict[str, str], *args: Any, **kwargs: Any) -> tuple[str, str | None]:
    assessment = assess(environment, *args, **kwargs)
    return assessment.outcome, assessment.reason


# --- What the value itself says ------------------------------------------------


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"A_URL": "postgres://app:pw@postgress:5432/app"}, ("problem", None)),
        ({"A_URL": "redis://cache"}, ("problem", None)),
        ({"A_URL": "postgresql+asyncpg://cache/app"}, ("problem", None)),
        ({"A_URL": "http://nas:8080"}, ("problem", None)),
        # An unknown URL type can be anything: a tag, or the ID of a chat.
        ({"A_URL": "foo://cache:99"}, ("unchecked", "unclear_connection")),
        ({"A_URL": "foo://u:p@cache"}, ("unchecked", "unclear_connection")),
        ({"A_URL": "discord://token@123456789"}, ("unchecked", "unclear_connection")),
        ({"A_URL": "ubuntu:docker://node:16-bullseye"}, ("unchecked", "unclear_connection")),
        ({"A_URL": "zookeeper://cache:2181"}, ("problem", None)),
        ({"A_URL": "postgres://app:pw@:5432/app"}, ("unchecked", "empty_host")),
        ({"A_URL": "foo://cache"}, ("unchecked", "unclear_connection")),
        ({"A_URL": "s3://mybucket/x"}, ("fine", None)),
        ({"A_URL": "s3://minio:9000/x"}, ("problem", None)),
        ({"DB_HOST": "postgress", "DB_USER": "app"}, ("problem", None)),
        ({"DB_HOST": "postgress"}, ("unchecked", "unclear_connection")),
        ({"DB_HOST": "postgress:5432"}, ("unchecked", "unclear_connection")),
        ({"DB_HOST": "postgress", "DB_PORT": "5432"}, ("unchecked", "unclear_connection")),
        ({"VIRTUAL_HOST": "myapp", "VIRTUAL_PORT": "80"}, ("unchecked", "unclear_connection")),
        ({"A_URL": "http://localhost:8000"}, ("unchecked", "browser_or_container")),
        ({"A_URL": "ws://u:p@127.0.0.1"}, ("unchecked", "browser_or_container")),
        ({"A_URL": "postgres://localhost:5432"}, ("problem", None)),
        ({"DB_HOST": "localhost", "DB_PASSWORD": "pw"}, ("problem", None)),
        ({"DB_HOST": "localhost"}, ("unchecked", "unclear_connection")),
        ({"A_URL": "foo://localhost"}, ("unchecked", "unclear_connection")),
        ({"A_URL": "s3://localhost/x"}, ("fine", None)),
    ],
)
def test_verdicts_from_the_value(
    environment: dict[str, str], expected: tuple[str, str | None]
) -> None:
    assert verdict(environment) == expected


def test_matched_external_and_ip_hosts_are_not_assessed() -> None:
    environment = {
        "A_URL": "redis://postgres",
        "B_URL": "https://a.example",
        "C_URL": "tcp://10.0.0.1",
    }

    assert assess_references(build(environment)) == ()


# --- What the project says -----------------------------------------------------


def test_extra_hosts_make_a_host_known() -> None:
    assert verdict(CACHE, {"extra_hosts": ["cache=192.168.1.20"]}) == ("fine", None)


def test_external_links_make_a_host_known() -> None:
    assert verdict(CACHE, {"external_links": ["other_redis_1:cache"]}) == ("fine", None)


@pytest.mark.parametrize(
    "known",
    [
        {"extra_hosts": ["cache=192.168.1.20"]},
        {"external_links": ["other_redis_1:cache"]},
        {"links": ["db:cache"]},
    ],
)
def test_a_shared_network_brings_the_other_services_names(known: dict[str, Any]) -> None:
    # As in a VPN sidecar: api has the hosts file and the DNS of postgres.
    assert verdict(CACHE, {"network_mode": "service:postgres"}, postgres=known) == ("fine", None)


@pytest.mark.parametrize("host", ["demo-postgres-1", "demo_postgres_2", "Demo-Postgres-1"])
def test_default_container_names_are_known(host: str) -> None:
    assert verdict({"A_URL": f"redis://{host}"}) == ("fine", None)


@pytest.mark.parametrize(
    ("host", "postgres"),
    [
        ("demo-postgres-1", {"container_name": "pg"}),  # this name replaces the default
        ("demo-postgress-1", {}),
        ("other-postgres-1", {}),
        ("demo-postgres-x", {}),
    ],
)
def test_other_names_like_default_container_names_stay_a_problem(
    host: str, postgres: dict[str, Any]
) -> None:
    assert verdict({"A_URL": f"redis://{host}"}, postgres=postgres) == ("problem", None)


def test_the_default_container_name_of_an_inactive_service() -> None:
    inactive = (InactiveService(name="cache", profiles=("full",)),)

    result = verdict({"A_URL": "redis://demo-cache-1"}, inactive=inactive, lookup="read")

    assert result == ("unchecked", "inactive_profile")


def test_extra_hosts_of_another_service_do_not_count() -> None:
    other = {"extra_hosts": ["cache=192.168.1.20"]}

    assert verdict(CACHE, postgres=other) == ("problem", None)


@pytest.mark.parametrize(
    "inactive",
    [
        InactiveService(name="cache", profiles=("full",)),
        InactiveService(name="redis", names=("Cache",), profiles=("full",)),  # container name
        InactiveService(name="redis", names=("c1", "cache"), profiles=("full",)),  # alias
    ],
)
def test_inactive_profile_by_name_container_name_and_alias(inactive: InactiveService) -> None:
    result = verdict(CACHE, inactive=(inactive,), lookup="read")

    assert result == ("unchecked", "inactive_profile")


def test_external_network() -> None:
    service = {"networks": {"internal": None, "shared": None}}

    assert verdict(CACHE, service, EXTERNAL) == ("unchecked", "external_network")


def test_external_network_of_another_service_does_not_count() -> None:
    result = verdict(
        CACHE, {"networks": {"internal": None}}, EXTERNAL, {"networks": {"shared": None}}
    )

    assert result == ("problem", None)


@pytest.mark.parametrize(
    ("mode", "postgres_mode"),
    [
        ("host", None),
        ("container:x", None),
        ("some-existing-network", None),
        ("service:postgres", "host"),
        ("service:postgres", "service:api"),  # a loop
    ],
)
def test_network_mode(mode: str, postgres_mode: str | None) -> None:
    postgres = {"network_mode": postgres_mode} if postgres_mode else {}

    result = verdict(CACHE, {"network_mode": mode}, postgres=postgres)

    assert result == ("unchecked", "network_mode")


def test_network_mode_service_uses_the_other_services_networks() -> None:
    result = verdict(
        CACHE, {"network_mode": "service:postgres"}, EXTERNAL, {"networks": {"shared": None}}
    )

    assert result == ("unchecked", "external_network")


def test_network_mode_none_is_not_a_reason() -> None:
    assert verdict(CACHE, {"network_mode": "none"}) == ("problem", None)


def test_profiles_unreadable() -> None:
    assert verdict(CACHE, lookup="unreadable") == ("unchecked", "profiles_unreadable")


@pytest.mark.parametrize("lookup", ["not_needed", "no_profiles", "read", "unlisted"])
def test_other_lookup_states_keep_the_problem(lookup: ProfileLookup) -> None:
    assert verdict(CACHE, lookup=lookup) == ("problem", None)


@pytest.mark.parametrize("mode", ["host", "service:postgres", "container:x"])
def test_loopback_is_fine_in_shared_namespaces(mode: str) -> None:
    assert verdict({"A_URL": "http://localhost"}, {"network_mode": mode}) == ("fine", None)


# --- Which reason comes first ----------------------------------------------------


def test_an_inactive_profile_beats_an_external_network() -> None:
    result = verdict(
        CACHE,
        {"networks": {"shared": None}},
        EXTERNAL,
        inactive=(InactiveService(name="cache", profiles=("full",)),),
        lookup="read",
    )

    assert result == ("unchecked", "inactive_profile")


def test_an_external_network_beats_an_unclear_connection() -> None:
    assessment = assess({"VIRTUAL_HOST": "myapp"}, {"networks": {"shared": None}}, EXTERNAL)

    assert (assessment.reason, assessment.clear) == ("external_network", False)


def test_an_unclear_connection_beats_unreadable_profiles() -> None:
    result = verdict({"DB_HOST": "cache"}, lookup="unreadable")

    assert result == ("unchecked", "unclear_connection")


# --- When it is worth asking Compose about profiles --------------------------------


@pytest.mark.parametrize(
    ("environment", "service", "expected"),
    [
        ({"A_URL": "s3://mybucket"}, {}, False),
        (CACHE, {"extra_hosts": ["cache=1.2.3.4"]}, False),
        ({"A_URL": "http://localhost"}, {}, False),
        ({"A_URL": "redis://postgres"}, {}, False),
        (CACHE, {}, True),
        ({"VIRTUAL_HOST": "myapp"}, {}, True),
    ],
)
def test_needs_profiles(
    environment: dict[str, str], service: dict[str, Any], expected: bool
) -> None:
    assert needs_profiles(build(environment, service)) is expected


# --- Localhost that is right -------------------------------------------------------


@pytest.mark.parametrize(
    ("environment", "service", "expected"),
    [
        ({"A_URL": "redis://localhost:6379"}, {"expose": ["6379"]}, ("fine", None)),
        ({"A_URL": "redis://localhost:6379"}, {"expose": ["6370-6380"]}, ("fine", None)),
        ({"A_URL": "tcp://localhost:3000"}, {"ports": [PORT]}, ("fine", None)),
        # Inside the container, the published port is closed.
        ({"A_URL": "redis://localhost:3001"}, {"ports": [PORT]}, ("problem", None)),
    ],
)
def test_localhost_on_a_port_of_the_service_itself(
    environment: dict[str, str], service: dict[str, Any], expected: tuple[str, str | None]
) -> None:
    assert verdict(environment, service) == expected


@pytest.mark.parametrize("variable", ["MARIADB_ROOT_HOST", "KAFKA_ADVERTISED_HOST"])
def test_server_settings_are_not_connections(variable: str) -> None:
    prefix = variable.removesuffix("_HOST")

    project = build({variable: "localhost", f"{prefix}_PASSWORD": "pw"})

    assert assess_references(project) == ()
