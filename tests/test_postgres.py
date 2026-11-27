"""Tests for secret equality labels and the PostgreSQL rules (SD106-SD108)."""

from typing import Any

import pytest
from pydantic import ValidationError

from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.models import ComposeProject, Finding, Service
from stackdoctor.postgres import credential_mismatch, database_mismatch, missing_superuser_password
from stackdoctor.validation import validate_project

PW_A = "SD_FAKE_SENTINEL_POSTGRES_A_0601"
PW_B = "SD_FAKE_SENTINEL_POSTGRES_B_0602"


def project(**services: dict[str, Any]) -> ComposeProject:
    return parse_compose_config({"name": "demo", "services": services})


# Compose always attaches services to the project's default network.
NETWORKS = {"default": None}


def db(**environment: str | None) -> dict[str, Any]:
    return {"image": "postgres:17-alpine", "environment": environment, "networks": NETWORKS}


def api(**environment: str | None) -> dict[str, Any]:
    return {"image": "example/api:1.0", "environment": environment, "networks": NETWORKS}


def ids(findings: list[Finding] | tuple[Finding, ...]) -> list[tuple[str, str, str | None]]:
    return [(f.rule_id, f.severity.value, f.service) for f in findings]


def labels(compose: ComposeProject) -> dict[str, dict[str, str]]:
    return {service.name: service.secret_labels for service in compose.services}


# --- Equality labels ---------------------------------------------------------------------


def test_equal_secrets_share_a_label_across_services() -> None:
    compose = project(
        api=api(DATABASE_URL=f"postgres://app:{PW_A}@db/app", CACHE_TOKEN=PW_B),
        db=db(POSTGRES_PASSWORD=PW_A),
        worker=api(DB_PASSWORD=PW_B, LOG_LEVEL="info"),
    )

    assert labels(compose) == {
        "api": {"CACHE_TOKEN": "secret-1", "DATABASE_URL": "secret-2"},
        "db": {"POSTGRES_PASSWORD": "secret-2"},
        "worker": {"DB_PASSWORD": "secret-1"},
    }


def test_files_empty_values_and_urls_without_passwords_get_no_label() -> None:
    compose = project(
        db=db(
            POSTGRES_PASSWORD_FILE="/run/secrets/db",
            POSTGRES_PASSWORD="",
            REPLICA_URL="postgres://replica@other/app",
            API_TOKEN=None,
        )
    )

    assert labels(compose) == {"db": {}}


def test_labels_never_contain_values() -> None:
    compose = project(api=api(DATABASE_URL=f"postgres://app:{PW_A}@db/app"), db=db())

    dumped = compose.model_dump_json() + validate_project(compose).model_dump_json()
    assert PW_A not in dumped


def test_label_field_only_accepts_labels() -> None:
    with pytest.raises(ValidationError, match="only hold labels"):
        Service(name="api", secret_labels={"DB_PASSWORD": PW_A})


# --- SD106 credential mismatch ------------------------------------------------------------


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        ({"DATABASE_URL": f"postgres://app:{PW_B}@db:5432/app"}, [("SD106", "error", "api")]),
        ({"DATABASE_URL": f"postgresql://app:{PW_A}@db:5432/app"}, []),
        ({"DB_HOST": "db", "DB_USER": "app", "DB_PASSWORD": PW_B}, [("SD106", "error", "api")]),
        ({"db_host": "db:5432", "db_user": "app", "db_passwd": PW_A}, []),
        ({"DATABASE_URL": "postgres://app@db:5432/app"}, []),  # no password to compare
        ({"DB_HOST": "db", "DB_USER": "app"}, []),
        ({"DB_HOST": "db", "DB_USER": "app", "DB_PASSWORD_FILE": "/run/secrets/x"}, []),
    ],
)
def test_password_mismatch(client: dict[str, str], expected: list[Any]) -> None:
    compose = project(api=api(**client), db=db(POSTGRES_USER="app", POSTGRES_PASSWORD=PW_A))

    assert ids(list(credential_mismatch(compose))) == expected


def test_password_mismatch_cites_both_labels() -> None:
    compose = project(
        api=api(DATABASE_URL=f"postgres://app:{PW_B}@db/app"),
        db=db(POSTGRES_USER="app", POSTGRES_PASSWORD=PW_A),
    )

    (finding,) = credential_mismatch(compose)

    assert [(ref.path, ref.excerpt) for ref in finding.evidence] == [
        (("services", "api", "secret_labels", "DATABASE_URL"), "secret-1"),
        (("services", "db", "secret_labels", "POSTGRES_PASSWORD"), "secret-2"),
    ]
    assert PW_A not in finding.model_dump_json() and PW_B not in finding.model_dump_json()


@pytest.mark.parametrize(
    "server",
    [
        {"POSTGRES_PASSWORD_FILE": "/run/secrets/db"},
        # Its value is redacted (the key contains "auth"), so any value skips.
        {"POSTGRES_PASSWORD": PW_A, "POSTGRES_HOST_AUTH_METHOD": "trust"},
        {"POSTGRES_PASSWORD": PW_A, "POSTGRES_HOST_AUTH_METHOD": "md5"},
    ],
)
def test_password_is_not_compared_when_the_server_does_not_say(server: dict[str, str]) -> None:
    compose = project(
        api=api(DATABASE_URL=f"postgres://postgres:{PW_B}@db/postgres"), db=db(**server)
    )

    assert list(credential_mismatch(compose)) == []


def test_unknown_user_is_a_warning_and_skips_the_password() -> None:
    compose = project(
        api=api(DATABASE_URL=f"postgres://app:{PW_B}@db/app"),
        db=db(POSTGRES_PASSWORD=PW_A),  # creates the default user "postgres"
    )

    (finding,) = credential_mismatch(compose)

    assert ids([finding]) == [("SD106", "warning", "api")]
    assert '"postgres"' in finding.message
    assert finding.evidence[1].path == ("services", "db", "environment")


def test_prefix_pair_user_mismatch_cites_the_user_variable() -> None:
    compose = project(
        api=api(PG_HOST="db", PG_USER="admin", PG_PASSWORD=PW_A),
        db=db(POSTGRES_USER="app", POSTGRES_PASSWORD=PW_A),
    )

    (finding,) = credential_mismatch(compose)

    assert [ref.path[-1] for ref in finding.evidence] == ["PG_USER", "POSTGRES_USER"]


@pytest.mark.parametrize(
    "services",
    [
        # Not PostgreSQL: MySQL has other variables.
        {"api": api(DB_HOST="db", DB_PASSWORD=PW_B), "db": {"image": "mysql:8"}},
        # A service referring to itself.
        {"db": db(POSTGRES_PASSWORD=PW_A, SELF_URL=f"postgres://postgres:{PW_B}@db/x")},
        # A URL to a PostgreSQL service with another scheme is not a login.
        {
            "api": api(HEALTH_URL=f"http://postgres:{PW_B}@db:8080/"),
            "db": db(POSTGRES_PASSWORD=PW_A),
        },
    ],
)
def test_non_clients_are_ignored(services: dict[str, Any]) -> None:
    assert list(credential_mismatch(project(**services))) == []


# --- SD107 missing superuser password -----------------------------------------------------


@pytest.mark.parametrize(
    ("environment", "expected_path"),
    [
        ({"POSTGRES_USER": "app"}, ("services", "db", "environment")),
        ({"POSTGRES_PASSWORD": ""}, ("services", "db", "environment", "POSTGRES_PASSWORD")),
        ({"POSTGRES_PASSWORD": None}, ("services", "db", "environment", "POSTGRES_PASSWORD")),
    ],
)
def test_missing_or_empty_password(
    environment: dict[str, str | None], expected_path: tuple[str, ...]
) -> None:
    (finding,) = missing_superuser_password(project(db=db(**environment)))

    assert ids([finding]) == [("SD107", "warning", "db")]
    assert finding.evidence[0].path == expected_path


@pytest.mark.parametrize(
    "services",
    [
        {"db": db(POSTGRES_PASSWORD=PW_A)},
        {"db": db(POSTGRES_PASSWORD_FILE="/run/secrets/db")},
        {"db": db(POSTGRES_HOST_AUTH_METHOD="trust")},
        {"db": {"image": "bitnami/postgresql:17"}},  # another image, other variables
        {"db": {"image": "registry.example.com/team/postgres:17", "environment": {}}} | {},
    ],
)
def test_password_present_or_not_the_official_image(services: dict[str, Any]) -> None:
    findings = list(missing_superuser_password(project(**services)))

    expected = 1 if services["db"]["image"].endswith("team/postgres:17") else 0
    assert len(findings) == expected


# --- SD108 database mismatch --------------------------------------------------------------


@pytest.mark.parametrize(
    ("client", "server", "expected"),
    [
        ({"DATABASE_URL": f"postgres://app:{PW_A}@db/orders"}, {"POSTGRES_DB": "app"}, 1),
        ({"DATABASE_URL": f"postgres://app:{PW_A}@db/app"}, {"POSTGRES_DB": "app"}, 0),
        ({"DATABASE_URL": f"postgres://app:{PW_A}@db/app"}, {}, 0),  # defaults to the user
        ({"DATABASE_URL": f"postgres://app:{PW_A}@db"}, {"POSTGRES_DB": "x"}, 0),  # no name
        ({"DB_HOST": "db", "DB_USER": "app", "DB_NAME": "orders"}, {}, 1),
        ({"DB_HOST": "db", "DB_USER": "app", "DB_DATABASE": "app"}, {}, 0),
        # The user does not exist either: SD106 reports it, SD108 stays quiet.
        ({"DATABASE_URL": f"postgres://other:{PW_A}@db/orders"}, {}, 0),
    ],
)
def test_database_mismatch(client: dict[str, str], server: dict[str, str], expected: int) -> None:
    compose = project(
        api=api(**client), db=db(POSTGRES_USER="app", POSTGRES_PASSWORD=PW_A, **server)
    )

    findings = list(database_mismatch(compose))

    assert ids(findings) == [("SD108", "warning", "api")] * expected


def test_database_default_is_cited_through_the_environment() -> None:
    compose = project(
        api=api(DB_HOST="db", DB_USER="app", DB_NAME="orders"),
        db=db(POSTGRES_USER="app", POSTGRES_PASSWORD=PW_A),
    )

    (finding,) = database_mismatch(compose)

    assert '"app"' in finding.message
    assert [ref.path for ref in finding.evidence] == [
        ("services", "api", "environment", "DB_NAME"),
        ("services", "db", "environment"),
    ]


def test_full_reports_with_postgres_findings_check_out() -> None:
    compose = project(
        api=api(DATABASE_URL=f"postgres://app:{PW_B}@db/orders"),
        db=db(POSTGRES_USER="app", POSTGRES_PASSWORD=PW_A),
        other=db(),
    )

    report = validate_project(compose)

    check_report(report)
    assert ids(report.findings) == [
        ("SD106", "error", "api"),
        ("SD107", "warning", "other"),
        ("SD108", "warning", "api"),
    ]
