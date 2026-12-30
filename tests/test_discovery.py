"""Tests for Compose discovery, using fake runners (no Docker needed)."""

import json
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from stackdoctor.discovery import (
    MAX_STDERR_CHARS,
    ComposeConfigError,
    ComposeOutputError,
    ComposeTimeoutError,
    DiscoveryError,
    DockerNotFoundError,
    RunResult,
    discover,
    parse_compose_config,
    safe_stderr,
    subprocess_runner,
)
from stackdoctor.models import (
    Dependency,
    Healthcheck,
    InactiveService,
    Network,
    PortMapping,
    ServiceDependency,
)
from stackdoctor.redaction import REDACTED
from stackdoctor.validation import validate_project

SENTINEL = "SD_FAKE_SENTINEL_DISCOVERY_0201"


class FakeRunner:
    """Records calls and returns a fixed result or raises a fixed exception."""

    def __init__(self, result: RunResult | None = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[list[str], Path, float]] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append((list(args), cwd, timeout))
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def fixture_output(compose_dir: Path) -> str:
    return (compose_dir / "config.json").read_text(encoding="utf-8")


def assert_error_is_clean(error: BaseException, secrets: Sequence[str]) -> None:
    message = str(error)
    for secret in secrets:
        assert secret not in message
    # The original exception (which may carry raw output) must not be chained.
    assert error.__cause__ is None
    assert error.__suppress_context__


# --- Parsing the captured fixture -------------------------------------------


def test_discovers_fixture_services(basic_compose_dir: Path) -> None:
    runner = FakeRunner(RunResult(0, fixture_output(basic_compose_dir), ""))

    project = discover(basic_compose_dir, runner=runner)

    assert project.name == "stackdoctor-fixture-basic"
    assert [service.name for service in project.services] == ["api", "db", "web"]
    assert project.networks == (
        Network(name="backend", driver="bridge", resource_name="stackdoctor-fixture-basic_backend"),
        Network(name="frontend", resource_name="stackdoctor-fixture-basic_frontend"),
    )

    api, db, web = project.services
    assert api.image == "example/api:1.0"
    assert api.ports == (PortMapping(target=8000, published="8000", host_ip="127.0.0.1"),)
    assert api.networks == ("backend", "frontend")
    assert api.depends_on == (ServiceDependency(service="db", condition="service_healthy"),)
    assert api.environment == {
        "API_TOKEN": REDACTED,
        "DATABASE_URL": f"postgres://app:{REDACTED}@db:5432/app",
        "Db_Password": REDACTED,
        "LOG_LEVEL": "info",
        "STRIPE_KEY": REDACTED,
    }
    assert api.healthcheck is None

    assert db.healthcheck == Healthcheck(interval="5s", timeout="3s", retries=5)
    assert db.environment["POSTGRES_PASSWORD"] == REDACTED
    assert db.environment["POSTGRES_USER"] == "app"

    assert web.restart == "unless-stopped"
    assert web.ports == (PortMapping(target=80, published="8080"),)
    assert web.depends_on == (ServiceDependency(service="api"),)

    assert project.dependencies == (
        Dependency(
            source="api",
            target="db",
            kind="declared",
            via="depends_on",
            condition="service_healthy",
        ),
        Dependency(
            source="api",
            target="db",
            kind="inferred",
            via="environment",
            variable="DATABASE_URL",
            scheme="postgres",
            port=5432,
        ),
        Dependency(
            source="web",
            target="api",
            kind="declared",
            via="depends_on",
            condition="service_started",
        ),
    )


def test_discovered_project_contains_no_fixture_secrets(
    basic_compose_dir: Path, basic_fixture_secrets: tuple[str, ...]
) -> None:
    raw = fixture_output(basic_compose_dir)
    # Guard against a fixture that silently lost its secrets.
    for secret in basic_fixture_secrets:
        assert secret in raw

    project = discover(basic_compose_dir, runner=FakeRunner(RunResult(0, raw, "")))

    dumped = project.model_dump_json()
    for secret in basic_fixture_secrets:
        assert secret not in dumped


def test_runner_receives_compose_command(basic_compose_dir: Path) -> None:
    runner = FakeRunner(RunResult(0, fixture_output(basic_compose_dir), ""))

    discover(basic_compose_dir, ["compose.yaml", Path("override.yaml")], runner=runner, timeout=5)

    compose = ["docker", "compose", "-f", "compose.yaml", "-f", "override.yaml", "config"]
    assert runner.calls == [
        ([*compose, "--format", "json"], basic_compose_dir, 5),
        ([*compose, "--profiles"], basic_compose_dir, 5),
    ]


# --- Parsing edge cases -------------------------------------------------------


def minimal_config(**service: Any) -> dict[str, Any]:
    return {"name": "demo", "services": {"app": service}}


def test_minimal_service_defaults() -> None:
    project = parse_compose_config(minimal_config(image="busybox"))

    (app,) = project.services
    assert app.image == "busybox"
    assert app.ports == ()
    assert app.networks == ()
    assert app.depends_on == ()
    assert app.environment == {}
    assert app.healthcheck is None
    assert project.networks == ()


def test_build_and_unset_environment() -> None:
    project = parse_compose_config(
        minimal_config(build={"context": "."}, environment={"OPTIONAL": None})
    )

    (app,) = project.services
    assert app.has_build
    assert app.environment == {"OPTIONAL": None}


def test_network_details_are_parsed() -> None:
    project = parse_compose_config(
        {
            "name": "demo",
            "services": {
                "api": {
                    "expose": ["8000", 9000],
                    "container_name": "demo-api",
                    "networks": {"backend": {"aliases": ["api-internal"]}, "default": None},
                    "links": ["db:database"],
                },
                "db": {},
                "worker": {"network_mode": "service:api"},
            },
        }
    )

    api, db, worker = project.services
    assert api.expose == ("8000", "9000")
    assert api.container_name == "demo-api"
    assert api.networks == ("backend", "default")
    assert api.network_aliases == {"backend": ("api-internal",)}
    assert api.links == ("db:database",)
    assert db.network_aliases == {}
    assert worker.network_mode == "service:api"
    assert [(d.source, d.target, d.via) for d in project.dependencies] == [
        ("api", "db", "links"),
        ("worker", "api", "network_mode"),
    ]


@pytest.mark.parametrize(
    ("service", "where"),
    [
        ({"expose": "8000"}, "services.app.expose"),
        ({"links": "db"}, "services.app.links"),
        ({"networks": {"n": {"aliases": "x"}}}, "services.app.networks.n.aliases"),
        ({"networks": {"n": "x"}}, "services.app.networks.n"),
    ],
)
def test_network_detail_shapes_are_checked(service: dict[str, Any], where: str) -> None:
    with pytest.raises(ComposeOutputError, match=rf"unexpected shape at {re.escape(where)}\.$"):
        parse_compose_config(minimal_config(**service))


@pytest.mark.parametrize(
    "healthcheck",
    [
        {"disable": True},
        {"test": ["NONE"]},
        {},
    ],
)
def test_disabled_healthcheck_counts_as_none(healthcheck: dict[str, Any]) -> None:
    project = parse_compose_config(minimal_config(healthcheck=healthcheck))

    assert project.services[0].healthcheck is None


def test_healthcheck_command_is_never_stored() -> None:
    project = parse_compose_config(
        minimal_config(healthcheck={"test": ["CMD", "mysqladmin", "ping", f"-p{SENTINEL}"]})
    )

    assert project.services[0].healthcheck == Healthcheck()
    assert SENTINEL not in project.model_dump_json()


def test_port_defaults_and_numeric_published() -> None:
    project = parse_compose_config(minimal_config(ports=[{"target": 53, "published": 5353}]))

    assert project.services[0].ports == (PortMapping(target=53, published="5353"),)


def test_external_network() -> None:
    project = parse_compose_config(
        {"name": "demo", "services": {}, "networks": {"shared": {"external": True}, "x": None}}
    )

    assert project.networks == (Network(name="shared", external=True), Network(name="x"))


@pytest.mark.parametrize(
    ("data", "where"),
    [
        ([], "the top level"),
        ({"name": "demo"}, "services"),
        ({"name": "demo", "services": {"app": "busybox"}}, "services.app"),
        (minimal_config(ports="8080:80"), "services.app.ports"),
        (minimal_config(ports=["8080:80"]), "services.app.ports[0]"),
        (minimal_config(environment=["A=1"]), "services.app.environment"),
    ],
)
def test_unexpected_shapes_are_reported_by_location(data: object, where: str) -> None:
    with pytest.raises(ComposeOutputError, match=rf"unexpected shape at {re.escape(where)}\.$"):
        parse_compose_config(data)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"services": {}}, "missing 'name' at the top level"),
        (minimal_config(ports=[{"published": "80"}]), "missing 'target' at services.app.ports[0]"),
    ],
)
def test_missing_required_values(data: object, message: str) -> None:
    with pytest.raises(ComposeOutputError, match=re.escape(message)):
        parse_compose_config(data)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            minimal_config(ports=[{"target": 80}, {"target": SENTINEL}]),
            "unexpected values at services.app.ports[1]: target (int_parsing).",
        ),
        (
            minimal_config(environment={"COUNT": [SENTINEL]}),
            "unexpected values at services.app: environment.COUNT (string_type).",
        ),
        (
            minimal_config(healthcheck={"interval": "5s", "retries": SENTINEL}),
            "unexpected values at services.app.healthcheck: retries (int_parsing).",
        ),
        (
            minimal_config(depends_on={"db": {"required": SENTINEL}}),
            "unexpected values at services.app.depends_on.db: required (bool_parsing).",
        ),
        (
            {"name": "demo", "services": {}, "networks": {"n": {"driver": [SENTINEL]}}},
            "unexpected values at networks.n: driver (string_type).",
        ),
        (
            {"name": [SENTINEL], "services": {}},
            "unexpected values at the top level: name (string_type).",
        ),
    ],
)
def test_invalid_values_are_located_and_never_echo_input(data: object, expected: str) -> None:
    with pytest.raises(ComposeOutputError) as caught:
        parse_compose_config(data)

    assert str(caught.value) == f"Compose output has {expected}"
    assert_error_is_clean(caught.value, [SENTINEL])


def test_many_invalid_values_are_summarized() -> None:
    data = minimal_config(image=[1], restart=[2], environment={"A": [3], "B": [4]})

    with pytest.raises(ComposeOutputError, match=r"and 1 more\.$"):
        parse_compose_config(data)


# --- Failure modes --------------------------------------------------------------


def test_missing_project_directory(tmp_path: Path) -> None:
    runner = FakeRunner(RunResult(0, "{}", ""))

    with pytest.raises(DiscoveryError, match="Project directory not found"):
        discover(tmp_path / "missing", runner=runner)
    assert runner.calls == []


def test_docker_not_installed(tmp_path: Path) -> None:
    runner = FakeRunner(error=FileNotFoundError("docker"))

    with pytest.raises(DockerNotFoundError, match="Docker CLI not found") as caught:
        discover(tmp_path, runner=runner)
    assert_error_is_clean(caught.value, [])


def test_timeout(tmp_path: Path) -> None:
    error = subprocess.TimeoutExpired(["docker"], 2.5, output=f"PASSWORD={SENTINEL}")
    runner = FakeRunner(error=error)

    with pytest.raises(ComposeTimeoutError, match=r"within 2\.5 seconds") as caught:
        discover(tmp_path, runner=runner, timeout=2.5)
    assert_error_is_clean(caught.value, [SENTINEL])


def test_invalid_json_reports_only_byte_count(tmp_path: Path) -> None:
    stdout = f'{{"services": {{"DB_PASSWORD": "{SENTINEL}", "é": '
    runner = FakeRunner(RunResult(0, stdout, ""))

    with pytest.raises(ComposeOutputError) as caught:
        discover(tmp_path, runner=runner)

    size = len(stdout.encode("utf-8"))
    assert str(caught.value) == f"Compose returned invalid JSON ({size} bytes)."
    assert_error_is_clean(caught.value, [SENTINEL])


def test_config_error_redacts_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    environment_secret = "SD_FAKE_SENTINEL_ENVIRONMENT_0202"
    monkeypatch.setenv("STACKDOCTOR_TEST_PASSWORD", environment_secret)
    stderr = (
        f"error: DB_PASSWORD={SENTINEL}\n"
        f"invalid url postgres://app:{SENTINEL}@db:5432\n"
        f"value '{environment_secret}' is not valid\n"
    )
    runner = FakeRunner(RunResult(15, "", stderr))

    with pytest.raises(ComposeConfigError) as caught:
        discover(tmp_path, runner=runner)

    message = str(caught.value)
    assert caught.value.returncode == 15
    assert message.startswith("docker compose config failed with exit code 15: error:")
    assert f"postgres://app:{REDACTED}@db:5432" in message
    assert SENTINEL not in message
    assert environment_secret not in message


def test_config_error_without_stderr(tmp_path: Path) -> None:
    runner = FakeRunner(RunResult(1, "", "  \n"))

    with pytest.raises(ComposeConfigError) as caught:
        discover(tmp_path, runner=runner)

    assert str(caught.value) == "docker compose config failed with exit code 1."


def test_config_error_truncates_long_stderr(tmp_path: Path) -> None:
    runner = FakeRunner(RunResult(1, "", "x" * (MAX_STDERR_CHARS + 500)))

    with pytest.raises(ComposeConfigError) as caught:
        discover(tmp_path, runner=runner)

    message = str(caught.value)
    # The end is kept: Compose prints the error last.
    assert ": [truncated] x" in message
    assert message.endswith("x")
    assert message.count("x") == MAX_STDERR_CHARS + 1  # +1 for "exit"


def test_config_error_redacts_before_truncating(tmp_path: Path) -> None:
    # The secret straddles the truncation point; redacting first removes it whole.
    prefix = "y" * (MAX_STDERR_CHARS - 20)
    runner = FakeRunner(RunResult(1, "", f"{prefix} PASSWORD={SENTINEL}"))

    with pytest.raises(ComposeConfigError) as caught:
        discover(tmp_path, runner=runner)

    assert SENTINEL[:10] not in str(caught.value)


# --- The real subprocess runner ---------------------------------------------------


def test_subprocess_runner_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["args"] = args
        captured.update(kwargs)
        return subprocess.CompletedProcess(args, 3, stdout="out", stderr="err")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = subprocess_runner(("docker", "compose", "version"), cwd=tmp_path, timeout=7)

    assert result == RunResult(3, "out", "err")
    assert captured == {
        "args": ["docker", "compose", "version"],
        "cwd": tmp_path,
        "capture_output": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 7,
        "check": False,
    }
    # No shell: arguments are never interpreted by a shell.
    assert "shell" not in captured


def test_fixture_is_valid_json(basic_compose_dir: Path) -> None:
    # Keeps the captured fixture loadable even if someone edits it by hand.
    assert isinstance(json.loads(fixture_output(basic_compose_dir)), dict)


# --- Hosts known outside the project ------------------------------------------


@pytest.mark.parametrize(
    "extra_hosts",
    [
        # The shapes different Compose versions print.
        ["nas=192.168.1.20", "six=::1"],
        ["nas:192.168.1.20", "six:::1"],
        {"nas": "192.168.1.20", "six": "::1"},
        {"nas": ["192.168.1.20"], "six": ["::1"]},
        ["Six=::1", "NAS=192.168.1.20"],
    ],
)
def test_extra_hosts_keep_only_names(extra_hosts: Any) -> None:
    project = parse_compose_config(minimal_config(extra_hosts=extra_hosts))

    assert project.services[0].extra_hosts == ("nas", "six")
    assert "192.168.1.20" not in project.model_dump_json()


def test_external_links_keep_the_name_used_inside() -> None:
    project = parse_compose_config(minimal_config(external_links=["other_redis_1:redis", "legacy"]))

    assert project.services[0].external_links == ("legacy", "redis")


@pytest.mark.parametrize("value", [7, [7], "nas=1.2.3.4"])
def test_malformed_extra_hosts_are_reported_by_location(value: Any) -> None:
    with pytest.raises(ComposeOutputError, match=r"services\.app\.extra_hosts"):
        parse_compose_config(minimal_config(extra_hosts=value))


def test_profile_facts_default_to_not_needed() -> None:
    project = parse_compose_config(minimal_config())

    assert (project.inactive_services, project.profile_lookup) == ((), "not_needed")


# --- Services behind inactive profiles -------------------------------------------

FAULTS = Path(__file__).parent / "fixtures" / "compose" / "faults"
Answer = RunResult | Exception


class ProfileRunner:
    """Answers the three Compose commands separately, and records the calls."""

    def __init__(self, default: Answer, profiles: Answer, expanded: Answer) -> None:
        self.default, self.profiles, self.expanded = default, profiles, expanded
        self.calls: list[tuple[list[str], Path, float]] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append((list(args), cwd, timeout))
        if "--profiles" in args:
            answer = self.profiles
        elif "--profile" in args:
            answer = self.expanded
        else:
            answer = self.default
        if isinstance(answer, Exception):
            raise answer
        return answer


def ok(output: object) -> RunResult:
    return RunResult(0, output if isinstance(output, str) else json.dumps(output), "")


def shop(**services: Any) -> dict[str, Any]:
    api = {"environment": {"REDIS_URL": "redis://Cache:6379"}}
    return {"name": "shop", "services": {"api": api, **services}}


HIDDEN = {
    "profiles": ["dev", "full"],
    "container_name": "c1",
    "networks": {"default": {"aliases": ["c2"]}},
}
TIMEOUT = subprocess.TimeoutExpired(["docker"], 30, output=SENTINEL.encode())


def lookup(tmp_path: Path, profiles: Answer, expanded: Answer) -> tuple[Any, int]:
    runner = ProfileRunner(ok(shop()), profiles, expanded)
    return discover(tmp_path, runner=runner), len(runner.calls)


def test_only_profile_names_are_read_without_unknown_hosts(basic_compose_dir: Path) -> None:
    runner = FakeRunner(ok(fixture_output(basic_compose_dir)))

    project = discover(basic_compose_dir, runner=runner)

    assert (project.profile_lookup, len(runner.calls)) == ("not_needed", 2)
    assert runner.calls[1][0][-1] == "--profiles"


def test_no_profiles_means_no_second_read(tmp_path: Path) -> None:
    project, calls = lookup(tmp_path, ok("\n"), TIMEOUT)

    assert (project.profile_lookup, project.inactive_services, calls) == ("no_profiles", (), 2)


def test_inactive_services_are_read(tmp_path: Path) -> None:
    project, calls = lookup(tmp_path, ok("dev\nfull\n"), ok(shop(cache=HIDDEN)))

    assert (project.profile_lookup, calls) == ("read", 3)
    assert project.inactive_services == (
        InactiveService(name="cache", names=("c1", "c2"), profiles=("dev", "full")),
    )
    assert [service.name for service in project.services] == ["api"]


def test_active_services_are_not_listed_as_inactive(tmp_path: Path) -> None:
    config = shop(tools={"profiles": ["debug"]})
    runner = ProfileRunner(ok(config), ok("debug\n"), ok(config))

    project = discover(tmp_path, runner=runner)

    assert (project.profile_lookup, project.inactive_services) == ("read", ())


@pytest.mark.parametrize(
    "answer",
    [
        RunResult(1, "", f"unknown flag: --profiles {SENTINEL}"),
        TIMEOUT,
        FileNotFoundError("docker"),
        ok(shop()),  # not a list of names
        ok("full\nnot a name\n"),
    ],
)
def test_listing_failure_is_unlisted(tmp_path: Path, answer: Answer) -> None:
    project, calls = lookup(tmp_path, answer, ok(shop(cache=HIDDEN)))

    assert (project.profile_lookup, project.inactive_services, calls) == ("unlisted", (), 2)
    assert SENTINEL not in project.model_dump_json()


@pytest.mark.parametrize(
    "answer",
    [
        RunResult(1, "", f"unknown flag: --profile {SENTINEL}"),
        TIMEOUT,
        ok("{not json"),
        ok([]),
        ok({"services": []}),
        ok(shop(cache=7)),
        ok(shop(cache={"profiles": "full"})),
        ok(shop(cache={"profiles": [7]})),
        ok(shop(cache={**HIDDEN, "container_name": 7})),
        ok(shop(cache={**HIDDEN, "networks": 7})),
        ok(shop(cache={**HIDDEN, "networks": {"default": {"aliases": 7}}})),
        ok(shop(cache=HIDDEN, other={})),  # inactive, but by no profile
    ],
)
def test_reading_failure_is_unreadable(tmp_path: Path, answer: Answer) -> None:
    project, calls = lookup(tmp_path, ok("full\n"), answer)

    assert (project.profile_lookup, project.inactive_services, calls) == ("unreadable", (), 3)
    assert SENTINEL not in project.model_dump_json()


def test_an_ignored_profile_option_is_unreadable(tmp_path: Path) -> None:
    project, calls = lookup(tmp_path, ok("full\n"), ok(shop()))

    assert (project.profile_lookup, calls) == ("unreadable", 3)


def test_profile_commands_use_the_same_files_and_timeout(tmp_path: Path) -> None:
    runner = ProfileRunner(ok(shop()), ok("dev\nfull\n"), ok(shop(cache=HIDDEN)))

    discover(tmp_path, ["a.yaml"], runner=runner, timeout=7)

    compose = ["docker", "compose", "-f", "a.yaml"]
    assert runner.calls == [
        ([*compose, "config", "--format", "json"], tmp_path, 7),
        ([*compose, "config", "--profiles"], tmp_path, 7),
        ([*compose, "--profile", "*", "config", "--format", "json"], tmp_path, 7),
    ]


def test_expanded_output_keeps_no_secrets(tmp_path: Path) -> None:
    cache = {
        **HIDDEN,
        "image": f"registry/{SENTINEL}",
        "environment": {"REDIS_PASSWORD": SENTINEL, "PLAIN": SENTINEL},
        "labels": {"note": SENTINEL},
    }
    expanded = RunResult(0, json.dumps(shop(cache=cache)), f"warning: {SENTINEL}")

    project, _ = lookup(tmp_path, ok("dev\nfull\n"), expanded)

    assert project.profile_lookup == "read"
    assert SENTINEL not in project.model_dump_json()


@pytest.mark.parametrize("option", ["rejected", "ignored"])
def test_a_typo_still_fails_without_all_profiles_support(option: str) -> None:
    # The unknown-host example has no profiles, so the option is never needed.
    example = ok(fixture_output(FAULTS / "unknown-host"))
    runner = ProfileRunner(
        default=example,
        profiles=ok(""),
        expanded=RunResult(1, "", "unknown profile") if option == "rejected" else example,
    )

    report = validate_project(discover(FAULTS / "unknown-host", runner=runner))

    assert [(f.rule_id, f.severity.value) for f in report.findings] == [("SD101", "error")]
    assert not any("--profile" in args for args, _, _ in runner.calls)


def test_a_typo_still_fails_when_profiles_are_readable(tmp_path: Path) -> None:
    services = {
        "api": {"environment": {"DATABASE_URL": "postgres://app:x@postgress:5432/app"}},
        "postgres": {},
    }
    runner = ProfileRunner(
        ok(shop(**services)), ok("debug\n"), ok(shop(**services, tools={"profiles": ["debug"]}))
    )

    project = discover(tmp_path, runner=runner)

    assert project.profile_lookup == "read"
    assert [f.rule_id for f in validate_project(project).findings] == ["SD101"]


# --- Values that Compose quotes in errors ---------------------------------------------


@pytest.mark.parametrize(
    ("stderr", "kept"),
    [
        ('failed to read /p/.env: line 4: unterminated quoted value "{} b\nC=2', "line 4"),
        ("failed to read /p/.env: line 4: unterminated quoted value '{}", "line 4"),
        (
            'failed to read /p/.env: line 1: unexpected character "%" in variable name "A B%{}=1"',
            'unexpected character "%"',
        ),
        ('failed to read /p/.env: Invalid template: "{}${{ss"', "/p/.env"),
        (
            "invalid interpolation format for services.a.environment.DB_PASSWORD.\n"
            "You may need to escape any $ with another $.\n{}pa${{ss",
            "services.a.environment.DB_PASSWORD.\nYou may need to escape any $ with another $.",
        ),
        ("yaml: line 3: cannot unmarshal !!str `{}...` into map", "into map"),
    ],
)
def test_values_that_compose_quotes_are_hidden(stderr: str, kept: str) -> None:
    text = safe_stderr(stderr.format("SDFAKEquoted"))

    assert "SDFAKEquoted" not in text
    assert "C=2" not in text
    assert kept in text


def test_a_missing_required_variable_is_still_explained() -> None:
    message = (
        "error while interpolating services.a.environment.A: "
        "required variable NEEDED is missing a value: set NEEDED first"
    )

    assert safe_stderr(message) == message


# --- Secrets of the caller that the project interpolates -------------------------------

CALLER_SECRET = "SDFAKEcaller0123456789"


def caller_config() -> dict[str, Any]:
    config = minimal_config(
        image=f"registry/{CALLER_SECRET}",
        container_name=CALLER_SECRET,
        environment={
            "FOO": f"redis://{CALLER_SECRET}:6379",
            f"X_{CALLER_SECRET}": "1",
            "DB_PASSWORD": CALLER_SECRET,
            "DB_HOST": "postgres",
        },
    )
    config["services"]["postgres"] = {"image": "postgres:17"}
    return config


def test_secrets_of_the_caller_are_hidden_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MY_API_TOKEN", CALLER_SECRET)
    monkeypatch.setenv("POSTGRES_PASSWORD", "postgres")
    runner = FakeRunner(RunResult(0, json.dumps(caller_config()), ""))

    project = discover(tmp_path, runner=runner)
    report = validate_project(project)

    assert CALLER_SECRET not in project.model_dump_json()
    assert CALLER_SECRET not in report.model_dump_json()
    # A common word is not hidden: it is a host here.
    environment = next(s for s in project.services if s.name != "postgres").environment
    assert environment["DB_HOST"] == "postgres"
    assert environment["DB_PASSWORD"] == REDACTED


def test_a_secret_of_the_caller_may_look_like_a_label() -> None:
    config = minimal_config(environment={"DB_PASSWORD": CALLER_SECRET, "NOTE": "a secret-1 b"})

    service = parse_compose_config(config, known_secrets=["secret-1"]).services[0]

    assert service.secret_labels == {"DB_PASSWORD": "secret-1"}
    assert service.environment["NOTE"] == f"a {REDACTED} b"


def test_labels_still_compare_a_secret_of_the_caller() -> None:
    config = minimal_config(environment={"DB_PASSWORD": CALLER_SECRET})
    config["services"]["db"] = {"environment": {"POSTGRES_PASSWORD": CALLER_SECRET}}

    project = parse_compose_config(config, known_secrets=[CALLER_SECRET])

    labels = [label for s in project.services for label in s.secret_labels.values()]
    assert labels == ["secret-1", "secret-1"]
