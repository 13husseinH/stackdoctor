"""SD109 to SD114: host ports, quotes, `$$VAR`, shared networks and database images."""

import time
from typing import Any

import pytest

from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.literals import quoted_variables
from stackdoctor.models import Finding, Severity
from stackdoctor.validation import validate_project

SECRET = "SD_FAKE_SENTINEL_MISTAKES_1501"


def findings(rule_id: str, **services: dict[str, Any]) -> list[Finding]:
    networks = {"default": None, "outside": {"external": True, "name": "outside"}}
    config = {"name": "demo", "services": services, "networks": networks}
    report = validate_project(parse_compose_config(config))
    check_report(report)
    assert SECRET not in report.model_dump_json()
    return [f for f in report.findings if f.rule_id == rule_id]


def port(published: str | None, target: int = 80, **more: Any) -> dict[str, Any]:
    return {"mode": "ingress", "target": target, "protocol": "tcp", "published": published, **more}


def web(*ports: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"image": "nginx", "networks": {"default": None}, "ports": list(ports), **more}


# --- SD109: the same host port twice -----------------------------------------------------


def test_two_services_on_one_host_port() -> None:
    [finding] = findings("SD109", a=web(port("8080")), b=web(port("8080", 81)))

    assert finding.severity is Severity.WARNING
    assert finding.service == "b"
    assert "8080" in finding.title
    assert "a" in finding.message.split() and "b" in finding.message.split()
    assert [ref.path for ref in finding.evidence] == [
        ("services", "a", "ports", 0),
        ("services", "b", "ports", 0),
    ]


def test_three_services_on_one_host_port_are_one_finding() -> None:
    [finding] = findings("SD109", a=web(port("80")), b=web(port("80")), c=web(port("80")))

    assert len(finding.evidence) == 3


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({}, {"host_ip": "127.0.0.1"}),
        ({"host_ip": "0.0.0.0"}, {"host_ip": "192.168.1.5"}),
        ({"host_ip": "127.0.0.1"}, {"host_ip": "127.0.0.1"}),
        ({"host_ip": "::"}, {"host_ip": "::1"}),
        ({}, {"host_ip": "::"}),
    ],
)
def test_addresses_that_overlap(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert findings("SD109", a=web(port("80", **first)), b=web(port("80", **second)))


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (port("53"), port("53", protocol="udp")),
        (port("80", host_ip="127.0.0.1"), port("80", host_ip="127.0.0.2")),
        (port("80", host_ip="0.0.0.0"), port("80", host_ip="::")),
        # Fine on Docker Desktop, so not certain.
        (port("80"), port("80", host_ip="::1")),
        (port("80"), port("81")),
        # Docker chooses a free port.
        (port(None), port(None)),
        (port("0"), port("0")),
        (port("8000-8010"), port("8000")),
        (port("8000-8010"), port("8000-8010")),
        (port("\u00b2"), port("\u00b2")),
    ],
)
def test_ports_that_do_not_clash(first: dict[str, Any], second: dict[str, Any]) -> None:
    assert findings("SD109", a=web(first), b=web(second)) == []


@pytest.mark.parametrize(
    "more", [{"scale": 0}, {"deploy": {"replicas": 0}}, {"network_mode": "host", "networks": None}]
)
def test_a_service_that_does_not_publish_its_port(more: dict[str, Any]) -> None:
    assert findings("SD109", a=web(port("80")), b=web(port("80"), **more)) == []


def test_a_job_that_ends_before_the_other_starts() -> None:
    waits = {"depends_on": {"job": {"condition": "service_completed_successfully"}}}

    assert findings("SD109", job=web(port("80")), web=web(port("80"), **waits)) == []


def test_one_service_with_a_host_port_twice() -> None:
    [finding] = findings("SD109", a=web(port("80", 80), port("80", 81)))

    assert finding.service == "a"
    # Merged files can list a port twice: Docker takes that as one.
    assert findings("SD109", a=web(port("80", 80), port("80", 80, host_ip="0.0.0.0"))) == []


# --- SD110: quotes that are part of the value ----------------------------------------------


def env(**environment: str | None) -> dict[str, Any]:
    return {"image": "example/app", "networks": {"default": None}, "environment": environment}


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("API_URL", '"http://api:8080"'),
        ("API_URL", "'http://api:8080'"),
        ("REDIS_HOST", '"redis"'),
        ("REDIS_ADDR", '"redis:6379"'),
        ("KAFKA_BROKERS", '"kafka:9092,other:9092"'),
        ("PORT", '"8080"'),
        ("RATE", '"0.5"'),
        ("DEBUG", '"true"'),
        ("DEBUG", "'False'"),
        ("DATA_SOURCE_NAME", f'"root:{SECRET}@(mysql:3306)/"'),
        ("DATABASE_URL", f'"postgres://app:{SECRET}@db:5432/app"'),
        ("AUTH_URL", f'"http://app:{SECRET}@api:80"'),
    ],
)
def test_a_value_in_quotes(variable: str, value: str) -> None:
    [finding] = findings("SD110", app=env(**{variable: value}))

    assert finding.severity is Severity.WARNING
    assert finding.service == "app"
    assert variable in finding.message
    assert finding.hint and f"- {variable}=" in finding.hint
    assert finding.evidence[0].path == ("services", "app", "environment", variable)


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("API_URL", "http://api:8080"),
        ("PORT", "8080"),
        ("EMPTY", '""'),
        ("ONE", '"'),
        # Each of these can be meant, or work anyway.
        ("JAVA_OPTS", '"-Xms512m -Xmx512m"'),
        ("TITLE", '"My shop"'),
        ("MYSQL_USER", '"app"'),
        ("MYSQL_PASSWORD", f'"{SECRET}"'),
        ("HOSTS", '"a:1","b:2"'),
        ("LIST", '["http://api:8080"]'),
        ("NOTE", '"see http://example.com for more"'),
        ("MIXED", "\"http://api'"),
    ],
)
def test_other_quotes_are_left_alone(variable: str, value: str) -> None:
    assert findings("SD110", app=env(**{variable: value})) == []


def test_a_long_value_is_not_searched() -> None:
    started = time.monotonic()

    assert quoted_variables({"LONG": '"' + "a" * 200_000 + '"'}) == ()
    assert time.monotonic() - started < 1


# --- SD111: $$VAR where no shell expands it --------------------------------------------------


def checked(*test: str, **environment: str) -> dict[str, Any]:
    return {**env(**environment), "healthcheck": {"test": list(test)}}


@pytest.mark.parametrize(
    "argument",
    [
        "$$DB_PASSWORD",
        "$${DB_PASSWORD}",
        "-p$$DB_PASSWORD",
        "--password=$${DB_PASSWORD:-x}",
        "http://localhost/$$DB_PASSWORD/health",
        "$DB_PASSWORD",
    ],
)
def test_a_variable_in_a_health_check_without_a_shell(argument: str) -> None:
    service = checked("CMD", "sqlcmd", "-P", argument, DB_PASSWORD=SECRET)
    [finding] = findings("SD111", db=service)

    assert finding.severity is Severity.WARNING
    assert finding.service == "db"
    assert "DB_PASSWORD" in finding.message
    assert finding.hint and "CMD-SHELL" in finding.hint
    assert finding.evidence[0].path == ("services", "db", "healthcheck", "unexpanded", 0)


@pytest.mark.parametrize(
    "test",
    [
        ("CMD-SHELL", "check -p $$DB_PASSWORD"),
        ("CMD", "sh", "-c", "check -p $$DB_PASSWORD"),
        ("CMD", "/bin/bash", "-ec", "check -p $$DB_PASSWORD"),
        ("CMD", "timeout", "5", "sh", "-c", "check -p $$DB_PASSWORD"),
        ("CMD", "busybox", "ash", "-c", "check $$DB_PASSWORD"),
        # Languages with variables of their own.
        ("CMD", "php", "-r", "$$DB_PASSWORD = 1;"),
        ("CMD", "pwsh", "-Command", "check $$DB_PASSWORD"),
        ("CMD", "/usr/bin/perl5.36", "-e", "print $$DB_PASSWORD"),
        # Not a variable of this service: perhaps a price, a pattern or a password.
        ("CMD", "check", "pa$$word"),
        ("CMD", "check", "$$HOME"),
        ("CMD", "check", "$$DB_PASSWORD_FILE"),
        ("CMD", "check", "$$$$DB_PASSWORD"),
        ("CMD", "check", "DB_PASSWORD"),
        # Programs that run their argument in a shell, or have such variables.
        ("CMD", "su", "app", "-c", "check -p $$DB_PASSWORD"),
        ("CMD", "su", "app", "-c", "$$DB_PASSWORD"),
        ("CMD", "other-su", "-c", "check -p $$DB_PASSWORD"),
        ("CMD", "jq", "--arg", "DB_PASSWORD", "x", "$$DB_PASSWORD"),
        ("CMD", "check", "--eval", "x.aggregate([{$$DB_PASSWORD:1}])"),
        ("NONE",),
    ],
)
def test_other_health_checks_are_left_alone(test: tuple[str, ...]) -> None:
    assert findings("SD111", db=checked(*test, DB_PASSWORD=SECRET)) == []


def test_nothing_else_of_the_health_check_is_kept() -> None:
    service = checked("CMD", "check", f"-p{SECRET}", "$$DB_USER", DB_USER="app")
    compose = parse_compose_config({"name": "demo", "services": {"db": service}})

    healthcheck = compose.services[0].healthcheck
    assert healthcheck is not None
    assert healthcheck.unexpanded == ("DB_USER",)
    assert SECRET not in compose.model_dump_json()


# --- SD112: a service in another one's network -----------------------------------------------


def sharer(**more: Any) -> dict[str, Any]:
    return {"image": "redis", "network_mode": "service:vpn", **more}


def test_ports_on_a_service_in_another_ones_network() -> None:
    [finding] = findings("SD112", vpn=web(), cache=sharer(ports=[port("6379", 6379)]))

    assert finding.severity is Severity.ERROR
    assert finding.service == "cache"
    assert finding.hint and "vpn" in finding.hint
    assert [ref.path for ref in finding.evidence] == [
        ("services", "cache", "network_mode"),
        ("services", "cache", "ports"),
    ]


def test_the_name_of_a_service_in_another_ones_network() -> None:
    app = env(REDIS_URL="redis://cache:6379")
    [finding] = findings("SD112", vpn=web(), cache=sharer(), app=app)

    assert finding.severity is Severity.ERROR
    assert finding.service == "app"
    assert finding.hint == "Use vpn:6379."


def test_the_name_is_unknown_inside_the_shared_network_too() -> None:
    app = sharer(environment={"REDIS_URL": "redis://cache:6379"})
    [finding] = findings("SD112", vpn=web(), cache=sharer(), app=app)

    assert finding.service == "app"
    assert finding.hint == "Use localhost:6379."


@pytest.mark.parametrize(
    "services",
    [
        {"vpn": web(port("6379", 6379)), "cache": sharer(), "app": env(REDIS_HOST="vpn")},
        {"vpn": web(), "cache": sharer(), "app": sharer(environment={"REDIS_HOST": "localhost"})},
        # The owner answers to the name.
        {
            "vpn": web(networks={"default": {"aliases": ["cache"]}}),
            "cache": sharer(),
            "app": env(REDIS_HOST="cache"),
        },
        {
            "vpn": web(),
            "cache": sharer(),
            "app": {**env(REDIS_HOST="cache"), "extra_hosts": ["cache=10.0.0.5"]},
        },
        # Its own name, for example as its public address.
        {"vpn": web(), "cache": sharer(environment={"PUBLIC_HOST": "cache"})},
        # Someone else on that network can have the name.
        {
            "vpn": web(networks={"outside": None}),
            "cache": sharer(),
            "app": {**env(REDIS_HOST="cache"), "networks": {"outside": None}},
        },
        {"vpn": web(), "cache": sharer(scale=0, ports=[port("1")])},
    ],
)
def test_working_shared_networks(services: dict[str, Any]) -> None:
    assert findings("SD112", **services) == []


def test_a_sharer_out_of_reach_is_reported_once() -> None:
    app = {**env(REDIS_URL="redis://cache:6379"), "networks": {"other": None}}
    services = {"vpn": web(), "cache": sharer(), "app": app}
    report = validate_project(parse_compose_config({"name": "demo", "services": services}))

    assert [f.rule_id for f in report.findings] == ["SD102"]


# --- SD113: PostgreSQL 18 or later with a volume at the old path -------------------------------

OLD_PATH = "/var/lib/postgresql/data"


def postgres(tag: str = ":18", *targets: str, **more: Any) -> dict[str, Any]:
    volumes = [
        {"type": "volume", "source": f"v{index}", "target": target}
        for index, target in enumerate(targets or [OLD_PATH])
    ]
    login = {"POSTGRES_PASSWORD": SECRET, **more.pop("environment", {})}
    return {"image": f"postgres{tag}", "environment": login, "volumes": volumes, **more}


@pytest.mark.parametrize(
    "db",
    [
        postgres(":18"),
        postgres(":18.1-alpine"),
        postgres(":19beta1"),
        postgres(":18@sha256:" + "0" * 64),
        postgres(":18", OLD_PATH + "/"),
        postgres(":18", image="registry.example:5000/library/postgres:18"),
        postgres(":18", command=["-c", "shared_buffers=256MB"]),
        postgres(":18", volumes=None, tmpfs=[f"{OLD_PATH}:size=64m"]),
        postgres(":18", volumes=None, tmpfs=OLD_PATH),
    ],
)
def test_postgres_18_refuses_a_volume_at_the_old_path(db: dict[str, Any]) -> None:
    [finding] = findings("SD113", db=db)

    assert finding.severity is Severity.ERROR
    assert finding.service == "db"
    assert OLD_PATH in finding.message
    # Moving the mount of a volume with data does not upgrade it.
    assert "make a backup first" in (finding.hint or "")
    assert [ref.path for ref in finding.evidence] == [
        ("services", "db", "image"),
        ("services", "db", "mounts_old_postgres_path"),
    ]


@pytest.mark.parametrize(
    "db",
    [
        postgres(":17"),
        postgres(":9.6"),
        postgres(""),  # any version, perhaps an old one that was pulled long ago
        postgres(":latest"),
        postgres(":alpine3.23"),
        postgres(":18", "/var/lib/postgresql"),
        postgres(":18", "/var/lib/postgresql/18/docker"),
        postgres(":18", "/var/lib/postgresql", OLD_PATH),  # the first may already have data
        postgres(":18", "/var/lib/postgresql/data-old"),
        postgres(":18", environment={"PGDATA": OLD_PATH}),
        postgres(":18", environment={"PGDATA": f"{OLD_PATH}/pgdata"}),
        postgres(":18", image="postgis/postgis:18-3.6"),
        postgres(":18", image="example/postgres:18"),
        postgres(":18", build={"context": "."}),
        postgres(":18", entrypoint=["sh", "/start.sh"]),
        postgres(":18", scale=0),
        postgres(":18", volumes=None),
    ],
)
def test_postgres_volumes_that_can_work(db: dict[str, Any]) -> None:
    assert findings("SD113", db=db) == []


# --- SD114: MySQL and MariaDB without a root password -----------------------------------------


def mysql(image: str = "mysql:8.4", **environment: str | None) -> dict[str, Any]:
    return {"image": image, "environment": environment}


@pytest.mark.parametrize(
    ("db", "variable"),
    [
        (mysql(), "MYSQL_ROOT_PASSWORD"),
        (mysql("mysql"), "MYSQL_ROOT_PASSWORD"),
        (mysql("mariadb:11.8"), "MARIADB_ROOT_PASSWORD"),
        (mysql("registry.example:5000/library/mysql:8"), "MYSQL_ROOT_PASSWORD"),
        (mysql(MYSQL_USER="app", MYSQL_PASSWORD=SECRET), "MYSQL_ROOT_PASSWORD"),
        (mysql(MYSQL_ALLOW_EMPTY_PASSWORD=""), "MYSQL_ROOT_PASSWORD"),
        (mysql(MARIADB_ROOT_PASSWORD=SECRET), "MYSQL_ROOT_PASSWORD"),  # only MariaDB reads it
        ({**mysql(), "command": ["--max-connections=50"]}, "MYSQL_ROOT_PASSWORD"),
        ({**mysql(), "command": ["mysqld", "--max-connections=50"]}, "MYSQL_ROOT_PASSWORD"),
        ({**mysql("mariadb"), "command": ["mariadbd", "--skip-log-bin"]}, "MARIADB_ROOT_PASSWORD"),
    ],
)
def test_mysql_without_a_root_password(db: dict[str, Any], variable: str) -> None:
    [finding] = findings("SD114", db=db)

    assert finding.severity is Severity.WARNING  # a volume with data starts without it
    assert finding.service == "db"
    assert finding.title == "db has no root password"
    assert finding.message.startswith(f"{variable} is not set on db.")
    assert variable in (finding.hint or "")
    assert [ref.path for ref in finding.evidence] == [("services", "db", "environment")]


@pytest.mark.parametrize("value", ["", None])
def test_mysql_with_a_root_password_from_a_variable_that_is_not_set(value: str | None) -> None:
    [finding] = findings("SD114", db=mysql(MYSQL_ROOT_PASSWORD=value))

    assert finding.title == f"db has {'no' if value is None else 'an empty'} root password"
    assert [ref.path for ref in finding.evidence] == [
        ("services", "db", "environment", "MYSQL_ROOT_PASSWORD")
    ]


@pytest.mark.parametrize(
    "db",
    [
        mysql(MYSQL_ROOT_PASSWORD=SECRET),
        mysql(MYSQL_ROOT_PASSWORD_FILE="/run/secrets/root"),
        mysql(MYSQL_ALLOW_EMPTY_PASSWORD="yes"),
        mysql(MYSQL_RANDOM_ROOT_PASSWORD="1"),
        mysql("mariadb", MYSQL_ROOT_PASSWORD=SECRET),
        mysql("mariadb", MARIADB_ROOT_PASSWORD=SECRET),
        mysql("mariadb", MARIADB_ROOT_PASSWORD_HASH=f"*{SECRET}"),
        mysql("mariadb", MARIADB_ALLOW_EMPTY_ROOT_PASSWORD="1"),
        mysql("mariadb", MARIADB_RANDOM_ROOT_PASSWORD="1"),
        mysql("bitnami/mysql"),
        mysql("example/mariadb:1"),
        mysql("mysql/mysql-server"),
        mysql("prom/mysqld-exporter"),
        {**mysql(), "build": {"context": "."}},
        {**mysql(), "entrypoint": ["sh", "/start.sh"]},
        {**mysql(), "command": ["mysql", "-h", "db"]},  # a client
        {**mysql(), "scale": 0},
    ],
)
def test_mysql_services_that_can_start(db: dict[str, Any]) -> None:
    assert findings("SD114", db=db) == []
