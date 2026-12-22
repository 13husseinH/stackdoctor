"""`diagnose` never says more than it knows: the rules' own findings are always
shown, an answer needs collected data, and a run that stops early says why."""

import asyncio
import json

import pytest

from agent_fakes import (
    FIXTURES_DIR,
    UNKNOWN_HOST,
    Request,
    ScriptedProvider,
    Sleeps,
    call,
    cite,
    results,
    run,
    submission,
    submit,
    tools,
)
from stackdoctor.agent import providers
from stackdoctor.agent.loop import DISCOVER_TOOL, VALIDATE_TOOL, Limits
from stackdoctor.agent.prompts import SYSTEM_PROMPT
from stackdoctor.agent.providers.base import ProviderError, Turn, Usage
from stackdoctor.cli import format_diagnosis
from stackdoctor.discovery import RunResult
from stackdoctor.mcp_server import SERVER_INSTRUCTIONS

BASIC = FIXTURES_DIR / "basic"
NO_USAGE = Usage()


def no_problem() -> Turn:
    return submit({"status": "no_problem_found", "findings": []})


def with_unchecked() -> RunResult:
    """The healthy project, plus a host that looks like a typo but may be right."""
    config = json.loads((BASIC / "config.json").read_text(encoding="utf-8"))
    service = next(iter(config["services"].values()))
    service.setdefault("environment", {})["CACHE_HOST"] = "rediss"
    return RunResult(0, json.dumps(config), "")


def many_services(count: int) -> RunResult:
    config = json.loads((UNKNOWN_HOST / "config.json").read_text(encoding="utf-8"))
    for index in range(count):
        config["services"][f"worker{index}"] = {
            "image": f"example/worker{index}:1.0",
            "environment": {f"SETTING_{n}": f"value-{n}" for n in range(6)},
            "networks": {"default": None},
        }
    return RunResult(0, json.dumps(config), "")


# --- "No problem" needs collected data -------------------------------------------


def test_no_problem_without_any_check_is_sent_back() -> None:
    provider = ScriptedProvider([no_problem(), tools(call(VALIDATE_TOOL)), no_problem()])

    diagnosis = run(provider, BASIC)

    assert diagnosis.status == "no_problem_found"
    assert diagnosis.run.tool_calls == 1
    # The model may call a tool now: a forced submission would repeat the answer.
    assert provider.requests[1].force_tool is None
    (result,) = results(provider.requests[1])
    assert VALIDATE_TOOL in str(result.content)


def test_no_problem_without_any_check_is_never_accepted() -> None:
    diagnosis = run(ScriptedProvider([no_problem(), no_problem()]), BASIC)

    assert diagnosis.status == "incomplete"
    assert diagnosis.run.stop_reason == "invalid_output"
    assert "without checking" in (diagnosis.run.stop_detail or "")


def test_no_problem_after_only_failed_tools_is_never_accepted() -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), no_problem(), no_problem()])

    diagnosis = run(provider, result=RunResult(1, "", "no configuration file provided"))

    assert diagnosis.status == "incomplete"


# --- The rules' findings are always shown ----------------------------------------


def test_no_problem_is_never_printed_over_the_rules_findings() -> None:
    diagnosis = run(ScriptedProvider([tools(call(VALIDATE_TOOL)), no_problem()]))

    out = format_diagnosis(diagnosis)
    assert "the AI found no problem, but StackDoctor's own checks did" in out
    assert "the agent found no problem" not in out
    assert "SD101" in out
    assert diagnosis.checks is not None
    assert [finding.rule_id for finding in diagnosis.checks.findings] == ["SD101"]


def test_a_clean_project_says_the_checks_found_nothing_either() -> None:
    diagnosis = run(ScriptedProvider([tools(call(VALIDATE_TOOL)), no_problem()]), BASIC)

    out = format_diagnosis(diagnosis)
    assert "Diagnosis: the agent found no problem" in out
    assert "StackDoctor's own checks (no AI)\n  No problems found" in out


def test_unchecked_connections_are_shown() -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), no_problem()])

    out = format_diagnosis(run(provider, BASIC, result=with_unchecked()))

    assert "CACHE_HOST" in out
    assert "No problems found in what could be checked." in out


def test_the_rules_findings_are_next_to_the_answer() -> None:
    out = format_diagnosis(run(ScriptedProvider([tools(call(VALIDATE_TOOL)), submit()])))

    assert out.index("Root cause") < out.index("StackDoctor's own checks (no AI)")
    assert out.index("SD101") < out.index("Run: fake")


@pytest.mark.parametrize(
    "stopped",
    [
        ProviderError("Fake API error 403: denied", kind="fatal"),
        ProviderError("Fake API error 503: busy", kind="transient"),
    ],
)
def test_a_run_that_stops_early_keeps_the_rules_findings(stopped: ProviderError) -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), stopped])

    diagnosis = run(provider, limits=Limits(max_retries=0))

    out = format_diagnosis(diagnosis)
    assert diagnosis.status == "incomplete"
    assert "SD101" in out


# --- Claims ------------------------------------------------------------------------


def test_the_headline_does_not_claim_support() -> None:
    out = format_diagnosis(run(ScriptedProvider([tools(call(VALIDATE_TOOL)), submit()])))

    assert "Diagnosis: the AI's most likely cause; check the citations" in out
    assert "supported by" not in out


def naming(service: str) -> Turn:
    arguments = submission()
    findings = arguments["findings"]
    assert isinstance(findings, list)
    assert isinstance(findings[0], dict)
    findings[0]["service"] = service
    return submit(arguments)


def test_a_service_that_does_not_exist_is_sent_back_then_flagged() -> None:
    wrong = naming("cache")
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), wrong, wrong])

    diagnosis = run(provider)

    (result,) = results(provider.requests[2])
    assert "no service named 'cache'" in str(result.content)
    assert diagnosis.findings == ()
    (claim,) = diagnosis.unsupported
    assert claim.problems == ("the project has no service named 'cache'",)
    # The root cause names no service, so it stands on its own citations.
    assert diagnosis.status == "diagnosed"


@pytest.mark.parametrize("service", ["api", "api, postgres", "api and postgres", "api/postgres"])
def test_existing_services_are_accepted(service: str) -> None:
    diagnosis = run(ScriptedProvider([tools(call(VALIDATE_TOOL)), naming(service)]))

    assert diagnosis.unsupported == ()
    assert diagnosis.run.repairs == 0


# --- What the model and MCP clients are told ----------------------------------------


@pytest.mark.parametrize("text", [SYSTEM_PROMPT, SERVER_INSTRUCTIONS])
def test_unchecked_is_explained(text: str) -> None:
    assert '"unchecked"' in text
    assert "not a problem found" in " ".join(text.split())


# --- Request limits: leave a result out instead of stopping ---------------------------


def test_a_result_that_does_not_fit_is_left_out() -> None:
    provider = ScriptedProvider(
        [
            tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL), usage=NO_USAGE),
            submit(submission(root=[cite()]), usage=NO_USAGE),
        ],
        name="groq",
        max_request_tokens=6000,
    )

    diagnosis = run(provider, result=many_services(9))

    discovered, validated = results(provider.requests[1])
    assert "left out" in str(discovered.content["error"])
    assert "untrusted_tool_output" in validated.content
    assert diagnosis.status == "diagnosed"


def test_a_later_result_that_does_not_fit_is_left_out() -> None:
    provider = ScriptedProvider(
        [
            tools(call(VALIDATE_TOOL), usage=NO_USAGE),
            tools(call(DISCOVER_TOOL), usage=NO_USAGE),
            submit(submission(root=[cite()]), usage=NO_USAGE),
        ],
        name="groq",
        max_request_tokens=6000,
    )

    diagnosis = run(provider, result=many_services(9))

    (result,) = results(provider.requests[2])
    assert "left out" in str(result.content["error"])
    assert diagnosis.status == "diagnosed"


def test_a_first_result_that_cannot_fit_names_the_options() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL), usage=NO_USAGE)], name="groq", max_request_tokens=6000
    )

    diagnosis = run(provider, result=many_services(40))

    detail = diagnosis.run.stop_detail or ""
    assert diagnosis.run.stop_reason == "provider_error"
    assert "--max-request-tokens" in detail
    assert "--fallback" in detail
    assert "SD101" in format_diagnosis(diagnosis)


def test_a_handover_leaves_out_what_does_not_fit() -> None:
    busy = ProviderError("busy", kind="transient", status=503)
    primary = ScriptedProvider([tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL)), busy])
    small = ScriptedProvider(
        [submit(submission(root=[cite()]), usage=NO_USAGE)], name="groq", max_request_tokens=6000
    )

    diagnosis = run(
        primary, fallbacks=[small], limits=Limits(max_retries=0), result=many_services(9)
    )

    assert "left out" in str(small.requests[0].message)
    assert diagnosis.status == "diagnosed"


# --- Timeouts ------------------------------------------------------------------------


def test_a_timeout_shows_the_last_provider_error() -> None:
    async def hangs(request: Request) -> Turn:
        await asyncio.sleep(60)
        raise AssertionError("not reached")  # pragma: no cover

    busy = ProviderError("Fake API error 503: overloaded", kind="transient", status=503)
    provider = ScriptedProvider([busy, hangs])

    diagnosis = run(provider, limits=Limits(timeout_seconds=0.3), sleep=Sleeps())

    assert diagnosis.run.stop_reason == "timeout"
    detail = diagnosis.run.stop_detail or ""
    assert "stopped after 0.3 seconds" in detail
    assert "Fake API error 503: overloaded" in detail


def test_an_error_that_was_cleared_is_not_blamed_for_a_timeout() -> None:
    async def hangs(request: Request) -> Turn:
        await asyncio.sleep(60)
        raise AssertionError("not reached")  # pragma: no cover

    busy = ProviderError("Fake API error 503: overloaded", kind="transient", status=503)
    provider = ScriptedProvider([busy, tools(call(VALIDATE_TOOL)), hangs])

    diagnosis = run(provider, limits=Limits(timeout_seconds=1.0), sleep=Sleeps())

    assert "overloaded" not in (diagnosis.run.stop_detail or "")


# --- Defaults ------------------------------------------------------------------------


def test_the_default_gemini_model_is_the_one_the_benchmark_measured() -> None:
    assert providers.GEMINI.default_model == "gemini-3.5-flash-lite"
