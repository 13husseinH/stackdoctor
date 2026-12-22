"""HolmesGPT in the benchmark, with a fake `holmes` runner. Never starts the real HolmesGPT.

tests/conftest.py also makes any attempt to find the real executable fail.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client

from agent_fakes import Sleeps
from stackdoctor.agent.providers.base import ProviderUnavailableError
from stackdoctor.benchmark import __main__ as cli
from stackdoctor.benchmark import holmes, report, runner
from stackdoctor.benchmark.runner import ModelSpec
from stackdoctor.benchmark.scenarios import load_scenarios

ROOT = Path(__file__).parent / "fixtures" / "compose"
SCENARIOS = load_scenarios(ROOT, ["unknown-host", "basic"])
UNKNOWN_HOST, BASIC = SCENARIOS
ANSWER = (
    "api's DATABASE_URL points to host postgress, which no service is called.\n"
    "VERDICT: problem_found"
)
RESULT: dict[str, Any] = {
    "result": ANSWER,
    "tool_calls": [{"tool_name": "validate_compose_project", "result": {"data": "..."}}],
    "num_llm_calls": 2,
    "prompt_tokens": 9000,
    "completion_tokens": 400,
    "reasoning_tokens": 150,
    "total_cost": 0.5,
}
GOOD_STATUS = [
    {"name": "stackdoctor", "status": "enabled"},
    {"name": "core_investigation", "status": "enabled"},
    {"name": "docker/core", "status": "disabled"},
]


class FakeHolmes:
    """Stands in for `subprocess.run` on the holmes executable."""

    def __init__(
        self,
        result: dict[str, Any] | None = None,
        log: str = "",
        returncode: int = 0,
        version: str = holmes.HOLMES_VERSION,
        timeout: bool = False,
    ) -> None:
        self.result, self.log, self.returncode = result, log, returncode
        self.version, self.timeout = version, timeout
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.configs: list[str] = []

    def __call__(self, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), kwargs))
        if args[1] == "version":
            return subprocess.CompletedProcess(args, 0, stdout=f"{self.version}\n", stderr="")
        self.configs.append(Path(args[args.index("--config") + 1]).read_text(encoding="utf-8"))
        if self.timeout:
            raise subprocess.TimeoutExpired(args, 1.0)
        if self.result is not None:
            output = Path(args[args.index("--json-output-file") + 1])
            output.write_text(json.dumps(self.result), encoding="utf-8")
        return subprocess.CompletedProcess(args, self.returncode, stdout=self.log, stderr="")


@pytest.fixture
def status(tmp_path: Path) -> Path:
    path = tmp_path / "toolsets_status.json"
    path.write_text(json.dumps(GOOD_STATUS), encoding="utf-8")
    return path


def run(fake: FakeHolmes, status: Path, scenario: Any = UNKNOWN_HOST, **kw: Any) -> dict[str, Any]:
    return asyncio.run(
        holmes.run_holmes(
            "holmes",
            scenario.directory,
            kw.pop("provider", "groq"),
            kw.pop("model", "openai/gpt-oss-120b"),
            scenario.answer,
            runner=fake,
            status_file=status,
        )
    )


# --- One run ------------------------------------------------------------------------------


def test_a_run_is_scored_from_its_text(status: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STACKDOCTOR_GROQ_API_KEY", "SD_FAKE_SENTINEL_GROQ_KEY_9001")
    fake = FakeHolmes(RESULT)

    fields = run(fake, status)

    assert fields["stop_reason"] == "answered"
    assert fields["score"].bugs_found == ("unknown-host",)
    assert fields["score"].verdict == "problem_found"
    assert (fields["tool_calls"], fields["model_calls"]) == (1, 2)
    # Reasoning is inside completion tokens; the cost is StackDoctor's estimate.
    assert (fields["input_tokens"], fields["output_tokens"], fields["thinking_tokens"]) == (
        9000,
        250,
        150,
    )
    assert fields["estimated_cost_usd"] == pytest.approx(9000 * 0.33e-6 + 400 * 0.71e-6)
    assert fields["answer"] == {"text": ANSWER, "tool_calls": ["validate_compose_project"]}
    ((args, options),) = fake.calls
    assert args[1:3] == ["ask", holmes.PROMPT]
    assert args[args.index("--model") + 1] == "groq/openai/gpt-oss-120b"
    assert args[args.index("--max-steps") + 1] == "10"
    assert "--bash-always-deny" in args and "--no-interactive" in args
    assert options["env"]["PYTHONUTF8"] == "1"
    assert "TOOL_SCHEMA_NO_PARAM_OBJECT_IF_NO_PARAMS" not in options["env"]


def test_holmes_gets_the_gemini_key_as_gemini_api_key_only(
    status: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "SD_FAKE_SENTINEL_GEMINI_KEY_9004"
    monkeypatch.setenv("STACKDOCTOR_GEMINI_API_KEY", key)
    monkeypatch.setenv("GEMINI_API_KEY", "SD_FAKE_SENTINEL_GEMINI_KEY_9005")
    monkeypatch.setenv("GROQ_API_KEY", "SD_FAKE_SENTINEL_GROQ_KEY_9006")
    monkeypatch.setenv("STACKDOCTOR_GROQ_API_KEY", "SD_FAKE_SENTINEL_GROQ_KEY_9009")
    monkeypatch.setenv("COMPOSE_PROFILES", "debug")
    fake = FakeHolmes(RESULT)

    run(fake, status, provider="gemini", model="gemini-3.8-flash")

    ((_, options),) = fake.calls
    env = options["env"]
    assert env["GEMINI_API_KEY"] == key
    assert "STACKDOCTOR_GEMINI_API_KEY" not in env
    assert "GROQ_API_KEY" not in env
    assert "STACKDOCTOR_GROQ_API_KEY" not in env
    assert env["COMPOSE_PROFILES"] == "debug"
    # Only the subprocess gets the key under LiteLLM's name.
    assert os.environ["GEMINI_API_KEY"] == "SD_FAKE_SENTINEL_GEMINI_KEY_9005"


def test_holmes_gets_the_groq_key_as_groq_api_key_only(
    status: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "SD_FAKE_SENTINEL_GROQ_KEY_9010"
    monkeypatch.setenv("STACKDOCTOR_GROQ_API_KEY", key)
    monkeypatch.setenv("GROQ_API_KEY", "SD_FAKE_SENTINEL_GROQ_KEY_9011")
    monkeypatch.setenv("STACKDOCTOR_GEMINI_API_KEY", "SD_FAKE_SENTINEL_GEMINI_KEY_9012")
    fake = FakeHolmes(RESULT)

    run(fake, status)

    ((_, options),) = fake.calls
    env = options["env"]
    assert env["GROQ_API_KEY"] == key
    assert not {"STACKDOCTOR_GROQ_API_KEY", "STACKDOCTOR_GEMINI_API_KEY", "GEMINI_API_KEY"} & set(
        env
    )
    # Only the subprocess gets the key under LiteLLM's name.
    assert os.environ["GROQ_API_KEY"] == "SD_FAKE_SENTINEL_GROQ_KEY_9011"


@pytest.mark.parametrize(
    ("provider", "standard"), [("gemini", "GEMINI_API_KEY"), ("groq", "GROQ_API_KEY")]
)
def test_holmes_never_gets_a_key_set_only_under_the_standard_name(
    provider: str, standard: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(f"STACKDOCTOR_{standard}", raising=False)
    monkeypatch.setenv(standard, "SD_FAKE_SENTINEL_STANDARD_KEY_9007")

    assert standard not in holmes.environment(provider)
    with pytest.raises(
        ProviderUnavailableError,
        match=rf"^Set STACKDOCTOR_{standard} to run HolmesGPT on {provider}\.$",
    ):
        holmes.check_key(provider)


def test_gemini_gets_its_schema_setting(status: Path) -> None:
    fake = FakeHolmes(RESULT)

    run(fake, status, provider="gemini", model="gemini-3.8-flash")

    ((args, options),) = fake.calls
    assert args[args.index("--model") + 1] == "gemini/gemini-3.8-flash"
    assert options["env"]["TOOL_SCHEMA_NO_PARAM_OBJECT_IF_NO_PARAMS"] == "true"


def test_the_prompt_and_config_do_not_name_the_scenario(status: Path) -> None:
    fake = FakeHolmes(RESULT)

    run(fake, status)

    assert "unknown-host" not in holmes.PROMPT
    assert "project_dir='.'" in holmes.PROMPT and "VERDICT" in holmes.PROMPT
    (config,) = fake.configs
    # Only this machine reads the config: the path is for the server process.
    assert '"mcp"' in config and json.dumps(str(UNKNOWN_HOST.directory.resolve())) in config
    for toolset in ("docker/core", "internet", "bash", "kubernetes/core", "connectivity_check"):
        assert f'"{toolset}": {{enabled: false}}' in config
    assert '"core_investigation"' not in config


def test_an_answer_without_a_verdict_has_none(status: Path) -> None:
    fields = run(FakeHolmes({**RESULT, "result": "Looks fine."}), status, BASIC)

    assert fields["score"].verdict == "none"
    assert not fields["score"].status_correct


@pytest.mark.parametrize(
    ("log", "reason"),
    [
        ("litellm.ServiceUnavailableError: GeminiException 503", "provider_error"),
        ("Traceback ... KeyError: 'x'", "agent_error"),
    ],
)
def test_a_run_without_an_answer_is_saved_as_stopped(status: Path, log: str, reason: str) -> None:
    fields = run(FakeHolmes(None, log=log, returncode=1), status)

    assert fields["stop_reason"] == reason
    assert fields["stop_detail"].startswith("exit 1: ")
    assert fields["score"].verdict == "none"
    assert fields["answer"] == {"text": ""}


def test_a_rate_limit_is_deferred(status: Path) -> None:
    with pytest.raises(holmes.HolmesRateLimited):
        run(
            FakeHolmes(None, log="litellm.RateLimitError: 429 Too Many Requests", returncode=1),
            status,
        )


def test_a_timeout_is_a_stopped_run(status: Path) -> None:
    fields = run(FakeHolmes(timeout=True), status)

    assert fields["stop_reason"] == "timeout"


@pytest.mark.parametrize(
    "key_variable",
    ["STACKDOCTOR_GEMINI_API_KEY", "GEMINI_API_KEY", "STACKDOCTOR_GROQ_API_KEY", "GROQ_API_KEY"],
)
def test_keys_in_holmes_output_are_redacted(
    status: Path, key_variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "SD_FAKE_SENTINEL_GEMINI_KEY_9002"
    monkeypatch.setenv(key_variable, key)
    log = f"APIConnectionError: POST https://generativelanguage.googleapis.com/v1?key={key}"

    fields = run(FakeHolmes(None, log=log, returncode=1), status)
    answered = run(FakeHolmes({**RESULT, "result": f"{ANSWER} {key}"}), status)

    assert key not in fields["stop_detail"]
    assert key not in answered["answer"]["text"]


def test_other_toolsets_stop_the_benchmark(status: Path) -> None:
    status.write_text(
        json.dumps([*GOOD_STATUS, {"name": "docker/core", "status": "enabled"}]), encoding="utf-8"
    )

    with pytest.raises(holmes.HolmesToolsetError, match="docker/core"):
        run(FakeHolmes(RESULT), status)


@pytest.mark.parametrize("listed", [[], [{"name": "core_investigation", "status": "enabled"}]])
def test_stackdoctor_must_be_enabled(status: Path, listed: list[dict[str, str]]) -> None:
    status.write_text(json.dumps(listed), encoding="utf-8")

    with pytest.raises(holmes.HolmesToolsetError, match="only StackDoctor's tools"):
        run(FakeHolmes(RESULT), status)


def test_an_unreadable_status_stops_the_benchmark(tmp_path: Path) -> None:
    with pytest.raises(holmes.HolmesToolsetError, match="cannot read"):
        run(FakeHolmes(RESULT), tmp_path / "missing.json")


# --- Setup checks ----------------------------------------------------------------------


def test_find_holmes_on_path_or_in_the_uv_tool_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The conftest guard replaces find_holmes; undo it to test the real one,
    # which only looks for the executable and never runs it.
    monkeypatch.undo()
    find = holmes.find_holmes
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/holmes")
    assert find() == "/usr/bin/holmes"

    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with pytest.raises(ProviderUnavailableError, match=re.escape(holmes.INSTALL)):
        find()
    binary = tmp_path / ".local" / "bin" / ("holmes.exe" if os.name == "nt" else "holmes")
    binary.parent.mkdir(parents=True)
    binary.write_text("", encoding="utf-8")
    assert find() == str(binary)


def test_keys_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STACKDOCTOR_GROQ_API_KEY", raising=False)

    with pytest.raises(ProviderUnavailableError, match="Set STACKDOCTOR_GROQ_API_KEY to run"):
        holmes.check_key("groq")
    monkeypatch.setenv("STACKDOCTOR_GROQ_API_KEY", "SD_FAKE_SENTINEL_GROQ_KEY_9013")
    holmes.check_key("groq")
    monkeypatch.delenv("STACKDOCTOR_GEMINI_API_KEY", raising=False)
    with pytest.raises(
        ProviderUnavailableError,
        match=r"Set STACKDOCTOR_GEMINI_API_KEY to run HolmesGPT on gemini",
    ):
        holmes.check_key("gemini")
    monkeypatch.setenv("STACKDOCTOR_GEMINI_API_KEY", "SD_FAKE_SENTINEL_GEMINI_KEY_9008")
    holmes.check_key("gemini")
    with pytest.raises(ProviderUnavailableError, match="does not support anthropic"):
        holmes.check_key("anthropic")


# --- Through the runner -------------------------------------------------------------------


def holmes_benchmark(
    tmp_path: Path, fake: FakeHolmes, monkeypatch: pytest.MonkeyPatch
) -> runner.Outcome:
    monkeypatch.setenv("STACKDOCTOR_GROQ_API_KEY", "SD_FAKE_SENTINEL_GROQ_KEY_9003")
    jobs = runner.plan([UNKNOWN_HOST], ["holmesgpt"], [ModelSpec("groq", "openai/gpt-oss-120b")], 1)
    original = holmes.run_holmes

    async def with_status(*args: Any, **kwargs: Any) -> dict[str, Any]:
        status = tmp_path / "status.json"
        status.write_text(json.dumps(GOOD_STATUS), encoding="utf-8")
        return await original(*args, **kwargs, status_file=status)

    monkeypatch.setattr(holmes, "run_holmes", with_status)
    return asyncio.run(
        runner.run_benchmark(
            jobs,
            tmp_path / "out",
            holmes_path="holmes",
            holmes_runner=fake,
            log=lambda line: None,
            sleep=Sleeps(),
        )
    )


def test_the_runner_runs_and_records_holmesgpt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = holmes_benchmark(tmp_path, FakeHolmes(RESULT), monkeypatch)

    assert outcome.done == 1
    (record,) = report.load_records(tmp_path / "out")
    assert (record.agent, record.model, record.agent_version) == (
        "holmesgpt",
        "groq:openai/gpt-oss-120b",
        "0.48.0",
    )
    assert record.settings == {"max_steps": "10"}
    assert record.score.bugs_found == ("unknown-host",)


def test_the_runner_defers_a_rate_limited_holmesgpt_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHolmes(None, log="RateLimitError", returncode=1)

    outcome = holmes_benchmark(tmp_path, fake, monkeypatch)

    assert (outcome.done, outcome.deferred) == (0, 1)


def test_the_runner_needs_the_pinned_holmesgpt_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(
        ProviderUnavailableError, match=re.escape("needs HolmesGPT 0.48.0; found 0.49.0")
    ):
        holmes_benchmark(tmp_path, FakeHolmes(RESULT, version="0.49.0"), monkeypatch)
    with pytest.raises(ProviderUnavailableError, match="found no version"):
        holmes_benchmark(tmp_path, FakeHolmes(RESULT, version=""), monkeypatch)


# --- The MCP server it uses ------------------------------------------------------------------


def test_the_served_capture_hides_the_scenario_name() -> None:
    served = runner.served_config(UNKNOWN_HOST.directory)

    assert "unknown-host" not in served
    assert json.loads(served)["name"] == runner.NEUTRAL_PROJECT


def test_the_capture_server_serves_the_scenario_as_compose_project() -> None:
    async def validate() -> dict[str, Any]:
        async with Client(runner.capture_server(UNKNOWN_HOST.directory)) as client:
            listed = await client.list_tools()
            assert {tool.name for tool in listed.tools} == {
                "discover_compose_project",
                "validate_compose_project",
            }
            result = await client.call_tool("validate_compose_project", {"project_dir": "."})
            assert result.structured_content is not None
            return dict(result.structured_content)

    report_data = asyncio.run(validate())

    assert report_data["project"] == runner.NEUTRAL_PROJECT
    assert "unknown-host" not in json.dumps(report_data)
    assert [f["rule_id"] for f in report_data["findings"]] == ["SD101"]


def test_cli_mcp_serves_over_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[tuple[Path, str]] = []

    class Server:
        def __init__(self, directory: Path) -> None:
            self.directory = directory

        def run(self, transport: str) -> None:
            served.append((self.directory, transport))

    monkeypatch.setattr(runner, "capture_server", Server)

    assert cli.main(["mcp", str(UNKNOWN_HOST.directory)]) == 0
    assert served == [(UNKNOWN_HOST.directory, "stdio")]


def test_a_rate_limited_holmesgpt_run_waits_and_tries_once_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class LimitedOnce(FakeHolmes):
        def __call__(self, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            asked = [a for a, _ in self.calls if a[1] == "ask"]
            self.result = RESULT if asked else None
            self.log = "" if asked else "RateLimitError: 429"
            self.returncode = 0 if asked else 1
            return super().__call__(args, **kwargs)

    outcome = holmes_benchmark(tmp_path, LimitedOnce(), monkeypatch)

    assert (outcome.done, outcome.deferred) == (1, 0)


def test_a_timeout_while_the_provider_failed_is_a_provider_error(status: Path) -> None:
    class SlowProvider(FakeHolmes):
        def __call__(self, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append((list(args), kwargs))
            raise subprocess.TimeoutExpired(args, 1.0, output=b"ServiceUnavailableError 503")

    fields = run(SlowProvider(), status)

    assert fields["stop_reason"] == "provider_error"


def test_the_saved_error_detail_skips_startup_noise(status: Path) -> None:
    log = "\n".join(
        [
            "\u2705 Toolset core_investigation",
            "MCP server 'stackdoctor' logs: somewhere",
            "\u2502   2700 \u2502 raise e",
            *(f"line {n}" for n in range(20)),
            "IndexError: list index out of range",
        ]
    )

    fields = run(FakeHolmes(None, log=log, returncode=1), status)

    detail = fields["stop_detail"]
    assert detail.endswith("line 19 | IndexError: list index out of range")
    assert "line 6 |" in detail and "line 5 |" not in detail
    assert "Toolset" not in detail and "\u2502" not in detail


def test_a_timeout_on_a_quota_is_deferred(status: Path) -> None:
    class Quota(FakeHolmes):
        def __call__(self, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append((list(args), kwargs))
            raise subprocess.TimeoutExpired(
                args, 1.0, output="litellm.RateLimitError: 429 RESOURCE_EXHAUSTED", stderr=None
            )

    with pytest.raises(holmes.HolmesRateLimited, match="RESOURCE_EXHAUSTED"):
        run(Quota(), status)


def test_a_plain_timeout_keeps_the_end_of_the_output(status: Path) -> None:
    class Slow(FakeHolmes):
        def __call__(self, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append((list(args), kwargs))
            raise subprocess.TimeoutExpired(args, 1.0, output=None, stderr=b"still thinking")

    fields = run(Slow(), status)

    assert fields["stop_reason"] == "timeout"
    assert fields["stop_detail"] == "HolmesGPT did not finish in time: still thinking"
