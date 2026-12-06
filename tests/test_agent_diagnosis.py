"""The Diagnosis model, the submission parser and citation resolution."""

from typing import Any

import pytest
from pydantic import ValidationError

from stackdoctor.agent.diagnosis import (
    MAX_FINDINGS,
    Diagnosis,
    RootCause,
    RunStats,
    SubmittedCitation,
    check_diagnosis,
    parse_submission,
    resolve_citation,
    resolve_citations,
)
from stackdoctor.evidence import EvidenceError
from stackdoctor.models import EvidenceItem, EvidenceRef

ITEM = EvidenceItem(
    id="config",
    source="compose_config",
    description="test",
    data={
        "services": {
            "api": {
                "environment": {"HOST": "db", "EMPTY": ""},
                "networks": ["front", "back"],
                "ports": [{"target": 80, "published": "8080"}],
            },
        },
    },
)
ITEMS = {"config": ITEM}
STATS = RunStats(provider="fake", model="m", stop_reason="submitted")
HOST = EvidenceRef(item="config", path=("services", "api", "environment", "HOST"), excerpt="db")


def resolve(item: str, *path: str | int) -> EvidenceRef | str:
    return resolve_citation(SubmittedCitation(item=item, path=list(path)), ITEMS)


# --- Diagnosis ------------------------------------------------------------------


def test_diagnosed_needs_a_root_cause_and_only_then() -> None:
    with pytest.raises(ValidationError, match="exactly when"):
        Diagnosis(status="diagnosed", run=STATS)
    with pytest.raises(ValidationError, match="exactly when"):
        Diagnosis(
            status="unsupported",
            root_cause=RootCause(summary="x", evidence=(HOST,)),
            evidence=(ITEM,),
            run=STATS,
        )


def test_citations_must_name_items_in_the_diagnosis() -> None:
    with pytest.raises(ValidationError, match="not in the diagnosis"):
        Diagnosis(
            status="diagnosed", root_cause=RootCause(summary="x", evidence=(HOST,)), run=STATS
        )


def test_evidence_ids_are_unique() -> None:
    with pytest.raises(ValidationError, match="unique"):
        Diagnosis(status="no_problem_found", evidence=(ITEM, ITEM), run=STATS)


def test_check_diagnosis_resolves_every_citation() -> None:
    good = Diagnosis(
        status="diagnosed",
        root_cause=RootCause(summary="x", evidence=(HOST,)),
        evidence=(ITEM,),
        run=STATS,
    )
    check_diagnosis(good)

    wrong = Diagnosis(
        status="diagnosed",
        root_cause=RootCause(
            summary="x", evidence=(EvidenceRef(item="config", path=HOST.path, excerpt="other"),)
        ),
        evidence=(ITEM,),
        run=STATS,
    )
    with pytest.raises(EvidenceError, match="does not match"):
        check_diagnosis(wrong)


# --- Citations ------------------------------------------------------------------


def test_citation_resolves_and_records_the_excerpt() -> None:
    assert resolve("config", "services", "api", "environment", "HOST") == HOST
    assert resolve("config", "services", "api", "environment", "EMPTY") == EvidenceRef(
        item="config", path=("services", "api", "environment", "EMPTY"), excerpt='""'
    )


@pytest.mark.parametrize("index", ["1", 1])
def test_list_indexes_may_be_strings_or_integers(index: str | int) -> None:
    ref = resolve("config", "services", "api", "networks", index)

    assert isinstance(ref, EvidenceRef)
    assert ref.path == ("services", "api", "networks", 1)
    assert ref.excerpt == "back"


def test_lists_and_flat_objects_can_be_cited() -> None:
    networks = resolve("config", "services", "api", "networks")
    port = resolve("config", "services", "api", "ports", "0")

    assert isinstance(networks, EvidenceRef)
    assert networks.excerpt == "front, back"
    assert isinstance(port, EvidenceRef)
    assert port.excerpt == '{"published": "8080", "target": 80}'


@pytest.mark.parametrize(
    ("path", "problem"),
    [
        (("services", "web"), "does not resolve"),
        (("services", "api", "networks", "2"), "does not resolve"),
        (("services", "api", "networks", "-1"), "does not resolve"),
        (("services", "api", "networks", "x"), "does not resolve"),
        (("services", "api", "environment", "HOST", "deeper"), "does not resolve"),
        (("services", "api"), "too broad"),
        (("services",), "too broad"),
    ],
)
def test_unresolvable_or_broad_citations(path: tuple[str, ...], problem: str) -> None:
    resolved = resolve("config", *path)

    assert isinstance(resolved, str)
    assert problem in resolved


def test_unknown_item() -> None:
    assert resolve("inspect:db", "state") == (
        "evidence item 'inspect:db' was not returned by any tool in this run"
    )


# --- The submission -------------------------------------------------------------


def citation() -> dict[str, Any]:
    return {"item": "config", "path": ["services"]}


def test_valid_submission_ignores_extra_keys() -> None:
    parsed = parse_submission(
        {
            "status": "problem_found",
            "root_cause": {"summary": "s", "evidence": [citation()], "confidence": "high"},
            "findings": [],
            "suggested_fix": "   ",
            "notes": "extra",
        }
    )

    assert not isinstance(parsed, list)
    assert parsed.root_cause is not None
    assert parsed.suggested_fix is None  # blank means none


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "status: Field required"),
        ({"status": "maybe", "findings": []}, "status: Input should be"),
        ({"status": "problem_found", "findings": []}, "needs a root_cause"),
        (
            {"status": "problem_found", "root_cause": {"summary": "s", "evidence": []}},
            "root_cause.evidence: List should have at least 1 item",
        ),
        (
            {"status": "no_problem_found", "findings": [{"title": "t"}]},
            "findings.0.explanation: Field required",
        ),
        (
            {
                "status": "problem_found",
                "root_cause": {"summary": "s", "evidence": [citation()]},
                "findings": [
                    {"title": "t", "explanation": "e", "evidence": [citation()]}
                    for _ in range(MAX_FINDINGS + 1)
                ],
            },
            "findings: List should have at most",
        ),
    ],
)
def test_malformed_submissions_are_described(arguments: dict[str, Any], expected: str) -> None:
    problems = parse_submission(arguments)

    assert isinstance(problems, list)
    assert any(expected in problem for problem in problems), problems


def test_problems_never_echo_submitted_values() -> None:
    secretish = "SD_FAKE_SENTINEL_ECHO_0903"
    problems = parse_submission({"status": secretish, "findings": secretish})

    assert isinstance(problems, list)
    assert secretish not in " ".join(problems)


def test_duplicate_citations_are_kept_once() -> None:
    host = SubmittedCitation(item="config", path=["services", "api", "environment", "HOST"])

    refs, problems = resolve_citations([host, host], ITEMS)

    assert refs == [HOST]
    assert problems == []


def test_the_status_problems_say_how_to_fix_them() -> None:
    finding: dict[str, Any] = {
        "title": "t",
        "explanation": "e",
        "evidence": [{"item": "config", "path": ["services"]}],
    }
    mixed = parse_submission({"status": "no_problem_found", "findings": [finding]})
    missing = parse_submission({"status": "problem_found", "findings": []})

    assert isinstance(mixed, list)
    assert isinstance(missing, list)
    assert "submit status problem_found with a root_cause" in mixed[0]
    assert '"findings": []' in mixed[0]
    assert "or submit status no_problem_found with no findings" in missing[0]


def test_nulls_count_as_absent() -> None:
    parsed = parse_submission(
        {
            "status": "no_problem_found",
            "findings": [],
            "root_cause": None,
            "suggested_fix": None,
        }
    )

    assert not isinstance(parsed, list)
    assert parsed.root_cause is None
    assert parsed.suggested_fix is None
