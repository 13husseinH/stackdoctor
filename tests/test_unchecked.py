"""Tests for the connections a report lists as "couldn't check"."""

from typing import Any

import pytest
from pydantic import ValidationError

from stackdoctor.discovery import parse_compose_config
from stackdoctor.evidence import EvidenceError, check_report, format_path
from stackdoctor.models import (
    REPORT_SCHEMA_VERSION,
    InactiveService,
    Severity,
    UncheckedConnection,
    ValidationReport,
)
from stackdoctor.validation import fails, format_connection, result_line, validate_project

FULL = InactiveService(name="cache", names=("c1",), profiles=("full",))
SHARED = {"shared": {"external": True}}


def validate(
    api: dict[str, str],
    others: list[str] | None = None,
    service: dict[str, Any] | None = None,
    networks: dict[str, Any] | None = None,
    **facts: Any,
) -> ValidationReport:
    services = {"api": {"environment": api, **(service or {})}, **{n: {} for n in others or []}}
    config = {"name": "demo", "services": services, "networks": networks}
    return validate_project(parse_compose_config(config, **facts))


def only(report: ValidationReport) -> UncheckedConnection:
    (item,) = report.unchecked
    assert report.findings == ()
    return item


def test_a_bare_host_typo_is_unchecked_with_a_hint() -> None:
    report = validate({"DB_HOST": "postgress"}, ["postgres"])

    item = only(report)
    assert report.unchecked_count == 1
    assert (item.rule_id, item.reason, item.host) == ("SD101", "unclear_connection", "postgress")
    assert (item.service, item.variable, item.port) == ("api", "DB_HOST", None)
    assert item.hint == 'Did you mean "postgres"?'
    assert not fails(report, Severity.WARNING)


def test_several_urls_in_one_variable() -> None:
    value = "http://localhost:3000,http://localhost:5173,http://localhost:3000"

    report = validate({"CORS_ORIGINS": value})

    assert [item.port for item in report.unchecked] == [3000, 5173]
    assert report.unchecked_count == 2


def test_items_are_sorted_with_a_missing_port_first() -> None:
    report = validate({"B_URL": "http://localhost:80,http://localhost", "A_HOST": "x"})

    assert [(i.variable, i.port) for i in report.unchecked] == [
        ("A_HOST", None),
        ("B_URL", None),
        ("B_URL", 80),
    ]


def test_result_line() -> None:
    assert result_line(validate({})) == "No problems found."
    assert result_line(validate({"A_HOST": "x"})) == (
        "No problems found in what could be checked. 1 connection couldn't be checked."
    )
    assert result_line(validate({"A_HOST": "x", "B_HOST": "y"})) == (
        "No problems found in what could be checked. 2 connections couldn't be checked."
    )
    assert result_line(validate({"A_URL": "redis://x", "B_HOST": "y"})) is None


def test_ipv6_addresses_are_shown_in_brackets() -> None:
    item = only(validate({"PUBLIC_URL": "http://[::1]:8000"}))

    assert format_connection(item) == "PUBLIC_URL -> [::1]:8000"


# --- Each reason: message, hint and evidence ---------------------------------------

REDIS = {"REDIS_URL": "redis://cache:6379"}


@pytest.mark.parametrize(
    ("options", "message", "hint", "evidence"),
    [
        (
            {"api": REDIS, "inactive_services": [FULL], "profile_lookup": "read"},
            'REDIS_URL points at "cache", a service that only runs with the profile "full", '
            "which is not active.",
            'If this service needs it, add the profile "full" to the ones you use, for example in '
            "COMPOSE_PROFILES.",
            "inactive_services.cache.profiles",
        ),
        (
            {
                "api": {"REDIS_URL": "redis://c1"},
                "inactive_services": [
                    InactiveService(name="cache", names=("c1",), profiles=("dev", "full"))
                ],
                "profile_lookup": "read",
            },
            'REDIS_URL points at "c1", which is "cache", a service that only runs with one of '
            'the profiles "dev", "full", none of which is active.',
            'If this service needs it, add the profile "dev" to the ones you use, for example in '
            "COMPOSE_PROFILES.",
            "inactive_services.cache.profiles",
        ),
        (
            {"api": REDIS, "service": {"networks": {"shared": None}}, "networks": SHARED},
            'api is on the external network "shared", so "cache" may run in another project.',
            None,
            "networks.shared.external",
        ),
        (
            {"api": REDIS, "service": {"network_mode": "host"}},
            'api uses network_mode: host, so "cache" is looked up outside this project.',
            None,
            "services.api.network_mode",
        ),
        (
            {"api": {"DB_HOST": "zzzz"}},
            "DB_HOST may not be a connection: it has no matching user or password setting.",
            None,
            None,
        ),
        (
            {"api": {"A_URL": "foo://zzzz"}},
            'A_URL may not be a connection: "foo" is not a connection type StackDoctor knows.',
            None,
            None,
        ),
        (
            {"api": {"DB_HOST": "localhost"}},
            "DB_HOST may not be a connection: it has no matching user or password setting.",
            "If this is a connection, use the target service's name instead of localhost.",
            None,
        ),
        (
            {"api": REDIS, "profile_lookup": "unreadable"},
            "This project uses profiles, but Compose could not list the services behind them, "
            'so "cache" may be one of them.',
            None,
            None,
        ),
        (
            {"api": {"PUBLIC_URL": "http://127.0.0.1:8000"}},
            "PUBLIC_URL points at 127.0.0.1. That is right if a browser on your machine uses "
            "it, or if api means itself. It is wrong if api should reach another container.",
            "Keep it in the first two cases. Otherwise, use the target service's name.",
            None,
        ),
    ],
)
def test_message_hint_and_evidence(
    options: dict[str, Any], message: str, hint: str | None, evidence: str | None
) -> None:
    item = only(validate(**options))

    assert (item.message, item.hint) == (message, hint)
    paths = [format_path(ref.path) for ref in item.evidence]
    assert paths == [f"services.api.environment.{item.variable}", *([evidence] if evidence else [])]


def test_the_localhost_hint_names_the_service_on_that_port() -> None:
    config = {
        "name": "demo",
        "services": {
            "web": {"environment": {"NEXT_PUBLIC_API_URL": "http://localhost:8000"}},
            "backend": {"expose": ["8000"]},
        },
    }

    item = only(validate_project(parse_compose_config(config)))

    assert (item.rule_id, item.reason) == ("SD104", "browser_or_container")
    assert item.hint == "Keep it in the first two cases. If you meant backend, use backend:8000."


@pytest.mark.parametrize("name", ["cachee", "c11"])
def test_a_typo_of_an_inactive_service_gets_a_hint(name: str) -> None:
    report = validate({"REDIS_HOST": name}, inactive_services=[FULL], profile_lookup="read")

    assert only(report).hint == (
        f'Did you mean "{name[:-1]}"? It only runs with the profile "full", which is not active.'
    )


def test_a_typo_of_a_network_alias_gets_a_hint() -> None:
    config = {
        "name": "demo",
        "services": {
            "api": {"environment": {"REDIS_HOST": "queue-mian"}},
            "redis": {"networks": {"default": {"aliases": ["queue-main"]}}},
        },
    }

    assert only(validate_project(parse_compose_config(config))).hint == (
        'Did you mean "queue-main"?'
    )


# --- The report -------------------------------------------------------------------


def test_unchecked_evidence_is_checked() -> None:
    data = validate({"DB_HOST": "zzzz"}).model_dump(mode="json")
    data["unchecked"][0]["evidence"][0]["excerpt"] = "something else"

    with pytest.raises(EvidenceError, match="SD101"):
        check_report(ValidationReport.model_validate(data))


def test_unchecked_evidence_must_be_in_the_report() -> None:
    data = validate({"DB_HOST": "zzzz"}).model_dump(mode="json")
    data["evidence"] = []

    with pytest.raises(ValidationError, match="not in the report"):
        ValidationReport.model_validate(data)


def test_the_count_must_match_the_list() -> None:
    data = validate({"DB_HOST": "zzzz"}).model_dump(mode="json")
    data["unchecked_count"] = 0

    with pytest.raises(ValidationError, match="unchecked_count"):
        ValidationReport.model_validate(data)


def test_reports_without_the_new_fields_are_still_valid() -> None:
    data = validate({}).model_dump(mode="json")
    del data["unchecked"], data["unchecked_count"]

    report = ValidationReport.model_validate(data)

    assert (report.unchecked, report.unchecked_count) == ((), 0)
    assert report.schema_version == REPORT_SCHEMA_VERSION == 1


def test_a_url_without_a_host_is_explained() -> None:
    report = validate({"DATABASE_URL": "postgres://app:x@:5432/app"}, ["api2"])

    item = only(report)
    assert (item.reason, item.host, item.port, item.hint) == (
        "empty_host",
        "",
        5432,
        "If the host comes from a variable, check that the variable is set.",
    )
    assert format_connection(item) == "DATABASE_URL -> (no host)"
