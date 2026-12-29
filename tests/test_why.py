"""`stackdoctor why`: the first failure, what it caused, and what is never shown."""

import json
import subprocess
import time
import timeit
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import cli, mcp_server, redaction, symptoms, why
from stackdoctor.discovery import RunResult, parse_compose_config
from stackdoctor.errorlog import hide_random, read_lines
from stackdoctor.live import Connector, LiveUnavailableError, TcpResult
from stackdoctor.models import ComposeProject
from stackdoctor.redaction import REDACTED, KnownSecrets
from stackdoctor.symptoms import hosts_named, recognize, says_it_works
from stackdoctor.why import MAX_OUTPUT_LINES, explain, format_explanation

START = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)
NOW = START + timedelta(minutes=10)
SECRET = "Sd-Fake-Sentinel-Why-2401"
DB = {
    "image": "postgres:17",
    "environment": {"POSTGRES_USER": "app", "POSTGRES_PASSWORD": SECRET, "POSTGRES_DB": "shop"},
}
DB_URL = {"DATABASE_URL": f"postgres://app:{SECRET}@db:5432/shop"}
REFUSED = (
    'psycopg.OperationalError: connection to server at "db" (172.18.0.2), port 5432 failed: '
    "Connection refused"
)
NOT_FOUND = "Error: getaddrinfo ENOTFOUND postgress"
READY = "LOG:  database system is ready to accept connections"


def stamp(seconds: float) -> str:
    return (START + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")


def log(*lines: tuple[float, str]) -> str:
    return "".join(f"{stamp(seconds)} {text}\n" for seconds, text in lines)


class Docker:
    """Answers `ps`, `inspect` and `logs`, and remembers what it was asked."""

    def __init__(self, **services: dict[str, Any]) -> None:
        self.states: list[dict[str, Any]] = []
        self.logs: dict[str, str] = {}
        self.calls: list[list[str]] = []
        for service, given in services.items():
            state = dict(given)
            self.logs[f"{service}01"] = state.pop("log", "")
            self.states.append(
                {
                    "id": f"{service}01",
                    "service": service,
                    "oneoff": "False",
                    "status": "running",
                    "exit_code": 0,
                    "oom_killed": False,
                    "restart_count": 0,
                    "started_at": stamp(0),
                    "health": None,
                    "networks": [None],
                    "ports": {},
                    **state,
                }
            )

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append(list(args))
        if args[1] == "ps":
            return RunResult(0, "".join(f"{s['id']}\n" for s in self.states), "")
        if args[1] == "logs":
            return RunResult(0, "", self.logs[args[-1]])
        if args[1] == "context":
            return RunResult(0, "unix:///var/run/docker.sock\n", "")
        assert args[1] == "inspect"
        return RunResult(0, "".join(json.dumps(s) + "\n" for s in self.states), "")


def project(**services: dict[str, Any]) -> ComposeProject:
    return parse_compose_config(
        {
            "name": "shop",
            "services": {n: {"networks": {"default": None}, **s} for n, s in services.items()},
            "networks": {"default": None},
        }
    )


def shown(compose: ComposeProject, docker: Docker, now: datetime = NOW) -> str:
    return "\n".join(format_explanation(explain(compose, runner=docker, clock=lambda: now)))


APP: dict[str, Any] = {"image": "example/api", "environment": DB_URL}


# --- What a line says ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        (NOT_FOUND, "name_not_found"),
        ("dial tcp: lookup db on 127.0.0.11:53: no such host", "name_not_found"),
        ("java.net.UnknownHostException: kafka", "name_not_found"),
        ('nginx: [emerg] host not found in upstream "api:3000"', "name_not_found"),
        ("socket.gaierror: [Errno -2] Name or service not known", "name_not_found"),
        (REFUSED, "connection_refused"),
        ("Error: connect ECONNREFUSED 127.0.0.1:6379", "connection_refused"),
        ("dial tcp 172.18.0.2:5672: connect: connection refused", "connection_refused"),
        ("Can't connect to MySQL server on 'db' (111)", "connection_refused"),
        ("com.mysql.cj.jdbc.exceptions: Communications link failure", "cannot_connect"),
        ("kafka.errors.NoBrokersAvailable: NoBrokersAvailable", "cannot_connect"),
        ("Error: connect ETIMEDOUT 10.0.0.5:443", "timeout"),
        ('FATAL: password authentication failed for user "app"', "login_failed"),
        ("Access denied for user 'app'@'172.18.0.3' (using password: YES)", "login_failed"),
        ("ReplyError: NOAUTH Authentication required.", "login_failed"),
        ("MongoServerError: Authentication failed.", "login_failed"),
        ("Login failed for user 'sa'.", "login_failed"),
        ("ACCESS_REFUSED - Login was refused using authentication mechanism", "login_failed"),
        ('FATAL: database "shop" does not exist', "missing_database"),
        ("Unknown database 'shop'", "missing_database"),
        ('ERROR: relation "users" does not exist', "missing_database"),
        ("sqlite3.OperationalError: no such table: users", "missing_database"),
        ("KeyError 'API_URL'", "missing_variable"),
        ("Error: Environment variable JWT_SECRET is not set", "missing_variable"),
        ("sh: DB_HOST: parameter not set", "missing_variable"),
        ("Error: Cannot find module 'express'", "missing_file"),
        ("ModuleNotFoundError: No module named 'flask'", "missing_file"),
        ("cat: /config/app.yml: No such file or directory", "missing_file"),
        ("exec /entrypoint.sh: exec format error", "missing_file"),
        ("Error: EACCES: permission denied, open '/data/x'", "permission_denied"),
        ("Error: listen EADDRINUSE: address already in use :::3000", "port_in_use"),
        ("FATAL ERROR: Reached heap limit - JavaScript heap out of memory", "out_of_memory"),
        ("java.lang.OutOfMemoryError: Java heap space", "out_of_memory"),
        ('nginx: [emerg] unknown directive "proxy_pas"', "bad_setting"),
        ("ERROR in handler: something odd", "other"),
        ("Server listening on port 3000", None),
        ('level=info msg="connection refused, using the cache"', None),
        ("0 errors, 0 failed", None),
        ("    at TCPConnectWrap.afterConnect ECONNREFUSED", None),
        ("mbind: Operation not permitted", None),
    ],
)
def test_common_errors_are_recognized(line: str, kind: str | None) -> None:
    symptom = recognize(line)
    assert (symptom.kind if symptom else None) == kind


@pytest.mark.parametrize(
    ("line", "host"),
    [
        (NOT_FOUND, ("postgress", None)),
        ("lookup db on 127.0.0.11:53: no such host", ("db", None)),
        (REFUSED, ("db", 5432)),
        ("connect ECONNREFUSED ::1:27017", ("::1", 27017)),
        ("mongodb:27017: [Errno -2] Name does not resolve", ("mongodb", 27017)),
        ("Can't connect to MySQL server on 'db:3306' (111)", ("db", 3306)),
        (
            'connect() failed, client: 10.0.0.1, upstream: "http://172.18.0.3:3000/", host: "x:80"',
            ("172.18.0.3", 3000),
        ),
    ],
)
def test_the_host_in_an_error_is_found(line: str, host: tuple[str, int | None]) -> None:
    assert hosts_named(line)[0] == host


@pytest.mark.parametrize(
    ("line", "works"),
    [
        ("Connected to MongoDB", "surely"),
        ("Database connection established", "surely"),
        (READY, "surely"),
        ("Server listening on 3000", "maybe"),
        ("not connected", None),
        ("waiting until the database is ready", None),
        ("Error: connected but failed", None),
    ],
)
def test_what_counts_as_working(line: str, works: str | None) -> None:
    assert says_it_works(line) == works


@pytest.mark.parametrize(
    "text",
    [
        "a" * 4000,
        "db" * 2000,
        "A_" * 2000,
        ":" * 4000,
        "x: " * 1300,
        "connection to " * 280,
        '"' * 4000,
    ],
)
def test_a_strange_log_does_not_make_it_slow(text: str) -> None:
    began = time.perf_counter()
    for _ in range(20):
        recognize(text)
        hosts_named(text)
        says_it_works(text)
    assert time.perf_counter() - began < 2


# --- The first failure ----------------------------------------------------------------------


def test_a_running_app_without_a_health_check_is_read() -> None:
    compose = project(
        api={"image": "example/api", "environment": {"DB_URL": "postgres://app@postgress/shop"}},
        postgres=DB,
    )
    docker = Docker(api={"log": log((5, NOT_FOUND))}, postgres={"log": log((3, READY))})

    text = shown(compose, docker)

    assert "Likely first failure: api - host name not found" in text
    assert NOT_FOUND in text
    assert "services.api.environment.DB_URL" in text
    assert 'Did you mean "postgres"?' in text


def test_the_database_that_crashed_comes_before_the_app_that_needs_it() -> None:
    crash = "FATAL:  database files are incompatible with server"
    docker = Docker(
        api={"status": "exited", "exit_code": 1, "log": log((9, REFUSED))},
        db={"status": "exited", "exit_code": 1, "log": log((10, crash))},
    )

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: db" in text
    assert "log (since 10:00:10 UTC): FATAL: database files are incompatible" in text
    assert "api: connection refused, because of db" in text


def test_a_name_only_in_the_log_is_followed_too() -> None:
    """The address is in the app's code: the configuration doesn't connect the two."""
    docker = Docker(
        api={"log": log((9, "Error: getaddrinfo ENOTFOUND cache"))},
        cache={"status": "exited", "exit_code": 1, "log": log((2, "Can't open file '/x.conf'"))},
    )
    compose = project(api={"image": "example/api"}, cache={"image": "redis:8"})

    assert "Likely first failure: cache" in shown(compose, docker)


def test_a_service_that_was_stopped_explains_the_errors_of_others() -> None:
    docker = Docker(
        api={"log": log((99, "Error: getaddrinfo ENOTFOUND db"))},
        db={"status": "exited", "exit_code": 0, "log": log((90, "database system is shut down"))},
    )

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: db - it is not running" in text
    assert "api: host name not found, because of db" in text


def test_a_migration_that_failed_comes_before_the_missing_table() -> None:
    docker = Docker(
        api={"log": log((20, 'ERROR: relation "users" does not exist'))},
        migrate={"status": "exited", "exit_code": 1, "log": log((9, "ERROR: syntax error"))},
        db={"log": log((3, READY))},
    )
    compose = project(api=APP, migrate={"image": "example/m", "environment": DB_URL}, db=DB)

    text = shown(compose, docker)

    assert "Likely first failure: migrate" in text
    assert "api: missing database or table, because of migrate" in text


# --- A cause in the service that an app depends on ------------------------------------------

RUNS = "/usr/local/bin/docker-entrypoint.sh: running /docker-entrypoint-initdb.d/init.sh"
NO_LOGIN = f"{REFUSED.rpartition(' ')[0]} FATAL: password authentication failed for user"
AUTHOR = 'FATAL:  database "author" does not exist'


@pytest.mark.parametrize(
    ("image", "setup"),
    [
        ("mongo:8", "/docker-entrypoint-initdb.d/init.sh: line 6: mongo: command not found"),
        ("postgres:17", "psql:/docker-entrypoint-initdb.d/a.sql:3: ERROR:  syntax error at end"),
        ("mysql:8", "ERROR 1064 (42000) at line 3: You have an error in your SQL syntax"),
    ],
)
def test_a_setup_script_that_failed_explains_a_login(image: str, setup: str) -> None:
    """The server runs again, but without the user that the script should have made."""
    login = "Error: Authentication failed for user 'app' on mongo, postgres and mysql"
    docker = Docker(
        api={"started_at": stamp(60), "log": log((61, login))},
        # The newest run says nothing about it.
        db={"started_at": stamp(30), "log": log((3, RUNS), (4, setup), (31, READY))},
    )
    url = {"DB_HOST": "db"}

    text = shown(project(api={"image": "x/api", "environment": url}, db={"image": image}), docker)

    assert "Likely first failure: db - " in text
    assert "a setup script failed when it first started" in text
    assert f"log (since 10:00:04 UTC): {setup.replace('  ', ' ')}" in text
    assert "api: login failed, because of db" in text


@pytest.mark.parametrize(
    "server",
    [
        [(3, RUNS), (4, "CREATE ROLE"), (5, READY)],
        [(3, RUNS), (4, 'ERROR:  role "app" already exists'), (5, READY)],
        [(3, RUNS), (4, READY), (5, "ERROR:  syntax error at end of input")],  # a client's
        [(3, "docker-entrypoint.sh: ignoring /docker-entrypoint-initdb.d/readme.md"), (5, READY)],
    ],
)
def test_a_login_that_no_setup_script_explains_stays_with_the_app(
    server: list[tuple[float, str]],
) -> None:
    docker = Docker(api={"log": log((61, NO_LOGIN))}, db={"log": log(*server)})

    assert "Likely first failure: api - login failed" in shown(project(api=APP, db=DB), docker)


def test_a_setup_script_that_stopped_compose_explains_what_never_started() -> None:
    """The server stopped with the script, so `up` gave up. Then Docker started it again."""
    setup = log((3, RUNS), (4, "ERROR:  syntax error"), (31, READY))
    db = {"started_at": stamp(30), "restart_count": 1, "health": "healthy", "log": setup}
    waits = {**APP, "depends_on": {"db": {"condition": "service_healthy"}}}

    text = shown(project(api=waits, db=DB), Docker(api={"status": "created"}, db=db))

    assert "Likely first failure: db - error; a setup script failed" in text
    assert "api: not started: it waits for db" in text


DONE = "PostgreSQL init process complete; ready for start up."


MISSING_SCRIPTS = [
    "psql:/docker-entrypoint-initdb.d/01-schema.sql: error: could not read from input file: "
    "Is a directory",
    "/usr/local/bin/docker-entrypoint.sh: line 185: /docker-entrypoint-initdb.d/01-init.sh: "
    "Is a directory",
]
NO_TABLE = 'ERROR:  relation "users" does not exist'


@pytest.mark.parametrize("setup", MISSING_SCRIPTS)
def test_a_setup_script_that_does_not_exist_explains_a_missing_table(setup: str) -> None:
    """Docker makes an empty folder for a file that is not there, and the server stops at it."""
    server = log((3, RUNS), (4, setup), (31, READY), (61, NO_TABLE))
    docker = Docker(
        api={"started_at": stamp(60), "log": log((61, NO_TABLE))},
        db={"started_at": stamp(30), "restart_count": 1, "log": server},
    )

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: db - missing file or program; a setup script failed" in text
    assert f"log (since 10:00:04 UTC): {setup}" in text
    assert "Docker makes an empty folder for a file that does not exist" in text
    assert "api: missing database or table, because of db" in text


@pytest.mark.parametrize(
    ("image", "setup"),
    [
        (
            "mysql:8.4",
            "ERROR: Can't initialize batch_readline - may be the input source is a directory or a "
            "block device.",
        ),
        ("mariadb:11.8", "ERROR: Can't read from a directory 'stdin'"),
    ],
)
def test_a_missing_setup_script_of_mysql_gets_the_same_advice(image: str, setup: str) -> None:
    runs = "[Note] [Entrypoint]: running /docker-entrypoint-initdb.d/01-schema.sql"
    no_table = "ERROR 1146 (42S02) at line 1: Table 'shop.users' doesn't exist"
    login = {"MYSQL_ROOT_PASSWORD": SECRET}
    docker = Docker(
        api={"log": log((61, no_table))}, db={"log": log((3, runs), (4, setup), (31, READY))}
    )
    compose = project(
        api={"image": "x/api", "environment": {"DB_HOST": "db"}},
        db={"image": image, "environment": login},
    )

    text = shown(compose, docker)

    assert "Likely first failure: db - missing file or program; a setup script failed" in text
    assert "Docker makes an empty folder for a file that does not exist" in text


def test_a_missing_table_without_a_failed_script_stays_with_the_app() -> None:
    """The app never ran its migrations."""
    server = log((3, RUNS), (4, "CREATE EXTENSION"), (5, DONE), (6, READY), (61, NO_TABLE))
    docker = Docker(api={"log": log((61, NO_TABLE))}, db={"log": server})

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: api - missing database or table" in text


@pytest.mark.parametrize("setup", MISSING_SCRIPTS)
def test_a_database_that_stays_down_after_a_missing_script(setup: str) -> None:
    db = {"status": "exited", "exit_code": 2, "log": log((3, RUNS), (4, setup))}

    text = shown(project(api=APP, db=DB), Docker(api={"log": log((61, REFUSED))}, db=db))

    assert "Likely first failure: db - " in text
    assert setup in text


@pytest.mark.parametrize(
    "line",
    [
        'FATAL:  role "root" does not exist',
        'FATAL:  database "app" does not exist',
        "FATAL:  terminating connection due to administrator command",
        'FATAL:  terminating background worker "Scheduler" due to administrator command',
        'ERROR:  role "old" does not exist',
    ],
)
def test_what_a_server_logs_in_its_setup_is_not_a_failed_script(line: str) -> None:
    """A health check asks too early, the server stops once, and `DROP ROLE` may fail."""
    lines = log((3, RUNS), (4, f"2026-12-24 10:00:04.000 UTC [77] {line}"), (5, DONE), (6, READY))
    db = {"log": lines, "health": "healthy", "restart_count": 1}
    waits = {**APP, "depends_on": {"db": {"condition": "service_healthy"}}}

    login = shown(project(api=APP, db=DB), Docker(api={"log": log((61, NO_LOGIN))}, db=db))
    created = shown(project(api=waits, db=DB), Docker(api={"status": "created"}, db=db))

    assert "Likely first failure: api - login failed" in login
    assert "No failure found" in created


@pytest.mark.parametrize(
    ("error", "answer"),
    [
        ("init.sh: line 6: mongo: command not found", "Not clear"),
        (f"{RUNS.rpartition(' ')[2]}: could not create app", "Likely first failure: api"),
        ('ERROR:  cannot create "app" twice', "Likely first failure: db"),
    ],
)
def test_a_setup_that_went_on_after_an_error_is_less_sure(error: str, answer: str) -> None:
    lines = log((3, RUNS), (4, error), (5, DONE), (6, READY))
    login = f'{NO_LOGIN} "app"'

    text = shown(project(api=APP, db=DB), Docker(api={"log": log((61, login))}, db={"log": lines}))

    assert answer in text


def test_a_later_error_of_the_database_does_not_hide_the_missing_one() -> None:
    later = 'could not open file "x": No space left on device'
    docker = Docker(
        api={"log": log((20, f"Error: {AUTHOR}"))}, db={"log": log((3, READY), (590, later))}
    )

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: db - missing database" in text
    assert 'database "author" does not exist' in text


@pytest.mark.parametrize(
    "line",
    [
        "2026-12-24 10:00:03.000 UTC [1] FATAL:  database files are incompatible with server",
        "[ERROR] InnoDB: Unsupported redo log format. The redo log was created with MySQL 8.4.0",
    ],
)
def test_data_from_another_version_is_not_called_a_wrong_setting(line: str) -> None:
    """The volume is from before the image got another major version."""
    db = {"status": "restarting", "exit_code": 1, "restart_count": 5, "log": log((3, line))}
    docker = Docker(api={"log": log((61, REFUSED))}, db=db)

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: db - its data is from another version; it keeps" in text
    assert "next: Go back to the version that made the data, and make a backup." in text
    assert "api: connection refused, because of db" in text


def test_postgres_18_with_a_volume_at_the_old_path_says_where_it_belongs() -> None:
    line = "Error: in 18+, these Docker images are configured to store database data in a"
    data = {"type": "volume", "source": "data", "target": "/var/lib/postgresql/data"}
    db = {"status": "restarting", "exit_code": 1, "restart_count": 5, "log": log((3, line))}
    docker = Docker(api={"log": log((61, REFUSED))}, db=db)

    text = shown(project(api=APP, db={**DB, "image": "postgres:18", "volumes": [data]}), docker)

    assert "Likely first failure: db - a setting was not accepted" in text
    assert "setting: services.db.image = postgres:18" in text
    assert "next: For a new volume, mount it at /var/lib/postgresql." in text


def test_mysql_without_a_root_password_says_which_setting() -> None:
    line = "[ERROR] [Entrypoint]: Database is uninitialized and password option is not specified"
    db = {"status": "restarting", "exit_code": 1, "restart_count": 5, "log": log((3, line))}
    compose = project(db={"image": "mysql:8.4", "environment": {"MYSQL_DATABASE": "shop"}})

    text = shown(compose, Docker(db=db))

    assert "Likely first failure: db - missing variable or setting" in text
    assert "next: Set MYSQL_ROOT_PASSWORD" in text


def test_a_database_that_the_app_then_created_is_no_failure() -> None:
    lines = [(20, f"Error: {AUTHOR}"), (21, "Created database 'author'"), (22, "listening on 80")]

    assert "No failure found" in shown(
        project(api=APP, db=DB), Docker(api={"log": log(*lines)}, db={"log": log((3, READY))})
    )


def test_a_warning_about_a_database_alone_is_not_sure() -> None:
    lines = [(20, f"WARN: {AUTHOR}"), (30, "bye")]
    api = {"status": "exited", "exit_code": 1, "log": log(*lines)}

    text = shown(project(api=APP, db=DB), Docker(api=api, db={"log": log((3, READY))}))

    assert "Not clear" in text


def test_a_failed_setup_script_alone_is_not_reported() -> None:
    docker = Docker(api={}, db={"log": log((3, RUNS), (4, "ERROR:  syntax error"), (5, READY))})

    assert "No failure found" in shown(project(api=APP, db=DB), docker)


def test_the_first_lines_of_a_long_log_are_read_too() -> None:
    first = log((3, RUNS), (4, "ERROR:  syntax error"), (5, READY))

    class Long(Docker):
        def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            result = super().__call__(args, cwd=cwd, timeout=timeout)
            if "--until" not in args:
                return result
            assert "--tail" not in args  # Docker takes the newest lines first
            return RunResult(0, "", first + busy)

    busy = log(*((100 + i / 10, f"LOG:  checkpoint {i}") for i in range(1000)))
    docker = Long(api={"log": log((300, NO_LOGIN))}, db={"created": stamp(0), "log": busy})

    assert "Likely first failure: db" in shown(project(api=APP, db=DB), docker)
    assert len([call for call in docker.calls if "--until" in call]) == 1


@pytest.mark.parametrize(
    ("api", "db", "seen"),
    [
        ([(20, f"Error: {AUTHOR}")], [(3, READY)], "in the log of api"),
        ([(20, f"Error: {AUTHOR}")], [(3, READY), (20, AUTHOR)], "log (since 10:00:20 UTC)"),
        ([], [(3, READY), (590, AUTHOR), (595, AUTHOR)], "2 times"),
    ],
)
def test_a_missing_database_is_to_be_fixed_in_the_database_service(
    api: list[tuple[float, str]], db: list[tuple[float, str]], seen: str
) -> None:
    env = {"DATABASE_URL": f"postgres://app:{SECRET}@db:5432/author"}
    docker = Docker(api={"log": log(*api)}, db={"log": log(*db)})

    text = shown(project(api={"image": "x/api", "environment": env}, db=DB), docker)

    assert "Likely first failure: db - missing database or table" in text
    assert 'database "author" does not exist' in text
    assert seen in text
    assert "api: missing database or table, because of db" in text


def test_a_warning_about_a_database_explains_a_failed_health_check() -> None:
    line = f"WARN [io.agr.pool] (agroal-11) Datasource '<default>': {AUTHOR}"
    docker = Docker(
        api={"health": "unhealthy", "log": log((20, line))},
        db={"log": log((3, READY), (20, AUTHOR))},
    )

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: db - missing database" in text
    assert "api: missing database or table, because of db" in text


def test_a_missing_table_stays_with_the_app() -> None:
    docker = Docker(
        api={"log": log((20, 'psycopg.errors.UndefinedTable: relation "users" does not exist'))},
        db={"log": log((3, READY), (20, 'ERROR:  relation "users" does not exist'))},
    )

    assert "Likely first failure: api - missing" in shown(project(api=APP, db=DB), docker)


def test_a_health_check_that_names_no_database_is_no_failure() -> None:
    """`pg_isready -U app` asks for the database "app", and is content without it."""
    line = 'FATAL:  database "app" does not exist'
    docker = Docker(api={}, db={"log": log((3, READY), (590, line), (595, line))})

    assert "No failure found" in shown(project(api=APP, db=DB), docker)


def test_an_error_of_its_own_is_not_blamed_on_another_service() -> None:
    docker = Docker(
        api={"status": "exited", "exit_code": 1, "log": log((2, "Cannot find module 'x'"))},
        db={"status": "exited", "exit_code": 1, "log": log((3, "PANIC:  could not write"))},
    )

    text = shown(project(api=APP, db=DB), docker)

    assert "Not clear what broke first. These errors do not explain each other:" in text
    assert "- api - missing file or program" in text
    assert "- db - " in text
    assert "Likely first" not in text


def test_a_login_that_only_the_database_logs_is_about_the_client() -> None:
    line = 'FATAL:  password authentication failed for user "app"'
    docker = Docker(api={}, db={"log": log((590, line), (595, line))})

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: api - login failed" in text
    assert "in the log of db" in text


def test_a_login_after_early_refusals_is_the_failure() -> None:
    wrong = REFUSED.replace("Connection refused", "FATAL: password authentication failed")
    docker = Docker(api={"log": log((1, REFUSED), (4, wrong))}, db={"log": log((3, READY))})

    assert "api - login failed" in shown(project(api=APP, db=DB), docker)


def test_an_app_that_did_not_wait() -> None:
    docker = Docker(
        api={"status": "exited", "exit_code": 1, "log": log((1, REFUSED))},
        db={"log": log((6, READY))},
    )

    text = shown(project(api=APP, db=DB), docker)

    assert "db was ready only after api had tried to reach it" in text
    assert "condition: service_healthy" in text


def test_docker_could_not_start_it() -> None:
    reason = "driver failed: Bind for 0.0.0.0:8080 failed: port is already allocated"
    docker = Docker(web={"status": "created", "exit_code": 128, "start_error": reason})
    ports = [{"target": 80, "published": "8080", "protocol": "tcp"}]

    text = shown(project(web={"image": "nginx", "ports": ports}), docker)

    assert "web - port already in use; Docker could not start it" in text
    assert "services.web.ports: 8080:80" in text


PORTS = [{"target": 80, "published": "8080", "protocol": "tcp", "host_ip": "127.0.0.1"}]
WEB = {"image": "nginx", "ports": PORTS}


def answers(result: TcpResult) -> Connector:
    def connect(host: str, port: int, timeout: float) -> TcpResult:
        assert (host, port) == ("127.0.0.1", 8080)
        return result

    return connect


def test_a_busy_port_that_docker_gives_no_reason_for() -> None:
    """Docker Desktop only prints that a port is in use, and keeps no reason."""
    docker = Docker(web={"status": "created"}, api={})
    compose = project(web=WEB, api={"image": "x/api"})

    result = explain(compose, runner=docker, clock=lambda: NOW, connect=answers("open"))
    text = "\n".join(format_explanation(result))

    assert "Likely first failure: web - port already in use; it was never started" in text
    assert "found: 127.0.0.1:8080: address already in use" in text
    assert "services.web.ports: 8080:80" in text
    assert "docker ps --filter publish=8080" in text


def test_a_busy_port_is_less_sure_if_nothing_runs() -> None:
    """Perhaps it was `docker compose create`, and nobody tried to start it."""
    result = explain(
        project(web=WEB),
        runner=Docker(web={"status": "created"}),
        clock=lambda: NOW,
        connect=answers("open"),
    )

    assert result.outcome == "unclear"


def test_only_ports_of_this_computer_are_tried() -> None:
    def connect(host: str, port: int, timeout: float) -> TcpResult:
        raise AssertionError("connected")

    web = {**WEB, "ports": [{**PORTS[0], "host_ip": "192.168.77.9"}]}
    docker = Docker(web={"status": "created"}, api={})

    explain(
        project(web=web, api={"image": "x/api"}),
        runner=docker,
        clock=lambda: NOW,
        connect=connect,
    )


def test_a_container_that_was_only_created_is_no_failure() -> None:
    docker = Docker(web={"status": "created"}, api={})
    compose = project(web=WEB, api={"image": "x/api"})

    result = explain(compose, runner=docker, clock=lambda: NOW, connect=answers("refused"))
    text = "\n".join(format_explanation(result))

    assert "No failure found" in text
    assert "web: created, but not started. To see why: docker compose up -d web" in text


@pytest.mark.parametrize(
    ("state", "endpoint"),
    [({"status": "running"}, "unix:///x"), ({"status": "created"}, "ssh://user@example.com")],
)
def test_no_port_is_tried_without_a_reason(state: dict[str, str], endpoint: str) -> None:
    class Elsewhere(Docker):
        def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            if args[1] == "context":
                return RunResult(0, endpoint, "")
            return super().__call__(args, cwd=cwd, timeout=timeout)

    def connect(host: str, port: int, timeout: float) -> TcpResult:
        raise AssertionError("connected")

    explain(project(web=WEB), runner=Elsewhere(web=state), clock=lambda: NOW, connect=connect)


def test_docker_could_not_start_it_and_says_nothing() -> None:
    docker = Docker(web={"status": "created", "exit_code": 127}, api={})

    text = shown(project(web={"image": "nginx"}, api={"image": "x/api"}), docker)

    assert "Likely first failure: web - Docker could not start it" in text


def test_a_container_without_a_known_error_shows_its_last_lines() -> None:
    docker = Docker(job={"status": "exited", "exit_code": 3, "log": log((1, "one"), (2, "two"))})

    text = shown(project(job={"image": "example/job"}), docker)

    assert "Likely first failure: job - it exited with code 3" in text
    assert "also in the log: two" in text


def test_every_copy_of_a_scaled_service_is_read() -> None:
    docker = Docker(api={}, db={"log": log((3, READY))})
    docker.states.append({**docker.states[0], "id": "api02"})
    docker.logs["api02"] = log((5, NOT_FOUND))

    assert "Likely first failure: api" in shown(project(api=APP, db=DB), docker)


# --- Healthy projects, and errors that are over --------------------------------------------


@pytest.mark.parametrize(
    "api_log",
    [
        [(1, "started")],
        [(1, REFUSED), (3, REFUSED), (5, "Connected to database")],
        [(1, REFUSED), (2, REFUSED), (4, REFUSED), (9, "Server listening on 3000")],
        [(1, "Listening on 3000"), (99, "WARN: SENTRY_DSN is not set, reporting disabled")],
        [(1, "ready"), (99, "Error: Cannot find module 'bufferutil', falling back")],
        [(1, "ready"), (99, "warn: update check failed: getaddrinfo ENOTFOUND registry.npmjs.org")],
        [(1, "ready"), (99, "Error: Invalid credentials")],
        [(1, "ready"), (99, "[Error: aborted] { code: 'ECONNRESET' }")],
        [(1, f"{REFUSED}, retrying in 2 s"), (3, f"{REFUSED}, retrying in 2 s")],
        [(1, REFUSED), (2, REFUSED), (3, REFUSED), (4, REFUSED)],  # and then nothing any more
        [(1, "WARN: cannot connect yet")],
    ],
)
def test_a_healthy_project_has_no_failure(api_log: list[tuple[float, str]]) -> None:
    root = 'FATAL:  role "root" does not exist'  # `pg_isready` without a user
    docker = Docker(
        api={"log": log(*api_log)},
        db={"health": "healthy", "log": log((3, READY), (590, root), (595, root))},
    )

    text = shown(project(api=APP, db=DB), docker)

    assert "No failure found" in text or "Invalid credentials" in str(api_log)
    assert "Likely first" not in text
    assert "root" not in text


@pytest.mark.parametrize(
    "api_log",
    [
        [(1, "Server listening on 3000"), (1.5, REFUSED)],
        [(1, REFUSED), (1.2, "Server listening on 3000")],  # the rest of the start
        [(1, REFUSED), (5, "Connected to Redis")],  # something else
        [(1, REFUSED), (2, REFUSED), (3, REFUSED), (4, "max retries exceeded, giving up")],
        [(595, REFUSED), (597, REFUSED), (599, REFUSED)],
    ],
)
def test_an_error_that_is_not_over_counts(api_log: list[tuple[float, str]]) -> None:
    docker = Docker(api={"log": log(*api_log)}, db={"log": log((0.5, READY))})

    assert "Likely first failure: api" in shown(project(api=APP, db=DB), docker)


TABLE = 'error: relation "users" does not exist'


@pytest.mark.parametrize(
    "later",
    [
        [(2, TABLE), (3, TABLE), (4, TABLE)],  # and then nobody asked again
        [(2, "Connected to Redis")],
        [(2, "Browser connected")],
        [(9, "Server listening on port 3000")],
    ],
)
def test_a_missing_table_stays_missing(later: list[tuple[float, str]]) -> None:
    docker = Docker(api={"log": log((1, TABLE), *later)}, db={"log": log((0, READY))})

    text = shown(project(api=APP, db=DB), docker)

    assert "Likely first failure: api - missing database or table" in text


@pytest.mark.parametrize(
    "later",
    [
        [(2, "Connected to Redis")],
        [(2, "Client connected: 172.18.0.1")],
        [(2, "Socket client connected")],
        [(4, "Server listening on port 3000")],  # it may do without, or not
    ],
)
def test_another_success_does_not_end_a_connection_error(later: list[tuple[float, str]]) -> None:
    line = "Error: connect ECONNREFUSED 172.18.0.2:5432"
    docker = Docker(api={"log": log((1, line), *later)}, db={"log": log((0, READY))})

    text = shown(project(api=APP, db=DB), docker)

    assert line in text
    assert "No failure found" not in text


def test_a_proxy_error_is_not_over_because_another_path_works() -> None:
    error = (
        "[error] connect() failed (111: Connection refused) while connecting to upstream, "
        'client: 10.0.0.1, request: "GET /api HTTP/1.1", upstream: "http://172.18.0.3:3000/"'
    )
    compose = project(web={"image": "nginx"}, api={"image": "example/api"})
    for path, over in (("/logo.png", False), ("/api", True)):
        docker = Docker(
            web={"log": log((1, error), (2, f'10.0.0.1 - - "GET {path} HTTP/1.1" 200 5'))}, api={}
        )

        assert ("No failure found" in shown(compose, docker)) is over


def test_a_visitor_without_a_favicon_is_no_failure() -> None:
    line = (
        '[error] 30#30: *1 open() "/usr/share/nginx/html/favicon.ico" failed (2: No such file or '
        'directory), client: 10.0.0.1, server: x, request: "GET /favicon.ico HTTP/1.1"'
    )

    text = shown(project(web={"image": "nginx"}), Docker(web={"log": log((590, line))}))

    assert "No failure found" in text


def test_the_error_that_stopped_it_counts_more_than_a_warning() -> None:
    crash = "TypeError: Cannot read properties of undefined (reading 'x')"
    lines = log((1, "WARN: SENTRY_DSN is not set"), (2, crash))
    docker = Docker(api={"status": "exited", "exit_code": 1, "log": lines})

    text = shown(project(api={"image": "example/api"}), docker)

    assert f"UTC): {crash}" in text


def test_services_that_blame_each_other_are_not_clear() -> None:
    docker = Docker(
        a={"log": log((1, "Error: connect ECONNREFUSED b:81"))},
        b={"log": log((2, "Error: connect ECONNREFUSED a:82"))},
    )

    text = shown(project(a={"image": "example/a"}, b={"image": "example/b"}), docker)

    assert "Not clear what broke first" in text
    assert "- a - " in text
    assert "- b - " in text


@pytest.mark.parametrize(
    "line",
    [
        "mkdir: cannot create directory '/data/uploads': Permission denied",
        "PHP Warning:  require(/app/vendor/autoload.php): No such file or directory",
        "Can't reach database server at `db:5432`",
        '{"level":50,"msg":"boom"}',
        "SQLSTATE: could not find driver",
    ],
)
def test_a_running_app_that_says_less_clearly_what_is_wrong(line: str) -> None:
    docker = Docker(api={"log": log((1, "hello"), (599, line))}, db={"log": log((0, READY))})

    assert "No failure found" not in shown(project(api=APP, db=DB), docker)


def test_an_earlier_run_does_not_count_when_the_new_one_works() -> None:
    docker = Docker(
        api={"restart_count": 2, "started_at": stamp(60), "log": log((1, REFUSED), (61, "hello"))},
        db={"log": log((3, READY))},
    )

    assert "No failure found" in shown(project(api=APP, db=DB), docker)


def test_a_proxy_error_is_over_when_the_app_became_ready() -> None:
    line = (
        "[error] connect() failed (111: Connection refused) while connecting to upstream, "
        'client: 10.0.0.1, upstream: "http://api:3000/"'
    )
    docker = Docker(web={"log": log((1, line))}, api={"log": log((9, "Server listening on 3000"))})
    compose = project(web={"image": "nginx"}, api={"image": "example/api"})

    assert "No failure found" in shown(compose, docker)


def test_an_unclear_error_is_not_called_the_cause() -> None:
    docker = Docker(api={"log": log((1, "hello"), (2, "ERROR: odd value 7"))})

    text = shown(project(api={"image": "example/api"}), docker)

    assert "Not clear what broke first. This may be it:" in text
    assert "Likely first" not in text


def test_a_stopped_project_is_not_a_failure() -> None:
    docker = Docker(api={"status": "exited", "exit_code": 143, "log": log((1, "bye"))})

    text = shown(project(api={"image": "example/api"}), docker)

    assert "No failure found" in text
    assert "api: not running" in text


# --- What it shows -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        f"Error: login with {SECRET} failed",
        f"Error: connect ECONNREFUSED postgres://app:{SECRET}@db:5432",
        "Error: password authentication failed: \x1b[31mSd-Fake\x1b[0m-Sentinel-Why-2401",
        "Error: connection refused, token=somethingelse-2402",
        'Error: cannot connect with password "somethingelse-2402"',
    ],
)
def test_no_secret_in_a_log_is_shown(line: str) -> None:
    for state in ({"status": "exited", "exit_code": 1}, {}):
        docker = Docker(
            api={"log": log((1, line), (2, line)), **state}, db={"log": log((3, READY))}
        )

        text = shown(project(api=APP, db=DB), docker)

        assert "Likely first failure: api" in text or "Not clear" in text
        assert SECRET not in text
        assert "somethingelse" not in text
        assert REDACTED in text


RANDOM = "a1B2c3D4e5F6g7H8i9J0k1L2"


def test_the_explanation_hides_what_the_log_line_hides() -> None:
    docker = Docker(api={"log": log((1, f"Error: getaddrinfo ENOTFOUND {RANDOM}"))})

    text = shown(project(api={"image": "example/api"}), docker)

    assert RANDOM.lower() not in text.lower()


def test_the_setting_is_hidden_and_short_too() -> None:
    line = "Error: SMTP_LOGIN must be an email"
    for value in (RANDOM, "word " * 1000):
        compose = project(api={"image": "example/api", "environment": {"SMTP_LOGIN": value}})

        text = shown(compose, Docker(api={"log": log((1, line))}))

        assert "environment.SMTP_LOGIN" in text
        assert RANDOM not in text
        assert max(len(shown_line) for shown_line in text.splitlines()) < 400


def test_a_known_secret_in_an_error_of_docker_is_hidden() -> None:
    class Broken(Docker):
        def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            if args[1] == "logs":
                return RunResult(1, "", f"cannot read {SECRET}")
            return super().__call__(args, cwd=cwd, timeout=timeout)

    text = shown(project(api=APP, db=DB), Broken(api={}, db={}))

    assert "the log of api: cannot read" in text
    assert SECRET not in text


def test_the_end_of_a_private_key_is_hidden() -> None:
    text = log((1, "c2VjcmV0"), (2, "-----END RSA PRIVATE KEY-----"), (3, "two"))

    lines = read_lines(text, "", KnownSecrets())

    assert "c2VjcmV0" not in str(lines)
    assert "two" in [line for _, line in lines]


HEX = "0123456789abcdef" * 2
HOSTILE = ["x-", "env ", "environment ", "connection to ", "a.b:"]


@pytest.mark.parametrize("word", HOSTILE)
def test_a_line_that_is_repeated_is_read_once(word: str, monkeypatch: pytest.MonkeyPatch) -> None:
    line = "Error ECONNREFUSED " + word * (3900 // len(word))
    searched = count_searches(monkeypatch)

    shown(project(api={"image": "example/api"}), Docker(api={"log": log(*[(1, line)] * 1000)}))

    assert 0 < searched[0] <= 3


@pytest.mark.parametrize("word", HOSTILE)
def test_the_name_of_a_secret_is_judged_once(word: str, monkeypatch: pytest.MonkeyPatch) -> None:
    judged = []
    original = redaction.is_sensitive_key

    def judge(key: str) -> bool:
        judged.append(key)
        return original(key)

    monkeypatch.setattr(redaction, "is_sensitive_key", judge)

    KnownSecrets().hide(f"Error {word * 1000}\n" * 100)

    assert len(judged) <= 3


@pytest.mark.parametrize(
    "line",
    [
        "Error: connect ECONNREFUSED h{0}:80",
        "Error: something odd {0}",
        'connect() failed (111), client: 10.0.0.1, request: "GET /{0} HTTP/1.1", '
        'upstream: "http://h{0}:80/"',
    ],
)
def test_many_different_errors_are_each_read_a_few_times(
    line: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work grows with the length of the log, not with its square."""
    lines = [(i / 10, line.format(i)) for i in range(1000)]
    searched = count_searches(monkeypatch)
    compared = count_calls(monkeypatch, why, "says_it_works")

    shown(project(api={"image": "example/api"}), Docker(api={"log": log(*lines)}))

    assert 1000 <= searched[0] <= 3000
    assert compared[0] <= why.MAX_ERRORS * 1000


@pytest.mark.parametrize("text", ["+", "a=", "Aa+", "ab", "0f"])
def test_long_text_is_searched_for_random_parts_in_one_go(text: str) -> None:
    """Compares two lengths, so it does not depend on how fast the computer is."""

    def seconds(length: int) -> float:
        line = text * (length // len(text))
        return min(timeit.repeat(lambda: hide_random(line), number=5, repeat=7))

    assert seconds(64_000) < 40 * seconds(4_000)  # 16 times, or 256 if it is quadratic


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        (f"id {HEX} end", f"id {REDACTED} end"),
        (f"id={HEX}", f"id={REDACTED}"),
        ("Ab3Ab3Ab3Ab3Ab3Ab3Ab3 end", f"{REDACTED} end"),
        ("a=+Ab3Ab3Ab3Ab3Ab3Ab3Ab3", REDACTED),
        ("this_is_a_long_ordinary_name", "this_is_a_long_ordinary_name"),
    ],
)
def test_long_random_text_is_hidden(text: str, hidden: str) -> None:
    assert hide_random(text) == hidden


def count_searches(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many lines were really searched for errors, and not only looked up."""
    for remembered in (recognize, says_it_works):
        remembered.cache_clear()
    return count_calls(monkeypatch, symptoms, "_find_symptom")


def count_calls(monkeypatch: pytest.MonkeyPatch, module: ModuleType, name: str) -> list[int]:
    calls = [0]
    original = getattr(module, name)

    def counted(*args: Any) -> Any:
        calls[0] += 1
        return original(*args)

    monkeypatch.setattr(module, name, counted)
    return calls


def test_a_secret_with_several_lines_is_hidden_and_the_times_stay() -> None:
    key = "PRIVATE KEY-----"
    text = log(
        (1, "one"), (2, f"-----BEGIN {key}"), (3, "c2VjcmV0"), (4, f"-----END {key}"), (5, "two")
    )

    lines = [entry for entry in read_lines(text, "", KnownSecrets()) if entry[1]]

    assert lines[0] == (stamp(1), "one")
    assert lines[4] == (stamp(5), "two")
    assert "c2VjcmV0" not in str(lines)


def test_terminal_codes_and_new_lines_cannot_change_the_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = Docker(api={"log": log((1, "\x1b]0;title\x07\x1b[2JError: ECONNREFUSED \u202e\r x"))})
    monkeypatch.setattr(cli, "discover", lambda *a, **k: project(api={"image": "example/api"}))
    monkeypatch.setattr(cli, "explain", lambda p, **k: explain(p, runner=docker, clock=lambda: NOW))

    result = CliRunner().invoke(cli.app, ["why"])

    assert result.exit_code == 0
    assert "ECONNREFUSED" in result.output
    assert not set("\x1b\x07\r\u202e") & set(result.output)


def test_it_fits_on_one_screen() -> None:
    names = [f"s{i}" for i in range(30)]
    long = "Error: Cannot find module " + "x " * 400
    lines = log(*((i, f"{long} {i}") for i in range(20)))
    docker = Docker(**{n: {"status": "exited", "exit_code": 1, "log": lines} for n in names})
    compose = project(**{n: {"image": "example/x"} for n in names})

    output = shown(compose, docker).splitlines()

    assert len(output) <= MAX_OUTPUT_LINES
    assert "more services with errors" in output[-1]


def test_it_only_reads() -> None:
    docker = Docker(api={"log": log((1, REFUSED))}, db={})

    shown(project(api=APP, db=DB), docker)

    assert {call[1] for call in docker.calls} == {"ps", "inspect", "logs"}
    assert all("--tail" in call for call in docker.calls if call[1] == "logs")


def test_what_could_not_be_read_is_said() -> None:
    class Broken(Docker):
        def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            if args[1] == "logs" and args[-1] == "api01":
                raise subprocess.TimeoutExpired(list(args), timeout)
            if args[1] == "logs":
                return RunResult(1, "", "configured logging driver does not support reading")
            return super().__call__(args, cwd=cwd, timeout=timeout)

    text = shown(project(api=APP, db=DB, gone={"image": "x"}), Broken(api={}, db={}))

    assert "the log of api: it did not finish in time" in text
    assert "the log of db: configured logging driver" in text
    assert "gone: no container" in text


def test_a_project_without_containers() -> None:
    assert "The project has no containers" in shown(project(api=APP, db=DB), Docker())


def test_the_command_without_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise LiveUnavailableError("the daemon is not running")

    monkeypatch.setattr(cli, "discover", lambda *a, **k: project(api=APP, db=DB))
    monkeypatch.setattr(cli, "explain", unavailable)

    assert CliRunner().invoke(cli.app, ["why"]).exit_code == cli.EXIT_LIVE_UNAVAILABLE


def test_ai_apps_cannot_ask_for_it() -> None:
    """Text from logs never goes to an AI app."""
    source = Path(mcp_server.__file__).read_text(encoding="utf-8")

    assert why.__name__ not in source
    assert "explain" not in source


# --- A server that nobody else can reach -----------------------------------------------


def refused_by(host: str, port: int) -> str:
    return (
        f"ERROR HTTPConnectionPool(host='{host}', port={port}): Max retries exceeded with url: / "
        f"(Caused by NewConnectionError(\"HTTPConnection(host='{host}', port={port}): Failed to "
        'establish a new connection: [Errno 111] Connection refused"))'
    )


def web_and(server: str, log_of_server: str, port: int, **state: Any) -> tuple[Any, Docker]:
    """A client that `server` refuses from second 6 on."""
    line = refused_by(server, port)
    compose = project(web={"image": "example/web"}, **{server: {"image": "example/server"}})
    docker = Docker(
        web={"log": log((6, line), (8, line), (599, line))},
        **{server: {"log": log_of_server, **state}},
    )
    return compose, docker


# As uvicorn, gunicorn, Django, Flask, Vite, Node.js and PostgreSQL write it.
LOOPBACK_LINES = [
    ("INFO:     Uvicorn running on http://127.0.0.1:8000 (Press CTRL+C to quit)", 8000),
    ("[2026-12-29 19:36:08 +0000] [1] [INFO] Listening at: http://127.0.0.1:8000 (1)", 8000),
    ("Starting WSGI development server at http://127.0.0.1:8000/", 8000),
    (" * Running on http://127.0.0.1:5000", 5000),
    ("  ➜  Local:   http://localhost:5173/", 5173),
    ("Server running at http://localhost:3000", 3000),
    ("Server listening on http://[::1]:3000", 3000),
    ('2026-12-29 UTC [1] LOG:  listening on IPv4 address "127.0.0.1", port 5432', 5432),
]


@pytest.mark.parametrize(("line", "port"), LOOPBACK_LINES)
def test_a_server_that_listens_only_on_loopback_is_named(line: str, port: int) -> None:
    text = shown(*web_and("api", log((1, line)), port))

    assert "Likely first failure: api - it listens only inside its own container" in text
    assert " ".join(line.split()) in text  # repeated spaces are not shown
    assert "0.0.0.0" in text
    assert "look at: docker compose logs api" in text
    assert "web: connection refused, because of api" in text


@pytest.mark.parametrize(
    ("lines", "port"),
    [
        # Flask on all addresses also names 127.0.0.1.
        ([" * Running on http://127.0.0.1:5000", " * Running on http://172.22.0.3:5000"], 5000),
        (["  Local:   http://localhost:5173/", "  Network: http://192.168.48.3:5173/"], 5173),
        (["ready - started server on 0.0.0.0:3000, url: http://localhost:3000"], 3000),
        (["Server running at http://localhost:3000"], 3001),  # the client has another port
        (["Debugger listening on ws://127.0.0.1:9229/0a1b"], 3000),
        (["Connected to the cache at 127.0.0.1:3000"], 3000),  # it is a client there
    ],
)
def test_a_server_that_does_not_listen_only_on_loopback_is_not_blamed(
    lines: list[str], port: int
) -> None:
    text = shown(*web_and("api", log(*((1, line) for line in lines)), port))

    assert "Likely first failure: web - connection refused" in text


def test_a_server_on_loopback_is_not_blamed_for_an_error_before_it_was_ready() -> None:
    compose = project(web={"image": "example/web"}, api={"image": "example/api"})
    web = {"status": "exited", "exit_code": 1, "log": log((1, refused_by("api", 3000)))}
    api = {"log": log((9, "Server running at http://localhost:3000"))}

    text = shown(compose, Docker(web=web, api=api))

    assert "api was ready only after web had tried to reach it" in text


def test_an_error_that_goes_on_is_not_explained_by_a_late_start() -> None:
    line = refused_by("api", 3001)
    compose = project(web={"image": "example/web"}, api={"image": "example/api"})
    docker = Docker(
        web={"log": log((1, line), (20, line), (599, line))},
        api={"log": log((9, "Server listening on 3000"))},
    )

    text = shown(compose, docker)

    assert "was ready only after" not in text
    assert "api is running, but does not answer web on port 3001" in text


FPM_READY = "[29-Dec-2026 19:36:11] NOTICE: ready to handle connections"


def test_a_ready_server_that_refuses_the_port_of_its_image_is_listed_too() -> None:
    text = shown(*web_and("php-fpm", log((1, FPM_READY)), 9000, ports={"9000/tcp": None}))

    assert "Not clear what broke first. One of these is set up wrong:" in text
    assert "- web - connection refused" in text
    assert "- php-fpm - it runs, but refuses connections on port 9000" in text
    assert FPM_READY in text
    assert "next: " in text
    assert "address that php-fpm listens on" in text


@pytest.mark.parametrize(
    ("server_log", "port", "ports"),
    [
        (log((1, FPM_READY)), 9001, {"9000/tcp": None}),  # the client has another port
        (log((1, FPM_READY)), 9000, {}),  # nothing says that 9000 is right
        (log((1, FPM_READY)), 9000, {"9000/udp": None}),
        (log((1, "hello")), 9000, {"9000/tcp": None}),  # perhaps not ready yet
        (log((599, FPM_READY)), 9000, {"9000/tcp": None}),
        # It says that it uses another port.
        (log((1, "Server listening on 0.0.0.0:8080")), 9000, {"9000/tcp": None}),
    ],
)
def test_a_server_is_not_listed_without_a_reason(
    server_log: str, port: int, ports: dict[str, Any]
) -> None:
    text = shown(*web_and("php-fpm", server_log, port, ports=ports))

    assert "Likely first failure: web - connection refused" in text


def test_a_second_port_of_a_known_server_says_nothing() -> None:
    line = refused_by("queue", 5671)
    compose = project(web={"image": "example/web"}, queue={"image": "rabbitmq:4"})
    docker = Docker(
        web={"log": log((6, line), (599, line))},
        queue={
            "log": log((1, "Server startup complete; ready to accept connections")),
            "ports": {"5671/tcp": None, "5672/tcp": None},
        },
    )

    assert "Likely first failure: web - connection refused" in shown(compose, docker)


def test_an_address_in_a_log_line_of_a_server_is_shown_without_its_secret() -> None:
    line = f"Server running at http://app:{SECRET}@localhost:3000"

    assert SECRET not in shown(*web_and("api", log((1, line)), 3000))
