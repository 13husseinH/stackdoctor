"""The benchmark runner, report and command line, with fake providers. No network, no keys.

CI runs these; the real benchmark needs API keys and never runs in CI.
"""

import asyncio
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from mcp.server.mcpserver import MCPServer

from agent_fakes import (
    FLASH_PRICE,
    ScriptedProvider,
    Sleeps,
    call,
    results,
    submission,
    submit,
    tools,
)
from stackdoctor.agent.loop import DISCOVER_TOOL, VALIDATE_TOOL
from stackdoctor.agent.providers.base import (
    LLMProvider,
    Price,
    ProviderError,
    ProviderUnavailableError,
    Session,
    ToolResult,
    ToolSpec,
    Turn,
)
from stackdoctor.benchmark import __main__ as cli
from stackdoctor.benchmark import report, runner
from stackdoctor.benchmark.runner import Job, ModelSpec, RunRecord
from stackdoctor.benchmark.scenarios import DEFAULT_ROOT, load_scenarios
from stackdoctor.discovery import RunResult
from stackdoctor.mcp_server import create_server

REPO = Path(__file__).parent.parent
ROOT = REPO / "tests" / "fixtures" / "compose"
SCENARIOS = load_scenarios(ROOT, ["unknown-host", "basic", "wrong-service-port"])
MODEL = ModelSpec("gemini", "fake-flash")
# HolmesGPT runs are tested with a fake runner, never through the defaults.
LOCAL_AGENTS = ("baseline", "stackdoctor")
SENTINEL = re.compile(r"SD_FAKE_SENTINEL_\w+")
# The prompts M6 ran with (docs/benchmark.md), kept for the record.
M6_PROMPT_HASH = "9d17edadc490dfbb"
# The current prompts: changed after M6 so that no-problem answers are
# accepted (docs/benchmark.md, "Frozen prompts"). A change to any prompt or
# tool description changes this hash; update it only with a benchmark run on
# the new prompts.
PROMPT_HASH = "d613ec3cf413cd39"


@dataclass
class FakeAgentProvider:
    """Calls validate, then submits: the unknown-host diagnosis there, no problem elsewhere.

    ``errors`` maps text in a tool result to an error raised whenever it appears.
    """

    errors: Mapping[str, ProviderError] = field(default_factory=dict)
    name: str = "gemini"
    model: str = "fake-flash"
    can_force_tool: bool = True
    max_request_tokens: int | None = None
    settings: Mapping[str, str] = field(default_factory=lambda: {"thinking_level": "low"})
    calls: int = 0

    def price(self) -> Price | None:
        return FLASH_PRICE

    def start(self, system: str, tools: Sequence[ToolSpec]) -> Session:
        return _FakeSession(self)


@dataclass
class _FakeSession:
    provider: FakeAgentProvider

    async def send(
        self, message: str | Sequence[ToolResult], *, force_tool: str | None = None
    ) -> Turn:
        self.provider.calls += 1
        if isinstance(message, str):
            return tools(call(VALIDATE_TOOL))
        content = json.dumps([dict(result.content) for result in message])
        for marker, error in self.provider.errors.items():
            if marker in content:
                raise error
        if "postgress" in content:
            return submit(submission())
        return submit({"status": "no_problem_found", "findings": []})


def benchmark(
    out: Path,
    provider: LLMProvider,
    jobs: Sequence[Job] | None = None,
    **options: Any,
) -> runner.Outcome:
    planned = jobs if jobs is not None else runner.plan(SCENARIOS, LOCAL_AGENTS, [MODEL], 2)
    return asyncio.run(
        runner.run_benchmark(
            planned,
            out,
            provider_factory=lambda spec: provider,
            sleep=options.pop("sleep", Sleeps()),
            log=options.pop("log", lambda line: None),
            **options,
        )
    )


def records(out: Path) -> dict[tuple[str, str, int], RunRecord]:
    return {(r.scenario, r.agent, r.run): r for r in report.load_records(out)}


# --- Running and resuming --------------------------------------------------------------


def test_the_plan_interleaves_runs_and_runs_the_baseline_once() -> None:
    other = ModelSpec("groq", "m")

    jobs = runner.plan(SCENARIOS[:2], LOCAL_AGENTS, [MODEL, other], 2)

    assert [(j.scenario.name, j.agent, str(j.model), j.run) for j in jobs] == [
        ("unknown-host", "baseline", "None", 1),
        ("unknown-host", "stackdoctor", "gemini:fake-flash", 1),
        ("unknown-host", "stackdoctor", "groq:m", 1),
        ("basic", "baseline", "None", 1),
        ("basic", "stackdoctor", "gemini:fake-flash", 1),
        ("basic", "stackdoctor", "groq:m", 1),
        ("unknown-host", "stackdoctor", "gemini:fake-flash", 2),
        ("unknown-host", "stackdoctor", "groq:m", 2),
        ("basic", "stackdoctor", "gemini:fake-flash", 2),
        ("basic", "stackdoctor", "groq:m", 2),
    ]


def test_a_benchmark_runs_every_job_and_scores_it(tmp_path: Path) -> None:
    outcome = benchmark(tmp_path, FakeAgentProvider(), git_commit="abc1234")

    assert (outcome.done, outcome.skipped, outcome.deferred) == (9, 0, 0)
    saved = records(tmp_path)
    found = saved[("unknown-host", "stackdoctor", 2)]
    assert found.model == "gemini:fake-flash"
    assert found.score.bugs_found == ("unknown-host",)
    assert found.score.root_cause_correct is True
    assert (found.stop_reason, found.tool_calls, found.model_calls) == ("submitted", 1, 2)
    assert found.git_commit == "abc1234"
    assert found.prompt_hash == PROMPT_HASH
    assert found.settings == {"thinking_level": "low"}
    assert found.answer["status"] == "diagnosed"
    assert saved[("basic", "stackdoctor", 1)].score.status_correct
    missed = saved[("wrong-service-port", "stackdoctor", 1)]
    assert missed.score.false_alarm is False
    assert missed.score.bugs_found == ()
    baseline = saved[("unknown-host", "baseline", 1)]
    assert (baseline.model, baseline.stop_reason, baseline.tool_calls) == (None, "completed", None)
    assert baseline.score.bugs_found == ("unknown-host",)
    assert baseline.answer["findings"]
    path = Job(SCENARIOS[0], "stackdoctor", MODEL, 1).path(tmp_path)
    assert path == tmp_path / "runs/unknown-host/stackdoctor/gemini__fake-flash/run-1.json"


def test_the_agent_sees_the_project_when_scenarios_are_loaded_from_a_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The command line loads scenarios from the relative DEFAULT_ROOT; the
    # tests above use an absolute root, which hid a bug where every tool call
    # failed with "Project directory not found inside the allowed roots".
    monkeypatch.chdir(REPO)
    [scenario] = load_scenarios(DEFAULT_ROOT, ["unknown-host"])
    assert not scenario.directory.is_absolute()
    provider = ScriptedProvider([tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL)), submit()])

    benchmark(tmp_path, provider, [Job(scenario, "stackdoctor", MODEL, 1)])

    outputs = [result.content["untrusted_tool_output"] for result in results(provider.requests[1])]
    assert all(isinstance(output, dict) for output in outputs)
    discovered, validated = cast(list[dict[str, Any]], outputs)
    assert "error" not in discovered
    assert "error" not in validated
    assert {service["name"] for service in discovered["services"]} >= {"api", "postgres"}
    assert [(f["rule_id"], f["service"]) for f in validated["findings"]] == [("SD101", "api")]
    assert "postgress" in validated["findings"][0]["title"]
    record = records(tmp_path)[("unknown-host", "stackdoctor", 1)]
    assert (record.stop_reason, record.tool_calls, record.tool_errors) == ("submitted", 2, 0)
    assert record.score.bugs_found == ("unknown-host",)


def failing_tools(monkeypatch: pytest.MonkeyPatch, *, working_calls: int = 0) -> None:
    """Serve scenarios whose `docker compose config` fails after ``working_calls`` calls."""
    left = [working_calls]

    def capture_server(directory: Path) -> MCPServer:
        captured = RunResult(0, runner.served_config(directory), "")

        def compose(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
            if left[0] > 0:
                left[0] -= 1
                return captured
            return RunResult(1, "", "compose broke")

        return create_server([directory], runner=compose, live_tools=False)

    monkeypatch.setattr(runner, "capture_server", capture_server)


def test_a_run_whose_tool_calls_all_fail_is_a_tool_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_tools(monkeypatch)
    # The unknown tool gets a note from the loop, which is not tool output.
    provider = ScriptedProvider(
        [
            tools(call("no_such_tool"), call(VALIDATE_TOOL), call(DISCOVER_TOOL)),
            submit({"status": "no_problem_found", "findings": []}),
        ]
    )
    jobs = [Job(SCENARIOS[0], "stackdoctor", MODEL, 1)]

    outcome = benchmark(tmp_path, provider, jobs)

    assert (outcome.done, outcome.stopped) == (1, None)
    record = records(tmp_path)[("unknown-host", "stackdoctor", 1)]
    assert (record.stop_reason, record.tool_calls, record.tool_errors) == ("tool_failure", 2, 2)
    assert record.failed
    assert record.stop_detail is not None
    assert record.stop_detail.startswith("all 2 tool calls returned an error (first: ")
    assert record.stop_detail.endswith("the run stopped with submitted")
    # Left out of the accuracy counts, shown apart, and tried again later.
    assert runner.remaining(jobs, tmp_path) == 1
    report.write_report(tmp_path, SCENARIOS[:1], jobs, [])
    text = (tmp_path / report.RESULTS_FILE).read_text(encoding="utf-8")
    assert "tool_failure" in text
    assert "(1 failed)" in text


def test_a_run_with_one_working_tool_call_is_scored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_tools(monkeypatch, working_calls=1)
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), tools(call(DISCOVER_TOOL)), submit()])

    benchmark(tmp_path, provider, [Job(SCENARIOS[0], "stackdoctor", MODEL, 1)])

    record = records(tmp_path)[("unknown-host", "stackdoctor", 1)]
    assert (record.stop_reason, record.tool_calls, record.tool_errors) == ("submitted", 2, 1)
    assert not record.failed


def test_two_tool_failures_in_a_row_stop_the_benchmark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_tools(monkeypatch)
    lines: list[str] = []
    jobs = runner.plan(SCENARIOS, LOCAL_AGENTS, [MODEL], 1)

    outcome = benchmark(tmp_path, FakeAgentProvider(), jobs, log=lines.append)

    # Baseline and StackDoctor on the first two scenarios; the third never runs.
    assert outcome.done == 4
    assert outcome.stopped is not None
    assert outcome.stopped.startswith("2 StackDoctor runs in a row got only errors")
    assert lines[-1] == f"stopping: {outcome.stopped}"
    assert set(records(tmp_path)) == {
        ("unknown-host", "baseline", 1),
        ("unknown-host", "stackdoctor", 1),
        ("basic", "baseline", 1),
        ("basic", "stackdoctor", 1),
    }


def test_a_working_run_resets_the_tool_failure_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One working call: the first run is scored, the next two are tool failures.
    failing_tools(monkeypatch, working_calls=1)
    jobs = runner.plan(SCENARIOS, ["stackdoctor"], [MODEL], 1)

    outcome = benchmark(tmp_path, FakeAgentProvider(), jobs)

    assert outcome.done == 3
    assert outcome.stopped is not None
    reasons = [records(tmp_path)[(s.name, "stackdoctor", 1)].stop_reason for s in SCENARIOS]
    assert reasons == ["submitted", "tool_failure", "tool_failure"]


def test_cli_reports_a_stopped_benchmark(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_tools(monkeypatch)
    original = runner.run_benchmark

    async def run(jobs: Sequence[Job], out: Path, **options: Any) -> runner.Outcome:
        return await original(
            jobs, out, provider_factory=lambda spec: FakeAgentProvider(), sleep=Sleeps(), **options
        )

    monkeypatch.setattr(runner, "run_benchmark", run)

    code = cli.main(
        [
            "run",
            "--agents",
            "stackdoctor",
            "--models",
            "gemini:fake-flash",
            "--runs",
            "1",
            "--out",
            str(tmp_path),
            "--scenarios-dir",
            str(ROOT),
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "2 runs finished now, 0 earlier," in captured.out
    assert "Resume later" not in captured.out
    assert "error: the benchmark stopped: 2 StackDoctor runs in a row" in captured.err
    assert (tmp_path / report.RESULTS_FILE).exists()


def test_a_rate_limit_defers_the_model_and_a_later_run_resumes(tmp_path: Path) -> None:
    limited = ProviderError("quota", kind="transient", status=429)
    lines: list[str] = []

    first = benchmark(
        tmp_path,
        FakeAgentProvider(errors={"http://api:8080": limited}),
        log=lines.append,
    )

    # wrong-service-port is the last job of run 1: after it is rate-limited,
    # the model's three run-2 jobs wait too. The baseline runs every time.
    assert (first.done, first.deferred, first.deferred_models) == (
        5,
        4,
        ["stackdoctor gemini:fake-flash"],
    )
    assert not Job(SCENARIOS[2], "stackdoctor", MODEL, 1).path(tmp_path).exists()
    assert any(line.startswith("deferred stackdoctor gemini:fake-flash: ") for line in lines)

    second = benchmark(tmp_path, FakeAgentProvider())

    assert (second.done, second.skipped, second.deferred) == (4, 5, 0)
    assert len(records(tmp_path)) == 9


def test_a_quota_the_provider_calls_exhausted_is_deferred(tmp_path: Path) -> None:
    exhausted = ProviderError("Limit reached on tokens per day", kind="exhausted", status=429)
    jobs = runner.plan(SCENARIOS[1:2], ["stackdoctor"], [MODEL], 1)

    outcome = benchmark(tmp_path, FakeAgentProvider(errors={"Db_Password": exhausted}), jobs)

    assert (outcome.done, outcome.deferred) == (0, 1)


def test_other_provider_failures_are_saved_and_reported_apart(tmp_path: Path) -> None:
    broken = ProviderError("unavailable", kind="transient", status=503)
    jobs = runner.plan(SCENARIOS[1:2], ["stackdoctor"], [MODEL], 1)

    outcome = benchmark(tmp_path, FakeAgentProvider(errors={"Db_Password": broken}), jobs)

    assert outcome.done == 1
    (record,) = records(tmp_path).values()
    assert record.stop_reason == "provider_error"
    assert record.failed
    report.write_report(tmp_path, SCENARIOS[1:2], jobs)
    text = (tmp_path / report.RESULTS_FILE).read_text(encoding="utf-8")
    assert "| `basic` | healthy | 0/0 (1 failed) |" in text


def test_a_missing_key_stops_before_any_run(tmp_path: Path) -> None:
    def unavailable(spec: ModelSpec) -> FakeAgentProvider:
        raise ProviderUnavailableError("Set STACKDOCTOR_GEMINI_API_KEY")

    with pytest.raises(ProviderUnavailableError):
        asyncio.run(
            runner.run_benchmark(
                runner.plan(SCENARIOS, LOCAL_AGENTS, [MODEL], 1),
                tmp_path,
                provider_factory=unavailable,
            )
        )

    assert not (tmp_path / runner.RUNS_DIR).exists()


def test_runs_on_one_provider_are_spaced_out(tmp_path: Path) -> None:
    sleeps = Sleeps()
    jobs = runner.plan(SCENARIOS[:2], ["stackdoctor"], [MODEL], 1)

    benchmark(
        tmp_path,
        FakeAgentProvider(),
        jobs,
        sleep=sleeps,
        pauses={"gemini": 10.0},
        clock=lambda: 100.0,
    )

    assert sleeps.delays == [10.0]


def test_a_finished_run_is_written_whole(tmp_path: Path) -> None:
    benchmark(tmp_path, FakeAgentProvider())

    assert not list(tmp_path.rglob("*.partial"))


# --- The report -------------------------------------------------------------------------


def test_the_report_has_totals_groups_scenarios_and_stop_reasons(tmp_path: Path) -> None:
    jobs = runner.plan(SCENARIOS, LOCAL_AGENTS, [MODEL], 2)
    benchmark(tmp_path, FakeAgentProvider(), jobs)

    report.write_report(tmp_path, SCENARIOS, jobs)

    text = (tmp_path / report.RESULTS_FILE).read_text(encoding="utf-8")
    assert "Finished runs: 9 of 9 planned." in text
    assert f"Prompt version: `{PROMPT_HASH}`." in text
    assert "| validate (rules only) | 1 | 2/3 (67%) | 1/2 (50%) | - | 0/1 (0%) |" in text
    assert (
        "| stackdoctor: gemini:fake-flash | 2 | 4/6 (67%) | 2/4 (50%) | 2/4 (50%) | 0/2 (0%) |"
        in text
    )
    assert "| Faults no rule detects | 0/1 | 0/2 |" in text
    assert "| `unknown-host` | rule | 1/1 | 2/2 |" in text
    assert "| stackdoctor: gemini:fake-flash | submitted 6 |" in text
    summary = json.loads((tmp_path / report.SUMMARY_FILE).read_text(encoding="utf-8"))
    assert (summary["planned_runs"], summary["finished_runs"]) == (9, 9)
    agent = summary["columns"][1]
    assert (agent["model"], agent["bugs_found"], agent["bugs_total"]) == ("gemini:fake-flash", 2, 4)
    assert agent["median_tokens"] == 254


def test_a_report_without_runs_has_empty_cells(tmp_path: Path) -> None:
    jobs = runner.plan(SCENARIOS[:1], ["stackdoctor"], [MODEL], 1)

    text = report.render([], SCENARIOS[:1], jobs)

    assert "Finished runs: 0 of 1 planned." in text
    assert (
        "| stackdoctor: gemini:fake-flash | 1 | - | - | - | - | n/a | 0 | 0 | - | - | - |" in text
    )
    assert "| `unknown-host` | rule | - |" in text


def test_mixed_prompt_versions_are_flagged(tmp_path: Path) -> None:
    benchmark(tmp_path, FakeAgentProvider())
    saved = report.load_records(tmp_path)
    changed = [saved[0].model_copy(update={"prompt_hash": "0000"}), *saved[1:]]

    text = report.render(changed, SCENARIOS, runner.plan(SCENARIOS, LOCAL_AGENTS, [MODEL], 2))

    assert "**Warning:** these results mix 2 prompt versions" in text


# --- Secrets and frozen prompts -------------------------------------------------------------


def test_result_files_contain_no_fixture_secret(tmp_path: Path) -> None:
    benchmark(tmp_path, FakeAgentProvider())
    report.write_report(tmp_path, SCENARIOS, runner.plan(SCENARIOS, LOCAL_AGENTS, [MODEL], 2))

    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert len(files) == 11
    for path in files:
        assert not SENTINEL.search(path.read_text(encoding="utf-8")), path


def test_committed_benchmark_results_contain_no_fixture_secret() -> None:
    for path in (REPO / "benchmarks").rglob("*"):
        if path.is_file():
            assert not SENTINEL.search(path.read_text(encoding="utf-8")), path


def test_prompts_are_pinned() -> None:
    assert asyncio.run(runner.prompt_hash()) == PROMPT_HASH
    assert PROMPT_HASH != M6_PROMPT_HASH  # results from the two are never mixed


# --- The command line --------------------------------------------------------------------


def test_model_specs() -> None:
    spec = ModelSpec.parse("groq:openai/gpt-oss-120b")

    assert (spec.provider, spec.model, str(spec)) == (
        "groq",
        "openai/gpt-oss-120b",
        "groq:openai/gpt-oss-120b",
    )
    assert spec.slug == "groq__openai_gpt-oss-120b"
    for bad in ("groq", ":m", "groq:"):
        with pytest.raises(ValueError, match="PROVIDER:MODEL"):
            ModelSpec.parse(bad)


def test_cli_runs_the_baseline_then_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--out", str(tmp_path), "--scenarios-dir", str(ROOT)]

    assert (
        cli.main(["run", "--agents", "baseline", "--scenarios", "basic", "unknown-host", *args])
        == 0
    )
    assert "2 runs finished now, 0 earlier, 0 left." in capsys.readouterr().out
    assert cli.main(["report", *args]) == 0

    plan = json.loads((tmp_path / runner.PLAN_FILE).read_text(encoding="utf-8"))
    assert plan["scenarios"] == ["basic", "unknown-host"]
    assert "Finished runs: 2 of 2 planned." in (tmp_path / report.RESULTS_FILE).read_text(
        encoding="utf-8"
    )


def test_cli_prints_the_resume_command_when_runs_are_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    limited = ProviderError("quota", kind="transient", status=429)
    provider = FakeAgentProvider(errors={"Db_Password": limited})
    original = runner.run_benchmark

    async def run(jobs: Sequence[Job], out: Path, **options: Any) -> runner.Outcome:
        return await original(jobs, out, provider_factory=provider_for, sleep=Sleeps(), **options)

    def provider_for(spec: ModelSpec) -> FakeAgentProvider:
        return provider

    monkeypatch.setattr(runner, "run_benchmark", run)

    code = cli.main(
        [
            "run",
            "--agents",
            "stackdoctor",
            "--models",
            "gemini:fake-flash",
            "--runs",
            "1",
            "--scenarios",
            "basic",
            "--out",
            str(tmp_path),
            "--scenarios-dir",
            str(ROOT),
        ]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "0 runs finished now, 0 earlier, 1 left." in out
    assert "Rate-limited for now: stackdoctor gemini:fake-flash." in out
    assert f"Resume later with: {cli.RESUME}" in out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["run", "--scenarios", "nope"], "unknown scenario"),
        (["run", "--models", "gemini"], "PROVIDER:MODEL"),
        (["report"], "run the benchmark first"),
    ],
)
def test_cli_usage_errors(
    argv: list[str], message: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main([*argv, "--out", str(tmp_path), "--scenarios-dir", str(ROOT)])

    assert code == 2
    assert message in capsys.readouterr().err


def test_cli_reports_a_missing_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("STACKDOCTOR_GEMINI_API_KEY", raising=False)
    # A key under the standard name is never used.
    monkeypatch.setenv("GEMINI_API_KEY", "SD_FAKE_SENTINEL_GEMINI_KEY_0701")

    code = cli.main(
        [
            "run",
            "--agents",
            "stackdoctor",
            "--models",
            "gemini:gemini-3.8-flash",
            "--scenarios",
            "basic",
            "--out",
            str(tmp_path),
            "--scenarios-dir",
            str(ROOT),
        ]
    )

    assert code == 2
    assert "Set STACKDOCTOR_GEMINI_API_KEY to use the Gemini provider" in capsys.readouterr().err


def test_cli_rejects_zero_runs(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["run", "--runs", "0"])

    assert "must be at least 1" in capsys.readouterr().err


def test_the_commit_is_recorded_and_marked_dirty(monkeypatch: pytest.MonkeyPatch) -> None:
    results = iter(
        [
            subprocess.CompletedProcess([], 0, stdout="abc1234\n"),
            subprocess.CompletedProcess([], 1),
        ]
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: next(results))

    assert cli._commit() == "abc1234-dirty"


def test_no_commit_without_git(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*args: Any, **kwargs: Any) -> None:
        raise OSError("git not found")

    monkeypatch.setattr(subprocess, "run", missing)

    assert cli._commit() is None


def test_the_benchmark_module_runs_as_a_script() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "stackdoctor.benchmark", "--help"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
    )

    assert result.returncode == 0, result.stderr
    assert "run" in result.stdout


def test_no_pause_when_the_last_run_on_a_provider_was_long_ago(tmp_path: Path) -> None:
    sleeps = Sleeps()
    ticks = iter(range(0, 10_000, 100))
    jobs = runner.plan(SCENARIOS[:2], ["stackdoctor"], [MODEL], 1)

    benchmark(
        tmp_path,
        FakeAgentProvider(),
        jobs,
        sleep=sleeps,
        pauses={"gemini": 10.0},
        clock=lambda: float(next(ticks)),
    )

    assert sleeps.delays == []


def test_the_watched_provider_passes_everything_through() -> None:
    fake = FakeAgentProvider(can_force_tool=False, max_request_tokens=6000)
    watched = runner._Watched(fake)

    assert (watched.name, watched.model, dict(watched.settings)) == (
        "gemini",
        "fake-flash",
        {"thinking_level": "low"},
    )
    assert (watched.can_force_tool, watched.max_request_tokens) == (False, 6000)
    assert watched.price() == FLASH_PRICE
    assert not watched.rate_limited


# --- Provider failures are tried again ---------------------------------------------------


def test_a_provider_failure_is_tried_again_up_to_three_times(tmp_path: Path) -> None:
    broken = ProviderError("unavailable", kind="transient", status=503)
    jobs = runner.plan(SCENARIOS[1:2], ["stackdoctor"], [MODEL], 1)
    failing = FakeAgentProvider(errors={"Db_Password": broken})

    for attempt in (1, 2, 3):
        outcome = benchmark(tmp_path, failing, jobs)
        (record,) = records(tmp_path).values()
        assert (outcome.done, record.attempts, record.failed) == (1, attempt, True)
        assert runner.remaining(jobs, tmp_path) == (0 if attempt == 3 else 1)

    # After the third failed try the run is final; a working provider is not asked.
    assert benchmark(tmp_path, FakeAgentProvider(), jobs).skipped == 1


def test_a_retried_failure_is_replaced_by_a_real_result(tmp_path: Path) -> None:
    broken = ProviderError("unavailable", kind="transient", status=503)
    jobs = runner.plan(SCENARIOS[1:2], ["stackdoctor"], [MODEL], 1)
    benchmark(tmp_path, FakeAgentProvider(errors={"Db_Password": broken}), jobs)

    benchmark(tmp_path, FakeAgentProvider(), jobs)

    (record,) = records(tmp_path).values()
    assert (record.stop_reason, record.attempts, record.failed) == ("submitted", 2, False)
    assert runner.remaining(jobs, tmp_path) == 0


def test_a_timeout_while_the_provider_failed_is_a_provider_failure(tmp_path: Path) -> None:
    benchmark(tmp_path, FakeAgentProvider())
    record = report.load_records(tmp_path)[1]

    timed_out = record.model_copy(update={"stop_reason": "timeout"})
    retried_out = timed_out.model_copy(update={"provider_errors": 4})

    assert not timed_out.failed
    assert retried_out.failed


def test_provider_errors_are_counted(tmp_path: Path) -> None:
    flaky = ProviderError("unavailable", kind="transient", status=503)
    provider = FakeAgentProvider()
    jobs = runner.plan(SCENARIOS[:1], ["stackdoctor"], [MODEL], 1)
    calls = {"n": 0}
    original = _FakeSession.send

    async def once_flaky(self: _FakeSession, message: Any, *, force_tool: Any = None) -> Turn:
        calls["n"] += 1
        if calls["n"] == 1:
            raise flaky
        return await original(self, message, force_tool=force_tool)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_FakeSession, "send", once_flaky)
        benchmark(tmp_path, provider, jobs)

    (record,) = records(tmp_path).values()
    assert (record.stop_reason, record.provider_errors) == ("submitted", 1)


def test_unprintable_characters_do_not_end_the_benchmark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", console)
    args = ["--out", str(tmp_path), "--scenarios-dir", str(ROOT)]

    assert cli.main(["run", "--agents", "baseline", "--scenarios", "basic", *args]) == 0
    print("\u2705 checked")  # not in cp1252

    console.flush()
    buffer = console.buffer
    assert isinstance(buffer, io.BytesIO)
    assert b"? checked" in buffer.getvalue()


def test_streams_without_reconfigure_are_left_alone() -> None:
    cli._replace_unprintable(object())


# --- Fewer runs for one model ------------------------------------------------------------


def test_a_model_can_have_fewer_runs() -> None:
    other = ModelSpec("groq", "m")

    jobs = runner.plan(SCENARIOS[:1], ["stackdoctor"], [MODEL, other], 3, {str(MODEL): 1})

    assert [(str(j.model), j.run) for j in jobs] == [
        ("gemini:fake-flash", 1),
        ("groq:m", 1),
        ("groq:m", 2),
        ("groq:m", 3),
    ]


def test_the_report_shows_runs_per_column_and_explains_the_trim(tmp_path: Path) -> None:
    other = ModelSpec("groq", "m")
    trim = {str(MODEL): 1, f"holmesgpt:{other}": 0}
    jobs = runner.plan(SCENARIOS[:1], runner.AGENTS, [MODEL, other], 3, trim)
    notes = runner.trim_notes(runner.AGENTS, [MODEL, other], 3, trim)

    text = report.render([], SCENARIOS[:1], jobs, notes)
    summary = report.summarize([], jobs)

    title = "stackdoctor: gemini:fake-flash (1 run per scenario, not 3)"
    assert f"| {title} | 1 |" in text
    assert "| stackdoctor: groq:m | 3 |" in text
    assert "| validate (rules only) | 1 |" in text
    assert "holmesgpt: groq:m" not in text.split("## How to read this")[0].replace(
        "holmesgpt on `groq:m`", ""
    )
    assert notes == [
        "**Fewer runs.** Most columns ran 3 times per scenario; these ran fewer, "
        f"{runner.TRIM_REASON}: stackdoctor on `gemini:fake-flash` (1), holmesgpt on "
        "`gemini:fake-flash` (1). Their counts are out of fewer runs, so they say less about "
        "how consistent each one is.",
        "**Not run**, for the same reason: holmesgpt on `groq:m`.",
    ]
    for note in notes:
        assert note in text
    assert [c["runs_per_scenario"] for c in summary["columns"]] == [1, 1, 3, 1]


def test_an_agent_specific_count_wins_over_the_models() -> None:
    trim = {str(MODEL): 1, f"holmesgpt:{MODEL}": 2}

    assert runner.runs_of("stackdoctor", MODEL, 3, trim) == 1
    assert runner.runs_of("holmesgpt", MODEL, 3, trim) == 2
    assert runner.runs_of("holmesgpt", ModelSpec("groq", "m"), 3, trim) == 3


def test_no_trim_notes_when_every_column_runs_fully() -> None:
    jobs = runner.plan(SCENARIOS[:1], LOCAL_AGENTS, [MODEL], 2)

    assert runner.trim_notes(LOCAL_AGENTS, [MODEL], 2) == []
    assert "Fewer runs" not in report.render([], SCENARIOS[:1], jobs)


def test_saved_runs_outside_the_plan_are_not_counted(tmp_path: Path) -> None:
    benchmark(tmp_path, FakeAgentProvider())  # two runs per scenario
    jobs = runner.plan(SCENARIOS, LOCAL_AGENTS, [MODEL], 1)

    report.write_report(tmp_path, SCENARIOS, jobs)

    text = (tmp_path / report.RESULTS_FILE).read_text(encoding="utf-8")
    assert "Finished runs: 6 of 6 planned." in text
    assert "Saved runs no longer in the plan, not counted: 3." in text


def test_cli_uses_the_m6_trim_by_default_and_takes_runs_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--out", str(tmp_path), "--scenarios-dir", str(ROOT), "--scenarios", "basic"]

    assert cli.main(["run", "--agents", "baseline", *args]) == 0
    plan = json.loads((tmp_path / runner.PLAN_FILE).read_text(encoding="utf-8"))
    assert plan["runs_for"] == dict(runner.DEFAULT_RUNS_FOR)

    extra = ["--runs-for", "groq:a/b=2", "--runs-for", "holmesgpt:groq:a/b=0"]
    assert cli.main(["run", "--agents", "baseline", *extra, *args]) == 0
    plan = json.loads((tmp_path / runner.PLAN_FILE).read_text(encoding="utf-8"))
    assert plan["runs_for"] == {
        **runner.DEFAULT_RUNS_FOR,
        "groq:a/b": 2,
        "holmesgpt:groq:a/b": 0,
    }
    assert "Report:" in capsys.readouterr().out


def test_the_m6_plan_has_171_runs() -> None:
    models = [ModelSpec.parse(m) for m in runner.DEFAULT_MODELS]
    jobs = runner.plan(
        load_scenarios(ROOT), runner.AGENTS, models, runner.DEFAULT_RUNS, runner.DEFAULT_RUNS_FOR
    )

    counts = {f"{c.agent}: {c.model}": c.runs for c in report.columns(jobs)}
    assert counts == {
        "baseline: None": 1,
        "stackdoctor: gemini:gemini-3.5-flash-lite": 3,
        "stackdoctor: groq:openai/gpt-oss-120b": 3,
        "holmesgpt: gemini:gemini-3.5-flash-lite": 1,
        "holmesgpt: groq:openai/gpt-oss-120b": 1,
    }
    assert len(jobs) == 171
    # Dropped models are not in the plan at all, for any agent.
    assert not set(runner.DROPPED_MODELS) & set(runner.DEFAULT_MODELS)
    assert not any(
        model in key for key in runner.DEFAULT_RUNS_FOR for model in runner.DROPPED_MODELS
    )


def _one_run(out: Path) -> RunRecord:
    benchmark(out, FakeAgentProvider(), [Job(SCENARIOS[0], "stackdoctor", MODEL, 1)])
    [record] = report.load_records(out)
    return record


def test_a_dropped_model_is_explained_with_its_saved_runs(tmp_path: Path) -> None:
    answered = _one_run(tmp_path)
    saved = [
        answered.model_copy(update={"stop_reason": "timeout", "provider_errors": 3}),
        answered.model_copy(update={"stop_reason": "timeout", "provider_errors": 3}),
        answered.model_copy(update={"stop_reason": "provider_error", "provider_errors": 4}),
        answered,
        answered.model_copy(update={"model": "groq:kept"}),
    ]

    notes = report.dropped_notes({str(MODEL): "too often unavailable", "groq:other": "gone"}, saved)

    assert notes == [
        f"**Dropped:** `{MODEL}`, too often unavailable. Its 4 saved runs, not counted: "
        "1 finished, 3 failed (provider_error 1, submitted 1, timeout 2), with 10 provider "
        "errors in all. Runs a rate limit or quota stopped are not saved, so they are not in "
        "these counts.",
        "**Dropped:** `groq:other`, gone. None of its runs were saved.",
    ]


def test_one_saved_run_and_one_error_are_singular(tmp_path: Path) -> None:
    record = _one_run(tmp_path).model_copy(update={"provider_errors": 1})

    [note] = report.dropped_notes({str(MODEL): "gone"}, [record])

    assert "Its 1 saved run, not counted: 1 finished, 0 failed (submitted 1)" in note
    assert "with 1 provider error in all" in note


def test_cli_drops_the_m6_dropped_models_unless_asked_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--out", str(tmp_path), "--scenarios-dir", str(ROOT), "--scenarios", "basic"]
    dropped, kept = list(runner.DROPPED_MODELS)

    assert cli.main(["run", "--agents", "baseline", *args]) == 0
    plan = json.loads((tmp_path / runner.PLAN_FILE).read_text(encoding="utf-8"))
    assert plan["dropped"] == dict(runner.DROPPED_MODELS)
    assert not set(runner.DROPPED_MODELS) & set(plan["models"])
    text = (tmp_path / report.RESULTS_FILE).read_text(encoding="utf-8")
    for model, reason in runner.DROPPED_MODELS.items():
        assert f"**Dropped:** `{model}`, {reason}." in text

    # Giving one dropped model with --models runs it again; the other stays dropped.
    assert cli.main(["run", "--agents", "baseline", "--models", dropped, *args]) == 0
    plan = json.loads((tmp_path / runner.PLAN_FILE).read_text(encoding="utf-8"))
    assert plan["dropped"] == {kept: runner.DROPPED_MODELS[kept]}
    # `report` uses the saved plan, so it keeps what `run` decided.
    assert cli.main(["report", *args[:4]]) == 0
    text = (tmp_path / report.RESULTS_FILE).read_text(encoding="utf-8")
    assert f"**Dropped:** `{dropped}`" not in text
    assert f"**Dropped:** `{kept}`" in text
    capsys.readouterr()


@pytest.mark.parametrize("value", ["groq:m", "=2", "groq:m=-1", "nomodel=2", "groq:m=x"])
def test_cli_rejects_bad_runs_for(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["run", "--runs-for", value])


def test_cli_passes_the_output_cap_to_every_stackdoctor_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[dict[str, Any]] = []

    def fake_create_provider(name: str, **kwargs: Any) -> FakeAgentProvider:
        created.append({"name": name, **kwargs})
        return FakeAgentProvider()

    async def run(jobs: Sequence[Job], out: Path, **options: Any) -> runner.Outcome:
        for spec in dict.fromkeys(job.model for job in jobs if job.model is not None):
            options["provider_factory"](spec)
        return runner.Outcome()

    monkeypatch.setattr(runner, "create_provider", fake_create_provider)
    monkeypatch.setattr(runner, "run_benchmark", run)

    code = cli.main(
        [
            "run",
            "--agents",
            "stackdoctor",
            "--models",
            "gemini:fake-flash",
            "groq:fake-oss",
            "--runs",
            "1",
            "--scenarios",
            "basic",
            "--max-output-tokens",
            "900",
            "--out",
            str(tmp_path),
            "--scenarios-dir",
            str(ROOT),
        ]
    )

    assert code == 0
    assert created == [
        {"name": "gemini", "model": "fake-flash", "max_output_tokens": 900},
        {"name": "groq", "model": "fake-oss", "max_output_tokens": 900},
    ]
