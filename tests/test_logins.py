"""Tests for logins to MySQL, MariaDB and RabbitMQ (SD115)."""

from typing import Any

import pytest

from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.models import ValidationReport
from stackdoctor.validation import validate_project

PW_A = "SD_FAKE_SENTINEL_LOGIN_A_1151"
PW_B = "SD_FAKE_SENTINEL_LOGIN_B_1152"
ROOT = "SD_FAKE_SENTINEL_LOGIN_ROOT_1153"

RABBIT = {"RABBITMQ_DEFAULT_USER": "shop", "RABBITMQ_DEFAULT_PASS": PW_A}
MYSQL = {"MYSQL_ROOT_PASSWORD": ROOT, "MYSQL_USER": "shop", "MYSQL_PASSWORD": PW_A}
MARIADB = {name.replace("MYSQL", "MARIADB"): value for name, value in MYSQL.items()}


def report(
    client: dict[str, str], image: str, server: dict[str, str], **more: Any
) -> ValidationReport:
    """A project where `api` connects to `srv`."""
    services = {
        "api": {"image": "example/api:1.0", "environment": client},
        "srv": {"image": image, "environment": server, **more},
    }
    for service in services.values():
        service["networks"] = {"default": None}
    result = validate_project(parse_compose_config({"name": "demo", "services": services}))
    check_report(result)
    for secret in (PW_A, PW_B, ROOT):
        assert secret not in result.model_dump_json()
    return result


def found(result: ValidationReport) -> list[tuple[str, str]]:
    return [(f.severity.value, f.title) for f in result.findings if f.rule_id == "SD115"]


UNKNOWN_USER = [("warning", "api logs in to srv as an unknown user")]
OTHER_PASSWORD = [("error", "api uses a different password than srv")]


def parts(user: str, password: str) -> dict[str, str]:
    return {"MQ_HOST": "srv", "MQ_USER": user, "MQ_PASSWORD": password}


# --- RabbitMQ ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        ({"MQ_URL": f"amqp://shop:{PW_A}@srv:5672/"}, []),
        ({"MQ_URL": f"amqp://shop:{PW_B}@srv:5672/"}, OTHER_PASSWORD),
        ({"MQ_URL": f"pyamqp://shop:{PW_B}@srv//"}, OTHER_PASSWORD),
        ({"MQ_URL": "amqp://guest:guest@srv:5672/"}, UNKNOWN_USER),
        (parts("shop", PW_A), []),
        (parts("shop", PW_B), OTHER_PASSWORD),
        (parts("guest", "guest"), UNKNOWN_USER),
        ({"MQ_HOST": "srv", "MQ_PASSWORD": PW_B}, []),  # maybe another user
        ({"MQ_HOST": "srv", "MQ_USER": "shop"}, []),
        ({"MQ_URL": "amqp://srv:5672/"}, []),
        ({"ADMIN_URL": "http://admin:admin@srv:15672/"}, []),
    ],
)
def test_rabbitmq(client: dict[str, str], expected: list[Any]) -> None:
    assert found(report(client, "rabbitmq:4-management", RABBIT)) == expected


@pytest.mark.parametrize(
    ("client", "server", "expected"),
    [
        # What is not set is `guest`.
        (("guest", "guest"), {}, []),
        (("shop", PW_A), {}, UNKNOWN_USER),
        (("guest", PW_A), {"RABBITMQ_DEFAULT_PASS": PW_A}, []),
        (("guest", PW_B), {"RABBITMQ_DEFAULT_PASS": PW_A}, OTHER_PASSWORD),
        (("shop", "guest"), {"RABBITMQ_DEFAULT_USER": "shop"}, []),
        (("guest", "guest"), {"RABBITMQ_DEFAULT_USER": "", "RABBITMQ_DEFAULT_PASS": ""}, []),
    ],
)
def test_the_default_user_of_rabbitmq(
    client: tuple[str, str], server: dict[str, str], expected: list[Any]
) -> None:
    assert found(report(parts(*client), "rabbitmq:4", server)) == expected


def test_what_a_rabbitmq_finding_says() -> None:
    url = {"MQ_URL": "amqp://guest:guest@srv:5672/"}
    (finding,) = report(url, "rabbitmq:4", RABBIT).findings

    assert finding.service == "api"
    assert 'connects to srv as "guest"' in finding.message
    assert 'only creates the user "shop"' in finding.message
    assert 'Use the user "shop"' in (finding.hint or "")
    assert [ref.path[1:] for ref in finding.evidence] == [
        ("api", "environment", "MQ_URL"),
        ("srv", "environment", "RABBITMQ_DEFAULT_USER"),
    ]

    (finding,) = report(parts("shop", PW_B), "rabbitmq:4", RABBIT).findings
    assert [ref.path[1:] for ref in finding.evidence] == [
        ("api", "secret_labels", "MQ_PASSWORD"),
        ("srv", "secret_labels", "RABBITMQ_DEFAULT_PASS"),
    ]


# --- MySQL and MariaDB -------------------------------------------------------------


@pytest.mark.parametrize(("image", "server"), [("mysql:8.4", MYSQL), ("mariadb:11.8", MARIADB)])
@pytest.mark.parametrize(
    ("client", "expected"),
    [
        (parts("shop", PW_A), []),
        (parts("shop", PW_B), OTHER_PASSWORD),
        (parts("root", ROOT), []),
        (parts("root", PW_A), OTHER_PASSWORD),
        (parts("other", PW_A), UNKNOWN_USER),
        ({"DB_URL": f"mysql://shop:{PW_B}@srv/shop"}, OTHER_PASSWORD),
        ({"DB_URL": f"mysql2://shop:{PW_B}@srv/shop"}, OTHER_PASSWORD),
        ({"DB_URL": f"mysql+pymysql://shop:{PW_B}@srv/shop"}, OTHER_PASSWORD),
        ({"DB_URL": f"mariadb://other:{PW_A}@srv/shop"}, UNKNOWN_USER),
    ],
)
def test_mysql(
    image: str, server: dict[str, str], client: dict[str, str], expected: list[Any]
) -> None:
    assert found(report(client, image, server)) == expected


def test_root_that_can_log_in_from_everywhere() -> None:
    server = {**MYSQL, "MYSQL_ROOT_HOST": "%"}

    assert found(report(parts("root", PW_B), "mysql:8.4", server)) == OTHER_PASSWORD


def test_mysql_does_not_create_a_user_without_a_password() -> None:
    server = {"MYSQL_ROOT_PASSWORD": ROOT, "MYSQL_USER": "shop"}
    (finding,) = report(parts("shop", PW_A), "mysql:8.4", server).findings

    assert (finding.rule_id, finding.severity.value) == ("SD115", "warning")
    assert "MYSQL_USER has no effect without MYSQL_PASSWORD" in finding.message
    assert finding.evidence[1].path[1:] == ("srv", "environment", "MYSQL_USER")


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        (("maria", PW_B), []),
        (("shop", PW_A), UNKNOWN_USER),
        (("maria", PW_A), OTHER_PASSWORD),
    ],
)
def test_the_names_of_mariadb_win(client: tuple[str, str], expected: list[Any]) -> None:
    server = {**MYSQL, "MARIADB_USER": "maria", "MARIADB_PASSWORD": PW_B}

    assert found(report(parts(*client), "mariadb:11.8", server)) == expected


def test_mysql_does_not_read_the_names_of_mariadb() -> None:
    server = {"MYSQL_ROOT_PASSWORD": ROOT, "MARIADB_USER": "shop", "MARIADB_PASSWORD": PW_A}

    assert found(report(parts("shop", PW_A), "mysql:8.4", server)) == UNKNOWN_USER


# --- Not known ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("client", "image", "server"),
    [
        (("shop", PW_B), "mysql:8", {**MYSQL, "MYSQL_PASSWORD": "", "MYSQL_PASSWORD_FILE": "/x"}),
        (("other", PW_B), "mysql:8", {**MYSQL, "MYSQL_USER": "", "MYSQL_USER_FILE": "/x"}),
        (("root", PW_B), "mysql:8", {"MYSQL_ROOT_PASSWORD_FILE": "/x"}),
        (("root", PW_B), "mysql:8", {**MYSQL, "MYSQL_RANDOM_ROOT_PASSWORD": "1"}),
        (("root", PW_B), "mysql:8", {**MYSQL, "MYSQL_ROOT_HOST": "localhost"}),
        (("root", PW_B), "mysql:8", {"MYSQL_ALLOW_EMPTY_PASSWORD": "1"}),
        (("shop", PW_B), "mariadb:11", {**MYSQL, "MARIADB_PASSWORD_HASH": PW_A}),
        (("root", PW_B), "mariadb:11", {"MARIADB_ROOT_PASSWORD_HASH": PW_A}),
        (("copy", PW_B), "mariadb:11", {**MYSQL, "MARIADB_REPLICATION_USER": "copy"}),
        (("other", PW_B), "rabbitmq:3.8", {"RABBITMQ_DEFAULT_USER_FILE": "/x"}),
        (("guest", PW_B), "rabbitmq:3.8", {"RABBITMQ_DEFAULT_PASS_FILE": "/x"}),
        (("other", PW_B), "bitnami/rabbitmq:4", RABBIT),
        (("other", PW_B), "bitnami/mariadb:11", MARIADB),
    ],
)
def test_logins_that_can_work(client: tuple[str, str], image: str, server: dict[str, str]) -> None:
    result = report(parts(*client), image, server)

    assert found(result) == []
    assert [item for item in result.unchecked if item.rule_id == "SD115"] == []


def mount(target: str) -> dict[str, Any]:
    return {"volumes": [{"type": "bind", "source": "/x", "target": target}]}


@pytest.mark.parametrize(
    ("user", "image", "more", "reason"),
    [
        ("other", "mysql:8", mount("/docker-entrypoint-initdb.d"), "has init scripts"),
        ("other", "mysql:8", {"command": ["--init-file", "/x.sql"]}, "has init scripts"),
        ("other", "mysql:8", {"command": ["mysqld", "--init_file=/x.sql"]}, "has init scripts"),
        ("other", "mysql:8", {"build": {"context": "."}}, "builds its own image"),
        ("shop", "mysql:8", {"build": {"context": "."}}, "builds its own image"),
        ("shop", "mysql:8", {"command": ["sh", "-c", "x"]}, "has its own command"),
        ("other", "rabbitmq:4", mount("/etc/rabbitmq/rabbitmq.conf"), "has its own configuration"),
        ("shop", "rabbitmq:4", mount("/etc/rabbitmq/definitions.json"), "its own configuration"),
        ("shop", "rabbitmq:4", mount("/etc/rabbitmq/"), "has its own configuration"),
        (
            "shop",
            "rabbitmq:4",
            {"configs": [{"source": "x", "target": "/etc/rabbitmq/conf.d/10-x.conf"}]},
            "has its own configuration",
        ),
    ],
)
def test_a_server_that_was_set_up_differently(
    user: str, image: str, more: dict[str, Any], reason: str
) -> None:
    server = RABBIT if image.startswith("rabbitmq") else MYSQL
    result = report(parts(user, PW_B), image, server, **more)

    assert found(result) == []
    (item,) = result.unchecked
    assert (item.rule_id, item.reason, item.service) == ("SD115", "customized_server", "api")
    assert (item.variable, item.host) == ("MQ_HOST", "srv")
    assert reason in item.message


@pytest.mark.parametrize(
    ("image", "more"),
    [
        # Scripts add users. They hardly ever change the first password.
        ("mysql:8", mount("/docker-entrypoint-initdb.d")),
        ("mysql:8", {"command": ["--max-connections=200"]}),
        ("rabbitmq:4", mount("/etc/rabbitmq/enabled_plugins")),
        ("rabbitmq:4", mount("/var/lib/rabbitmq")),
        ("rabbitmq:4", {"command": ["rabbitmq-server"]}),
    ],
)
def test_settings_that_do_not_change_the_login(image: str, more: dict[str, Any]) -> None:
    server = RABBIT if image.startswith("rabbitmq") else MYSQL

    assert found(report(parts("shop", PW_B), image, server, **more)) == OTHER_PASSWORD


def test_a_right_login_to_a_customized_server_is_not_listed() -> None:
    result = report(parts("shop", PW_A), "rabbitmq:4", RABBIT, build={"context": "."})

    assert result.unchecked == () and result.findings == ()


@pytest.mark.parametrize(
    "variable", ["RABBITMQ_CONFIG_FILE", "RABBITMQ_CONFIG_FILES", "RABBITMQ_CONF_ENV_FILE"]
)
def test_rabbitmq_with_a_configuration_elsewhere(variable: str) -> None:
    result = report(parts("other", PW_B), "rabbitmq:4", {**RABBIT, variable: "/opt/rabbit"})

    assert found(result) == []
    assert [item.reason for item in result.unchecked] == ["customized_server"]
    assert result.unchecked[0].evidence[1].path[1:] == ("srv", "environment", variable)
