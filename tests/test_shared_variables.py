"""An address that several services have, for example from one `.env` file.

Compose copies every variable of the file into every service, so having an address
does not mean using it.
"""

from typing import Any

import pytest

from stackdoctor.discovery import parse_compose_config
from stackdoctor.models import ComposeProject, ValidationReport
from stackdoctor.validation import validate_project

NET = {"networks": {"default": None}}
TYPO = {"DB_HOST": "postgress", "DB_USER": "app", "DB_PORT": "5432"}


def project(networks: dict[str, Any] | None = None, **services: Any) -> ComposeProject:
    config = {
        "name": "demo",
        "services": {name: {**NET, **spec} for name, spec in services.items()},
        "networks": networks or {"default": None},
    }
    return parse_compose_config(config)


def service(environment: dict[str, str], *needs: str, **more: Any) -> dict[str, Any]:
    depends_on = {name: {"condition": "service_started"} for name in needs}
    return {"environment": environment, "depends_on": depends_on, **more}


def errors(report: ValidationReport) -> list[tuple[str, str | None]]:
    return [(finding.rule_id, finding.service) for finding in report.findings]


def unsure(report: ValidationReport) -> list[tuple[str, str, str]]:
    return [(i.rule_id, i.service, i.variable) for i in report.unchecked]


DB = {"image": "postgres:17"}
READY = {**DB, "environment": {"POSTGRES_PASSWORD": "fake"}}


def test_only_a_service_that_needs_the_database_gets_the_error() -> None:
    report = validate_project(
        project(
            app=service(TYPO, "postgres"),
            web=service(TYPO, "app"),
            postgres={**DB, "environment": {**TYPO, "POSTGRES_PASSWORD": "fake"}},
        )
    )

    assert errors(report) == [("SD101", "app")]
    assert unsure(report) == [("SD101", "postgres", "DB_HOST"), ("SD101", "web", "DB_HOST")]
    item = report.unchecked[1]
    assert item.reason == "shared_variable"
    assert item.message == (
        "DB_HOST has the same value in app, postgres and web, so it may come from a shared "
        'file. If web uses it: no service here answers to "postgress".'
    )
    assert item.hint == 'Did you mean "postgres"?'


def test_the_name_works_for_one_of_them() -> None:
    env = {"DB_URL": "mysql://app@mysql/app"}
    report = validate_project(
        project(
            app=service(env, "shop_mysql", links=["shop_mysql:mysql"]),
            proxy=service(env, "app"),
            shop_mysql={
                "image": "mysql:9",
                "environment": {**env, "MYSQL_RANDOM_ROOT_PASSWORD": "1"},
            },
            # Even if it needs the database, its own address may be another variable.
            admin=service(env, "shop_mysql"),
        )
    )

    assert errors(report) == []
    assert [i.service for i in report.unchecked] == ["admin", "proxy", "shop_mysql"]


def test_one_service_alone_is_still_an_error() -> None:
    report = validate_project(project(app=service(TYPO), postgres=DB, web={}))

    assert ("SD101", "app") in errors(report)
    assert not report.unchecked


def test_different_values_are_not_shared() -> None:
    report = validate_project(
        project(
            app=service({"DB_URL": "redis://one"}),
            web=service({"DB_URL": "redis://two"}),
        )
    )

    assert errors(report) == [("SD101", "app"), ("SD101", "web")]


@pytest.mark.parametrize(
    ("needs", "wrong"), [((), []), (("db",), [("SD102", "web")]), (("api",), [])]
)
def test_a_service_that_cannot_reach_a_shared_address(
    needs: tuple[str, ...], wrong: list[tuple[str, str]]
) -> None:
    env = {"CACHE_URL": "redis://db:6379"}
    report = validate_project(
        project(
            networks={"front": None, "back": None},
            api=service(env, "db", networks={"front": None, "back": None}),
            web=service(env, *needs, networks={"front": None}),
            db={"image": "redis", "networks": {"back": None}},
        )
    )

    assert errors(report) == wrong
    assert unsure(report) == ([] if wrong else [("SD102", "web", "CACHE_URL")])
    if not wrong:
        assert report.unchecked[0].message == (
            "CACHE_URL has the same value in api and web, so it may come from a shared file. "
            "If web uses it: web shares no network with db."
        )
        assert report.checked is not None
        assert report.checked.connections == 1


def test_a_link_also_shows_that_a_service_needs_it() -> None:
    app = {**service(TYPO), "links": ["postgres"]}
    report = validate_project(project(app=app, web=service(TYPO), postgres=READY))

    assert errors(report) == [("SD101", "app")]


@pytest.mark.parametrize(
    "name",
    [
        {"container_name": "maindatabase"},
        {"hostname": "maindatabase"},
        {"networks": {"default": {"aliases": ["maindatabase"]}}},
    ],
)
def test_the_name_that_is_meant_can_be_another_name_of_the_service(name: dict[str, Any]) -> None:
    typo = {"DB_HOST": "maindatabasee", "DB_USER": "app"}
    store = {"image": "example/store", **name}
    report = validate_project(project(app=service(typo, "store"), web=service(typo), store=store))

    assert errors(report) == [("SD101", "app")]


def test_a_name_that_another_service_maps_itself_is_right() -> None:
    app = service(TYPO, "postgres")
    web = service(TYPO, extra_hosts=["postgress=10.0.0.5"])
    report = validate_project(project(app=app, web=web, postgres=READY))

    assert errors(report) == []
