"""Tests for the .env files of an app that runs outside Docker (SD116 and SD117)."""

import json
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import appenv, cli
from stackdoctor.appenv import AppEnv, check_app_env, find_env_files, read_env
from stackdoctor.cli import format_report
from stackdoctor.discovery import DiscoveryError, RunResult, discover, parse_compose_config
from stackdoctor.evidence import check_report
from stackdoctor.models import ValidationReport
from stackdoctor.validation import validate_project

PW_A = "SD_FAKE_SENTINEL_APPENV_A_1161"
PW_B = "SD_FAKE_SENTINEL_APPENV_B_1162"

POSTGRES: dict[str, Any] = {
    "image": "postgres:17",
    "environment": {"POSTGRES_USER": "shop", "POSTGRES_PASSWORD": PW_A},
    "ports": ["5432:5432"],
}
REDIS = {"image": "redis:8", "ports": ["6379:6379"]}


def url(port: int = 5432, password: str = PW_A, user: str = "shop") -> str:
    return f"DATABASE_URL=postgresql://{user}:{password}@localhost:{port}/shop\n"


class FakeCompose:
    """Fills in `${NAME:-default}` from the env file that Compose would use."""

    def __init__(self, services: dict[str, Any]) -> None:
        self.services = services
        self.calls: list[list[str]] = []
        self.fails_with: str | None = None  # an env file
        self.is_inconsistent = False

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append(list(args))
        assert 0 < timeout <= 30
        if self.is_inconsistent and "--no-consistency" not in args and "--profile" in args:
            return RunResult(1, "", "container name is already in use")
        chosen = args[args.index("--env-file") + 1] if "--env-file" in args else None
        if chosen is not None and chosen == self.fails_with:
            return RunResult(1, "", f"invalid: {PW_A}")
        file = cwd / (chosen or ".env")
        text = file.read_text(encoding="utf-8") if file.exists() else ""
        values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)

        def fill(match: re.Match[str]) -> str:
            return values.get(match[1]) or match[2] or ""

        filled = json.loads(re.sub(r"\$\{(\w+)(?::-([^}]*))?\}", fill, json.dumps(self.services)))
        for service in filled.values():
            service["ports"] = [self.port(port) for port in service.get("ports", [])]
            service.setdefault("networks", {"default": None})
        return RunResult(0, json.dumps({"name": "demo", "services": filled}), "")

    @staticmethod
    def port(spec: str) -> dict[str, Any]:
        spec, _, protocol = spec.partition("/")
        published, _, target = spec.rpartition(":")
        host_ip, _, published = published.rpartition(":")
        port: dict[str, Any] = {"target": int(target), "protocol": protocol or "tcp"}
        return port | ({"published": published} if published else {}) | {"host_ip": host_ip or None}


def write(directory: Path, files: dict[str, str]) -> None:
    for name, text in {"compose.yaml": "services: {}\n", **files}.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def check(
    directory: Path, services: dict[str, Any], files: dict[str, str], **options: Any
) -> tuple[ValidationReport, AppEnv]:
    write(directory, files)
    compose = options.pop("compose", None) or FakeCompose(services)
    project = discover(directory, runner=compose)
    result = check_app_env(directory, runner=compose, **options)
    report = validate_project(project, app_env=result)
    check_report(report)
    for text in (report.model_dump_json(), format_report(report), repr(result)):
        assert PW_A not in text
        assert PW_B not in text
    return report, result


def found(report: ValidationReport) -> list[tuple[str, str, str]]:
    return [
        (f.rule_id, f.severity.value, f.title)
        for f in report.findings
        if f.rule_id in ("SD116", "SD117")
    ]


OTHER_PORT = ("SD116", "warning", "api/.env uses port 5433, but db is on 5432")
OTHER_PASSWORD = ("SD117", "error", "api/.env has a different password than db")


# --- Ports ----------------------------------------------------------------------------


def test_matching_settings_are_fine(tmp_path: Path) -> None:
    report, result = check(tmp_path, {"db": POSTGRES}, {"api/.env": url()})

    assert found(report) == []
    assert result.files == ("api/.env",)
    assert result.addresses == 1
    text = format_report(report)
    assert "Checked: 1 service, 0 connections, 1 address in 1 .env file" in text
    assert "Read: api/.env" in text
    assert "so none was checked" not in text


def test_a_port_that_compose_does_not_publish(tmp_path: Path) -> None:
    report, _ = check(tmp_path, {"db": POSTGRES}, {"api/.env": url(5433)})

    assert found(report) == [OTHER_PORT]
    [finding] = [f for f in report.findings if f.rule_id == "SD116"]
    assert finding.service == "db"
    assert "DATABASE_URL" in finding.message
    assert finding.hint is not None
    assert "localhost:5432" in finding.hint
    assert any(ref.excerpt.endswith("@localhost:5433/shop") for ref in finding.evidence)


def test_a_server_without_a_published_port(tmp_path: Path) -> None:
    redis = {"image": "redis:8"}

    report, _ = check(tmp_path, {"cache": redis}, {".env": "REDIS_URL=redis://localhost:6379\n"})

    assert found(report) == [
        ("SD116", "warning", ".env uses port 6379, but cache has no port outside Docker")
    ]


def test_a_random_port_next_to_a_fixed_one_does_not_matter(tmp_path: Path) -> None:
    """An override file adds its ports to those of the first file."""
    redis = {"image": "redis:8", "ports": ["6379", "2424:6379"]}

    report, _ = check(tmp_path, {"redis": redis}, {".env": "REDIS_URL=redis://localhost:6379\n"})

    assert found(report) == [("SD116", "warning", ".env uses port 6379, but redis is on 2424")]


CACHE_USER = {"image": "example/api", "environment": {"REDIS_URL": "redis://cache:6379"}}


@pytest.mark.parametrize("ports", [[], ["6380:6379"]], ids=["no port", "another port"])
def test_a_server_that_compose_uses_itself_is_fine(ports: list[str], tmp_path: Path) -> None:
    """All of the app may run in Compose, or all of it outside with other servers."""
    services = {"cache": {"image": "redis:8", "ports": ports}, "api": CACHE_USER}

    report, _ = check(tmp_path, services, {".env": "REDIS_URL=redis://localhost:6379\n"})

    assert found(report) == []


@pytest.mark.parametrize(
    ("ports", "problem"),
    [([], "cache has no port outside Docker"), (["6380:6379"], "cache is on 6380")],
)
def test_a_server_of_a_file_that_uses_compose_is_a_problem(
    ports: list[str], problem: str, tmp_path: Path
) -> None:
    """Its database is the one in Compose, so its cache should be too."""
    services = {"db": POSTGRES, "cache": {"image": "redis:8", "ports": ports}, "api": CACHE_USER}

    report, _ = check(tmp_path, services, {".env": url() + "REDIS_URL=redis://localhost:6379\n"})

    assert found(report) == [("SD116", "warning", f".env uses port 6379, but {problem}")]


@pytest.mark.parametrize(
    "settings",
    [
        "REDIS_HOST=localhost\nREDIS_PORT=6379\n",
        "CACHE_HOST=127.0.0.1\nCACHE_PORT=6379\n",
        "REDIS_URL=redis://[::1]:6379/0\n",
        "REDIS_URL=redis://localhost\n",
        'export REDIS_URL="redis://localhost:6379" # local\n',
        "PORT_OF_REDIS=6379\nREDIS_URL=redis://localhost:${PORT_OF_REDIS}\n",
        "REDIS_CONNECTION=Host=localhost;Port=6379;User=x\n",
    ],
)
def test_ways_to_write_an_address(settings: str, tmp_path: Path) -> None:
    redis = {"image": "redis:8", "ports": ["2424:6379"]}

    report, _ = check(tmp_path, {"redis": redis}, {".env": settings})

    assert found(report) == [("SD116", "warning", ".env uses port 6379, but redis is on 2424")]


@pytest.mark.parametrize(
    ("image", "address", "port"),
    [
        ("mysql:8.4", "mysql://a@localhost:3307/x", 3306),
        ("mariadb:11", "mysql://a@localhost:3307/x", 3306),
        ("mongo:8", "mongodb://localhost:27018/x", 27017),
        ("rabbitmq:4", "amqp://localhost:5673", 5672),
        ("postgis/postgis:17-3.5", "postgresql+asyncpg://a@localhost:5433/x", 5432),
        ("pgvector/pgvector:pg17", "jdbc:postgresql://localhost:5433/x", 5432),
    ],
)
def test_other_servers(image: str, address: str, port: int, tmp_path: Path) -> None:
    services = {"srv": {"image": image, "ports": [f"{port}:{port}"]}}

    report, _ = check(tmp_path, services, {".env": f"SERVER_URL={address}\n"})

    assert found(report) == [
        ("SD116", "warning", f".env uses port {port + 1}, but srv is on {port}")
    ]


@pytest.mark.parametrize(
    ("services", "settings"),
    [
        pytest.param({"db": POSTGRES}, "API_URL=http://localhost:4000\n", id="web address"),
        pytest.param({"db": POSTGRES}, "REDIS_URL=redis://localhost:6380\n", id="no such server"),
        pytest.param(
            {"db": POSTGRES}, "DATABASE_URL=postgres://a:b@example.com:5433/x\n", id="remote"
        ),
        pytest.param({"db": POSTGRES}, "DB_HOST=localhost\nDB_PORT=5999\n", id="unknown kind"),
        pytest.param({"db": {**POSTGRES, "ports": ["5432"]}}, url(5433), id="random host port"),
        pytest.param(
            {"db": {**POSTGRES, "ports": ["5430-5439:5432"]}}, url(5433), id="range of ports"
        ),
        pytest.param(
            {"db": {**POSTGRES, "ports": ["5430-5439:5432"]}}, url(5450), id="outside the range"
        ),
        pytest.param(
            {"db": {"image": "mongo:8", "ports": ["27017:27017"]}},
            "MONGO_URL=mongodb://localhost:27018,localhost:27017/x\n",
            id="several hosts",
        ),
        pytest.param({"db": {**POSTGRES, "network_mode": "host"}}, url(5433), id="host network"),
        pytest.param({"db": {**POSTGRES, "scale": 0}}, url(5433), id="switched off"),
        pytest.param(
            {"db": POSTGRES, "pool": {"build": ".", "ports": ["5433:6432"]}},
            url(5433, user="pooled"),
            id="through a proxy",
        ),
        pytest.param(
            {"db": POSTGRES, "exporter": {"image": "prom/postgres-exporter"}},
            url(),
            id="similar name",
        ),
    ],
)
def test_what_is_not_a_wrong_port(services: dict[str, Any], settings: str, tmp_path: Path) -> None:
    report, _ = check(tmp_path, services, {"api/.env": settings})

    assert found(report) == []


@pytest.mark.parametrize("settings", [url(password=PW_B), url(5433)], ids=["password", "port"])
def test_a_server_on_another_address_of_the_computer(settings: str, tmp_path: Path) -> None:
    """On `localhost`, another server can use the same port."""
    server = {**POSTGRES, "ports": ["192.168.1.5:5432:5432"]}

    report, _ = check(tmp_path, {"db": server}, {"api/.env": settings})

    assert found(report) == []


@pytest.mark.parametrize("host_ip", ["127.0.0.1", "0.0.0.0", "::", "::1"])
def test_a_server_on_localhost(host_ip: str, tmp_path: Path) -> None:
    server = {**POSTGRES, "ports": [f"{host_ip}:5432:5432"]}

    report, _ = check(tmp_path, {"db": server}, {"api/.env": url(password=PW_B)})

    assert found(report) == [OTHER_PASSWORD]


def test_a_port_for_udp_is_another_one(tmp_path: Path) -> None:
    services = {"db": POSTGRES, "dns": {"image": "example/dns", "ports": ["5433:53/udp"]}}

    report, _ = check(tmp_path, services, {"api/.env": url(5433)})

    assert found(report) == [OTHER_PORT]


@pytest.mark.parametrize(
    "more",
    [
        {"command": ["postgres", "-p", "5433"]},
        {"environment": {**POSTGRES["environment"], "PGPORT": "5433"}},
    ],
)
def test_a_server_with_another_port_inside(more: dict[str, Any], tmp_path: Path) -> None:
    server = {**POSTGRES, "ports": ["5440:5433"], **more}

    report, _ = check(tmp_path, {"db": server}, {"api/.env": url(5433)})

    assert [title for _, _, title in found(report)] == [
        "api/.env uses port 5433, but db is on 5440"
    ]


def test_another_compose_file_may_publish_the_port(tmp_path: Path) -> None:
    files = {"api/.env": url(5433), "compose.dev.yaml": 'ports: ["5433:5432"]\n'}

    report, _ = check(tmp_path, {"db": POSTGRES}, files)

    assert found(report) == []


def test_a_server_behind_a_profile_counts(tmp_path: Path) -> None:
    compose = FakeCompose({"db": POSTGRES})

    check(tmp_path, {}, {"api/.env": url()}, compose=compose)

    [call] = compose.calls[-1:]
    assert call[call.index("--profile") + 1] == "*"


# --- Passwords ------------------------------------------------------------------------


def test_another_password(tmp_path: Path) -> None:
    report, _ = check(tmp_path, {"db": POSTGRES}, {"api/.env": url(password=PW_B)})

    assert found(report) == [OTHER_PASSWORD]
    [finding] = [f for f in report.findings if f.rule_id == "SD117"]
    assert "POSTGRES_PASSWORD" in finding.message
    assert finding.hint is not None
    assert "first" in finding.hint
    assert '"equal": false' in " ".join(ref.excerpt for ref in finding.evidence)


def test_another_password_next_to_a_host(tmp_path: Path) -> None:
    settings = f"DB_HOST=localhost\nDB_PORT=5432\nDB_USER=shop\nDB_PASSWORD={PW_B}\n"

    report, _ = check(tmp_path, {"db": POSTGRES}, {"api/.env": settings})

    assert found(report) == [OTHER_PASSWORD]


@pytest.mark.parametrize(
    ("image", "port", "environment", "address"),
    [
        ("mysql:8.4", 3306, {"MYSQL_ROOT_PASSWORD": PW_A}, "mysql://root:{}@localhost:3306/x"),
        ("mariadb:11", 3306, {"MARIADB_ROOT_PASSWORD": PW_A}, "mysql://root:{}@localhost/x"),
        ("rabbitmq:4", 5672, {"RABBITMQ_DEFAULT_PASS": PW_A}, "amqp://guest:{}@localhost:5672"),
        ("postgres:17", 5432, {"POSTGRES_PASSWORD": PW_A}, "postgres://postgres:{}@localhost/x"),
    ],
)
def test_passwords_of_other_servers(
    image: str, port: int, environment: dict[str, str], address: str, tmp_path: Path
) -> None:
    services = {
        "db": {"image": image, "environment": environment, "ports": [f"{port}:{port}"]},
    }
    wrong, right = tmp_path / "wrong", tmp_path / "right"

    report, _ = check(wrong, services, {"api/.env": f"SERVER_URL={address.format(PW_B)}\n"})
    assert found(report) == [OTHER_PASSWORD]
    report, _ = check(right, services, {"api/.env": f"SERVER_URL={address.format(PW_A)}\n"})
    assert found(report) == []


def test_a_password_is_decoded(tmp_path: Path) -> None:
    server = {**POSTGRES, "environment": {"POSTGRES_USER": "shop", "POSTGRES_PASSWORD": "a@b/c d"}}

    report, _ = check(tmp_path, {"db": server}, {"api/.env": url(password="a%40b%2Fc%20d")})

    assert found(report) == []


def test_a_password_is_only_a_warning_if_compose_uses_the_server_too(tmp_path: Path) -> None:
    services = {"db": POSTGRES, "api": {"image": "example/api", "depends_on": {"db": {}}}}

    report, _ = check(tmp_path, services, {"api/.env": url(password=PW_B)})

    assert found(report) == [("SD117", "warning", OTHER_PASSWORD[2])]


def test_two_servers_for_the_same_port_are_not_judged(tmp_path: Path) -> None:
    """They are in different profiles, and the file can be for either."""
    other = {**POSTGRES, "environment": {"POSTGRES_USER": "shop", "POSTGRES_PASSWORD": PW_B}}

    report, _ = check(tmp_path, {"a": POSTGRES, "b": other}, {"api/.env": url(password=PW_B)})

    assert found(report) == []


def test_a_secret_from_the_environment_is_hidden_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOME_API_TOKEN", PW_A)
    redis = {"image": "redis:8", "ports": ["6379:6379"]}
    settings = f"REDIS_URL=redis://localhost:6380/{PW_A}\n"

    report, _ = check(tmp_path, {"cache": redis}, {".env": settings})  # looks for the secret

    assert len(found(report)) == 1


def test_a_warning_in_one_setup_is_no_error_in_another(tmp_path: Path) -> None:
    """The app runs in Compose too, but only with the settings of the other file."""
    api = {"image": "example/api", "depends_on": {"db": {}}, "scale": "${APP_SCALE:-0}"}
    files = {".env.local": "APP_SCALE=1\n", "api/.env.local": url(password=PW_B)}

    report, _ = check(tmp_path, {"db": POSTGRES, "api": api}, files)

    assert found(report) == [
        ("SD117", "warning", "api/.env.local has a different password than db")
    ]


def test_a_literal_dollar_is_the_same_password(tmp_path: Path) -> None:
    """Compose prints `$$` for the `$` of a value."""
    environment = {"POSTGRES_USER": "shop", "POSTGRES_PASSWORD": f"{PW_A}$$x"}
    settings = url(password=f"{PW_A}$x").replace("=", "='", 1).replace("\n", "'\n")

    report, result = check(
        tmp_path, {"db": {**POSTGRES, "environment": environment}}, {"api/.env": settings}
    )

    assert result.addresses == 1
    assert found(report) == []


def test_a_password_of_the_file_is_hidden_everywhere(tmp_path: Path) -> None:
    settings = f"DB_PASSWORD={PW_B}\n{url(5433, PW_B)}".replace("/shop", f"/{PW_B}")

    report, _ = check(tmp_path, {"db": POSTGRES}, {"api/.env": settings})  # looks for it

    assert found(report) == [OTHER_PORT]


def test_a_password_may_look_like_a_label(tmp_path: Path) -> None:
    """StackDoctor's own labels for equal secrets are `secret-1`, `secret-2` and so on."""
    settings = f"DB_PASSWORD=secret-1\n{url(password=PW_B)}"

    report, result = check(tmp_path, {"db": POSTGRES}, {"api/.env": settings})

    assert result.addresses == 1
    assert found(report) == [OTHER_PASSWORD]


@pytest.mark.parametrize(
    ("folder", "server"),
    [("shop-console", "db"), ("api", "shop-console-db")],
    ids=["file", "server"],
)
def test_a_name_that_is_also_a_hidden_value(folder: str, server: str, tmp_path: Path) -> None:
    """Such a value looks like a secret, but the name is no secret."""
    settings = f"SESSION_KEY_PREFIX=shop-console\n{url(5433)}"

    report, _ = check(tmp_path, {server: POSTGRES}, {f"{folder}/.env": settings})

    title = f"{folder}/.env uses port 5433, but {server} is on 5432"
    assert found(report) == [("SD116", "warning", title)]


def test_a_password_for_tests_is_only_a_warning(tmp_path: Path) -> None:
    """The file may be for the database of a CI job."""
    report, _ = check(tmp_path, {"db": POSTGRES}, {"api/.env.test": url(password=PW_B)})

    assert found(report) == [("SD117", "warning", "api/.env.test has a different password than db")]


ENVIRONMENT = {"POSTGRES_USER": "shop"}


@pytest.mark.parametrize(
    ("server", "settings"),
    [
        pytest.param(POSTGRES, url(password=PW_B, user="app"), id="another user"),
        pytest.param(POSTGRES, f"DATABASE_URL=postgres://:{PW_B}@localhost:5432/x\n", id="no user"),
        pytest.param(POSTGRES, "DATABASE_URL=postgres://shop@localhost/x\n", id="no password"),
        pytest.param({**POSTGRES, "build": "."}, url(password=PW_B), id="own build"),
        pytest.param({**POSTGRES, "image": "acme/postgres"}, url(password=PW_B), id="own image"),
        pytest.param({**POSTGRES, "command": ["./x.sh"]}, url(password=PW_B), id="own command"),
        pytest.param({**POSTGRES, "environment": ENVIRONMENT}, url(password=PW_B), id="not set"),
        pytest.param(
            {
                **POSTGRES,
                "environment": {
                    **ENVIRONMENT,
                    "POSTGRES_PASSWORD": PW_A,
                    "POSTGRES_HOST_AUTH_METHOD": "trust",
                },
            },
            url(password=PW_B),
            id="no password needed",
        ),
    ],
)
def test_passwords_that_are_not_compared(
    server: dict[str, Any], settings: str, tmp_path: Path
) -> None:
    report, _ = check(tmp_path, {"db": server}, {"api/.env": settings})

    assert found(report) == []


@pytest.mark.parametrize("password", ["your-password", "<password>", "change_me", "xxxx", "***"])
def test_a_placeholder_in_an_example_is_fine(password: str, tmp_path: Path) -> None:
    files = {"api/.env.example": url(password=password)}

    report, _ = check(tmp_path, {"db": POSTGRES}, files)

    assert found(report) == []


PLACEHOLDER = f"DB_PASSWORD=change_me\n{url(password=PW_B)}"
FILLED_IN_BY_ENV = {
    "image": "postgres:17",
    "environment": {"POSTGRES_USER": "shop", "POSTGRES_PASSWORD": "${DB_PASSWORD}"},
    "ports": ["5432:5432"],
}


@pytest.mark.parametrize("options", [{}, {"given": [".env"], "search": False}])
def test_an_unedited_copy_of_an_example_is_like_the_example(
    options: dict[str, Any], tmp_path: Path
) -> None:
    files = {".env.example": PLACEHOLDER, ".env": f"# mine\n{PLACEHOLDER}"}

    report, result = check(tmp_path, {"db": FILLED_IN_BY_ENV}, files, **options)

    assert found(report) == []
    assert ".env" in result.files


@pytest.mark.parametrize(
    "mine",
    [
        pytest.param(f"DB_PASSWORD={PW_A}\n{url(password='change_me')}", id="app forgotten"),
        pytest.param(f"DB_PASSWORD=change_me\n{url(password=PW_A)}", id="server forgotten"),
    ],
)
def test_a_placeholder_left_in_one_place_is_a_problem(mine: str, tmp_path: Path) -> None:
    files = {".env.example": PLACEHOLDER, ".env": mine}

    report, _ = check(tmp_path, {"db": FILLED_IN_BY_ENV}, files)

    assert found(report) == [("SD117", "error", ".env has a different password than db")]


# --- Which Compose settings a file belongs to -------------------------------------------

FROM_ENV = {
    "image": "postgres:17",
    "environment": {"POSTGRES_USER": "shop", "POSTGRES_PASSWORD": "${DB_PASSWORD:-fallback}"},
    "ports": ["${DB_PORT:-5432}:5432"],
}
MINE = f"DB_PASSWORD={PW_A}\nDB_PORT=5440\n"
EXAMPLE = f"DB_PASSWORD={PW_B}\nDB_PORT=5441\n"


@pytest.mark.parametrize(
    "files",
    [
        pytest.param({".env": MINE + url(5440), ".env.example": EXAMPLE + url(5441, PW_B)}),
        pytest.param(
            {".env": MINE, ".env.example": EXAMPLE, "api/.env.example": url(5441, PW_B)},
            id="my own settings do not make the example wrong",
        ),
        pytest.param(
            {".env.example": EXAMPLE, "api/.env": url(5441, PW_B)}, id="nothing copied yet"
        ),
        pytest.param({".env": MINE, "api/.env.example": url(5432, PW_B)}, id="no example of it"),
        pytest.param({".env": MINE, ".env.local": url(5440)}, id="on top of .env"),
        pytest.param({".env.test": EXAMPLE + url(5441, PW_B)}, id="used with --env-file"),
    ],
)
def test_a_file_is_compared_with_the_settings_it_belongs_to(
    files: dict[str, str], tmp_path: Path
) -> None:
    report, _ = check(tmp_path, {"db": FROM_ENV}, files)

    assert found(report) == []


@pytest.mark.parametrize(
    ("files", "titles"),
    [
        (
            {".env": MINE, ".env.example": EXAMPLE + url(5441, PW_A)},
            [".env.example has a different password than db"],
        ),
        (
            {".env": MINE, ".env.example": EXAMPLE, "api/.env.example": url(5440, PW_B)},
            ["api/.env.example uses port 5440, but db is on 5441"],
        ),
        (
            {".env": MINE + url(5440, PW_B)},
            [".env has a different password than db"],
        ),
    ],
)
def test_mistakes_with_settings_from_env_files(
    files: dict[str, str], titles: list[str], tmp_path: Path
) -> None:
    report, _ = check(tmp_path, {"db": FROM_ENV}, files)

    assert [title for _, _, title in found(report)] == titles


def test_a_file_also_belongs_to_one_with_the_same_name(tmp_path: Path) -> None:
    """Compose may be started with `--env-file .env.test`."""
    files = {".env": MINE, ".env.test": EXAMPLE, "api/.env.test": url(5441, PW_B)}

    report, _ = check(tmp_path, {"db": FROM_ENV}, files)

    assert found(report) == []


def test_an_example_without_one_for_compose_is_named(tmp_path: Path) -> None:
    files = {".env": MINE, "api/.env.example": url(5999)}

    report, _ = check(tmp_path, {"db": FROM_ENV}, files)

    assert found(report) == []
    [notice] = [n for n in report.notices if n.kind == "env_file_not_compared"]
    assert notice.names == ("api/.env.example",)


def test_a_file_that_compose_cannot_use_is_named(tmp_path: Path) -> None:
    compose = FakeCompose({"db": FROM_ENV})
    compose.fails_with = ".env.example"

    report, _ = check(tmp_path, {}, {".env.example": EXAMPLE + url(5999)}, compose=compose)

    assert found(report) == []
    [notice] = [n for n in report.notices if n.kind == "env_file_not_compared"]
    assert notice.names == (".env.example",)


# --- Finding files ------------------------------------------------------------------------


def test_which_files_are_found(tmp_path: Path) -> None:
    wanted = [".env", ".env.example", "api/.env.development.local", "apps/web/.env.sample"]
    others = [
        ".env.production",
        ".env.prod.example",
        ".env.staging",
        ".envrc",
        "env.ts",
        "node_modules/x/.env",
        ".hidden/.env",
        "a/b/c/d/e/.env",
    ]
    write(tmp_path, dict.fromkeys([*wanted, *others], "A=1\n"))
    # Its settings belong to the other project.
    write(tmp_path / "other", {".env": "A=1\n"})

    assert find_env_files(tmp_path) == tuple(wanted)


@pytest.mark.parametrize(
    "files",
    [
        pytest.param({"api/compose.dev.yaml": "", "api/.env": ""}, id="other Compose file"),
        pytest.param({"templates/.env.example.hbs": ""}, id="template of a generator"),
    ],
)
def test_files_of_another_project_are_left_out(files: dict[str, str], tmp_path: Path) -> None:
    write(tmp_path, files)

    assert find_env_files(tmp_path) == ()


def test_links_are_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    write(outside, {".env": url()})
    project = tmp_path / "project"
    write(project, {})
    try:
        (project / ".env").symlink_to(outside / ".env")
        (project / "api").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("links are not allowed here")

    assert find_env_files(project) == ()


def test_the_number_of_files_is_limited(tmp_path: Path) -> None:
    write(tmp_path, {f"app{number:02}/.env": "A=1\n" for number in range(40)})

    report, result = check(tmp_path, {"db": POSTGRES}, {})

    assert len(result.files) == 30
    assert any(n.kind == "env_file_not_compared" for n in report.notices)


def test_a_file_can_be_given(tmp_path: Path) -> None:
    files = {"conf/dev.settings": url(5433), "api/.env": url(5434)}
    write(tmp_path, files)

    report, result = check(
        tmp_path, {"db": POSTGRES}, files, given=[Path("conf/dev.settings")], search=False
    )

    assert result.files == ("conf/dev.settings",)
    assert [title for _, _, title in found(report)] == [
        "conf/dev.settings uses port 5433, but db is on 5432"
    ]


def test_a_given_file_must_exist(tmp_path: Path) -> None:
    write(tmp_path, {})

    with pytest.raises(DiscoveryError, match=r"nope\.env"):
        check_app_env(tmp_path, given=[Path("nope.env")], runner=FakeCompose({}))


def test_compose_is_not_asked_without_a_local_address(tmp_path: Path) -> None:
    write(tmp_path, {".env": "API_URL=http://localhost:4000\nNAME=x\n"})
    compose = FakeCompose({"db": POSTGRES})

    result = check_app_env(tmp_path, runner=compose)

    assert compose.calls == []
    assert result.files == (".env",)
    assert result.addresses == 0


def test_time_is_limited_for_all_files_together(tmp_path: Path) -> None:
    def slow(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        raise subprocess.TimeoutExpired(list(args), timeout)

    write(tmp_path, {".env": url()})

    result = check_app_env(tmp_path, runner=slow, timeout=5)

    assert result.findings == ()
    assert [notice.names for notice in result.notices] == [(".env",)]


def test_no_time_left(tmp_path: Path) -> None:
    write(tmp_path, {".env": url()})
    compose = FakeCompose({"db": POSTGRES})

    result = check_app_env(tmp_path, runner=compose, timeout=0)

    assert compose.calls == []
    assert [notice.names for notice in result.notices] == [(".env",)]


def test_a_project_with_only_inactive_services_was_checked(tmp_path: Path) -> None:
    write(tmp_path, {"api/.env": url(5433)})
    result = check_app_env(tmp_path, runner=FakeCompose({"db": POSTGRES}))

    report = validate_project(
        parse_compose_config({"name": "demo", "services": {}}), app_env=result
    )

    assert found(report) == [OTHER_PORT]
    assert not any("nothing was checked" in notice.message for notice in report.notices)
    assert any("no active services" in notice.message for notice in report.notices)


def test_services_of_two_profiles_may_share_a_name(tmp_path: Path) -> None:
    compose = FakeCompose({"db": POSTGRES})
    compose.is_inconsistent = True

    report, _ = check(tmp_path, {}, {"api/.env": url(5433)}, compose=compose)

    assert found(report) == [OTHER_PORT]


def test_a_search_that_stops_early_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(appenv, "MAX_FOLDERS", 2)

    report, result = check(tmp_path, {"db": POSTGRES}, {"a/.env": "A=1\n", "b/.env": "A=1\n"})

    assert result.files == ("a/.env",)
    [notice] = [n for n in report.notices if n.kind == "env_file_not_compared"]
    assert "2 folders" in notice.message


def test_the_folder_of_the_given_compose_file_belongs_to_the_project(tmp_path: Path) -> None:
    write(tmp_path / "docker", {".env": "A=1\n"})

    assert check_app_env(tmp_path, ["docker/compose.yaml"], runner=FakeCompose({})).files == (
        "docker/.env",
    )
    assert check_app_env(tmp_path, runner=FakeCompose({})).files == ()


# --- Reading a file -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("A=1\r\nB = two words \n", {"A": "1", "B": "two words"}),
        ("# A=1\n\nexport A='x # y'\n", {"A": "x # y"}),
        ('A="x" # comment\nB=x # comment\nC=\n', {"A": "x", "B": "x", "C": ""}),
        ("\ufeffA=1\n", {"A": "1"}),
        ("A=1\nB=${A}2\nC=$A-3\nD='${A}'\n", {"A": "1", "B": "12", "C": "1-3", "D": "${A}"}),
        ("B=${A:-5}\n", {"B": "5"}),
        ("A=1\nA=2\n", {"A": "2"}),
    ],
)
def test_values_that_are_read(text: str, values: dict[str, str]) -> None:
    assert read_env(text) == (values, ())


@pytest.mark.parametrize(
    "text",
    [
        "A=pa$word\n",  # may be a variable or part of the password
        "A=${NOT_SET}\n",
        "A=x#y\n",  # some readers start a comment here
        'A="x\\ny"\n',
        'A="first line\nB=2\n"\n',
    ],
)
def test_values_that_readers_disagree_on_are_left_out(text: str) -> None:
    assert read_env(text) == ({}, ("A",))


def test_a_quote_inside_does_not_end_a_long_value() -> None:
    text = 'TEXT="a \\"quoted\\" word\nDATABASE_URL=postgres://a:b@localhost/x\n"\nA=1\n'

    assert read_env(text) == ({"A": "1"}, ("TEXT",))


def test_values_cannot_grow_without_end() -> None:
    lines = ["A0=abcdefgh", *(f"A{n}=${{A{n - 1}}}${{A{n - 1}}}" for n in range(1, 40))]

    values, unread = read_env("\n".join([*lines, "B=1"]))

    assert values["A1"] == "abcdefgh" * 2
    assert values["B"] == "1"
    assert "A39" in unread
    assert sum(map(len, values.values())) <= 1_000_000


def test_an_address_that_could_not_be_read_is_named(tmp_path: Path) -> None:
    settings = f"DATABASE_URL=postgres://shop:{PW_B}$x@localhost:5433/shop\nOTHER=a$b\n"

    report, _ = check(tmp_path, {"db": POSTGRES}, {"api/.env": settings})

    assert found(report) == []
    [notice] = [n for n in report.notices if n.kind == "env_file_unread"]
    assert notice.names == ("api/.env: DATABASE_URL",)


def test_an_address_that_is_hidden_is_named_if_it_is_a_server_here(tmp_path: Path) -> None:
    hidden = f"APP_DSN=postgres://shop:{PW_B}@localhost:5433/shop\n"
    others = (
        "AUTH_TOKEN_URL=http://localhost:3000/token\n"
        f"PROD_DSN=postgres://shop:{PW_B}@db.example.com/shop\n"
    )

    report, _ = check(tmp_path, {"db": POSTGRES}, {"api/.env": hidden + others})

    [notice] = [n for n in report.notices if n.kind == "env_file_unread"]
    assert notice.names == ("api/.env: APP_DSN",)


def test_a_port_that_was_not_read_is_not_guessed(tmp_path: Path) -> None:
    settings = "REDIS_HOST=localhost\nREDIS_PORT=$SOMETHING\n"

    report, _ = check(tmp_path, {"cache": {"image": "redis:8"}}, {".env": settings})

    assert found(report) == []


@pytest.mark.parametrize("content", [b"\xff\xfe\x00A", b"A=" + b"x" * 200_000])
def test_a_file_that_is_no_settings_file_is_named(content: bytes, tmp_path: Path) -> None:
    write(tmp_path, {})
    (tmp_path / ".env.local").write_bytes(content)

    report, result = check(tmp_path, {"db": POSTGRES}, {})

    assert result.files == ()
    [notice] = [n for n in report.notices if n.kind == "env_file_unread"]
    assert notice.names == (".env.local",)


# --- The command --------------------------------------------------------------------------


@pytest.fixture
def commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """A project in ``tmp_path`` and what the command asks `check_app_env` for."""
    calls: list[dict[str, Any]] = []
    write(tmp_path, {"api/.env": url(password=PW_B), "conf/x": url(5433)})
    compose = FakeCompose({"db": POSTGRES})

    def fake(directory: Path, files: Sequence[Path] = (), **options: Any) -> AppEnv:
        calls.append(options)
        return check_app_env(directory, files, **{**options, "runner": compose})

    monkeypatch.setattr(cli, "discover", lambda *a, **k: discover(*a, **{**k, "runner": compose}))
    monkeypatch.setattr(cli, "check_app_env", fake)
    return calls


def run(*args: str) -> tuple[int, str]:
    runner = CliRunner(env={"TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "200"})
    result = runner.invoke(cli.app, ["validate", *args])
    assert PW_B not in result.output
    return result.exit_code, result.output


def test_the_command_finds_files_by_itself(commands: list[Any], tmp_path: Path) -> None:
    code, output = run(str(tmp_path))

    assert code == 1
    assert "SD117" in output


def test_the_search_can_be_turned_off(commands: list[Any], tmp_path: Path) -> None:
    code, output = run(str(tmp_path), "--no-app-env")

    assert (code, commands) == (0, [])
    assert ".env" not in output


def test_only_the_given_file(commands: list[Any], tmp_path: Path) -> None:
    code, output = run(str(tmp_path), "--no-app-env", "--app-env", "conf/x")

    assert code == 0  # a wrong port is a warning
    assert "SD116" in output
    assert "SD117" not in output


def test_a_missing_file_is_an_error(commands: list[Any], tmp_path: Path) -> None:
    code, output = run(str(tmp_path), "--app-env", "nope")

    assert code == 3
    assert "nope" in output


def test_github_output_has_the_finding_and_the_files(commands: list[Any], tmp_path: Path) -> None:
    code, output = run(str(tmp_path), "--github")

    assert code == 1
    assert "::error" in output
    assert "api/.env" in output


def test_without_the_check_the_report_says_nothing_about_files() -> None:
    project = parse_compose_config({"name": "demo", "services": {}})

    report = validate_project(project)

    assert report.checked is not None
    assert report.checked.env_files == ()
    assert ".env" not in format_report(report)


# --- With the real Compose -------------------------------------------------------------


@pytest.mark.docker
def test_with_the_real_compose(tmp_path: Path) -> None:
    compose = (
        "services:\n  db:\n    image: postgres:17\n"
        "    environment: {POSTGRES_USER: shop, POSTGRES_PASSWORD: '${DB_PASSWORD:-x}'}\n"
        "    ports: ['127.0.0.1:${DB_PORT:-5432}:5432']\n"
    )
    files = {
        "compose.yaml": compose,
        ".env": MINE,
        ".env.example": EXAMPLE,
        "api/.env": url(5440, PW_B),
        "api/.env.example": url(5440, PW_B),
        "web/.env": url(5440, PW_A),
    }
    write(tmp_path, files)

    report = validate_project(discover(tmp_path), app_env=check_app_env(tmp_path))

    assert found(report) == [
        OTHER_PASSWORD,
        ("SD116", "warning", "api/.env.example uses port 5440, but db is on 5441"),
    ]
    assert PW_A not in report.model_dump_json()
    assert PW_B not in report.model_dump_json()


@pytest.mark.docker
def test_a_compose_file_in_a_folder_with_the_real_compose(tmp_path: Path) -> None:
    compose = "services: {db: {image: 'postgres:17', ports: ['${DB_PORT:-5432}:5432']}}\n"
    files = {
        "docker/compose.yaml": compose,
        "docker/.env": "DB_PORT=5440\n",
        "docker/.env.example": "DB_PORT=5441\n",
        "api/.env": url(5441),
        "api/.env.example": url(5441),
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    given = ["docker/compose.yaml"]

    result = check_app_env(tmp_path, given)

    assert [finding.title for finding in result.findings] == [
        "api/.env uses port 5441, but db is on 5440"
    ]
