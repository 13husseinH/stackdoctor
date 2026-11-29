"""Benchmark scenarios and their answer keys, and the deterministic scorer. No network."""

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from stackdoctor.agent.diagnosis import AIFinding, Diagnosis, RootCause, RunStats, UnsupportedClaim
from stackdoctor.benchmark.scenarios import (
    ANSWER_FILE,
    AnswerKey,
    Scenario,
    ScenarioError,
    check_scenario,
    load_scenarios,
)
from stackdoctor.benchmark.scoring import (
    baseline_outcome,
    score_diagnosis,
    score_report,
    score_text,
)
from stackdoctor.models import EvidenceItem, EvidenceRef
from stackdoctor.validation import validate_project

ROOT = Path(__file__).parent / "fixtures" / "compose"
SCENARIOS = load_scenarios(ROOT)
BY_NAME = {scenario.name: scenario for scenario in SCENARIOS}


# --- The scenarios ------------------------------------------------------------------


def test_the_benchmark_has_nineteen_scenarios_in_five_groups() -> None:
    groups = Counter(scenario.answer.group for scenario in SCENARIOS)

    assert groups == {"rule": 8, "healthy": 1, "decoy": 4, "no_rule": 4, "two_bugs": 2}


def test_every_fixture_with_a_capture_is_a_scenario() -> None:
    captured = {path.parent.name for path in ROOT.rglob("config.json")}

    assert captured == set(BY_NAME)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_every_answer_is_visible_to_an_agent(scenario: Scenario) -> None:
    # Every path resolves in the allowlisted, redacted config evidence item.
    assert check_scenario(scenario) == []


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
def test_validate_alone_scores_as_the_answer_key_says(scenario: Scenario) -> None:
    score = score_report(scenario.answer, validate_project(scenario.project))

    assert baseline_outcome(scenario.answer, score) == scenario.answer.baseline


def test_check_scenario_reports_paths_and_services_an_agent_cannot_see() -> None:
    scenario = BY_NAME["wrong-service-port"]
    bug = scenario.answer.bugs[0].model_copy(
        update={
            "services": ("web", "nobody"),
            "paths": (("services", "api", "command"), ("services", "web", "environment", "X")),
        }
    )
    broken = Scenario(
        scenario.name,
        scenario.directory,
        scenario.answer.model_copy(update={"bugs": (bug,)}),
    )

    problems = check_scenario(broken)

    assert problems[0] == "bug wrong-port: no service 'nobody'"
    assert len(problems) == 3
    assert "services.api.command" in problems[1]


# --- Loading --------------------------------------------------------------------------


def write(directory: Path, answer: Any) -> None:
    directory.mkdir(parents=True)
    text = answer if isinstance(answer, str) else json.dumps(answer)
    (directory / ANSWER_FILE).write_text(text, encoding="utf-8")


HEALTHY = {"group": "healthy", "status": "no_problem_found", "baseline": "clean"}


def test_load_by_name_keeps_the_order_and_drops_repeats(tmp_path: Path) -> None:
    write(tmp_path / "a", HEALTHY)
    write(tmp_path / "x" / "b", HEALTHY)

    assert [s.name for s in load_scenarios(tmp_path)] == ["a", "b"]
    assert [s.name for s in load_scenarios(tmp_path, ["b", "a", "b"])] == ["b", "a"]


def test_unknown_scenarios_are_an_error(tmp_path: Path) -> None:
    write(tmp_path / "a", HEALTHY)

    with pytest.raises(ScenarioError, match="unknown scenario"):
        load_scenarios(tmp_path, ["a", "nope"])


def test_duplicate_names_are_an_error(tmp_path: Path) -> None:
    write(tmp_path / "one" / "a", HEALTHY)
    write(tmp_path / "two" / "a", HEALTHY)

    with pytest.raises(ScenarioError, match="two scenarios are named 'a'"):
        load_scenarios(tmp_path)


def test_invalid_answer_keys_are_an_error(tmp_path: Path) -> None:
    write(tmp_path / "a", "{not json")

    with pytest.raises(ScenarioError, match=r"answer\.json"):
        load_scenarios(tmp_path)


def bug(id: str = "b", **changes: Any) -> dict[str, Any]:
    return {
        "id": id,
        "summary": "s",
        "services": ["api"],
        "paths": [["services", "api"]],
        "terms": [["api"]],
        **changes,
    }


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({**HEALTHY, "status": "problem_found"}, "only they, have no problem"),
        ({**HEALTHY, "bugs": [bug()]}, "bugs exactly when"),
        ({"group": "rule", "status": "problem_found", "baseline": "found"}, "bugs exactly when"),
        (
            {"group": "two_bugs", "status": "problem_found", "baseline": "found", "bugs": [bug()]},
            "two bugs",
        ),
        (
            {
                "group": "rule",
                "status": "problem_found",
                "baseline": "found",
                "bugs": [bug("a"), bug("b")],
            },
            "one bug",
        ),
        ({**HEALTHY, "baseline": "found"}, "baseline must fit"),
        (
            {
                "group": "two_bugs",
                "status": "problem_found",
                "baseline": "found",
                "bugs": [bug(), bug()],
            },
            "unique",
        ),
        (
            {
                "group": "rule",
                "status": "problem_found",
                "baseline": "found",
                "bugs": [bug(paths=[[]])],
            },
            "path must not be empty",
        ),
        (
            {
                "group": "rule",
                "status": "problem_found",
                "baseline": "found",
                "bugs": [bug(terms=[[""]])],
            },
            "non-empty term",
        ),
        ({**HEALTHY, "extra": 1}, "Extra inputs"),
    ],
)
def test_answer_key_rules(answer: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        AnswerKey.model_validate(answer)


# --- Scoring a diagnosis -----------------------------------------------------------------

PORT = BY_NAME["wrong-service-port"].answer
TWO = BY_NAME["rule-plus-reasoning"].answer
HEALTHY_KEY = BY_NAME["basic"].answer


def ref(*path: str | int, item: str = "config") -> EvidenceRef:
    return EvidenceRef(item=item, path=path, excerpt="x")


def diagnosis(
    status: str = "diagnosed",
    root: list[EvidenceRef] | None = None,
    findings: list[tuple[str | None, list[EvidenceRef]]] = (),  # type: ignore[assignment]
    unsupported: int = 0,
) -> Diagnosis:
    cited = {r.item for r in [*(root or []), *(r for _, refs in findings for r in refs)]}
    items = [
        EvidenceItem(id=item, source="compose_config", description="d", data={})
        for item in sorted(cited)
    ]
    return Diagnosis.model_validate(
        {
            "status": status,
            "evidence": items,
            "root_cause": RootCause(summary="s", evidence=tuple(root)) if root else None,
            "findings": [
                AIFinding(title="t", explanation="e", service=service, evidence=tuple(refs))
                for service, refs in findings
            ],
            "unsupported": [
                UnsupportedClaim(kind="finding", title="t", explanation="e", problems=("p",))
            ]
            * unsupported,
            "run": RunStats(provider="p", model="m", stop_reason="submitted"),
        }
    )


API_URL = ("services", "web", "environment", "API_URL")
OFF_KEY = [ref("services", "web", "image")]


def test_a_root_cause_citing_an_answer_path_finds_the_bug() -> None:
    score = score_diagnosis(PORT, diagnosis(root=[ref(*API_URL), ref("services", "web", "image")]))

    assert score.verdict == "problem_found"
    assert score.status_correct and not score.false_alarm
    assert (score.bugs_found, score.bugs_total) == (("wrong-port",), 1)
    assert score.root_cause_correct is True
    assert (score.citations, score.citations_on_key, score.unsupported_claims) == (2, 1, 0)


def test_a_value_inside_an_answer_path_counts() -> None:
    # The exposed port is answer path services.api.expose.0; a citation of
    # the whole expose list is too broad, one inside it is fine.
    inside = score_diagnosis(
        PORT, diagnosis(root=OFF_KEY, findings=[("api", [ref(*API_URL, "port")])])
    )
    too_broad = score_diagnosis(
        PORT, diagnosis(root=OFF_KEY, findings=[("api", [ref("services", "api", "expose")])])
    )

    assert inside.bugs_found == ("wrong-port",)
    assert too_broad.bugs_found == ()


def test_list_indexes_as_strings_match() -> None:
    score = score_diagnosis(
        PORT, diagnosis(root=OFF_KEY, findings=[(None, [ref("services", "api", "expose", "0")])])
    )

    assert score.bugs_found == ("wrong-port",)


def test_a_finding_about_another_service_does_not_find_the_bug() -> None:
    score = score_diagnosis(PORT, diagnosis(root=OFF_KEY, findings=[("db", [ref(*API_URL)])]))

    assert score.bugs_found == ()
    assert score.root_cause_correct is False  # it cites something else


def test_live_evidence_is_not_scored() -> None:
    score = score_diagnosis(PORT, diagnosis(root=[ref(*API_URL, item="inspect:web")]))

    assert score.bugs_found == ()
    assert score.citations == 0


def test_two_bugs_are_scored_separately() -> None:
    db_url = ("services", "api", "environment", "DATABASE_URL")
    score = score_diagnosis(
        TWO,
        diagnosis(root=[ref(*db_url)], findings=[("web", [ref("services", "web", "ports", 0)])]),
    )

    assert (score.bugs_found, score.bugs_total) == (("unknown-host",), 2)
    assert score.root_cause_correct is True
    assert baseline_outcome(TWO, score) == "partial"


def test_unsupported_claims_are_counted_not_matched() -> None:
    score = score_diagnosis(PORT, diagnosis(status="unsupported", unsupported=2))

    assert score.verdict == "problem_found"
    assert score.bugs_found == ()
    assert score.unsupported_claims == 2
    assert baseline_outcome(PORT, score) == "missed"


@pytest.mark.parametrize(
    ("status", "verdict", "correct", "false_alarm"),
    [
        ("no_problem_found", "no_problem_found", True, False),
        ("diagnosed", "problem_found", False, True),
        ("incomplete", "none", False, False),
    ],
)
def test_verdicts_on_a_healthy_project(
    status: str, verdict: str, correct: bool, false_alarm: bool
) -> None:
    root = [ref(*API_URL)] if status == "diagnosed" else None

    score = score_diagnosis(HEALTHY_KEY, diagnosis(status, root=root))

    assert (score.verdict, score.status_correct, score.false_alarm) == (
        verdict,
        correct,
        false_alarm,
    )
    assert score.root_cause_correct is None
    assert baseline_outcome(HEALTHY_KEY, score) == ("false_alarm" if false_alarm else "clean")


# --- Scoring free text ---------------------------------------------------------------------


def test_free_text_finds_bugs_by_their_terms_and_reads_the_last_verdict() -> None:
    text = (
        "VERDICT: no_problem_found (draft)\n"
        "web's API_URL calls api on 8080, but api listens on 3000.\n"
        "**VERDICT: problem_found**"
    )

    score = score_text(PORT, text)

    assert score.verdict == "problem_found"
    assert score.bugs_found == ("wrong-port",)
    assert score.root_cause_correct is True
    assert (score.citations, score.citations_on_key, score.unsupported_claims) == (None, None, None)


def test_free_text_needs_every_term_group_as_a_whole_word() -> None:
    score = score_text(PORT, "API_URLS point at 8080 and 30000.\nVerdict - problem_found")

    assert score.bugs_found == ()
    assert score.root_cause_correct is False
    assert score.verdict == "problem_found"


def test_free_text_without_a_verdict_has_none() -> None:
    score = score_text(HEALTHY_KEY, "Everything looks fine.")

    assert (score.verdict, score.status_correct, score.root_cause_correct) == ("none", False, None)
