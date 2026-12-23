"""Addresses that are not a URL and not in a `*_HOST` variable."""

from typing import Any

import pytest

from stackdoctor.dependencies import find_host_references
from stackdoctor.discovery import parse_compose_config
from stackdoctor.models import ComposeProject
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
        ("SMTP_SERVER", "mail:25", [("mail", 25)]),
        ("MQTT_BROKER", "mosquitto:1883", [("mosquitto", 1883)]),
    ],
)
def test_hosts_that_are_read(
    variable: str, value: str, expected: list[tuple[str, int | None]]
) -> None:
    assert hosts({variable: value}) == expected


def test_a_server_with_a_port_or_login_of_its_own() -> None:
    assert hosts({"SMTP_SERVER": "mail", "SMTP_PORT": "25"}) == [("mail", 25)]
    assert hosts({"MONGO_HOSTNAME": "mongo", "MONGO_USERNAME": "u"}) == [("mongo", None)]
    assert hosts({"X_DB_SERVER": "mongo", "X_DB_ADMINUSERNAME": "u"}) == [("mongo", None)]


@pytest.mark.parametrize(
    "environment",
    [
        {"WEB_SERVER": "gunicorn"},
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


def test_a_wrong_name_that_may_not_be_a_connection() -> None:
    report = validate_project(project({"SMTP_SERVER": "mail:25"}, mailpit={}))

    assert not report.findings
    assert [i.reason for i in report.unchecked] == ["unclear_connection"]


def test_localhost_in_a_connection_string() -> None:
    env = {"ConnectionStrings__Main": "Server=localhost;Database=x;Password=Fake-1801"}
    report = validate_project(project(env, db={"image": "mysql:9"}))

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


def test_the_port_on_the_host_is_still_found() -> None:
    kafka = {"ports": [{"target": 9094, "published": "9092"}]}
    report = validate_project(project({"KAFKA_BOOTSTRAP_SERVERS": "kafka:9092"}, kafka=kafka))

    assert [f.rule_id for f in report.findings] == ["SD103"]


def test_a_long_value_is_read_quickly() -> None:
    assert hosts({"DB": "a=b " * 20_000 + "!"}) == []
    assert hosts({"DB": "host=" + "a" * 100_000}) == []
