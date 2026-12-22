"""The agent loop, driven by a scripted fake provider against an in-process MCP server."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from agent_fakes import (
    DATABASE_URL,
    FAULTS_DIR,
    ScriptedProvider,
    Sleeps,
    call,
    cite,
    never_answers,
    results,
    run,
    submission,
    submit,
    text,
    tools,
)
from stackdoctor.agent import loop, providers
from stackdoctor.agent.diagnosis import SUBMIT_TOOL
from stackdoctor.agent.loop import (
    DISCOVER_TOOL,
    RUNTIME_TOOL,
    VALIDATE_TOOL,
    AgentConfigError,
    Limits,
    run_agent,
    server_parameters,
)
from stackdoctor.agent.prompts import LIMIT_REACHED, TEXT_ONLY
from stackdoctor.agent.providers.base import Price, ProviderError, ToolCall, Usage
from stackdoctor.discovery import RunResult
from stackdoctor.mcp_server import create_server
from stackdoctor.models import ValidationReport

URL_EXCERPT = "postgres://app:[REDACTED]@postgress:5432/app"


def offered(provider: ScriptedProvider) -> list[str]:
    return [spec.name for spec in provider.requests[0].tools]


# --- The normal path ------------------------------------------------------------


def test_tool_call_then_supported_diagnosis() -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert diagnosis.project == "stackdoctor-fault-unknown-host"
    assert diagnosis.root_cause is not None
    (ref,) = diagnosis.root_cause.evidence
    assert (ref.item, ref.path, ref.excerpt) == ("config", tuple(DATABASE_URL), URL_EXCERPT)
    assert [item.id for item in diagnosis.evidence] == ["config"]
    assert diagnosis.suggested_fix == "Rename the host in DATABASE_URL to postgres."
    assert diagnosis.unsupported == ()
    stats = diagnosis.run
    assert (stats.tool_calls, stats.model_calls, stats.retries, stats.repairs) == (1, 2, 0, 0)
    # Thinking tokens are reported separately and billed as output.
    assert (stats.input_tokens, stats.output_tokens, stats.thinking_tokens) == (200, 40, 14)
    assert stats.estimated_cost_usd == pytest.approx((200 * 0.75 + 54 * 3.75) / 1_000_000)
    assert stats.stop_reason == "submitted"
    assert stats.settings == {"thinking_level": "low"}


def test_tool_results_are_wrapped_as_untrusted_and_echo_the_call() -> None:
    validate = call(VALIDATE_TOOL, {"project_dir": "/etc"}, id="abc")
    provider = ScriptedProvider([tools(validate), submit()])

    run(provider)

    (result,) = results(provider.requests[1])
    assert result.call is validate
    assert set(result.content) == {"untrusted_tool_output"}
    output = result.content["untrusted_tool_output"]
    assert isinstance(output, dict)
    # The loop chose the project; the model's project_dir was ignored.
    assert output["project"] == "stackdoctor-fault-unknown-host"
    first = provider.requests[0].message
    assert isinstance(first, str)
    assert first.startswith("Diagnose")


def test_discover_tool_provides_config_evidence() -> None:
    provider = ScriptedProvider([tools(call(DISCOVER_TOOL)), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert [item.id for item in diagnosis.evidence] == ["config"]


def test_no_problem_found() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), submit({"status": "no_problem_found", "findings": []})]
    )

    diagnosis = run(provider, FAULTS_DIR.parent / "basic")

    assert diagnosis.status == "no_problem_found"
    assert diagnosis.root_cause is None
    assert diagnosis.evidence == ()


def test_tool_errors_are_returned_to_the_model() -> None:
    failure = RunResult(1, "", "no configuration file provided")
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(), submit()])

    diagnosis = run(provider, result=failure)

    (result,) = results(provider.requests[1])
    output = result.content["untrusted_tool_output"]
    assert isinstance(output, dict)
    assert "no configuration file provided" in str(output["error"])
    # Nothing was collected, so the citation cannot resolve and is flagged
    # after one repair.
    assert diagnosis.status == "unsupported"
    assert diagnosis.run.repairs == 1


# --- Which tools are offered ----------------------------------------------------


def test_live_tool_is_not_offered_without_live() -> None:
    provider = ScriptedProvider([tools(call(RUNTIME_TOOL)), submit(), submit()])

    run(provider)

    assert offered(provider) == [DISCOVER_TOOL, VALIDATE_TOOL, SUBMIT_TOOL]
    (result,) = results(provider.requests[1])
    assert "Unknown tool 'inspect_compose_runtime'" in str(result.content["error"])


def test_live_tool_is_hidden_even_if_the_server_offers_it() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), submit({"status": "no_problem_found", "findings": []})]
    )

    run(provider, live=False, live_tools=True)

    assert RUNTIME_TOOL not in offered(provider)


def test_live_tool_is_offered_with_live() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), submit({"status": "no_problem_found", "findings": []})]
    )

    run(provider, live=True)

    assert offered(provider) == [DISCOVER_TOOL, VALIDATE_TOOL, RUNTIME_TOOL, SUBMIT_TOOL]


def test_tool_specs_hide_the_argument_list() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), submit({"status": "no_problem_found", "findings": []})]
    )

    run(provider)

    for spec in provider.requests[0].tools[:-1]:
        assert "Args:" not in spec.description
        assert spec.parameters == {"type": "object", "properties": {}}


# --- Limits ---------------------------------------------------------------------


def test_tool_call_limit_forces_a_submission() -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), tools(call(VALIDATE_TOOL)), submit()])

    diagnosis = run(provider, limits=Limits(max_tool_calls=2))

    assert diagnosis.status == "diagnosed"
    assert diagnosis.run.tool_calls == 2
    assert [request.force_tool for request in provider.requests] == [None, None, SUBMIT_TOOL]


def test_parallel_calls_beyond_the_limit_are_not_run() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL, id="1"), call(DISCOVER_TOOL, id="2")), submit()]
    )

    diagnosis = run(provider, limits=Limits(max_tool_calls=1))

    first, second = results(provider.requests[1])
    assert "untrusted_tool_output" in first.content
    assert second.content == {"error": LIMIT_REACHED}
    assert diagnosis.run.tool_calls == 1


def test_ignoring_the_forced_submission_stops_the_run() -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), tools(call(VALIDATE_TOOL))])

    diagnosis = run(provider, limits=Limits(max_tool_calls=1))

    assert diagnosis.status == "incomplete"
    assert diagnosis.run.stop_reason == "tool_call_limit"
    assert diagnosis.run.tool_calls == 1


def test_wall_clock_timeout() -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), never_answers])

    diagnosis = run(provider, limits=Limits(timeout_seconds=0.2))

    assert diagnosis.status == "incomplete"
    assert diagnosis.run.stop_reason == "timeout"
    assert diagnosis.run.tool_calls == 1
    # What was collected before the timeout is still reported.
    assert diagnosis.project == "stackdoctor-fault-unknown-host"


def test_token_budget() -> None:
    big = Usage(input_tokens=900, output_tokens=200)
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL), usage=big), submit()])

    diagnosis = run(provider, limits=Limits(max_tokens=1_000))

    assert diagnosis.status == "incomplete"
    assert diagnosis.run.stop_reason == "token_budget"
    assert diagnosis.run.tool_calls == 0


def test_cost_cap() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), submit()], price_value=Price(1_000.0, 1_000.0)
    )

    diagnosis = run(provider, limits=Limits(max_cost_usd=0.05))

    assert diagnosis.run.stop_reason == "cost_cap"
    assert diagnosis.run.estimated_cost_usd == pytest.approx(0.127)


def test_a_valid_submission_is_kept_even_if_it_crossed_the_budget() -> None:
    big = Usage(input_tokens=5_000)
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(usage=big)])

    diagnosis = run(provider, limits=Limits(max_tokens=1_000))

    assert diagnosis.status == "diagnosed"


def test_cost_cap_needs_a_known_price() -> None:
    provider = ScriptedProvider([submit()], price_value=None)

    with pytest.raises(AgentConfigError, match="price"):
        run(provider)


def test_unknown_price_without_a_cost_cap() -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit()], price_value=None)

    diagnosis = run(provider, limits=Limits(max_cost_usd=None))

    assert diagnosis.status == "diagnosed"
    assert diagnosis.run.estimated_cost_usd is None


@pytest.mark.parametrize(
    "limits",
    [
        {"max_tool_calls": 0},
        {"timeout_seconds": 0},
        {"max_tokens": 0},
        {"max_retries": -1},
        {"max_cost_usd": 0},
    ],
)
def test_limits_must_be_positive(limits: dict[str, Any]) -> None:
    with pytest.raises(AgentConfigError):
        Limits(**limits)


# --- Retries --------------------------------------------------------------------


def test_rate_limits_and_server_errors_are_retried_with_backoff() -> None:
    sleeps = Sleeps()
    provider = ScriptedProvider(
        [
            ProviderError("rate limited", retryable=True, status=429, retry_after=7.0),
            ProviderError("unavailable", retryable=True, status=503),
            tools(call(VALIDATE_TOOL)),
            submit(),
        ]
    )

    diagnosis = run(provider, sleep=sleeps)

    assert diagnosis.status == "diagnosed"
    assert diagnosis.run.retries == 2
    assert diagnosis.run.model_calls == 2
    first, second = sleeps.delays
    assert first == 7.0  # Retry-After wins over the shorter backoff
    assert 1.0 <= second <= 2.0  # base 1 s, doubled, with jitter in [0.5, 1]


def test_backoff_is_capped() -> None:
    sleeps = Sleeps()
    errors = [ProviderError("busy", retryable=True, status=500, retry_after=5.0) for _ in range(3)]
    provider = ScriptedProvider(
        [
            *errors,
            tools(call(VALIDATE_TOOL)),
            submit({"status": "no_problem_found", "findings": []}),
        ]
    )

    run(provider, sleep=sleeps, limits=Limits(backoff_seconds=4.0, max_backoff_seconds=5.0))

    assert sleeps.delays[0] == 5.0  # Retry-After, within the cap
    assert all(delay <= 5.0 for delay in sleeps.delays)
    assert len(sleeps.delays) == 3


def test_a_wait_longer_than_the_cap_is_not_retried() -> None:
    # A daily quota, for example: sleeping for the cap would only fail again.
    sleeps = Sleeps()
    provider = ScriptedProvider(
        [ProviderError("quota", retryable=True, status=429, retry_after=999)]
    )

    diagnosis = run(provider, sleep=sleeps, limits=Limits(max_backoff_seconds=5.0))

    assert diagnosis.run.stop_reason == "provider_error"
    assert diagnosis.run.retries == 0
    assert sleeps.delays == []


@pytest.mark.parametrize("kind", ["exhausted", "too_large", "fatal"])
def test_only_transient_errors_are_retried(kind: Any) -> None:
    provider = ScriptedProvider([ProviderError("no", kind=kind, status=429)])

    diagnosis = run(provider)

    assert diagnosis.run.stop_reason == "provider_error"
    assert diagnosis.run.retries == 0
    assert len(provider.requests) == 1


def test_error_kinds() -> None:
    assert ProviderError("x", retryable=True).kind == "transient"
    assert ProviderError("x", retryable=False).kind == "fatal"
    assert ProviderError("x").kind == "fatal"
    assert ProviderError("x", kind="exhausted").retryable is False
    assert ProviderError("x", kind="transient").retryable is True


def test_retries_are_bounded() -> None:
    errors = [ProviderError("busy", retryable=True, status=503) for _ in range(4)]
    provider = ScriptedProvider(list(errors))

    diagnosis = run(provider, limits=Limits(max_retries=3))

    assert diagnosis.status == "incomplete"
    assert diagnosis.run.stop_reason == "provider_error"
    assert diagnosis.run.retries == 3
    assert len(provider.requests) == 4


def test_client_errors_are_not_retried() -> None:
    provider = ScriptedProvider([ProviderError("bad request", retryable=False, status=400)])

    diagnosis = run(provider)

    assert diagnosis.run.stop_reason == "provider_error"
    assert diagnosis.run.retries == 0
    assert diagnosis.run.stop_detail == "bad request"


# --- Malformed output and repairs -----------------------------------------------


def test_malformed_submission_gets_one_repair() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), submit({"findings": "not a list"}), submit()]
    )

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert diagnosis.run.repairs == 1
    repair = provider.requests[2]
    assert repair.force_tool == SUBMIT_TOOL
    (result,) = results(repair)
    message = str(result.content["error"])
    assert "status: Field required" in message
    assert "findings:" in message
    assert "not a list" not in message  # submitted values are never echoed


def test_malformed_twice_stops() -> None:
    bad: dict[str, JsonValue] = {"status": "problem_found", "findings": []}  # no root cause
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(bad), submit(bad)])

    diagnosis = run(provider)

    assert diagnosis.status == "incomplete"
    assert diagnosis.run.stop_reason == "invalid_output"
    assert "root_cause" in (diagnosis.run.stop_detail or "")


def test_inconsistent_no_problem_submission_is_malformed() -> None:
    bad = submission()
    bad["status"] = "no_problem_found"
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(bad), submit(bad)])

    diagnosis = run(provider)

    assert diagnosis.run.stop_reason == "invalid_output"


def test_text_answer_is_asked_to_submit() -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), text("It is the host."), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert provider.requests[2].message == TEXT_ONLY
    assert provider.requests[2].force_tool == SUBMIT_TOOL


def test_text_answers_twice_stop() -> None:
    provider = ScriptedProvider([text("Probably the host."), text("Still the host.")])

    diagnosis = run(provider)

    assert diagnosis.run.stop_reason == "invalid_output"


def test_calling_other_tools_when_asked_to_submit_stops() -> None:
    provider = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), text("Done."), tools(call(VALIDATE_TOOL))]
    )

    diagnosis = run(provider)

    assert diagnosis.run.stop_reason == "invalid_output"
    assert diagnosis.run.tool_calls == 1


def test_malformed_submission_call_gets_the_repair_turn() -> None:
    # A provider reports a call it could not decode with `error` set; every
    # provider does it the same way.
    broken = ToolCall(SUBMIT_TOOL, {}, id="c1", error="arguments are not valid JSON")
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), tools(broken), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert diagnosis.run.repairs == 1
    repair = results(provider.requests[2])[0]
    assert "arguments are not valid JSON" in str(repair.content)
    assert provider.requests[2].force_tool == SUBMIT_TOOL


def test_malformed_submission_call_twice_stops() -> None:
    broken = ToolCall(SUBMIT_TOOL, {}, id="c1", error="arguments are not valid JSON")
    provider = ScriptedProvider([tools(broken), tools(broken)])

    diagnosis = run(provider)

    assert diagnosis.run.stop_reason == "invalid_output"
    assert "not valid JSON" in (diagnosis.run.stop_detail or "")


def test_malformed_tool_call_is_reported_not_run() -> None:
    broken = ToolCall(VALIDATE_TOOL, {}, id="c1", error="arguments are not a JSON object")
    provider = ScriptedProvider(
        [
            tools(broken),
            tools(call(VALIDATE_TOOL)),
            submit({"status": "no_problem_found", "findings": []}),
        ]
    )

    diagnosis = run(provider)

    assert diagnosis.status == "no_problem_found"
    # A call that was not run is not counted as a tool call.
    assert diagnosis.run.tool_calls == 1
    (result,) = results(provider.requests[1])
    assert result.content == {"error": "Not run: arguments are not a JSON object"}


def test_calls_to_unknown_tools_are_not_counted() -> None:
    provider = ScriptedProvider([tools(call("json")), tools(call(VALIDATE_TOOL)), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert diagnosis.run.tool_calls == 1
    (result,) = results(provider.requests[1])
    assert "Unknown tool 'json'" in str(result.content["error"])


def test_a_model_that_never_makes_a_valid_call_stops_at_the_turn_limit() -> None:
    limits = Limits(max_tool_calls=2)
    provider = ScriptedProvider([tools(call("json"))] * (2 + loop.EXTRA_TURNS))

    diagnosis = run(provider, limits=limits)

    assert diagnosis.run.stop_reason == "turn_limit"
    assert diagnosis.run.tool_calls == 0
    assert diagnosis.run.model_calls == 2 + loop.EXTRA_TURNS


def test_output_the_provider_rejected_gets_the_repair_turn() -> None:
    rejected = ProviderError("attempted to call tool 'json'", kind="malformed_output", status=400)
    provider = ScriptedProvider([rejected, tools(call(VALIDATE_TOOL)), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert diagnosis.run.repairs == 1
    assert diagnosis.run.retries == 0
    first, second = (request.message for request in provider.requests[:2])
    assert isinstance(first, str) and isinstance(second, str)
    # The same message, with what went wrong and the exact tool names.
    note = second.removeprefix(first + "\n\n")
    assert note != second
    assert "rejected by the provider" in note
    assert "attempted to call tool 'json'" in note
    for name in (DISCOVER_TOOL, VALIDATE_TOOL, SUBMIT_TOOL):
        assert name in note


def test_rejected_reply_to_tool_results_repeats_them_with_a_note() -> None:
    rejected = ProviderError("attempted to call tool ''", kind="malformed_output", status=400)
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL, id="v")), rejected, submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert (diagnosis.run.tool_calls, diagnosis.run.repairs) == (1, 1)
    (sent,) = results(provider.requests[1])
    (repeated,) = results(provider.requests[2])
    assert repeated.call == sent.call
    note = repeated.content["note"]
    assert {**sent.content, "note": note} == repeated.content
    assert "attempted to call tool ''" in str(note)
    assert SUBMIT_TOOL in str(note)


def test_output_rejected_twice_stops_without_retrying() -> None:
    rejected = ProviderError("Invalid tool call generated", kind="malformed_output", status=400)
    sleeps = Sleeps()
    provider = ScriptedProvider([rejected, rejected])

    diagnosis = run(provider, sleep=sleeps)

    assert diagnosis.run.stop_reason == "invalid_output"
    assert "Invalid tool call generated" in (diagnosis.run.stop_detail or "")
    assert sleeps.delays == []


def test_other_calls_next_to_a_rejected_submission_are_not_run() -> None:
    turn = tools(call(VALIDATE_TOOL, id="v"), call(SUBMIT_TOOL, {"status": "x"}, id="s"))
    provider = ScriptedProvider([turn, submit()])

    run(provider)

    first, second = results(provider.requests[1])
    assert "Not run" in str(first.content["error"])
    assert "not accepted" in str(second.content["error"])


# --- Evidence references --------------------------------------------------------


def test_unknown_evidence_item_is_repaired_then_flagged() -> None:
    bad = submission(root=[cite("inspect:db", ["state"])], findings=[[cite()]])
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(bad), submit(bad)])

    diagnosis = run(provider)

    assert diagnosis.status == "unsupported"
    assert diagnosis.root_cause is None
    (claim,) = diagnosis.unsupported
    assert claim.kind == "root_cause"
    assert claim.problems == (
        "evidence item 'inspect:db' was not returned by any tool in this run",
    )
    # The finding whose citation resolves is kept as supported.
    (finding,) = diagnosis.findings
    assert finding.evidence[0].excerpt == URL_EXCERPT
    (result,) = results(provider.requests[2])
    assert "inspect:db" in str(result.content["error"])


def test_repaired_citation_is_accepted() -> None:
    bad = submission(root=[cite("config", ["services", "api", "environment", "MISSING"])])
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(bad), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "diagnosed"
    assert diagnosis.unsupported == ()
    assert diagnosis.run.repairs == 1


def test_citations_before_any_tool_call_do_not_resolve() -> None:
    provider = ScriptedProvider([submit(), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "unsupported"
    assert diagnosis.evidence == ()
    assert {claim.kind for claim in diagnosis.unsupported} == {"root_cause", "finding"}


def test_list_indexes_written_as_strings_resolve() -> None:
    network = cite("config", ["services", "api", "networks", "0"])
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(submission(root=[network]))])

    diagnosis = run(provider)

    assert diagnosis.root_cause is not None
    (ref,) = diagnosis.root_cause.evidence
    assert (ref.path, ref.excerpt) == (("services", "api", "networks", 0), "default")


def test_broad_citations_are_flagged() -> None:
    image = cite("config", ["services", "postgres", "image"])
    broad = submission(findings=[[image], [cite("config", ["services"])]])
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(broad), submit(broad)])

    diagnosis = run(provider)

    assert [finding.evidence[0].excerpt for finding in diagnosis.findings] == ["postgres:17-alpine"]
    (claim,) = diagnosis.unsupported
    assert "too broad" in claim.problems[0]


def test_model_text_is_redacted() -> None:
    secret = "SD_FAKE_SENTINEL_MODEL_ECHO_0901"
    provider = ScriptedProvider(
        [
            tools(call(VALIDATE_TOOL)),
            submit(submission(summary=f"password is {secret}", fix=f"use {secret}")),
        ]
    )

    diagnosis = run(provider, known_secrets=[secret])

    assert secret not in diagnosis.model_dump_json()


def test_a_known_secret_is_hidden_in_cited_evidence() -> None:
    # Any value of the fixture project will do: here, an image name.
    path = ["services", "postgres", "image"]
    answer = submission(findings=[[cite("config", path)]])
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(answer)])

    diagnosis = run(provider, known_secrets=["postgres:17-alpine"])

    assert "postgres:17-alpine" not in diagnosis.model_dump_json()
    assert [f.evidence[0].excerpt for f in diagnosis.findings] == ["[REDACTED]"]


# --- Starting the server --------------------------------------------------------


def test_server_parameters(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("STACKDOCTOR_GEMINI_API_KEY", "SD_FAKE_SENTINEL_GEMINI_KEY_0901")
    monkeypatch.setenv("GEMINI_API_KEY", "SD_FAKE_SENTINEL_GEMINI_KEY_0902")
    monkeypatch.setenv("GROQ_API_KEY", "SD_FAKE_SENTINEL_GROQ_KEY_0905")
    monkeypatch.setenv("COMPOSE_PROFILES", "debug")

    static = server_parameters(tmp_path, live=False, timeout=30)
    live = server_parameters(tmp_path, live=True, probe=True)

    assert static.args == [
        "-P",
        "-m",
        "stackdoctor",
        "mcp",
        "--root",
        str(tmp_path),
        "--log-level",
        "WARNING",
        "--timeout",
        "30",
        "--no-live-tools",
    ]
    assert live.args[-1] == "--allow-probes"
    assert "--no-live-tools" not in live.args
    assert static.env is not None
    assert "STACKDOCTOR_GEMINI_API_KEY" not in static.env
    assert "GEMINI_API_KEY" not in static.env
    assert "GROQ_API_KEY" not in static.env
    assert static.env["COMPOSE_PROFILES"] == "debug"
    with pytest.raises(AgentConfigError, match="probe requires live"):
        server_parameters(tmp_path, live=False, probe=True)


def test_server_never_gets_any_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    named = "MY_GATEWAY_TOKEN"
    for variable in (*providers.key_variables(), named):
        monkeypatch.setenv(variable, "SD_FAKE_SENTINEL_KEY_0903")

    parameters = server_parameters(tmp_path, live=False, key_variables=[named])

    assert parameters.env is not None
    assert "SD_FAKE_SENTINEL_KEY_0903" not in parameters.env.values()
    for spec in providers.PROVIDER_SPECS.values():
        assert set(spec.key_variables) <= set(providers.key_variables())
    # Never read, but still removed: a key exported under a standard name
    # for other tools must not reach the server either.
    assert {"GEMINI_API_KEY", "GROQ_API_KEY"} <= set(providers.key_variables())
    assert not {"GEMINI_API_KEY", "GROQ_API_KEY"} & {
        name for spec in providers.PROVIDER_SPECS.values() for name in spec.key_variables
    }


def test_compose_files_reach_every_tool_call() -> None:
    compose_dir = FAULTS_DIR / "unknown-host"
    seen: list[dict[str, Any]] = []

    def runner(args: Any, *, cwd: Path, timeout: float) -> RunResult:
        seen.append({"args": list(args)})
        return RunResult(0, (compose_dir / "config.json").read_text(encoding="utf-8"), "")

    server = create_server([compose_dir], runner=runner)
    provider = ScriptedProvider(
        [
            tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL)),
            submit({"status": "no_problem_found", "findings": []}),
        ]
    )

    asyncio.run(
        run_agent(
            provider,
            server,
            project_dir=str(compose_dir),
            compose_files=[str(compose_dir / "compose.yaml")],
            known_secrets=(),
        )
    )

    # Two tool calls. Each reads the project, then asks whether it uses profiles,
    # because this example has a host that matches nothing.
    assert [entry["args"][4:] for entry in seen] == [
        ["config", "--format", "json"],
        ["config", "--profiles"],
    ] * 2
    for entry in seen:
        assert entry["args"][entry["args"].index("-f") + 1].endswith("compose.yaml")


def test_runs_against_the_real_server_over_stdio(tmp_path: Path) -> None:
    # No tool call, so no Docker is needed: this checks the subprocess,
    # the stdio transport and the server's tool list.
    provider = ScriptedProvider(
        [
            submit({"status": "no_problem_found", "findings": []}),
            submit({"status": "no_problem_found", "findings": []}),
        ]
    )

    diagnosis = asyncio.run(
        run_agent(
            provider,
            server_parameters(tmp_path, live=False),
            project_dir=str(tmp_path),
            limits=Limits(timeout_seconds=60),
            known_secrets=(),
        )
    )

    # The run reached the model, so the server started; without a tool call
    # "no problem" is not accepted.
    assert diagnosis.run.stop_reason == "invalid_output"
    assert offered(provider) == [DISCOVER_TOOL, VALIDATE_TOOL, SUBMIT_TOOL]


@pytest.mark.parametrize("planted", ["stackdoctor/__init__.py", "secrets.py", "mcp.py"])
def test_python_files_of_the_project_are_never_run(
    planted: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `diagnose` is normally started inside the project, which is untrusted.
    module = tmp_path / planted
    module.parent.mkdir(exist_ok=True)
    marker = tmp_path / "was-run"
    module.write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    diagnosis = asyncio.run(
        run_agent(
            ScriptedProvider(
                [
                    submit({"status": "no_problem_found", "findings": []}),
                    submit({"status": "no_problem_found", "findings": []}),
                ]
            ),
            server_parameters(tmp_path, live=False),
            project_dir=str(tmp_path),
            limits=Limits(timeout_seconds=60),
            known_secrets=(),
        )
    )

    assert not marker.exists()
    # The run reached the model, so the server started; without a tool call
    # "no problem" is not accepted.
    assert diagnosis.run.stop_reason == "invalid_output"


def test_server_that_cannot_start(tmp_path: Path) -> None:
    from mcp import StdioServerParameters

    provider = ScriptedProvider([])
    missing = StdioServerParameters(command=str(tmp_path / "no-such-server"))

    diagnosis = asyncio.run(
        run_agent(provider, missing, project_dir=str(tmp_path), known_secrets=())
    )

    assert diagnosis.status == "incomplete"
    assert diagnosis.run.stop_reason == "server_error"
    assert provider.requests == []


def test_malformed_submission_over_budget_stops() -> None:
    big = Usage(input_tokens=5_000)
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit({"status": "x"}, usage=big)])

    diagnosis = run(provider, limits=Limits(max_tokens=1_000))

    assert diagnosis.run.stop_reason == "token_budget"
    assert diagnosis.run.repairs == 0


def test_unparsable_tool_output_is_not_collected_as_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken:
        @staticmethod
        def model_validate(data: object) -> ValidationReport:
            return ValidationReport.model_validate({})

    monkeypatch.setattr(loop, "ValidationReport", Broken)
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(), submit()])

    diagnosis = run(provider)

    assert diagnosis.status == "unsupported"
    assert diagnosis.evidence == ()


@pytest.mark.parametrize("nested", [False, True])
def test_server_failures_inside_task_groups(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, nested: bool
) -> None:
    async def fail(self: object) -> None:
        error: Exception = ExceptionGroup("startup", [OSError("spawn failed")])
        raise ExceptionGroup("outer", [error]) if nested else error

    monkeypatch.setattr(loop._Run, "investigate", fail)

    diagnosis = run(ScriptedProvider([]))

    assert diagnosis.run.stop_reason == "server_error"
    assert diagnosis.run.stop_detail == "the MCP server could not be used: spawn failed"


def test_other_task_group_failures_are_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(self: object) -> None:
        raise ExceptionGroup("bug", [ValueError("a bug")])

    monkeypatch.setattr(loop._Run, "investigate", fail)

    with pytest.raises(ExceptionGroup):
        run(ScriptedProvider([]))
