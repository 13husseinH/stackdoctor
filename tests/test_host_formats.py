"""Addresses that are not a URL and not in a `*_HOST` variable."""

import time
from typing import Any

import pytest

from stackdoctor.dependencies import find_host_references
from stackdoctor.discovery import parse_compose_config
from stackdoctor.models import ComposeProject
from stackdoctor.redaction import redact_text
from stackdoctor.validation import validate_project

NET = {"networks": {"default": None}}


def project(environment: dict[str, str], **others: Any) -> ComposeProject:
    services = {"app": {"environment": environment}, **others}
    return parse_compose_config(
        {
            "name": "demo",
            "services": {name: {**NET, **spec} for name, spec in services.items()},
            "networks": {"default": None},
        }
    )


def hosts(environment: dict[str, str]) -> list[tuple[str, int | None]]:
    return [(r.host, r.port) for r in find_host_references(project(environment).services)]


@pytest.mark.parametrize(
    ("variable", "value", "expected"),
    [
        ("Db__Default", "Host=db;Port=5432;Database=x;Username=u;Password=fake", [("db", 5432)]),
        ("Db__Default", "Server=db,1433;User Id=sa;Password=fake;Encrypt=false", [("db", 1433)]),
        ("Db__Default", "Password=fake 1;Data Source=tcp:db;Initial Catalog=x;", [("db", None)]),
        ("Db__Default", r"Server=db\SQLEXPRESS;Database=x", [("db", None)]),
        ("Db__Default", "Host=a:5433,b;Database=x", [("a", 5433), ("b", None)]),
        ("POSTGRES_URL", "host=db user=u password=fake port=5432", [("db", 5432)]),
        ("POSTGRES_URL", "dbname=x host = 'db' password='fa ke'", [("db", None)]),
        ("KAFKA_BOOTSTRAP_SERVERS", "a:9092, b:9093", [("a", 9092), ("b", 9093)]),
        ("Kafka__BootstrapServers", "kafka:9092", [("kafka", 9092)]),
        ("spring.kafka.bootstrap-servers", "kafka:9092", [("kafka", 9092)]),
        ("KAFKA_BROKERCONNECT", "kafka:9092", [("kafka", 9092)]),
        ("KAFKA_ZOOKEEPER_CONNECT", "zoo:2181/kafka", [("zoo", 2181)]),
        ("MQTT_BROKER", "mosquitto:1883", [("mosquitto", 1883)]),
    ],
)
def test_hosts_that_are_read(
    variable: str, value: str, expected: list[tuple[str, int | None]]
) -> None:
    assert hosts({variable: value}) == expected


def test_a_server_with_a_login_of_its_own() -> None:
    assert hosts({"SMTP_SERVER": "mail", "SMTP_PORT": "25", "SMTP_USER": "u"}) == [("mail", 25)]
    assert hosts({"X_DB_SERVER": "mongo", "X_DB_ROOT_PASSWORD": "fake"}) == [("mongo", None)]
    assert hosts({"MONGO_HOSTNAME": "mongo", "MONGO_USERNAME": "u"}) == [("mongo", None)]
    assert hosts({"X_DB_SERVER": "mongo", "X_DB_ADMINUSERNAME": "u"}) == [("mongo", None)]


@pytest.mark.parametrize(
    "environment",
    [
        {"WEB_SERVER": "gunicorn"},
        {"WEB_SERVER": "nginx", "WEB_PORT": "8080"},
        {"SMTP_SERVER": "mail:25"},
        {"MESSAGE_BROKER": "rabbitmq:3"},  # an image and its version
        {"KEYCLOAK_HOSTNAME": "localhost", "KEYCLOAK_ADMIN_USER": "admin"},
        {"KEYCLOAK_HOSTNAME": "login", "KEYCLOAK_ADMIN_USER": "admin"},
        {"KAFKA_BROKERS": "-:9092"},
        {"DB": "Data Source=shop;Password=fake;Mode=Memory;Cache=Shared"},
        {"DB": "Address=home;User=Bob"},
        {"DB": "Server=1433;Password=fake"},
        {"DB": "Host=[REDACTED];Port=5432;Database=x"},
        {"DB": "host=db user=u " + "a=b " * 600},
        {"REV_SERVER": "true", "REV_PORT": "80"},
        {"APP_HOSTNAME": "blog", "APP_PORT": "80"},
        {"KC_HOSTNAME": "localhost", "KC_DB_USERNAME": "u"},
        {"HOSTNAME": "web", "USER": "u"},
        {"KAFKA_BROKERS": "kafka"},
        {"KAFKA_BROKERS": "3"},
        {"KAFKA_ADVERTISED_BROKERS": "kafka:9092"},
        {"ALLOWED_SERVERS": "a:1,b:2"},
        {"OPTIONS": "host=db"},
        {"OPTIONS": "host=db;color=red"},
        {"OPTIONS": "run host=db user=u"},
        {"OPTIONS": "Database=x;Password=fake"},
        {"DB": "Server=(localdb)\\x;Database=y"},
        {"DB": "Server=.;Database=y"},
        {"DB": "host=/var/run/postgresql user=u"},
    ],
)
def test_other_settings_are_not_hosts(environment: dict[str, str]) -> None:
    assert hosts(environment) == []


@pytest.mark.parametrize(
    "environment",
    [
        # As in the image mongo-express: the login is not simply `<prefix>_USER`.
        {"ME_CONFIG_MONGODB_SERVER": "mongodb", "ME_CONFIG_MONGODB_ADMINUSERNAME": "root"},
        {"ConnectionStrings__Main": "Host=mongodb;Database=x"},
        {"KAFKA_BOOTSTRAP_SERVERS": "mongodb:27017"},
    ],
)
def test_a_wrong_name_is_an_error(environment: dict[str, str]) -> None:
    report = validate_project(project(environment, mongo={"image": "mongo"}))

    (finding,) = report.findings
    assert (finding.rule_id, finding.title) == ("SD101", 'Unknown host "mongodb"')
    assert finding.hint is not None and 'Did you mean "mongo"?' in finding.hint


@pytest.mark.parametrize(
    "environment",
    [
        {"APP_SERVER": "gunicorn", "APP_USER": "app"},
        {"WEB_SERVER": "apache", "WEB_USER": "www-data"},
        {"FEEDBACK_SERVER": "mailer", "FEEDBACK_USER": "u"},
        {"APP_HOSTNAME": "shop", "APP_USER": "app"},
        {"APP_HOSTNAME": "db-main", "APP_USER": "app"},  # shares a prefix with a container
        {"DB_HOSTNAME": "dbs", "DB_USER": "app"},
        {"DB": "Data Source=dbs;User Id=system;Password=fake"},
        {"C": "Data Source=ORCL;User Id=system;Password=fake"},  # a name in tnsnames.ora
        {"C": "Data Source=shop;Password=fake"},  # a file of SQLite
    ],
)
def test_a_name_that_may_not_be_a_connection(environment: dict[str, str]) -> None:
    report = validate_project(project(environment, db={"image": "postgres:17"}))

    assert "SD101" not in {f.rule_id for f in report.findings}
    assert "SD104" not in {f.rule_id for f in report.findings}
    (item,) = report.unchecked
    assert item.reason == "unclear_connection"
    assert "can also mean something else" in item.message


@pytest.mark.parametrize(
    ("variable", "value"), [("WEB_SERVER", "nginx"), ("APP_HOSTNAME", "nginx")]
)
def test_other_rules_do_not_judge_such_a_name(variable: str, value: str) -> None:
    prefix = variable.partition("_")[0]
    env = {variable: value, f"{prefix}_USER": "u", f"{prefix}_PORT": "8080"}
    nginx = {"ports": [{"target": 80, "published": "8080"}]}

    assert not validate_project(project(env, nginx=nginx)).findings
    apart = parse_compose_config(
        {
            "name": "demo",
            "services": {
                "app": {"environment": env, "networks": {"a": None}},
                "nginx": {"networks": {"b": None}},
            },
            "networks": {"a": None, "b": None},
        }
    )
    assert not validate_project(apart).findings


def test_the_server_of_a_database_is_judged_like_its_host() -> None:
    env = {"SMTP_SERVER": "mail", "SMTP_USER": "u", "SMTP_PORT": "587"}
    mail = {"ports": [{"target": 25, "published": "587"}]}
    assert [f.rule_id for f in validate_project(project(env, mail=mail)).findings] == ["SD103"]

    env = {"DB_SERVER": "localhost", "DB_USER": "u"}
    assert [f.rule_id for f in validate_project(project(env, db={})).findings] == ["SD104"]


def test_a_sql_server_connection_string_is_certain() -> None:
    env = {"C": "Data Source=sqlserver;Initial Catalog=x;Password=fake"}
    assert [f.rule_id for f in validate_project(project(env, db={})).findings] == ["SD101"]


@pytest.mark.parametrize(
    "value",
    [
        'Host=postgress;Password="fake"";Sekret=Horse9";Database=x',
        "Host=postgress;Password='fake'';Sekret=Horse9 a';Database=x",
        "Host=postgress;Password={fake}};Sekret=Horse9};Database=x",
        '"Password=fake Sekret Horse9;Host=postgress;Database=x"',
        "Host=postgress;Pwd\t=fake Sekret Horse9;Database=x",
        "ConnectionString=Password=fake Sekret Horse9;Server=postgress;Database=x",
        "Host=postgress;Password=fake=Sekret Horse9;Database=x",
        "postgress:6379,password=fake Sekret Horse9,ssl=true",
        "Server=postgress,Password=fake Sekret Horse9;Database=x",
    ],
)
def test_unusual_passwords_are_hidden_completely(value: str) -> None:
    app = project({"C": value}, postgres={})
    outputs = [app.model_dump_json(), validate_project(app).model_dump_json()]

    assert "postgress" in outputs[0]
    for part in ("fake", "Sekret", "Horse9"):
        assert part not in "".join(outputs)


def test_a_setting_after_the_password_is_kept() -> None:
    value = "Password=fake;Data Source=dbb,1433;Initial Catalog=x"
    hidden = "Password=[REDACTED];Data Source=dbb,1433;Initial Catalog=x"

    assert redact_text(value, one_value=True) == hidden
    assert redact_text(hidden, one_value=True) == redact_text(hidden) == hidden


def test_a_password_with_spaces_is_hidden_completely() -> None:
    value = "Host=postgress;Port=5432;Password=fake Sekret Horse9;Database=x"
    report = validate_project(project({"ConnectionStrings__Main": value}, postgres={}))

    assert [f.rule_id for f in report.findings] == ["SD101"]
    assert "Host=postgress;Port=5432;Password=[REDACTED];Database=x" in report.model_dump_json()
    for part in ("fake", "Sekret", "Horse9"):
        assert part not in report.model_dump_json()
        assert part not in project({"C": value}).model_dump_json()


def test_localhost_in_a_connection_string() -> None:
    env = {"ConnectionStrings__Main": "Server=localhost;Database=x;Password=Fake-1801"}
    report = validate_project(
        project(env, db={"image": "mysql:9", "environment": {"MYSQL_RANDOM_ROOT_PASSWORD": "1"}})
    )

    assert [f.rule_id for f in report.findings] == ["SD104"]
    assert "Fake-1801" not in report.model_dump_json()


KAFKA = {
    "environment": {
        "KAFKA_LISTENERS": "INTERNAL://:9092,EXTERNAL://:9094",
        "KAFKA_BOOTSTRAP_SERVERS": "localhost:9092",
    },
    "ports": [{"target": 9094, "published": "9092"}],
}


def test_a_listener_that_is_not_in_ports() -> None:
    assert not validate_project(
        project({"KAFKA_BOOTSTRAP_SERVERS": "kafka:9092"}, kafka=KAFKA)
    ).findings


def test_kafka_listeners_may_be_in_the_command() -> None:
    kafka = {"ports": [{"target": 19092, "published": "9092"}]}
    env = {"KAFKA_BROKERS": "kafka:9092"}

    assert not validate_project(project(env, kafka=kafka)).findings


def test_a_broker_may_call_itself() -> None:
    broker = {"environment": {"KAFKA_BOOTSTRAP_SERVERS": "localhost:9092"}}
    ports = {f"k{i}": {**broker, "ports": [{"target": 9092, "published": f"{i}"}]} for i in (1, 2)}

    assert not validate_project(project({}, kafka=broker)).findings
    assert not validate_project(project({}, **ports)).findings


def test_a_client_that_looks_for_kafka_on_localhost() -> None:
    kafka = {"ports": [{"target": 9092, "published": "9092"}]}
    report = validate_project(project({"KAFKA_BROKERS": "localhost:9092"}, kafka=kafka))

    assert [(f.rule_id, f.service) for f in report.findings] == [("SD104", "app")]


def test_the_port_on_the_host_is_still_found() -> None:
    kafka = {
        "environment": {"KAFKA_LISTENERS": "PLAINTEXT://:9094"},
        "ports": [{"target": 9094, "published": "9092"}],
    }
    report = validate_project(project({"KAFKA_BOOTSTRAP_SERVERS": "kafka:9092"}, kafka=kafka))

    assert [f.rule_id for f in report.findings] == ["SD103"]


def test_a_long_value_is_read_quickly() -> None:
    assert hosts({"DB": "a=b " * 20_000 + "!"}) == []
    assert hosts({"DB": "host=" + "a" * 100_000}) == []
    start = time.perf_counter()
    assert hosts({"DB_HOST": "a" * 200_000 + "!"}) == []
    assert time.perf_counter() - start < 5  # it took minutes when each letter was a new start
