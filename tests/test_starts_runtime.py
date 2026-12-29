"""Host ports, shared networks and failed starts on a real Docker (--run-runtime).

The isolation harness removes ports and networks, which these tests are about. So
they start their own small projects, which only sleep, and remove them.
"""

import json
import secrets
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from runtime_harness import COMMAND_TIMEOUT, POSTGRES_IMAGE, TEST_LABEL
from stackdoctor.discovery import discover
from stackdoctor.evidence import check_report
from stackdoctor.live import collect
from stackdoctor.models import ValidationReport
from stackdoctor.validation import validate_project
from stackdoctor.why import explain, format_explanation

pytestmark = pytest.mark.runtime

# Multi-arch indexes, looked up as in `runtime_harness`.
POSTGRES_18_IMAGE = (
    "postgres:18-alpine@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5"
)
MYSQL_IMAGE = "mysql:8.4@sha256:40cbe63f35f4ebcf8261d4bf3eceabce8a7d0043fef38b36315206a0c91a60ea"
MARIADB_IMAGE = (
    "mariadb:11.8@sha256:2b25eed044d8a905fc485627cd479a424b44561ae5f5a39b63cc3e89edbb20d8"
)
RABBITMQ_IMAGE = (
    "rabbitmq:4-alpine@sha256:7238c0fb55d0f18f338b675113e8d09222a2bf9749cd3bccc74e88a8fae99151"
)
SLEEP = {
    "image": POSTGRES_IMAGE,
    "entrypoint": ["sleep", "120"],
    "init": True,
    # Instead of the image's unnamed volume, which `down` leaves when a container was replaced.
    "tmpfs": ["/var/lib/postgresql/data"],
    "labels": {TEST_LABEL: "runtime"},
}


class Project:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.name = f"sdrt-{secrets.token_hex(4)}"

    def write(self, **services: dict[str, Any]) -> None:
        config = {"name": self.name, "services": {k: {**SLEEP, **v} for k, v in services.items()}}
        (self.directory / "compose.yaml").write_text(json.dumps(config), encoding="utf-8")

    def docker(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", *args],
            cwd=self.directory,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
            check=False,
        )

    def up(self) -> subprocess.CompletedProcess[str]:
        return self.docker("compose", "up", "-d")

    def report(self) -> ValidationReport:
        project = discover(self.directory)
        report = validate_project(project, live=collect(project, error_lines=True))
        check_report(report)
        return report


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Project]:
    project = Project(tmp_path)
    yield project
    project.docker("compose", "down", "--volumes", "--timeout", "1")


def test_the_same_host_port_twice(project: Project) -> None:
    # Docker chooses a free port first, so that this works on any computer.
    project.write(a={"ports": ["127.0.0.1::80"]})
    assert project.up().returncode == 0
    port = project.docker("compose", "port", "a", "80").stdout.strip().rpartition(":")[2]
    project.write(
        a={"ports": [f"127.0.0.1:{port}:80"]},
        b={"ports": [f"127.0.0.1:{port}:80"], "depends_on": ["a"]},
    )
    assert "port is already allocated" in project.up().stderr

    findings = {f.rule_id: f for f in project.report().findings if f.service == "b"}
    assert set(findings) == {"SD109", "SD201"}
    assert findings["SD201"].title == "b never started"
    assert f"{port} failed: port is already allocated" in findings["SD201"].message
    assert f"publish={port}" in (findings["SD201"].hint or "")


@pytest.mark.parametrize(
    ("path", "starts"), [("/var/lib/postgresql/data", False), ("/var/lib/postgresql", True)]
)
def test_postgres_18_and_the_path_of_its_volume(project: Project, path: str, starts: bool) -> None:
    project.write(
        db={
            "image": POSTGRES_18_IMAGE,
            "entrypoint": None,
            "tmpfs": [path],
            "environment": {"POSTGRES_PASSWORD": f"SD_FAKE_SENTINEL_{secrets.token_hex(4)}"},
            "healthcheck": {
                "test": ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                "interval": "1s",
                "retries": 60,
            },
        }
    )

    assert (project.docker("compose", "up", "-d", "--wait").returncode == 0) is starts
    log = project.docker("compose", "logs", "db").stdout
    assert ("(unused mount/volume)" in log) is not starts
    rules = {f.rule_id for f in project.report().findings}
    assert rules == (set() if starts else {"SD113", "SD201"})


@pytest.mark.parametrize("image", [MYSQL_IMAGE, MARIADB_IMAGE])
def test_mysql_and_mariadb_without_a_root_password(project: Project, image: str) -> None:
    project.write(db={"image": image, "entrypoint": None, "tmpfs": []})
    assert project.up().returncode == 0
    project.docker("wait", f"{project.name}-db-1")

    assert "password option is not specified" in project.docker("compose", "logs", "db").stdout
    assert {f.rule_id for f in project.report().findings} == {"SD114", "SD201"}


@pytest.mark.parametrize("server", ["mysql", "mariadb", "rabbitmq"])
def test_logins_that_the_server_rejects(project: Project, server: str) -> None:
    right, wrong = (f"SD_FAKE_SENTINEL_{secrets.token_hex(4)}" for _ in range(2))
    if server == "rabbitmq":
        image, port = RABBITMQ_IMAGE, "5672"
        environment = {"RABBITMQ_DEFAULT_USER": "shop", "RABBITMQ_DEFAULT_PASS": right}
        ready = ["CMD", "rabbitmq-diagnostics", "-q", "check_port_listener", port]
    else:
        image, port = (MYSQL_IMAGE if server == "mysql" else MARIADB_IMAGE), "3306"
        names = {"ROOT_PASSWORD": f"{right}-root", "USER": "shop", "PASSWORD": right}
        environment = {f"{server.upper()}_{name}": value for name, value in names.items()}
        # During the first start, the server only listens on its socket.
        admin = "mysqladmin" if server == "mysql" else "mariadb-admin"
        ready = ["CMD", admin, "ping", "-h", "127.0.0.1", "--silent"]

    def client(user: str, password: str) -> dict[str, Any]:
        return {"environment": {"SRV_HOST": "srv", "SRV_USER": user, "SRV_PASSWORD": password}}

    logins = {"good": ("shop", right), "user": ("guest", right), "password": ("shop", wrong)}
    project.write(
        srv={
            "image": image,
            "entrypoint": None,
            "tmpfs": [],
            "environment": environment,
            "healthcheck": {"test": ready, "interval": "2s", "timeout": "20s", "retries": 60},
        },
        **{name: client(*login) for name, login in logins.items()},
    )
    assert project.docker("compose", "up", "-d", "--wait").returncode == 0

    def works(user: str, password: str) -> bool:
        login = (
            ["rabbitmqctl", "authenticate_user", user, password]
            if server == "rabbitmq"
            else [server, "-h", "srv", f"-u{user}", f"-p{password}", "-e", "select 1"]
        )
        return project.docker("compose", "exec", "-T", "srv", *login).returncode == 0

    assert {name for name, login in logins.items() if works(*login)} == {"good"}
    findings = {(f.rule_id, f.service, f.severity.value) for f in project.report().findings}
    assert findings == {("SD115", "user", "warning"), ("SD115", "password", "error")}


def test_ports_in_a_shared_network(project: Project) -> None:
    project.write(vpn={}, app={"network_mode": "service:vpn", "ports": ["127.0.0.1::80"]})

    assert "conflicting options" in project.up().stderr
    assert "SD112" in {f.rule_id for f in project.report().findings}


def test_the_name_in_a_shared_network(project: Project) -> None:
    project.write(
        vpn={},
        app={"network_mode": "service:vpn"},
        web={"environment": {"APP_HOST": "app"}},
    )
    assert project.up().returncode == 0

    def resolves(name: str) -> bool:
        command = ["compose", "exec", "-T", "web", "getent", "hosts", name]
        return project.docker(*command).returncode == 0

    assert (resolves("vpn"), resolves("app")) == (True, False)
    assert [f.rule_id for f in project.report().findings] == ["SD112"]


def test_the_owner_of_a_shared_network_is_restarted(project: Project) -> None:
    project.write(vpn={}, app={"network_mode": "service:vpn"})
    assert project.up().returncode == 0
    assert project.report().findings == ()

    # Compose restarts both; Docker, for example after a crash, only the one.
    project.docker("compose", "restart", "--timeout", "1", "vpn")
    assert project.report().findings == ()
    project.docker("restart", "--time", "1", f"{project.name}-vpn-1")
    [restarted] = project.report().findings
    project.docker("compose", "up", "-d", "--no-deps", "--force-recreate", "vpn")
    [replaced] = project.report().findings
    project.docker("compose", "up", "-d", "--force-recreate", "app")

    assert (restarted.rule_id, restarted.service) == ("SD211", "app")
    assert "restarted" in restarted.message
    assert "replaced" in replaced.message
    assert project.report().findings == ()


def test_the_last_error_of_a_stopped_container(project: Project) -> None:
    secret = f"Fake {secrets.token_hex(3)} words"
    script = 'echo "Error: login with $$DB_PASSWORD refused" >&2; echo Aborting; exit 3'
    project.write(
        app={"entrypoint": ["sh", "-c", script], "environment": {"DB_PASSWORD": secret}},
        job={"entrypoint": ["true"]},
    )
    assert project.up().returncode == 0
    project.docker("wait", f"{project.name}-app-1", f"{project.name}-job-1")

    report = project.report()
    [finding] = report.findings
    assert (finding.rule_id, finding.service) == ("SD201", "app")
    assert 'Its log says: "Error: login with [REDACTED] refused"' in finding.message
    assert secret not in report.model_dump_json()


def test_starts_that_wait_or_were_not_asked_for(project: Project) -> None:
    sick = {"test": ["CMD", "false"], "interval": "1s", "retries": 1}
    project.write(
        db={"healthcheck": sick},
        web={"depends_on": {"db": {"condition": "service_healthy"}}},
        other={},
    )
    project.docker("compose", "create")
    assert project.report().findings == ()

    assert project.up().returncode != 0
    assert [(f.rule_id, f.service) for f in project.report().findings] == [
        ("SD202", "db"),
        ("SD201", "web"),
    ]


def test_why_says_that_another_program_has_the_port(project: Project) -> None:
    """Docker on Linux keeps the reason. Docker Desktop does not, so the port is tried."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        project.write(b={"ports": [f"127.0.0.1:{port}:80"]})
        assert project.up().returncode != 0
        alone = "\n".join(format_explanation(explain(discover(project.directory))))
        # Compose may not start `a` at all if `b` fails in the same `up`.
        project.write(a={})
        assert project.up().returncode == 0
        project.write(a={}, b={"ports": [f"127.0.0.1:{port}:80"]})
        # A new container: on Linux, Docker starts the one that failed without any network.
        assert project.docker("compose", "up", "-d", "--force-recreate", "b").returncode != 0
        text = "\n".join(format_explanation(explain(discover(project.directory))))

    assert "b - port already in use" in alone
    assert "Likely first failure: b - port already in use" in text
    assert "address already in use" in text
    assert f"services.b.ports: {port}:80" in text


@pytest.mark.parametrize("address", ["localhost", "*"])
def test_why_names_a_server_that_listens_only_on_loopback(project: Project, address: str) -> None:
    password = "SD_FAKE_SENTINEL_loopback"
    project.write(
        db={
            "entrypoint": ["docker-entrypoint.sh"],
            "command": ["postgres", "-c", f"listen_addresses={address}"],
            "environment": {"POSTGRES_PASSWORD": password},
        },
        api={
            "entrypoint": ["sh", "-c", "while :; do psql -c 'select 1'; sleep 1; done"],
            "environment": {"PGHOST": "db", "PGUSER": "postgres", "PGPASSWORD": password},
        },
    )
    assert project.up().returncode == 0
    wanted = "db - it listens only inside its own container" if address != "*" else "(1 row)"
    text = logs = ""
    for _ in range(30):
        time.sleep(1)
        logs = project.docker("compose", "logs", "api").stdout
        text = "\n".join(format_explanation(explain(discover(project.directory))))
        if wanted in text or wanted in logs:
            break

    if address == "*":  # refused only until it was ready
        assert wanted in logs
        assert "listens only" not in text
        assert "refuses connections" not in text
        return
    assert f"Likely first failure: {wanted}" in text
    assert "api: connection refused, because of db" in text
    assert "SD_FAKE_SENTINEL" not in text
