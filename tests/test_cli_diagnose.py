"""Tests for `stackdoctor diagnose`, with a scripted fake provider and no network."""

import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from pydantic import JsonValue
from typer.testing import CliRunner

from agent_fakes import (
    FAULTS_DIR,
    UNKNOWN_HOST,
    ScriptedProvider,
    call,
    cite,
    fixture_server,
    submission,
    submit,
    text,
    tools,
)
from stackdoctor import cli
from stackdoctor.agent import loop, providers
from stackdoctor.agent.diagnosis import Diagnosis
from stackdoctor.agent.loop import VALIDATE_TOOL
from stackdoctor.agent.providers.base import (
    LLMProvider,
    Price,
    ProviderError,
    ProviderUnavailableError,
)
from stackdoctor.discovery import RunResult, discover
from stackdoctor.live import LiveUnavailableError
from stackdoctor.models import ComposeProject

runner = CliRunner(env={"TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "200", "LINES": "50"})
SENTINEL = re.compile(r"SD_FAKE_SENTINEL_[A-Z0-9_]+")
NO_PROBLEM: dict[str, JsonValue] = {"status": "no_problem_found", "findings": []}
# Kept before any test replaces them.
REAL_CREATE_PROVIDER = providers.create_provider


class Setup:
    """Replaces discovery, the provider and the MCP server with test doubles."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        provider: ScriptedProvider | Exception,
        compose_dir: Path = UNKNOWN_HOST,
        fallbacks: Sequence[ScriptedProvider | Exception] = (),
    ) -> None:
        self.provider_args: list[dict[str, Any]] = []
        self.server_args: list[dict[str, Any]] = []
        self.discovered_files: list[list[Path]] = []
        self.agent_args: list[dict[str, Any]] = []
        self.compose_dir = compose_dir
        stdout = (compose_dir / "config.json").read_text(encoding="utf-8")

        def fake_runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            return RunResult(0, stdout, "")

        def fake_discover(
            project_dir: Path, compose_files: Sequence[Path] = (), *, timeout: float = 30
        ) -> ComposeProject:
            self.discovered_files.append(list(compose_files))
            return discover(project_dir, compose_files, runner=fake_runner, timeout=timeout)

        made = [provider, *fallbacks]

        def fake_create_provider(name: str, **kwargs: Any) -> LLMProvider:
            self.provider_args.append({"name": name, **kwargs})
            chosen = made.pop(0) if len(made) > 1 else made[0]
            if isinstance(chosen, Exception):
                raise chosen
            return chosen

        def fake_server_parameters(
            project_dir: Path,
            *,
            live: bool,
            probe: bool = False,
            timeout: float | None = None,
            key_variables: Sequence[str] = (),
        ) -> MCPServer:
            self.server_args.append(
                {
                    "live": live,
                    "probe": probe,
                    "timeout": timeout,
                    "key_variables": list(key_variables),
                }
            )
            return fixture_server(compose_dir, live_tools=live)

        monkeypatch.setattr(cli, "discover", fake_discover)
        monkeypatch.setattr(providers, "create_provider", fake_create_provider)
        monkeypatch.setattr(loop, "server_parameters", fake_server_parameters)
        real_run_agent = loop.run_agent

        async def recording_run_agent(*args: Any, **kwargs: Any) -> Diagnosis:
            self.agent_args.append(kwargs)
            return await real_run_agent(*args, **kwargs)

        monkeypatch.setattr(loop, "run_agent", recording_run_agent)

    def invoke(self, *args: str) -> Any:
        return runner.invoke(cli.app, ["diagnose", str(self.compose_dir), *args])


def diagnosed() -> ScriptedProvider:
    return ScriptedProvider([tools(call(VALIDATE_TOOL)), submit()])


# --- Output and exit codes ------------------------------------------------------


def test_diagnosis_text(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke()

    assert result.exit_code == 0, result.stderr
    out = result.stdout
    assert "Project: stackdoctor-fault-unknown-host" in out
    assert "Diagnosis: the AI's most likely cause; check the citations" in out
    assert "DATABASE_URL names host postgress" in out
    assert (
        "evidence: services.api.environment.DATABASE_URL = "
        "postgres://app:[REDACTED]@postgress:5432/app"
    ) in out
    assert "Suggested fix (not applied)" in out
    assert "Run: fake fake-model (thinking_level low)" in out
    assert "1 tool call, 2 model calls, 0 retries" in out
    assert "tokens: 200 input, 40 output, 14 thinking; estimated cost $0.0004" in out
    assert "stopped: submitted" in out


def test_diagnosis_json(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke("--json")

    assert result.exit_code == 0, result.stderr
    diagnosis = Diagnosis.model_validate_json(result.stdout)
    assert diagnosis.status == "diagnosed"
    assert diagnosis.run.thinking_tokens == 14


def test_no_problem_found_exits_0(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM)])
    setup = Setup(monkeypatch, provider, FAULTS_DIR.parent / "basic")

    result = setup.invoke()

    assert result.exit_code == 0, result.stderr
    assert "Diagnosis: the agent found no problem" in result.stdout


def test_unsupported_diagnosis_exits_5(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = submission(root=[cite("inspect:db", ["state"])])
    setup = Setup(
        monkeypatch, ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(bad), submit(bad)])
    )

    result = setup.invoke()

    assert result.exit_code == cli.EXIT_NO_DIAGNOSIS
    assert "Unsupported claims (their citations or services do not exist)" in result.stdout
    assert "problem: evidence item 'inspect:db' was not returned" in result.stdout


def test_incomplete_run_exits_5(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, ScriptedProvider([text("hmm"), text("still thinking")]))

    result = setup.invoke()

    assert result.exit_code == cli.EXIT_NO_DIAGNOSIS
    assert "Diagnosis: stopped before an answer" in result.stdout
    assert "stopped: invalid_output (the model answered in text" in result.stdout


def test_provider_failure_exits_6(monkeypatch: pytest.MonkeyPatch) -> None:
    failure = ProviderError("Gemini API error 403 PERMISSION_DENIED: denied", retryable=False)
    setup = Setup(monkeypatch, ScriptedProvider([failure]))

    result = setup.invoke()

    assert result.exit_code == cli.EXIT_PROVIDER_UNAVAILABLE
    assert "stopped: provider_error (Gemini API error 403" in result.stdout


def test_unavailable_provider_exits_6(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(
        monkeypatch, ProviderUnavailableError("Set STACKDOCTOR_GEMINI_API_KEY to use it.")
    )

    result = setup.invoke()

    assert result.exit_code == cli.EXIT_PROVIDER_UNAVAILABLE
    assert result.stderr == "Error: Set STACKDOCTOR_GEMINI_API_KEY to use it.\n"
    assert result.stdout == ""


def test_missing_api_key_with_the_real_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())
    monkeypatch.setattr(providers, "create_provider", REAL_CREATE_PROVIDER)
    monkeypatch.delenv("STACKDOCTOR_GEMINI_API_KEY", raising=False)
    # A key under the standard name is never used.
    monkeypatch.setenv("GEMINI_API_KEY", "SD_FAKE_SENTINEL_GEMINI_KEY_0702")

    result = setup.invoke()

    assert result.exit_code == cli.EXIT_PROVIDER_UNAVAILABLE
    assert "Set STACKDOCTOR_GEMINI_API_KEY to use the Gemini provider" in result.stderr
    assert "SD_FAKE_SENTINEL_GEMINI_KEY_0702" not in result.output


def test_missing_sdk_with_the_real_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())
    monkeypatch.setattr(providers, "create_provider", REAL_CREATE_PROVIDER)
    monkeypatch.setitem(sys.modules, "stackdoctor.agent.providers.gemini", None)

    result = setup.invoke()

    assert result.exit_code == cli.EXIT_PROVIDER_UNAVAILABLE
    assert "uv sync --extra gemini" in result.stderr
    assert "pip install" not in result.stderr


def test_discovery_failure_exits_3_without_calling_the_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    setup = Setup(monkeypatch, diagnosed())
    monkeypatch.setattr(cli, "discover", discover)

    result = runner.invoke(cli.app, ["diagnose", str(tmp_path / "missing")])

    assert result.exit_code == cli.EXIT_DISCOVERY_FAILED
    assert setup.provider_args == []


# --- Options ----------------------------------------------------------------------


def test_options_reach_the_provider_and_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM)], price_value=None)
    setup = Setup(monkeypatch, provider)
    monkeypatch.setenv("STACKDOCTOR_MODEL", "gemini-from-env")

    result = setup.invoke(
        "--thinking-level",
        "HIGH",
        "--price-input",
        "1",
        "--price-output",
        "2",
        "--timeout",
        "9",
    )

    assert result.exit_code == 2  # the fake provider ignores --price-*, so the cap refuses
    assert setup.provider_args == [
        {
            "name": "gemini",
            "model": "gemini-from-env",
            "thinking_level": "high",
            "price": Price(1.0, 2.0),
            "base_url": None,
            "api_key_variable": None,
            "max_request_tokens": None,
            "max_output_tokens": None,
        }
    ]
    assert "--no-cost-cap" in result.stderr


def test_model_option_and_no_cost_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM)], price_value=None)
    setup = Setup(monkeypatch, provider)

    result = setup.invoke("--model", "gemini-x", "--no-cost-cap", "--json")

    assert result.exit_code == 0, result.stderr
    assert setup.provider_args[0]["model"] == "gemini-x"
    assert json.loads(result.stdout)["run"]["estimated_cost_usd"] is None


def test_limits_are_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    script = ScriptedProvider([tools(call(VALIDATE_TOOL)), tools(call(VALIDATE_TOOL))])
    setup = Setup(monkeypatch, script)

    result = setup.invoke("--max-tool-calls", "1", "--json")

    assert result.exit_code == cli.EXIT_NO_DIAGNOSIS
    assert json.loads(result.stdout)["run"]["stop_reason"] == "tool_call_limit"


def test_compose_files_reach_discovery_and_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke("-f", "compose.yaml", "--file", str(UNKNOWN_HOST / "compose.yaml"))

    assert result.exit_code == 0, result.stderr
    expected = [(UNKNOWN_HOST / "compose.yaml").resolve()] * 2
    assert setup.discovered_files == [expected]
    assert setup.agent_args[0]["compose_files"] == [str(path) for path in expected]


def test_compose_files_outside_the_project_exit_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    setup = Setup(monkeypatch, diagnosed())
    outside = tmp_path / "compose.yaml"
    outside.write_text("services: {}" + chr(10), encoding="utf-8")

    for name in (str(outside), "../basic/compose.yaml"):
        result = setup.invoke("-f", name)

        assert result.exit_code == 2
        assert "is not inside the project directory" in result.stderr
    assert setup.discovered_files == []
    assert setup.provider_args == []


def test_default_max_time_comes_from_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    setup.invoke()
    setup.invoke("--max-time", "42")

    spec = providers.PROVIDER_SPECS["gemini"]
    first, second = (args["limits"] for args in setup.agent_args)
    assert first.timeout_seconds == spec.max_time_seconds
    assert first.max_backoff_seconds == spec.max_backoff_seconds
    assert second.timeout_seconds == 42


def test_openai_compatible_options_reach_the_provider_and_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke(
        "--provider",
        "openai-compatible",
        "--model",
        "m",
        "--base-url",
        "https://gw.example.com/v1",
        "--api-key-env",
        "MY_GATEWAY_TOKEN",
    )

    assert result.exit_code == 0, result.stderr
    assert setup.provider_args[0]["name"] == "openai-compatible"
    assert setup.provider_args[0]["base_url"] == "https://gw.example.com/v1"
    assert setup.provider_args[0]["api_key_variable"] == "MY_GATEWAY_TOKEN"
    assert setup.server_args[0]["key_variables"] == ["MY_GATEWAY_TOKEN"]
    assert setup.agent_args[0]["secret_variables"] == ["MY_GATEWAY_TOKEN"]


def test_fallbacks_are_created_first_and_reach_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    second = ScriptedProvider([], name="groq", model="openai/gpt-oss-120b")
    third = ScriptedProvider([], name="ollama", model="qwen3:8b", price_value=Price(0, 0))
    setup = Setup(monkeypatch, diagnosed(), fallbacks=[second, third])

    result = setup.invoke("--fallback", "groq:openai/gpt-oss-120b", "--fallback", "OLLAMA:qwen3:8b")

    assert result.exit_code == 0, result.stderr
    assert [(a["name"], a.get("model")) for a in setup.provider_args] == [
        ("gemini", None),
        ("groq", "openai/gpt-oss-120b"),
        ("ollama", "qwen3:8b"),  # split at the first colon only
    ]
    assert setup.provider_args[1]["thinking_level"] == "low"
    assert setup.agent_args[0]["fallbacks"] == [second, third]
    # The run's defaults suit the slowest provider in the chain.
    limits = setup.agent_args[0]["limits"]
    assert (limits.timeout_seconds, limits.max_backoff_seconds) == (600.0, 65.0)


def test_an_unavailable_fallback_exits_6_before_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    missing = ProviderUnavailableError("Set STACKDOCTOR_GROQ_API_KEY to use the Groq provider.")
    setup = Setup(monkeypatch, diagnosed(), fallbacks=[missing])

    result = setup.invoke("--fallback", "groq:openai/gpt-oss-120b")

    assert result.exit_code == cli.EXIT_PROVIDER_UNAVAILABLE
    assert "Set STACKDOCTOR_GROQ_API_KEY" in result.stderr
    assert setup.agent_args == []


@pytest.mark.parametrize(
    "value", ["groq", "groq:", ":model", "openai-compatible:m", "openai:gpt-6-luna"]
)
def test_invalid_fallbacks_exit_2(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke("--fallback", value)

    assert result.exit_code == 2
    assert "is not PROVIDER:MODEL" in result.stderr
    assert setup.provider_args == []


def test_models_tried_are_listed_in_the_text_report(monkeypatch: pytest.MonkeyPatch) -> None:
    failing = ScriptedProvider([ProviderError("Gemini API error 503: busy", kind="exhausted")])
    answering = ScriptedProvider(
        [tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM)], name="groq", model="openai/gpt-oss-120b"
    )
    setup = Setup(monkeypatch, failing, fallbacks=[answering])

    result = setup.invoke("--fallback", "groq:openai/gpt-oss-120b")

    assert result.exit_code == 0, result.stderr
    assert "Run: groq openai/gpt-oss-120b" in result.stdout
    assert "models tried, in order:" in result.stdout
    assert (
        "fake fake-model: 0 model calls, stopped: provider_error (Gemini API error 503: busy)"
        in result.stdout
    )
    assert "groq openai/gpt-oss-120b: 2 model calls, stopped: submitted" in result.stdout


def test_max_request_tokens_reaches_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke("--provider", "groq", "--max-request-tokens", "4000")

    assert result.exit_code == 0, result.stderr
    assert setup.provider_args[0]["max_request_tokens"] == 4000


def test_max_output_tokens_reaches_every_model(monkeypatch: pytest.MonkeyPatch) -> None:
    failing = ScriptedProvider([ProviderError("Groq API error 413: too large", kind="too_large")])
    setup = Setup(monkeypatch, failing, fallbacks=[diagnosed()])

    result = setup.invoke(
        "--provider", "groq", "--fallback", "groq:openai/gpt-oss-120b", "--max-output-tokens", "900"
    )

    assert result.exit_code == 0, result.stderr
    assert [args["max_output_tokens"] for args in setup.provider_args] == [900, 900]


def test_max_output_tokens_has_a_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke("--max-output-tokens", "10")

    assert result.exit_code == 2
    assert setup.provider_args == []


def test_groq_has_longer_run_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke("--provider", "groq")

    assert result.exit_code == 0, result.stderr
    limits = setup.agent_args[0]["limits"]
    assert (limits.timeout_seconds, limits.max_backoff_seconds) == (600.0, 65.0)


def test_unavailable_openai_compatible_provider_exits_6(monkeypatch: pytest.MonkeyPatch) -> None:
    # Discovery is replaced (CI must not need Docker: a real `docker compose
    # config` on a cold Windows runner can take longer than its timeout), but
    # the provider is the real one, whose check this test is about.
    setup = Setup(monkeypatch, ScriptedProvider([]))
    monkeypatch.setattr(providers, "create_provider", REAL_CREATE_PROVIDER)

    result = setup.invoke(
        "--provider", "openai-compatible", "--model", "m", "--base-url", "http://example.com/v1"
    )

    assert result.exit_code == cli.EXIT_PROVIDER_UNAVAILABLE, result.stderr
    assert "Plain http is only allowed" in result.stderr
    assert setup.discovered_files == [[]]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--probe"], "--probe requires --live"),
        (["--price-input", "1"], "Give both --price-input and --price-output"),
        (["--max-cost", "0"], "max_cost_usd must be positive"),
        (["--thinking-level", "minimal"], "minimal"),
        (["--provider", "openai"], "openai"),
        (["--api-key-env", "X"], "--api-key-env is only for --provider openai-compatible"),
        (["--base-url", "https://x.example/v1"], "--base-url is only for OpenAI-compatible"),
        (["--max-request-tokens", "4000"], "--max-request-tokens is only for OpenAI-compatible"),
        (["--provider", "anthropic", "--base-url", "https://x.example"], "--base-url is only"),
    ],
)
def test_invalid_usage_exits_2(
    monkeypatch: pytest.MonkeyPatch, args: list[str], message: str
) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke(*args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert setup.provider_args == []


def test_live_checks_docker_first(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM)]))
    checked: list[str] = []
    monkeypatch.setattr(cli, "check_docker", lambda project, timeout: checked.append(project.name))

    result = setup.invoke("--live", "--probe")

    assert result.exit_code == 0, result.stderr
    assert checked == ["stackdoctor-fault-unknown-host"]
    assert setup.server_args == [
        {"live": True, "probe": True, "timeout": 30.0, "key_variables": []}
    ]


def test_live_without_docker_exits_4(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    def unavailable(project: ComposeProject, timeout: float) -> None:
        raise LiveUnavailableError("docker ps failed with exit code 1.")

    monkeypatch.setattr(cli, "check_docker", unavailable)

    result = setup.invoke("--live")

    assert result.exit_code == cli.EXIT_LIVE_UNAVAILABLE
    assert "live checks could not run: docker ps failed" in result.stderr
    assert setup.provider_args == []


def test_static_run_does_not_offer_live_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(NO_PROBLEM)]))

    setup.invoke()

    assert setup.server_args == [
        {"live": False, "probe": False, "timeout": 30.0, "key_variables": []}
    ]


def _help_text(output: str) -> str:
    """Help output without layout: Rich wraps and frames it to the terminal width."""
    return " ".join(output.replace("|", " ").split())


def test_help_warns_about_data_sent_to_google() -> None:
    result = runner.invoke(cli.app, ["diagnose", "--help"])

    assert result.exit_code == 0
    assert "free tier, Google may use what it receives" in _help_text(result.stdout)


def test_help_installs_the_extra_from_stackdoctor_cli() -> None:
    result = runner.invoke(cli.app, ["diagnose", "--help"])
    text = _help_text(result.stdout)

    assert "uv sync --extra gemini" in text
    assert 'uv tool install "stackdoctor-cli[gemini]"' in text
    assert '"stackdoctor" there is a different project' in text
    # PyPI's "stackdoctor" is an unrelated project: never suggest it.
    assert re.search(r"(?<![\w-])stackdoctor\[", text) is None
    assert "pip install" not in text


# --- Secrets ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "compose_dir", sorted(p for p in FAULTS_DIR.iterdir() if p.is_dir()), ids=lambda p: p.name
)
@pytest.mark.parametrize("json_flag", [[], ["--json"]], ids=["text", "json"])
def test_output_never_contains_fixture_secrets(
    monkeypatch: pytest.MonkeyPatch, compose_dir: Path, json_flag: list[str]
) -> None:
    config = json.loads((compose_dir / "config.json").read_text(encoding="utf-8"))
    citations = [
        cite("config", ["services", name, "environment", key])
        for name, service in config["services"].items()
        for key in service.get("environment") or {}
    ]
    answer = submission(root=citations[:1], findings=[[ref] for ref in citations])
    setup = Setup(
        monkeypatch, ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(answer)]), compose_dir
    )

    result = setup.invoke(*json_flag)

    assert result.exit_code == 0, result.stderr
    secrets = set(SENTINEL.findall((compose_dir / "config.json").read_text(encoding="utf-8")))
    for secret in secrets:
        assert secret not in result.stdout
        assert secret not in result.stderr


# --- Other commands stay free of the agent ---------------------------------------


def test_cli_import_does_not_load_the_agent_or_any_sdk() -> None:
    code = (
        "import sys, stackdoctor.cli; "
        "prefixes = ('stackdoctor.agent', 'google', 'mcp'); "
        "loaded = [m for m in sys.modules if m.startswith(prefixes)]; "
        "print(loaded)"
    )

    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )

    assert completed.stdout.strip() == "[]"


# --- What the user sees while it runs -------------------------------------------------


def test_a_notice_says_what_is_sent_where(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed(), fallbacks=[diagnosed()])

    result = setup.invoke("--json", "--fallback", "groq:openai/gpt-oss-120b", "--max-time", "90")

    assert result.exit_code == 0, result.stderr
    assert "Sending the redacted configuration to Google (fake-model)" in result.stderr
    assert "If that fails: Groq (fake-model)" in result.stderr
    assert "Limits: 90 s, 150000 tokens, $0.1" in result.stderr
    assert "free tier, Google may use" in result.stderr
    # stdout stays valid JSON.
    Diagnosis.model_validate_json(result.stdout)


def test_the_notice_names_live_data(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())
    monkeypatch.setattr(cli, "check_docker", lambda project, *, timeout: None)

    result = setup.invoke("--live", "--provider", "anthropic", "--no-cost-cap")

    assert "configuration, container state and log events to Anthropic" in result.stderr
    assert "no cost cap" in result.stderr
    assert "Google" not in result.stderr


def test_a_local_model_sends_nothing_away(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup(monkeypatch, diagnosed())

    result = setup.invoke("--provider", "ollama", "--model", "llama3.2")

    assert "Using Ollama (fake-model) on this machine" in result.stderr
    assert "Sending" not in result.stderr


def test_a_custom_address_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = diagnosed()
    provider.settings = {"base_url": "https://models.example.com"}
    setup = Setup(monkeypatch, provider)

    result = setup.invoke(
        "--provider", "ollama", "--model", "m", "--base-url", "https://models.example.com/v1"
    )

    assert "to Ollama (fake-model) at https://models.example.com" in result.stderr


def test_progress_goes_to_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    busy = ProviderError("Fake API error 503: busy", retryable=True, status=503)
    provider = ScriptedProvider([busy, tools(call(VALIDATE_TOOL)), submit()])
    setup = Setup(monkeypatch, provider)
    monkeypatch.setattr("random.uniform", lambda low, high: 0.0)

    result = setup.invoke()

    lines = result.stderr.splitlines()
    assert "  asking fake-model" in lines
    assert any("Fake API error 503: busy; retry 1 of 3" in line for line in lines)
    assert "  running validate_compose_project" in lines
    assert "asking" not in result.stdout


def test_the_rules_findings_survive_a_provider_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    # No tool ran, so the findings come from StackDoctor itself.
    failure = ProviderError("Gemini API error 403 PERMISSION_DENIED: denied", retryable=False)
    setup = Setup(monkeypatch, ScriptedProvider([failure]))

    result = setup.invoke()

    assert result.exit_code == cli.EXIT_PROVIDER_UNAVAILABLE
    assert "SD101" in result.stdout
