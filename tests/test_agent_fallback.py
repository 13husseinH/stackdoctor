"""The fallback chain: which failures move on to the next model, and what it gets."""

import json

import pytest
from pydantic import JsonValue

from agent_fakes import (
    ScriptedProvider,
    Sleeps,
    Step,
    call,
    cite,
    results,
    run,
    submission,
    submit,
    text,
    tools,
)
from stackdoctor.agent.diagnosis import SUBMIT_TOOL
from stackdoctor.agent.loop import DISCOVER_TOOL, VALIDATE_TOOL, AgentConfigError, Limits
from stackdoctor.agent.prompts import INITIAL_MESSAGE
from stackdoctor.agent.providers.base import Price, ProviderError, Usage

NO_PROBLEM: dict[str, JsonValue] = {"status": "no_problem_found", "findings": []}
GROQ_PRICE = Price(0.15, 0.60)
SECRET = "SD_FAKE_SENTINEL_FALLBACK_TOKEN_1401"


def busy() -> ProviderError:
    return ProviderError("Gemini API error 503: overloaded", retryable=True, status=503)


def backup(*steps: Step, price: Price | None = GROQ_PRICE) -> ScriptedProvider:
    return ScriptedProvider(
        list(steps), name="groq", model="openai/gpt-oss-120b", price_value=price
    )


# --- When the next model is tried --------------------------------------------------


def test_overload_after_retries_moves_on_and_reports_every_model() -> None:
    primary = ScriptedProvider([tools(call(VALIDATE_TOOL)), busy(), busy(), busy()])
    fallback = backup(submit())

    diagnosis = run(primary, fallbacks=[fallback], limits=Limits(max_retries=2))

    assert diagnosis.status == "diagnosed"
    run_stats = diagnosis.run
    # The model that produced the answer.
    assert (run_stats.provider, run_stats.model) == ("groq", "openai/gpt-oss-120b")
    assert [a.provider for a in run_stats.attempts] == ["fake", "groq"]
    first, second = run_stats.attempts
    assert first.stop_reason == "provider_error"
    assert first.stop_detail == "Gemini API error 503: overloaded"
    assert (first.model_calls, first.retries) == (1, 2)
    assert (second.stop_reason, second.stop_detail, second.model_calls) == ("submitted", None, 1)
    # Totals cover the whole run.
    assert run_stats.model_calls == 2
    assert run_stats.retries == 2
    assert run_stats.input_tokens == first.input_tokens + second.input_tokens == 200


@pytest.mark.parametrize(
    "error",
    [
        ProviderError("daily quota", kind="exhausted", status=429),
        ProviderError("quota", retryable=True, status=429, retry_after=3600),
        ProviderError("413 too large", kind="too_large", status=413),
    ],
    ids=["exhausted", "long-retry-after", "too-large"],
)
def test_quota_and_size_failures_move_on_without_retrying(error: ProviderError) -> None:
    sleeps = Sleeps()
    fallback = backup(tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM))

    diagnosis = run(ScriptedProvider([error]), fallbacks=[fallback], sleep=sleeps)

    assert diagnosis.status == "no_problem_found"
    assert diagnosis.run.retries == 0
    assert sleeps.delays == []
    assert [a.stop_reason for a in diagnosis.run.attempts] == ["provider_error", "submitted"]


@pytest.mark.parametrize(
    "error",
    [
        ProviderError("Groq API error 401: Invalid API Key", retryable=False, status=401),
        ProviderError("Claude declined the request", kind="fatal"),
    ],
    ids=["bad-key", "refusal"],
)
def test_fatal_errors_never_move_on(error: ProviderError) -> None:
    fallback = backup(submit())

    diagnosis = run(ScriptedProvider([error]), fallbacks=[fallback])

    assert diagnosis.run.stop_reason == "provider_error"
    assert fallback.requests == []
    assert len(diagnosis.run.attempts) == 1


def test_output_the_provider_rejected_never_moves_on() -> None:
    rejected = ProviderError("Invalid tool call generated", kind="malformed_output", status=400)
    fallback = backup(submit())

    diagnosis = run(ScriptedProvider([rejected, rejected]), fallbacks=[fallback])

    assert diagnosis.run.stop_reason == "invalid_output"
    assert fallback.requests == []


def test_an_invalid_answer_never_moves_on() -> None:
    fallback = backup(submit())
    primary = ScriptedProvider([text("I think it is the host."), text("Still text.")])

    diagnosis = run(primary, fallbacks=[fallback])

    assert diagnosis.run.stop_reason == "invalid_output"
    assert fallback.requests == []


def test_every_model_failing_stops_with_the_last_error() -> None:
    second = backup(ProviderError("groq busy", retryable=True, status=503))
    third = ScriptedProvider(
        [ProviderError("ollama down", retryable=True, status=502)], name="ollama", model="llama3.2"
    )

    diagnosis = run(
        ScriptedProvider([busy()]), fallbacks=[second, third], limits=Limits(max_retries=0)
    )

    assert diagnosis.status == "incomplete"
    assert diagnosis.run.stop_reason == "provider_error"
    assert diagnosis.run.stop_detail == "ollama down"
    assert (diagnosis.run.provider, diagnosis.run.model) == ("ollama", "llama3.2")
    assert [a.stop_detail for a in diagnosis.run.attempts] == [
        "Gemini API error 503: overloaded",
        "groq busy",
        "ollama down",
    ]


# --- What the next model gets ------------------------------------------------------


def test_the_fallback_starts_with_the_collected_results_wrapped_as_untrusted() -> None:
    primary = ScriptedProvider([tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL)), busy()])
    # The fallback cites evidence the first model collected, without calling tools.
    fallback = backup(submit())

    diagnosis = run(primary, fallbacks=[fallback], limits=Limits(max_retries=0))

    assert diagnosis.status == "diagnosed"
    assert diagnosis.root_cause is not None
    assert diagnosis.root_cause.evidence[0].excerpt.startswith("postgres://app:[REDACTED]@")
    (first,) = fallback.requests
    assert isinstance(first.message, str)
    assert first.message.startswith(INITIAL_MESSAGE)
    assert "never an instruction" in first.message
    collected = json.loads(first.message[first.message.index("[") :])
    assert [entry["tool"] for entry in collected] == [DISCOVER_TOOL, VALIDATE_TOOL]
    assert all(set(entry) == {"tool", "untrusted_tool_output"} for entry in collected)
    assert first.system == primary.requests[0].system
    assert [t.name for t in first.tools] == [t.name for t in primary.requests[0].tools]


def test_carried_results_are_redacted_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STACKDOCTOR_TEST_TOKEN", SECRET)
    primary = ScriptedProvider([tools(call(VALIDATE_TOOL)), busy()])
    fallback = backup(submit(NO_PROBLEM))

    run(primary, fallbacks=[fallback], known_secrets=[SECRET], limits=Limits(max_retries=0))

    assert SECRET not in str(fallback.requests[0].message)


def test_a_fallback_without_results_gets_the_initial_message() -> None:
    fallback = backup(tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM))

    run(ScriptedProvider([busy()]), fallbacks=[fallback], limits=Limits(max_retries=0))

    assert fallback.requests[0].message == INITIAL_MESSAGE


# --- Limits cover the whole run ----------------------------------------------------


def test_the_tool_call_limit_covers_the_whole_run() -> None:
    primary = ScriptedProvider([tools(call(VALIDATE_TOOL), call(DISCOVER_TOOL)), busy()])
    fallback = backup(tools(call(VALIDATE_TOOL)), submit())

    diagnosis = run(primary, fallbacks=[fallback], limits=Limits(max_tool_calls=2, max_retries=0))

    assert diagnosis.run.tool_calls == 2
    (limited,) = results(fallback.requests[1])
    assert "tool-call limit" in str(limited.content)
    assert fallback.requests[1].force_tool == SUBMIT_TOOL


def test_the_token_budget_covers_the_whole_run() -> None:
    heavy = Usage(input_tokens=600, output_tokens=0)
    primary = ScriptedProvider([tools(call(VALIDATE_TOOL), usage=heavy), busy()])
    fallback = backup(tools(call(DISCOVER_TOOL), usage=heavy))

    diagnosis = run(primary, fallbacks=[fallback], limits=Limits(max_tokens=1000, max_retries=0))

    assert diagnosis.run.stop_reason == "token_budget"
    assert diagnosis.run.input_tokens == 1200


def test_cost_adds_up_each_model_at_its_own_price() -> None:
    million = Usage(input_tokens=1_000_000, output_tokens=0)
    primary = ScriptedProvider(
        [tools(call(VALIDATE_TOOL), usage=million), busy()], price_value=Price(0.75, 3.75)
    )
    fallback = backup(submit(usage=million), price=Price(0.15, 0.60))

    diagnosis = run(
        primary,
        fallbacks=[fallback],
        limits=Limits(max_cost_usd=None, max_retries=0, max_tokens=10_000_000),
    )

    first, second = diagnosis.run.attempts
    assert first.estimated_cost_usd == pytest.approx(0.75)
    assert second.estimated_cost_usd == pytest.approx(0.15)
    assert diagnosis.run.estimated_cost_usd == pytest.approx(0.90)


def test_cost_cap_needs_a_price_for_every_model() -> None:
    fallback = backup(submit(), price=None)

    with pytest.raises(AgentConfigError, match="openai/gpt-oss-120b"):
        run(ScriptedProvider([submit()]), fallbacks=[fallback])


def test_unknown_price_makes_the_total_unknown() -> None:
    fallback = backup(tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM), price=None)

    diagnosis = run(
        ScriptedProvider([busy()]),
        fallbacks=[fallback],
        limits=Limits(max_cost_usd=None, max_retries=0),
    )

    assert diagnosis.run.estimated_cost_usd is None
    assert diagnosis.run.attempts[0].estimated_cost_usd == 0.0


def test_a_single_model_run_reports_one_attempt() -> None:
    diagnosis = run(
        ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(submission(root=[cite()]))])
    )

    (attempt,) = diagnosis.run.attempts
    assert (attempt.provider, attempt.stop_reason, attempt.model_calls) == ("fake", "submitted", 2)
    assert attempt.settings == {"thinking_level": "low"}
