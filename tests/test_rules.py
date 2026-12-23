"""Tests for the validation rules, mostly SD101-SD105 (others have their own files)."""

import json
from pathlib import Path
from typing import Any

import pytest

from stackdoctor import rules
from stackdoctor.discovery import parse_compose_config
from stackdoctor.models import ComposeProject, Finding, Severity
from stackdoctor.validation import validate_project

FIXTURES_ROOT = Path(__file__).parent / "fixtures" / "compose"
CHECKS_ROOT = Path(__file__).parent / "fixtures" / "checks"
FIXTURE_DIRS = sorted(
    path.parent for root in (FIXTURES_ROOT, CHECKS_ROOT) for path in root.rglob("expected.json")
)


def summarize(findings: tuple[Finding, ...] | list[Finding]) -> list[dict[str, Any]]:
    return [
        {
            "rule_id": f.rule_id,
            "severity": f.severity.value,
            "service": f.service,
            "evidence": [list(ref.path) for ref in f.evidence],
        }
        for f in findings
    ]


def project(services: dict[str, Any], networks: dict[str, Any] | None = None) -> ComposeProject:
    return parse_compose_config({"name": "demo", "services": services, "networks": networks})


def run(rule: rules.Rule, compose: ComposeProject) -> list[Finding]:
    return list(rule(compose))


# --- Fixtures: every scenario yields exactly its expected findings ----------------------


def test_every_fault_scenario_has_a_fixture() -> None:
    names = {path.name for path in FIXTURE_DIRS}
    assert {
        "basic",
        "unknown-host",
        "no-shared-network",
        "host-port-internal",
        "localhost-reference",
        "healthy-without-healthcheck",
        "credential-mismatch",
        "postgres-no-password",
        "database-mismatch",
        "host-port-twice",
        "quotes-in-value",
        "variable-without-shell",
        "shared-network",
    } <= names


@pytest.mark.parametrize("compose_dir", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_findings_match_expected(compose_dir: Path) -> None:
    config = json.loads((compose_dir / "config.json").read_text(encoding="utf-8"))
    expected = json.loads((compose_dir / "expected.json").read_text(encoding="utf-8"))

    report = validate_project(parse_compose_config(config))

    assert summarize(report.findings) == expected["findings"]
    fields = {"rule_id", "reason", "service", "variable", "host", "port"}
    unchecked = [item.model_dump(mode="json", include=fields) for item in report.unchecked]
    assert unchecked == expected.get("unchecked", [])


def test_all_rules_are_registered_once() -> None:
    names = [rule.__name__ for rule in rules.ALL_RULES]

    assert len(names) == len(set(names)) == 12


# --- SD101 unknown host ---------------------------------------------------------------------


def test_sd101_suggests_extra_hosts_without_a_close_match() -> None:
    compose = project({"api": {"environment": {"MEDIA_URL": "http://nas:8080"}}})

    (finding,) = run(rules.unknown_host, compose)

    assert finding.severity is Severity.ERROR
    assert finding.message.startswith('MEDIA_URL points at "nas"')
    assert finding.hint == (
        'If "nas" is a device outside this project, add it to extra_hosts on api, '
        'for example "nas:192.168.1.20".'
    )


@pytest.mark.parametrize(
    "extra_hosts", [["nas=192.168.1.20"], ["nas:192.168.1.20"], {"nas": "192.168.1.20"}]
)
def test_following_the_extra_hosts_hint_clears_the_error(extra_hosts: Any) -> None:
    api = {"environment": {"MEDIA_URL": "http://nas:8080"}, "extra_hosts": extra_hosts}

    report = validate_project(project({"api": api}))

    assert (report.findings, report.unchecked) == ((), ())


def test_the_extra_hosts_hint_names_the_service_that_owns_the_network() -> None:
    # Docker refuses extra_hosts on a service that uses another one's network.
    environment = {"MEDIA_URL": "http://nas:8080"}
    services: dict[str, Any] = {
        "app": {"environment": environment, "network_mode": "service:vpn"},
        "vpn": {},
    }

    (finding,) = run(rules.unknown_host, project(services))

    assert finding.service == "app"
    assert finding.hint == (
        'If "nas" is a device outside this project, add it to extra_hosts on vpn, '
        'for example "nas:192.168.1.20".'
    )
    services["vpn"]["extra_hosts"] = ["nas=192.168.1.20"]
    assert run(rules.unknown_host, project(services)) == []


def test_no_extra_hosts_hint_without_a_network() -> None:
    api = {"environment": {"MEDIA_URL": "http://nas:8080"}, "network_mode": "none"}

    (finding,) = run(rules.unknown_host, project({"api": api}))

    assert finding.hint is None


def test_sd101_ignores_known_external_and_ip_hosts() -> None:
    services = {
        "api": {
            "environment": {
                "A_URL": "http://db-alias:80",
                "B_URL": "https://api.example.com",
                "C_URL": "http://10.0.0.1",
                "D_URL": "http://localhost",
                "E_HOST": "pg",
            }
        },
        "db": {
            "networks": {"default": {"aliases": ["db-alias"]}},
            "container_name": "pg",
        },
    }

    assert run(rules.unknown_host, project(services)) == []


# --- SD102 no shared network ------------------------------------------------------------------


def test_sd102_groups_variables_per_pair() -> None:
    services = {
        "api": {
            "environment": {"DB_HOST": "db", "DATABASE_URL": "postgres://db:5432/x"},
            "networks": {"a": None},
        },
        "db": {"networks": {"b": None}},
    }

    (finding,) = run(rules.no_shared_network, project(services))

    assert "(DATABASE_URL, DB_HOST)" in finding.message
    assert len(finding.evidence) == 4


@pytest.mark.parametrize(
    ("api", "db", "reason"),
    [
        ({"network_mode": "host"}, {}, "api uses network_mode: host"),
        ({}, {"network_mode": "host"}, "db uses network_mode: host"),
        ({}, {"network_mode": "none"}, "db uses network_mode: none"),
        ({"network_mode": "none"}, {}, "api uses network_mode: none"),
    ],
)
def test_sd102_network_modes(api: dict[str, Any], db: dict[str, Any], reason: str) -> None:
    services = {"api": {**api, "environment": {"DB_HOST": "db"}}, "db": db}

    (finding,) = run(rules.no_shared_network, project(services))

    assert reason in finding.message
    assert finding.evidence[-1].path[-1] == ("network_mode" if db else "networks")


def test_sd102_follows_shared_network_namespaces() -> None:
    # worker shares sidecar's namespace, which shares api's; api is on "backend" with db.
    services = {
        "api": {"networks": {"backend": None}},
        "sidecar": {"network_mode": "service:api"},
        "worker": {"network_mode": "service:sidecar", "environment": {"DB_HOST": "db"}},
        "db": {"networks": {"backend": None}},
    }

    assert run(rules.no_shared_network, project(services)) == []


@pytest.mark.parametrize("mode", ["container:abc123", "service:missing", "bridge"])
def test_sd102_skips_unmodeled_network_modes(mode: str) -> None:
    services = {"api": {"network_mode": mode, "environment": {"DB_HOST": "db"}}, "db": {}}

    assert run(rules.no_shared_network, project(services)) == []


def test_sd102_skips_network_mode_loops() -> None:
    services = {
        "a": {"network_mode": "service:b", "environment": {"DB_HOST": "db"}},
        "b": {"network_mode": "service:a"},
        "db": {},
    }

    assert run(rules.no_shared_network, project(services)) == []


def test_sd102_default_network_is_shared() -> None:
    services = {
        "api": {"networks": {"default": None}, "environment": {"DB_HOST": "db"}},
        "db": {"networks": {"default": None}},
    }

    assert run(rules.no_shared_network, project(services)) == []


# --- SD103 host port used internally ------------------------------------------------------------


@pytest.mark.parametrize(
    "db",
    [
        {"ports": [{"target": 6000, "published": "6000"}]},
        {"expose": ["6000"]},
        {"expose": ["5990-6010/tcp"]},
        {"image": "postgres:17", "environment": {"PGPORT": "6000"}},
    ],
)
def test_sd103_accepts_known_container_ports(db: dict[str, Any]) -> None:
    services = {"api": {"environment": {"DB_ADDR": "db:6000"}}, "db": db}

    assert run(rules.host_port_used_internally, project(services)) == []


def test_sd103_postgres_on_an_undeclared_port_is_a_warning() -> None:
    services = {
        "api": {"environment": {"DATABASE_URL": "postgres://db:6543/x"}},
        "db": {"image": "registry.example.com/library/postgres:17-alpine"},
    }

    (finding,) = run(rules.host_port_used_internally, project(services))

    assert (finding.rule_id, finding.severity.value) == ("SD103", "warning")
    assert finding.hint == "Use db:5432, or declare the port it uses."
    assert finding.evidence[1].path == ("services", "db", "image")


@pytest.mark.parametrize(
    "db",
    [
        {"image": "example/app"},  # nothing known about what it listens on
        {"image": "postgresql-exporter:1"},  # not a postgres image
        {"expose": ["not-a-port"]},
        {},
    ],
)
def test_sd103_says_nothing_without_port_knowledge(db: dict[str, Any]) -> None:
    services = {"api": {"environment": {"DB_ADDR": "db:7000"}}, "db": db}

    assert run(rules.host_port_used_internally, project(services)) == []


def test_sd103_ignores_references_without_a_port() -> None:
    services = {
        "api": {"environment": {"DB_HOST": "db"}},
        "db": {"image": "postgres:17", "ports": [{"target": 5432, "published": "5433"}]},
    }

    assert run(rules.host_port_used_internally, project(services)) == []


# --- SD104 localhost reference ---------------------------------------------------------------


@pytest.mark.parametrize("mode", ["host", "service:db", "container:abc"])
def test_sd104_allows_shared_namespaces(mode: str) -> None:
    services = {"api": {"network_mode": mode, "environment": {"DB_HOST": "localhost"}}, "db": {}}

    assert run(rules.localhost_reference, project(services)) == []


@pytest.mark.parametrize(
    ("value", "others", "hint"),
    [
        ("localhost", {"db": {}}, "Use the target service's name instead of localhost."),
        (
            "127.0.0.1:8000",
            {"a": {"expose": ["8000"]}, "b": {"expose": ["8000"]}},
            "Use the target service's name instead of localhost.",
        ),
        ("127.0.0.1:8000", {"a": {"expose": ["8000"]}}, "If you meant a, use a:8000."),
    ],
)
def test_sd104_hints(value: str, others: dict[str, Any], hint: str) -> None:
    # The user makes it clear that the address is a connection.
    environment = {"UPSTREAM_ADDR": value, "UPSTREAM_USER": "app"}
    services = {"api": {"environment": environment, "expose": ["8000"]}, **others}

    (finding,) = run(rules.localhost_reference, project(services))

    assert finding.hint == hint


# --- Hints -----------------------------------------------------------------------------------


def only_hint(services: dict[str, Any]) -> str | None:
    (finding,) = validate_project(project(services)).findings
    return finding.hint


NAS = (
    'If "{0}" is a device outside this project, add it to extra_hosts on api, for example '
    '"{0}:192.168.1.20".'
)


@pytest.mark.parametrize(
    ("url", "others", "hint"),
    [
        # Which service was meant: by its port, its image or the type of the URL.
        (
            "http://db:3306",
            {"database": {"expose": ["3306"]}},
            "If you meant database, use database:3306.",
        ),
        (
            "tcp://postgres:5432",
            {"db": {"image": "a/postgres:17"}},
            "If you meant db, use db:5432.",
        ),
        ("redis://kv:6379", {"cache": {"image": "redis:8"}}, "If you meant cache, use cache:6379."),
        ("http://db:80", {"b": {}, "a": {}}, "The other services here are a and b."),
        (
            "http://db:80",
            {name: {} for name in "abcdefgh"},
            "The other services here are a, b, c, d, e and 3 more.",
        ),
    ],
)
def test_an_unknown_host_names_the_services_first(
    url: str, others: dict[str, Any], hint: str
) -> None:
    host = url.split("/")[2].split(":")[0]

    result = only_hint({"api": {"environment": {"A_URL": url}}, **others})

    assert result == f"{hint} {NAS.format(host)}"


@pytest.mark.parametrize(
    ("host", "service", "close"),
    [
        ("postgress", "POSTGRES", True),
        ("bd", "db", True),
        ("mail", "main", False),
        ("supabase-mail", "supabase-meta", False),
        ("supabase-dbb", "supabase-db", True),
        ("nas", "nats", True),
    ],
)
def test_only_similar_names_are_suggested(host: str, service: str, close: bool) -> None:
    api = {"environment": {"A_URL": f"http://{host}:8080"}}

    hint = only_hint({"api": api, service: {}}) or ""

    assert hint.startswith(f'Did you mean "{service}"?') is close
    # A short name is easily similar by accident.
    assert ("extra_hosts" in hint) is (not close or len(host) < 5)


@pytest.mark.parametrize(
    ("api", "cache", "hint"),
    [
        (
            {"network_mode": "host"},
            {"ports": [{"target": 1, "published": "2"}, {"target": 6379, "published": "6380"}]},
            "Use 127.0.0.1:6380, where cache is published on the host.",
        ),
        (
            {"network_mode": "host"},
            {"ports": [{"target": 6379, "published": "6380", "host_ip": "10.0.0.5"}]},
            "Use 10.0.0.5:6380, where cache is published on the host.",
        ),
        (
            {"network_mode": "host"},
            {},
            "Publish port 6379 of cache on the host, and use 127.0.0.1 with the published port.",
        ),
        ({"network_mode": "host"}, {"network_mode": "host"}, "Use 127.0.0.1:6379."),
        (
            {},
            {"network_mode": "host"},
            'Use host.docker.internal instead of "cache", and add '
            '"host.docker.internal:host-gateway" to extra_hosts on api.',
        ),
        (
            {"network_mode": "none"},
            {},
            "Remove network_mode: none from api.",
        ),
        (
            {},
            {"network_mode": "none"},
            "Remove network_mode: none from cache.",
        ),
        (
            {"network_mode": "service:vpn"},
            {"networks": {"back": None}},
            "Attach vpn and cache to a shared network.",
        ),
    ],
)
def test_sd102_hints_fit_the_network_mode(
    api: dict[str, Any], cache: dict[str, Any], hint: str
) -> None:
    default = {"networks": {"default": None}}
    services = {
        "api": {"environment": {"A_URL": "redis://cache:6379"}, **(api or default)},
        "cache": cache if "network_mode" in cache or "networks" in cache else {**cache, **default},
        "vpn": default,
    }

    (finding,) = run(rules.no_shared_network, project(services))

    assert finding.hint == hint


def test_localhost_names_the_service_of_that_type() -> None:
    api = {"environment": {"REDIS_URL": "redis://localhost:6379"}}

    hint = only_hint({"api": api, "kv": {"image": "redis:8-alpine"}, "web": {}})

    assert hint == "If you meant kv, use kv:6379."


# --- SD105 healthy without healthcheck ------------------------------------------------------


@pytest.mark.parametrize(
    ("condition", "healthcheck"),
    [
        ("service_healthy", {"test": ["CMD", "true"], "interval": "5s"}),
        ("service_started", None),
        ("service_completed_successfully", None),
    ],
)
def test_sd105_only_fires_for_healthy_without_healthcheck(
    condition: str, healthcheck: dict[str, Any] | None
) -> None:
    db: dict[str, Any] = {"healthcheck": healthcheck} if healthcheck else {}
    services = {"api": {"depends_on": {"db": {"condition": condition}}}, "db": db}

    assert run(rules.healthy_without_healthcheck, project(services)) == []


def test_sd105_disabled_healthcheck_counts_as_none() -> None:
    services = {
        "api": {"depends_on": {"db": {"condition": "service_healthy"}}},
        "db": {"healthcheck": {"disable": True}},
    }

    (finding,) = run(rules.healthy_without_healthcheck, project(services))

    assert finding.rule_id == "SD105"


# --- Correct projects that were reported before --------------------------------------


def findings(services: dict[str, Any]) -> list[str]:
    for spec in services.values():
        if "network_mode" not in spec:
            spec.setdefault("networks", {"default": None})
    return [f.rule_id for f in validate_project(project(services)).findings]


def test_extra_hosts_come_before_a_service_with_the_same_name() -> None:
    environment = {"HA_URL": "http://ha:8123"}
    proxy = {"environment": environment, "extra_hosts": ["ha=host-gateway"]}
    services = {"proxy": proxy, "ha": {"network_mode": "host"}}

    assert findings(services) == []
    # A sidecar uses the hosts file of the service whose network it shares.
    sidecar = {"environment": environment, "network_mode": "service:proxy"}
    assert findings({**services, "sidecar": sidecar}) == []
    del proxy["extra_hosts"]
    assert findings(services) == ["SD102"]


def test_a_service_can_name_its_own_public_address() -> None:
    port = {"target": 3000, "published": "3001"}

    assert findings({"g": {"ports": [port], "environment": {"ROOT_URL": "http://g:3001"}}}) == []


def test_a_project_that_uses_a_hostname() -> None:
    environment = {"AMQP_URL": "amqp://rabbit:5672"}

    assert findings({"api": {"environment": environment}, "mq": {"hostname": "rabbit"}}) == []
