"""Tests for secret equality labels and the PostgreSQL rules (SD106-SD108)."""

from typing import Any

import pytest
from pydantic import ValidationError

from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.models import ComposeProject, Finding, Service, ValidationReport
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
        # A URL for SQLAlchemy also names the driver.
        (
            {"DATABASE_URL": f"postgresql+asyncpg://app:{PW_B}@db:5432/app"},
            [("SD106", "error", "api")],
        ),
        ({"DATABASE_URL": f"postgresql+asyncpg://app:{PW_A}@db:5432/app"}, []),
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
    assert list(missing_superuser_password(project(**services))) == []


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


# --- Correct projects that were reported before --------------------------------------------


def report(client: dict[str, str], **server: Any) -> ValidationReport:
    environment = {"POSTGRES_USER": "app", "POSTGRES_PASSWORD": PW_A}
    spec = {**db(**{**environment, **server.pop("environment", {})}), **server}
    result = validate_project(project(api=api(**client), db=spec))
    check_report(result)
    return result


@pytest.mark.parametrize(
    ("client", "server"),
    [
        # Encoded in the URL, as it must be, and plain on the server.
        ({"A_URL": "postgres://my%2Duser:SDF%40X%2F1@db/my%2Ddb"}, ("my-user", "SDF@X/1", "my-db")),
        # A % that was never encoded.
        ({"A_URL": "postgres://app:SDF%40X@db/app"}, ("app", "SDF%40X", "app")),
    ],
)
def test_url_parts_are_decoded(client: dict[str, str], server: tuple[str, str, str]) -> None:
    names = ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")

    result = report(client, environment=dict(zip(names, server, strict=True)))

    assert result.findings == ()


@pytest.mark.parametrize("database", ["postgres", "template1"])
def test_built_in_databases_exist(database: str) -> None:
    client = {"DATABASE_URL": f"postgres://app:{PW_A}@db/{database}"}

    assert report(client).findings == ()


@pytest.mark.parametrize(
    "environment",
    [
        {"POSTGRES_USER": None, "POSTGRES_USER_FILE": "/run/secrets/u"},
        {"POSTGRES_DB_FILE": "/run/secrets/d"},
    ],
)
def test_settings_in_files_are_unknown(environment: dict[str, str | None]) -> None:
    user = "shop" if "POSTGRES_USER_FILE" in environment else "app"
    client = {"DATABASE_URL": f"postgres://{user}:{PW_A}@db/shop"}

    result = report(client, environment=environment)

    assert (result.findings, result.unchecked) == ((), ())


INIT = {"type": "bind", "source": "./init", "target": "/docker-entrypoint-initdb.d"}
OTHER_USER = {"DATABASE_URL": f"postgres://shop:{PW_B}@db/shop"}
OTHER_DATABASE = {"DB_HOST": "db", "DB_USER": "app", "DB_NAME": "shop"}


@pytest.mark.parametrize(
    ("server", "cause"),
    [
        ({"volumes": [INIT]}, "has_init_scripts"),
        ({"volumes": [{**INIT, "target": INIT["target"] + "/a.sql"}]}, "has_init_scripts"),
        ({"configs": [{"source": "a", "target": INIT["target"] + "/a.sql"}]}, "has_init_scripts"),
        ({"image": "supabase/postgres:17"}, "image"),
        ({"build": {"context": "."}}, "has_build"),
        ({"entrypoint": ["/my-entrypoint.sh"]}, "runs_other_program"),
        ({"command": ["sh", "-c", f"start {PW_B}"]}, "runs_other_program"),
    ],
)
@pytest.mark.parametrize(
    ("client", "rule"), [(OTHER_USER, "SD106"), (OTHER_DATABASE, "SD108")], ids=["user", "database"]
)
def test_a_customized_server_is_not_judged(
    client: dict[str, str], rule: str, server: dict[str, Any], cause: str
) -> None:
    result = report(client, **server)

    assert result.findings == ()
    (item,) = result.unchecked
    assert (item.rule_id, item.reason, item.service) == (rule, "customized_postgres", "api")
    assert (item.variable, item.host) == (next(iter(client)), "db")
    assert item.evidence[-1].path == ("services", "db", cause)
    assert PW_B not in result.model_dump_json()


def test_a_customized_server_that_matches_is_not_listed() -> None:
    client = {"DATABASE_URL": f"postgres://app:{PW_A}@db/app"}

    assert report(client, volumes=[INIT]).unchecked == ()


def test_init_scripts_do_not_excuse_a_wrong_password() -> None:
    client = {"DATABASE_URL": f"postgres://app:{PW_B}@db/app"}

    assert ids(report(client, volumes=[INIT]).findings) == [("SD106", "error", "api")]


@pytest.mark.parametrize("command", [["postgres", "-c", "max_connections=9"], ["-c", "a=b"], None])
@pytest.mark.parametrize("image", ["postgres", "docker.io/library/postgres:17@sha256:0a"])
def test_the_official_image_with_options_is_judged(command: list[str] | None, image: str) -> None:
    assert ids(report(OTHER_USER, command=command, image=image).findings) == [
        ("SD106", "warning", "api")
    ]


@pytest.mark.parametrize("port", [["-p", "5433"], ["-p5433"], ["-c", "port=5433"]])
def test_a_port_in_the_command_is_known(port: list[str]) -> None:
    client = {"DATABASE_URL": f"postgres://app:{PW_A}@db:5433/app"}

    assert report(client, command=["postgres", *port]).findings == ()
    assert ids(report(client).findings) == [("SD103", "warning", "api")]


def test_a_client_that_uses_the_postgres_image_needs_no_password() -> None:
    backup = {"image": "postgres:17", "entrypoint": ["pg_dump"], "networks": NETWORKS}

    result = validate_project(project(backup=backup))

    assert result.findings == ()


def test_an_unknown_postgres_image_without_a_password_is_noted() -> None:
    spec = {"image": "team/postgres:17", "networks": NETWORKS}

    result = validate_project(project(db=spec, other=db(POSTGRES_PASSWORD=PW_A)))

    assert result.findings == ()
    assert [n.names for n in result.notices if n.kind == "customized_postgres"] == [("db",)]


@pytest.mark.parametrize(
    "client",
    [
        {"DB_HOST": "db", "DB_LOGIN": "shop", "DB_PASSWORD": PW_B},
        {"DATABASE_URL": f"postgres://:{PW_B}@db/app"},
    ],
)
def test_a_password_without_a_known_user_is_a_warning(client: dict[str, str]) -> None:
    (finding,) = report(client).findings

    assert ids([finding]) == [("SD106", "warning", "api")]
    assert "another user" in (finding.hint or "")


def test_each_url_in_a_list_has_its_own_user_and_database() -> None:
    urls = f"postgres://one:{PW_A}@db1/one,postgres://two:{PW_B}@db2/two"
    servers = {
        "db1": db(POSTGRES_USER="one", POSTGRES_PASSWORD=PW_A),
        "db2": db(POSTGRES_USER="two", POSTGRES_PASSWORD=PW_B),
    }

    assert validate_project(project(api=api(URLS=urls), **servers)).findings == ()
    wrong = urls.replace("@db2/two", "@db2/three")
    (finding,) = validate_project(project(api=api(URLS=wrong), **servers)).findings
    assert (finding.rule_id, '"three"' in finding.title) == ("SD108", True)


def test_the_plain_and_the_encoded_password_may_both_be_variables() -> None:
    client = {
        "DATABASE_URL": "postgres://app:SDF%40X@db/app",
        "DB_PASSWORD_ENCODED": "SDF%40X",
    }

    assert report(client, environment={"POSTGRES_PASSWORD": "SDF@X"}).findings == ()


@pytest.mark.parametrize("part", ["a%1B%5B2Jb", "a%0A%3A%3Aerror"])
def test_decoded_names_never_contain_control_characters(part: str) -> None:
    for url in (f"postgres://{part}:{PW_A}@db/app", f"postgres://app:{PW_A}@db/{part}"):
        (finding,) = report({"DATABASE_URL": url}).findings
        assert (finding.title + finding.message + (finding.hint or "")).isprintable()
        assert part in finding.message


def test_an_unjudged_password_cites_both_labels() -> None:
    client = {"DB_HOST": "db", "DB_USER": "app", "DB_NAME": "app", "DB_PASSWORD": PW_B}

    (item,) = report(client, image="team/postgres:17").unchecked

    assert item.rule_id == "SD106"
    assert [ref.path[2:] for ref in item.evidence] == [
        ("secret_labels", "DB_PASSWORD"),
        ("secret_labels", "POSTGRES_PASSWORD"),
        ("image",),
    ]


def test_the_hint_names_the_port_in_the_command() -> None:
    client = {"DATABASE_URL": f"postgres://app:{PW_A}@db:5432/app"}

    (finding,) = report(client, command=["-p", "5433"]).findings

    assert (finding.rule_id, "listens on 5433" in finding.message) == ("SD103", True)
    assert (finding.hint or "").startswith("Use db:5433,")
