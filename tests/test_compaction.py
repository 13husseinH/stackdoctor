"""Keeping requests within a provider's size limit without losing citable evidence."""

import json

import pytest
from pydantic import JsonValue

from agent_fakes import (
    UNKNOWN_HOST,
    ScriptedProvider,
    Step,
    call,
    cite,
    results,
    run,
    submission,
    submit,
    tools,
)
from stackdoctor.agent import compaction
from stackdoctor.agent.loop import DISCOVER_TOOL, VALIDATE_TOOL, Limits
from stackdoctor.agent.providers.base import ProviderError, Usage
from stackdoctor.discovery import RunResult

NO_USAGE = Usage()
# The system prompt and tool specs come to about 1600 estimated tokens; the
# discover + validate results of this configuration to about 5900, or 1700
# with strings shortened to 800 characters.
LONG_NOTES = "lorem ipsum " * 600


def long_config() -> RunResult:
    config = json.loads((UNKNOWN_HOST / "config.json").read_text(encoding="utf-8"))
    config["services"]["api"]["environment"]["STARTUP_NOTES"] = LONG_NOTES
    return RunResult(0, json.dumps(config), "")


def test_shorten_keeps_every_key_list_item_and_identifier() -> None:
    value: JsonValue = {
        "id": "x" * 500,
        "evidence": [{"item": "y" * 500, "data": {"logs": "z" * 500}}, "w" * 500, 7, None],
    }

    short = compaction.shorten(value, 10)

    assert isinstance(short, dict)
    assert short["id"] == "x" * 500
    evidence = short["evidence"]
    assert isinstance(evidence, list)
    assert len(evidence) == 4
    assert evidence[0] == {"item": "y" * 500, "data": {"logs": "zzzzzzzzzz…[truncated 490 chars]"}}
    assert evidence[1] == "wwwwwwwwww…[truncated 490 chars]"
    assert evidence[2:] == [7, None]


def test_fit_returns_results_unchanged_when_they_fit() -> None:
    results_: list[JsonValue] = [{"a": "short"}]

    assert compaction.fit(results_, 100) == results_


def test_fit_shortens_just_enough() -> None:
    results_: list[JsonValue] = [{"logs": "x" * 3000}]

    fitted = compaction.fit(results_, 400)

    assert fitted is not None
    assert compaction.estimate_tokens(fitted) <= 400
    first = fitted[0]
    assert isinstance(first, dict)
    assert str(first["logs"]).startswith("x" * 800)


def test_fit_gives_up_when_even_short_strings_do_not_fit() -> None:
    results_: list[JsonValue] = [{f"key{i}": "x" for i in range(500)}]

    assert compaction.fit(results_, 50) is None


def test_estimate_is_conservative() -> None:
    assert compaction.estimate_tokens("x" * 300) == 101
    assert compaction.estimate_tokens({"a": 1}) == len('{"a": 1}') // 3 + 1


# --- In the loop -------------------------------------------------------------------


def limited(limit: int, *steps: Step) -> ScriptedProvider:
    return ScriptedProvider(list(steps), name="groq", max_request_tokens=limit)


def test_tool_results_are_compacted_and_citations_still_resolve() -> None:
    provider = limited(
        3400,
        tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL), usage=NO_USAGE),
        submit(submission(root=[cite()]), usage=NO_USAGE),
    )

    diagnosis = run(provider, result=long_config())

    sent = results(provider.requests[1])
    assert all(result.content.get("note") == compaction.NOTE for result in sent)
    assert all("untrusted_tool_output" in result.content for result in sent)
    assert LONG_NOTES not in str([r.content for r in sent])
    assert "[truncated" in str([r.content for r in sent])
    assert compaction.estimate_tokens([dict(r.content) for r in sent]) <= 3400
    assert diagnosis.status == "diagnosed"
    assert diagnosis.root_cause is not None
    # The excerpt comes from the full local evidence, not the shortened copy.
    assert diagnosis.root_cause.evidence[0].excerpt == (
        "postgres://app:[REDACTED]@postgress:5432/app"
    )


def test_results_that_fit_are_sent_unchanged() -> None:
    provider = limited(100_000, tools(call(VALIDATE_TOOL), usage=NO_USAGE), submit(usage=NO_USAGE))

    run(provider)

    (result,) = results(provider.requests[1])
    assert "note" not in result.content


def test_results_that_cannot_fit_stop_the_run_as_too_large() -> None:
    # About 1000 tokens are left after the system prompt and tools; even the
    # shortest strings leave the results at about 1140.
    provider = limited(2600, tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL), usage=NO_USAGE))

    diagnosis = run(provider, result=long_config())

    assert diagnosis.run.stop_reason == "provider_error"
    assert "do not fit the groq request limit of 2600 tokens" in (diagnosis.run.stop_detail or "")


def test_a_larger_fallback_takes_over_when_results_cannot_fit() -> None:
    small = limited(1200, tools(call(VALIDATE_TOOL), usage=NO_USAGE))
    large = ScriptedProvider([submit()], name="gemini")

    diagnosis = run(small, fallbacks=[large])

    assert diagnosis.status == "diagnosed"
    assert [a.provider for a in diagnosis.run.attempts] == ["groq", "gemini"]
    assert "untrusted_tool_output" in str(large.requests[0].message)


def test_the_handover_is_compacted_for_a_small_fallback() -> None:
    primary = ScriptedProvider(
        [
            tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL)),
            ProviderError("busy", retryable=True, status=503),
        ]
    )
    small = limited(3500, submit(submission(root=[cite()]), usage=NO_USAGE))

    diagnosis = run(primary, fallbacks=[small], limits=Limits(max_retries=0), result=long_config())

    message = small.requests[0].message
    assert isinstance(message, str)
    assert compaction.NOTE in message
    assert LONG_NOTES not in message
    assert compaction.estimate_tokens(message) <= 3500
    assert diagnosis.status == "diagnosed"


def test_a_handover_that_cannot_fit_stops_the_run() -> None:
    primary = ScriptedProvider(
        [
            tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL)),
            ProviderError("busy", retryable=True, status=503),
        ]
    )
    tiny = limited(1100, submit())

    diagnosis = run(primary, fallbacks=[tiny], limits=Limits(max_retries=0))

    assert diagnosis.run.stop_reason == "provider_error"
    assert "collected tool results do not fit" in (diagnosis.run.stop_detail or "")
    assert tiny.requests == []


def test_the_providers_own_token_count_sizes_the_conversation() -> None:
    # The provider reports a prompt of 1900 tokens, so only ~100 are left for
    # the next results under a 2000-token limit.
    big = Usage(input_tokens=1900, output_tokens=50)
    provider = limited(2000, tools(call(VALIDATE_TOOL), usage=big))

    diagnosis = run(provider)

    assert diagnosis.run.stop_reason == "provider_error"
    assert "request limit of 2000 tokens" in (diagnosis.run.stop_detail or "")


@pytest.mark.parametrize("limit", [None])
def test_no_limit_means_no_compaction(limit: int | None) -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit()], max_request_tokens=limit)

    run(provider)

    (result,) = results(provider.requests[1])
    assert set(result.content) == {"untrusted_tool_output"}
    assert json.dumps(dict(result.content))


def test_a_handover_that_fits_is_sent_unchanged() -> None:
    primary = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), ProviderError("busy", retryable=True, status=503)]
    )
    roomy = limited(100_000, submit(usage=NO_USAGE))

    run(primary, fallbacks=[roomy], limits=Limits(max_retries=0))

    message = roomy.requests[0].message
    assert isinstance(message, str)
    assert compaction.NOTE not in message
    assert "untrusted_tool_output" in message
