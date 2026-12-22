"""Tests for dependency mapping and host reference extraction."""

from typing import Any

import pytest

from stackdoctor.dependencies import HostReference, find_host_references, map_dependencies
from stackdoctor.models import Dependency, Service, ServiceDependency
from stackdoctor.redaction import REDACTED

SENTINEL = "SD_FAKE_SENTINEL_DEPENDENCIES_0401"


def service(name: str, **fields: Any) -> Service:
    return Service(name=name, **fields)


def references(*services: Service) -> list[tuple[str, int | None, str | None, str, str | None]]:
    return [
        (ref.host, ref.port, ref.scheme, ref.category, ref.target)
        for ref in find_host_references(services)
    ]


# --- Host references ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (f"postgres://app:{SENTINEL}@db:5432/app", [("db", 5432, "postgres", "service", "db")]),
        ("redis://cache", [("cache", None, "redis", "service", "cache")]),
        ("http://DB:8080/health", [("db", 8080, "http", "service", "db")]),
        (
            "kafka://cache:9092,amqp://guest:x@db:5672",
            [
                ("cache", 9092, "kafka", "service", "cache"),
                ("db", 5672, "amqp", "service", "db"),
            ],
        ),
        ("https://api.stripe.com/v1", [("api.stripe.com", None, "https", "external", None)]),
        ("postgres://u:p@postgress:5432/x", [("postgress", 5432, "postgres", "unknown", None)]),
        ("http://localhost:3000", [("localhost", 3000, "http", "loopback", None)]),
        ("http://127.0.0.1:3000", [("127.0.0.1", 3000, "http", "loopback", None)]),
        ("http://[::1]:3000", [("::1", 3000, "http", "loopback", None)]),
        ("http://10.0.0.5:80", [("10.0.0.5", 80, "http", "ip", None)]),
        ("http://db:99999", [("db", None, "http", "service", "db")]),
        ("no url here", []),
        # The user name is never mistaken for a missing or hidden host.
        (f"postgres://db:{SENTINEL}@:5432/app", []),
        (f"postgres://db:{SENTINEL}@/app?host=/cloudsql/x", []),
        ("postgres://db@", []),
        (f"redis://token:{SENTINEL}", []),
        (f"postgres://auth:{SENTINEL}@db/x", [("db", None, "postgres", "service", "db")]),
        (
            "http://a:80,redis://cache",
            [("a", 80, "http", "unknown", None), ("cache", None, "redis", "service", "cache")],
        ),
    ],
)
def test_urls_in_values(value: str, expected: list[Any]) -> None:
    api = service("api", environment={"TARGET": value})

    assert references(api, service("db"), service("cache")) == expected


# Found in the real-world corpus (awesome-compose nginx-aspnet-mysql):
# ASPNETCORE_URLS=http://+:8000 is where the service listens, not a host it calls.
@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("ASPNETCORE_URLS", "http://+:8000"),
        ("ASPNETCORE_URLS", "http://localhost:5000;https://localhost:5001"),
        ("APP_URL", "http://+:8000"),
        ("APP_URL", "http://*:8000"),
        ("LISTEN_URL", "http://0.0.0.0:8080"),
        ("BIND_ADDRESS_URL", "tcp://localhost:9000"),
    ],
)
def test_listen_urls_and_wildcard_hosts_are_not_references(variable: str, value: str) -> None:
    db = service("db")
    assert references(service("api", environment={variable: value}), db) == []


def test_wildcard_host_does_not_hide_other_urls_in_the_value() -> None:
    api = service("api", environment={"UPSTREAMS": "http://+:80,http://db:5432"})

    assert references(api, service("db")) == [("db", 5432, "http", "service", "db")]


def test_redacted_url_keeps_host_and_port() -> None:
    # Redaction runs at model construction; the host and port must survive it.
    api = service("api", environment={"DATABASE_URL": f"postgres://app:{SENTINEL}@db:5432/app"})

    assert api.environment["DATABASE_URL"] == f"postgres://app:{REDACTED}@db:5432/app"
    assert references(api, service("db")) == [("db", 5432, "postgres", "service", "db")]


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"DB_HOST": "db"}, [("db", None, None, "service", "db")]),
        ({"DB_HOST": "db", "DB_PORT": "5433"}, [("db", 5433, None, "service", "db")]),
        (
            {"redis_host": "cache", "redis_port": "6379"},
            [("cache", 6379, None, "service", "cache")],
        ),
        ({"CACHE_ADDR": "cache:6379"}, [("cache", 6379, None, "service", "cache")]),
        ({"UPSTREAM_ADDRESS": "db"}, [("db", None, None, "service", "db")]),
        ({"DB_HOST": "db:5432", "DB_PORT": "1"}, [("db", 5432, None, "service", "db")]),
        # Bind and listen addresses, and a bare HOST, describe the server itself.
        ({"BIND_HOST": "localhost"}, []),
        ({"LISTEN_ADDR": "0.0.0.0:8000"}, []),
        ({"HOST": "0.0.0.0"}, []),
        # Not host-shaped.
        ({"DB_HOST": "two words"}, []),
        ({"DB_PORT": "5432"}, []),
    ],
)
def test_host_variables(environment: dict[str, str | None], expected: list[Any]) -> None:
    api = service("api", environment=environment)

    assert references(api, service("db"), service("cache")) == expected


def test_redacted_and_unset_values_are_skipped() -> None:
    api = service("api", environment={"SENTRY_DSN": f"https://{SENTINEL}@sentry.io/1", "X": None})

    assert api.environment["SENTRY_DSN"] == REDACTED
    assert references(api) == []


def test_names_resolve_through_aliases_container_names_and_links() -> None:
    db = service("db", container_name="Main-Postgres", network_aliases={"backend": ("pg",)})
    api = service(
        "api",
        links=("db:database",),
        environment={
            "A_HOST": "pg",
            "B_HOST": "main-postgres",
            "C_HOST": "database",
            "D_HOST": "db",
        },
    )

    assert [ref.target for ref in find_host_references([api, db])] == ["db", "db", "db", "db"]


def test_link_aliases_only_apply_to_the_linking_service() -> None:
    db = service("db")
    api = service("api", links=("db:database",))
    worker = service("worker", environment={"DB_HOST": "database"})

    (reference,) = find_host_references([api, db, worker])
    assert reference.category == "unknown"


def test_reference_records_source_and_variable() -> None:
    api = service("api", environment={"DATABASE_URL": "postgres://db:5432/app"})

    assert find_host_references([api, service("db")]) == (
        HostReference("api", "DATABASE_URL", "db", 5432, "postgres", "service", "db"),
    )


@pytest.mark.parametrize(
    ("environment", "has_login"),
    [
        ({"A_URL": "postgres://app:pw@db"}, True),
        ({"A_URL": "https://sometoken@db"}, True),
        ({"A_URL": "postgres://db"}, False),
        ({"DB_HOST": "db", "DB_USER": "app"}, True),
        ({"DB_HOST": "db", "DB_PASSWORD": "pw"}, True),
        ({"db_host": "db", "db_pass": "pw"}, True),
        ({"DB_HOST": "db", "DB_PASSWORD": ""}, False),
        ({"DB_HOST": "db", "DB_USER": None}, False),
        ({"DB_HOST": "db", "DB_PORT": "5432"}, False),
        ({"DB_HOST": "db", "REDIS_PASSWORD": "pw"}, False),
    ],
)
def test_references_record_whether_a_login_is_set(
    environment: dict[str, str | None], has_login: bool
) -> None:
    (reference,) = find_host_references([service("api", environment=environment), service("db")])

    assert reference.has_login is has_login


# --- Dependencies -----------------------------------------------------------------------


def test_declared_dependencies() -> None:
    services = [
        service(
            "api",
            depends_on=(ServiceDependency(service="db", condition="service_healthy"),),
            links=("db:database", "missing"),
        ),
        service("worker", network_mode="service:api"),
        service("hostnet", network_mode="host"),
        service("db"),
    ]

    assert map_dependencies(services) == (
        Dependency(
            source="api",
            target="db",
            kind="declared",
            via="depends_on",
            condition="service_healthy",
        ),
        Dependency(source="api", target="db", kind="declared", via="links"),
        Dependency(source="worker", target="api", kind="declared", via="network_mode"),
    )


def test_inferred_dependencies_skip_non_services_and_self() -> None:
    services = [
        service(
            "api",
            environment={
                "DATABASE_URL": "postgres://db:5432/app",
                "SELF_URL": "http://api:8000",
                "PAYMENTS_URL": "https://api.stripe.com",
                "TYPO_HOST": "dbb",
            },
        ),
        service("db"),
    ]

    assert map_dependencies(services) == (
        Dependency(
            source="api",
            target="db",
            kind="inferred",
            via="environment",
            variable="DATABASE_URL",
            scheme="postgres",
            port=5432,
        ),
    )


def test_duplicate_references_collapse_and_order_is_stable() -> None:
    services = [
        service("web", environment={"B_URL": "http://api:80", "A_URL": "http://api:80"}),
        service("api", environment={"DB_HOST": "db"}),
        service("db"),
    ]

    result = map_dependencies(services)

    assert [(d.source, d.target, d.variable) for d in result] == [
        ("api", "db", "DB_HOST"),
        ("web", "api", "A_URL"),
        ("web", "api", "B_URL"),
    ]
    assert map_dependencies(list(reversed(services))) == result


def test_dependencies_never_contain_values() -> None:
    services = [
        service("api", environment={"DATABASE_URL": f"postgres://app:{SENTINEL}@db:5432/app"}),
        service("db"),
    ]

    dumped = str([d.model_dump() for d in map_dependencies(services)])

    assert SENTINEL not in dumped
    assert REDACTED not in dumped
