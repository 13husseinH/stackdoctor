"""Run the benchmark: every scenario, agent, model and run, one result file each.

The runner is resumable. Each run is written to its own file as soon as it
finishes (``runs/<scenario>/<agent>/<model>/run-<n>.json``) and skipped when
it already exists, so an interrupted benchmark, or one spread over several
days of free-tier limits, continues where it stopped.

A run that ends on a rate limit or quota (HTTP 429, or a quota the provider
calls exhausted) is not saved: it was not the model's fault, and the next
invocation runs it again. That model is skipped for the rest of the
invocation; the other models go on. Any other provider failure is saved and
reported apart from wrong answers, and so is a StackDoctor run in which every
tool call returned an error (``tool_failure``): the model never saw the
project. Two of those in a row stop the benchmark.

The order interleaves runs, scenarios and models (run 1 of everything first),
so a partial benchmark stays balanced, and a pause per provider spaces the
runs out for free-tier limits.

StackDoctor's agent runs in-process against an MCP server that serves the
scenario's captured ``docker compose config``; HolmesGPT gets the same server
over stdio (`stackdoctor.benchmark.holmes`). No Docker, and every agent and
run gets identical input. Every setting is the default: the default thinking
level, no fallback model, the provider's run limits.

The served capture names the project ``compose-project``. The fixtures' own
project names (``stackdoctor-bench-wrong-service-port``) would give the
answer away.
"""

import asyncio
import functools
import hashlib
import inspect
import json
import subprocess
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import AwareDatetime, BaseModel, ConfigDict, JsonValue

from stackdoctor import __version__
from stackdoctor.agent import prompts
from stackdoctor.agent.diagnosis import SUBMIT_DESCRIPTION, SUBMIT_PARAMETERS
from stackdoctor.agent.loop import Limits, run_agent
from stackdoctor.agent.providers import create_provider, provider_spec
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
from stackdoctor.benchmark import holmes
from stackdoctor.benchmark.scenarios import Group, Scenario
from stackdoctor.benchmark.scoring import Score, score_diagnosis, score_report
from stackdoctor.discovery import RunResult
from stackdoctor.mcp_server import create_server
from stackdoctor.validation import validate_project

Agent = Literal["baseline", "stackdoctor", "holmesgpt"]
AGENTS: tuple[Agent, ...] = ("baseline", "stackdoctor", "holmesgpt")
# The project name every agent sees (see the module docstring).
NEUTRAL_PROJECT = "compose-project"
DEFAULT_MODELS = (
    "gemini:gemini-3.5-flash-lite",
    "groq:openai/gpt-oss-120b",
)
# Models taken out of the M6 plan, and why. Their saved runs stay on disk, and
# the report says how they ended (report.dropped_notes).
DROPPED_MODELS: Mapping[str, str] = {
    "gemini:gemini-3.8-flash": "too often unavailable on the free tier to benchmark",
    "groq:qwen/qwen3.8-27b": (
        "rejected by Groq's free-tier limit of 1,000 output tokens per minute, "
        "which it applies to each request's expected output"
    ),
}
DEFAULT_RUNS = 3
# Runs per scenario where M6 runs fewer than DEFAULT_RUNS, to fit the free
# tiers' daily quotas (Groq: 200,000 tokens a day per model). A key is
# "provider:model" (every agent) or "agent:provider:model" (one agent, which
# wins); 0 means not run at all. The report shows the runs per scenario of
# every column and lists the trim.
DEFAULT_RUNS_FOR: Mapping[str, int] = {
    "holmesgpt:groq:openai/gpt-oss-120b": 1,
    "holmesgpt:gemini:gemini-3.5-flash-lite": 1,
}
TRIM_REASON = (
    "to fit the free tiers' daily quotas (Groq, for one, allows 200,000 tokens a day per model)"
)
DEFAULT_OUT = Path("benchmarks") / "results" / "m6"
RUNS_DIR = "runs"
PLAN_FILE = "plan.json"
# Seconds between the starts of two runs on one provider, for free-tier limits
# (Groq's free tier allows 8K tokens per minute per model; Gemini's a few
# requests per minute).
PAUSES: Mapping[str, float] = {"gemini": 20.0, "groq": 30.0}
# Seconds to wait before trying a rate-limited HolmesGPT run once more.
RATE_LIMIT_WAIT = 65.0
# Tries for a run that ends in a provider failure, over all invocations.
MAX_ATTEMPTS = 3
# Progress lines, flushed so a redirected log shows each run as it ends.
_print = functools.partial(print, flush=True)
# A StackDoctor run in which every tool call returned an error: the model never
# saw the project. Saved as a failure, not scored as a wrong answer.
TOOL_FAILURE = "tool_failure"
# Tool failures in a row (StackDoctor runs) after which the benchmark stops:
# the capture server is deterministic, so they point at a bug, and every
# further run would spend quota for nothing.
MAX_TOOL_FAILURES = 2
# Stop reasons that are the provider's, the server's or the tools' failure,
# not the agent's.
FAILURE_REASONS = frozenset({"provider_error", "server_error", TOOL_FAILURE})
RATE_LIMITED = 429
# Characters of a tool error kept in a tool failure's stop detail.
ERROR_EXCERPT = 200

Sleep = Callable[[float], Awaitable[None]]
Log = Callable[[str], None]


class RunRecord(BaseModel):
    """One finished run: what was run, how it went, and its score."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario: str
    group: Group
    agent: str
    # "provider:model"; None for the baseline, which uses no model.
    model: str | None
    run: int
    finished_at: AwareDatetime
    git_commit: str | None
    prompt_hash: str
    agent_version: str
    settings: dict[str, str]
    stop_reason: str
    stop_detail: str | None
    duration_seconds: float
    input_tokens: int
    output_tokens: int
    thinking_tokens: int
    estimated_cost_usd: float | None
    tool_calls: int | None
    model_calls: int | None
    score: Score
    # The full answer: the Diagnosis, the validation report, or free text.
    answer: dict[str, JsonValue]
    # Provider errors during the run, retried or not.
    provider_errors: int = 0
    # Which try this is: a provider failure is tried again, up to MAX_ATTEMPTS.
    attempts: int = 1
    # Tool calls whose result was an error (StackDoctor runs).
    tool_errors: int = 0

    @property
    def failed(self) -> bool:
        """The provider, the server or the tools failed: the run says nothing about the agent.

        A timeout counts too when the provider kept failing during the run:
        the time went to retries, not to the agent.
        """
        if self.stop_reason in FAILURE_REASONS:
            return True
        return self.stop_reason == "timeout" and self.provider_errors > 0


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str

    @classmethod
    def parse(cls, text: str) -> "ModelSpec":
        provider, colon, model = text.partition(":")
        if not colon or not provider or not model:
            raise ValueError(f"expected PROVIDER:MODEL, got {text!r}")
        return cls(provider, model)

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"

    @property
    def slug(self) -> str:
        """A directory name: ':' and '/' are not allowed in file names everywhere."""
        return f"{self.provider}__{self.model.replace('/', '_')}"


@dataclass(frozen=True)
class Job:
    scenario: Scenario
    agent: str
    model: ModelSpec | None
    run: int

    def path(self, out: Path) -> Path:
        model = self.model.slug if self.model is not None else "rules"
        return out / RUNS_DIR / self.scenario.name / self.agent / model / f"run-{self.run}.json"


def plan(
    scenarios: Sequence[Scenario],
    agents: Sequence[str],
    models: Sequence[ModelSpec],
    runs: int,
    runs_for: Mapping[str, int] | None = None,
) -> list[Job]:
    """Every job, run 1 of everything first. The deterministic baseline runs once.

    ``runs_for`` gives a model, or one agent on a model, its own number of runs
    (see DEFAULT_RUNS_FOR).
    """
    jobs = []
    for run in range(1, runs + 1):
        for scenario in scenarios:
            for agent in agents:
                if agent == "baseline":
                    if run == 1:
                        jobs.append(Job(scenario, agent, None, 1))
                    continue
                jobs.extend(
                    Job(scenario, agent, model, run)
                    for model in models
                    if run <= runs_of(agent, model, runs, runs_for)
                )
    return jobs


def runs_of(
    agent: str, model: ModelSpec, runs: int, runs_for: Mapping[str, int] | None = None
) -> int:
    """Runs per scenario for one agent on one model."""
    given = runs_for or {}
    return given.get(f"{agent}:{model}", given.get(str(model), runs))


def trim_notes(
    agents: Sequence[str],
    models: Sequence[ModelSpec],
    runs: int,
    runs_for: Mapping[str, int] | None = None,
) -> list[str]:
    """What the report says about agents and models run fewer times, or not at all."""
    fewer, dropped = [], []
    for agent in agents:
        if agent == "baseline":
            continue
        for model in models:
            count = runs_of(agent, model, runs, runs_for)
            if count == 0:
                dropped.append(f"{agent} on `{model}`")
            elif count < runs:
                fewer.append(f"{agent} on `{model}` ({count})")
    notes = []
    if fewer:
        notes.append(
            f"**Fewer runs.** Most columns ran {runs} times per scenario; these ran fewer, "
            f"{TRIM_REASON}: {', '.join(fewer)}. Their counts are out of fewer runs, so they say "
            "less about how consistent each one is."
        )
    if dropped:
        notes.append(f"**Not run**, for the same reason: {', '.join(dropped)}.")
    return notes


class Deferred(Exception):
    """A rate limit or quota stopped the run: run it again later."""


@dataclass
class Outcome:
    done: int = 0
    skipped: int = 0
    deferred: int = 0
    deferred_models: list[str] = field(default_factory=list)
    # Why the benchmark stopped before the end, if it did.
    stopped: str | None = None


ProviderFactory = Callable[[ModelSpec], LLMProvider]


def default_provider(spec: ModelSpec, max_output_tokens: int | None = None) -> LLMProvider:
    return create_provider(spec.provider, model=spec.model, max_output_tokens=max_output_tokens)


async def run_benchmark(
    jobs: Sequence[Job],
    out: Path,
    *,
    provider_factory: ProviderFactory = default_provider,
    holmes_path: str | None = None,
    holmes_runner: holmes.Runner = subprocess.run,
    git_commit: str | None = None,
    pauses: Mapping[str, float] = PAUSES,
    sleep: Sleep = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    log: Log = _print,
) -> Outcome:
    """Run every job whose result file does not exist yet.

    Stops early, with ``Outcome.stopped`` set, after MAX_TOOL_FAILURES
    StackDoctor runs in a row in which every tool call returned an error.

    Raises:
        ProviderUnavailableError: before any run, if a model's provider
            cannot be created (a missing key or SDK), or HolmesGPT is
            needed and not installed at its pinned version.
    """
    # Checked first, so a missing key stops the benchmark before any run.
    created = {
        str(spec): provider_factory(spec)
        for spec in dict.fromkeys(
            job.model for job in jobs if job.model is not None and job.agent == "stackdoctor"
        )
    }
    holmes_jobs = [job for job in jobs if job.agent == "holmesgpt" and job.model is not None]
    agent = _HolmesAgent(holmes_path, holmes_runner)
    if holmes_jobs:
        agent.prepare({job.model.provider for job in holmes_jobs if job.model is not None})
    fingerprint = await prompt_hash()
    outcome = Outcome()
    last_start: dict[str, float] = {}
    tool_failures = 0
    for job in jobs:
        path = job.path(out)
        attempts = 1
        if path.exists():
            previous = _read(path)
            if not previous.failed or previous.attempts >= MAX_ATTEMPTS:
                outcome.skipped += 1
                continue
            # A provider failure is tried again, up to MAX_ATTEMPTS in all.
            attempts = previous.attempts + 1
        label = _label(job)
        if label in outcome.deferred_models:
            outcome.deferred += 1
            continue
        context = _Context(created, agent, fingerprint, git_commit, clock, sleep, attempts)
        result = await _attempt(job, context, last_start, pauses)
        if isinstance(result, Deferred) and job.agent == "holmesgpt":
            # HolmesGPT has no backoff of its own for a per-minute limit:
            # wait for it to reset and try once more.
            log(f"rate-limited: {label}; waiting {RATE_LIMIT_WAIT:.0f} s to try again")
            await sleep(RATE_LIMIT_WAIT)
            result = await _attempt(job, context, last_start, pauses)
        if isinstance(result, Deferred):
            outcome.deferred += 1
            outcome.deferred_models.append(label)
            log(f"deferred {label}: {result}; its remaining runs wait for the next invocation")
            continue
        record = result
        _write(path, record)
        outcome.done += 1
        log(_line(record))
        if job.agent == "stackdoctor":
            tool_failures = tool_failures + 1 if record.stop_reason == TOOL_FAILURE else 0
            if tool_failures >= MAX_TOOL_FAILURES:
                outcome.stopped = (
                    f"{tool_failures} StackDoctor runs in a row got only errors from every "
                    f"tool call, the last: {record.stop_detail}"
                )
                log(f"stopping: {outcome.stopped}")
                break
    return outcome


def remaining(jobs: Sequence[Job], out: Path) -> int:
    """Jobs without a final result: not run yet, or a provider failure to try again."""
    left = 0
    for job in jobs:
        path = job.path(out)
        if not path.exists():
            left += 1
            continue
        record = _read(path)
        if record.failed and record.attempts < MAX_ATTEMPTS:
            left += 1
    return left


async def _pace(
    provider: str,
    last_start: dict[str, float],
    pauses: Mapping[str, float],
    sleep: Sleep,
    clock: Callable[[], float],
) -> None:
    if provider in last_start:
        wait = last_start[provider] + pauses.get(provider, 0.0) - clock()
        if wait > 0:
            await sleep(wait)
    last_start[provider] = clock()


@dataclass(frozen=True)
class _Context:
    """What every run of one invocation shares."""

    created: Mapping[str, LLMProvider]
    agent: "_HolmesAgent"
    fingerprint: str
    git_commit: str | None
    clock: Callable[[], float]
    sleep: Sleep
    attempts: int


async def _attempt(
    job: Job, context: _Context, last_start: dict[str, float], pauses: Mapping[str, float]
) -> "RunRecord | Deferred":
    if job.model is not None:
        await _pace(job.model.provider, last_start, pauses, context.sleep, context.clock)
    try:
        return await _run(job, context)
    except Deferred as error:
        return error


def _label(job: Job) -> str:
    return f"{job.agent} {job.model}"


def _read(path: Path) -> RunRecord:
    return RunRecord.model_validate_json(path.read_text(encoding="utf-8"))


async def prompt_hash() -> str:
    """A fingerprint of everything the model is told: prompts and tool descriptions.

    Every result records this, and a test pins it, so results from
    different prompts are never mixed by accident (docs/benchmark.md).
    """
    server = create_server([Path()], live_tools=False)
    tools = await server.list_tools()
    parts = [
        prompts.SYSTEM_PROMPT,
        prompts.INITIAL_MESSAGE,
        prompts.LIMIT_REACHED,
        prompts.TEXT_ONLY,
        prompts.NOTHING_CHECKED,
        prompts.handover_message("{collected}"),
        prompts.repair_message(["{problem}"]),
        prompts.rejected_message("{problem}", ["{tool}"]),
        SUBMIT_DESCRIPTION,
        json.dumps(SUBMIT_PARAMETERS, sort_keys=True),
        # Normalized as the agent normalizes them: Python 3.13 strips
        # docstring indentation itself, and the hash must not depend on it.
        *(
            f"{tool.name}: {inspect.cleandoc(tool.description or '')}"
            for tool in sorted(tools, key=lambda t: t.name)
        ),
    ]
    return hashlib.sha256("\n\x00\n".join(parts).encode()).hexdigest()[:16]


def served_config(directory: Path) -> str:
    """The scenario's capture as agents see it: with a neutral project name."""
    text = (directory / "config.json").read_text(encoding="utf-8")
    name = json.loads(text)["name"]
    return text.replace(name, NEUTRAL_PROJECT)


def capture_server(directory: Path) -> MCPServer:
    """StackDoctor's MCP server, serving a scenario's capture instead of running Compose."""
    captured = RunResult(0, served_config(directory), "")

    def runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        return captured

    return create_server([directory], runner=runner, live_tools=False, log_level="WARNING")


# --- One run ------------------------------------------------------------------------


async def _run(job: Job, context: _Context) -> RunRecord:
    created, agent, clock, sleep = context.created, context.agent, context.clock, context.sleep
    common: dict[str, Any] = {
        "scenario": job.scenario.name,
        "group": job.scenario.answer.group,
        "agent": job.agent,
        "run": job.run,
        "git_commit": context.git_commit,
        "prompt_hash": context.fingerprint,
        "attempts": context.attempts,
        "agent_version": __version__,
        "model": str(job.model) if job.model is not None else None,
    }
    started = clock()
    if job.model is None:
        report = validate_project(job.scenario.project)
        return RunRecord(
            **common,
            finished_at=datetime.now(UTC),
            settings={},
            stop_reason="completed",
            stop_detail=None,
            duration_seconds=round(clock() - started, 3),
            input_tokens=0,
            output_tokens=0,
            thinking_tokens=0,
            estimated_cost_usd=0.0,
            tool_calls=None,
            model_calls=None,
            score=score_report(job.scenario.answer, report),
            answer=report.model_dump(mode="json"),
        )

    if job.agent == "holmesgpt":
        assert job.model is not None  # the baseline returned above
        try:
            fields = await holmes.run_holmes(
                agent.path,
                job.scenario.directory,
                job.model.provider,
                job.model.model,
                job.scenario.answer,
                runner=agent.runner,
                clock=clock,
            )
        except holmes.HolmesRateLimited as error:
            raise Deferred(str(error)) from None
        return RunRecord(
            **{**common, "agent_version": holmes.HOLMES_VERSION},
            finished_at=datetime.now(UTC),
            settings={"max_steps": str(holmes.MAX_STEPS)},
            **fields,
        )

    watched = _Watched(created[str(job.model)])
    spec = provider_spec(job.model.provider)
    # Absolute: the server resolves a relative project_dir against its root,
    # which is the scenario directory itself, so a relative path (as the
    # command line loads scenarios) would point inside it and every tool call
    # would fail. The model never sees project_dir: the loop passes it.
    directory = job.scenario.directory.resolve()
    diagnosis = await run_agent(
        watched,
        capture_server(directory),
        project_dir=str(directory),
        limits=Limits(
            timeout_seconds=spec.max_time_seconds,
            max_backoff_seconds=spec.max_backoff_seconds,
        ),
        sleep=sleep,
    )
    run = diagnosis.run
    if run.stop_reason == "provider_error" and watched.rate_limited:
        raise Deferred(run.stop_detail or "rate limited")
    stop_reason: str = run.stop_reason
    stop_detail = run.stop_detail
    if watched.tool_results and watched.tool_errors == watched.tool_results:
        # The model never saw the project, so its answer says nothing about it.
        stop_reason = TOOL_FAILURE
        stop_detail = (
            f"all {watched.tool_errors} tool calls returned an error "
            f"(first: {watched.first_tool_error}); the run stopped with {run.stop_reason}"
            + (f": {run.stop_detail}" if run.stop_detail else "")
        )
    return RunRecord(
        **common,
        finished_at=datetime.now(UTC),
        settings=dict(run.settings),
        stop_reason=stop_reason,
        stop_detail=stop_detail,
        duration_seconds=run.duration_seconds,
        input_tokens=run.input_tokens,
        output_tokens=run.output_tokens,
        thinking_tokens=run.thinking_tokens,
        estimated_cost_usd=run.estimated_cost_usd,
        tool_calls=run.tool_calls,
        model_calls=run.model_calls,
        score=score_diagnosis(job.scenario.answer, diagnosis),
        answer=diagnosis.model_dump(mode="json"),
        provider_errors=watched.errors,
        tool_errors=watched.tool_errors,
    )


@dataclass
class _HolmesAgent:
    """Where HolmesGPT is and how to start it; checked once, before any run."""

    configured: str | None
    runner: holmes.Runner
    path: str = ""

    def prepare(self, providers: set[str]) -> None:
        self.path = self.configured or holmes.find_holmes()
        found = self.runner(
            [self.path, "version"], capture_output=True, text=True, check=False, timeout=120
        )
        installed = (found.stdout or "").strip().splitlines()
        if not installed or installed[-1].strip() != holmes.HOLMES_VERSION:
            raise ProviderUnavailableError(
                f"The benchmark needs HolmesGPT {holmes.HOLMES_VERSION}; found "
                f"{installed[-1] if installed else 'no version'}. Install it with: {holmes.INSTALL}"
            )
        for provider in sorted(providers):
            holmes.check_key(provider)


class _Watched:
    """A provider that remembers the last error its sessions raised.

    It also counts the tool results the model received, and those that were
    errors: a result the loop wraps as tool output whose payload is an error.
    The loop's own notes (an unknown tool, the call limit) are not tool output.
    """

    def __init__(self, provider: LLMProvider) -> None:
        self._provider = provider
        self.last_error: ProviderError | None = None
        self.errors = 0
        self.tool_results = 0
        self.tool_errors = 0
        self.first_tool_error: str | None = None

    def count(self, message: str | Sequence[ToolResult]) -> None:
        """Count the tool results in a message the provider accepted."""
        if isinstance(message, str):
            return
        for result in message:
            output = result.content.get("untrusted_tool_output")
            if output is None:
                continue
            self.tool_results += 1
            if isinstance(output, dict) and "error" in output:
                self.tool_errors += 1
                if self.first_tool_error is None:
                    self.first_tool_error = str(output["error"])[:ERROR_EXCERPT]

    @property
    def rate_limited(self) -> bool:
        error = self.last_error
        return error is not None and (error.kind == "exhausted" or error.status == RATE_LIMITED)

    @property
    def name(self) -> str:
        return self._provider.name

    @property
    def model(self) -> str:
        return self._provider.model

    @property
    def settings(self) -> Mapping[str, str]:
        return self._provider.settings

    @property
    def can_force_tool(self) -> bool:
        return self._provider.can_force_tool

    @property
    def max_request_tokens(self) -> int | None:
        return self._provider.max_request_tokens

    def price(self) -> Price | None:
        return self._provider.price()

    def start(self, system: str, tools: Sequence[ToolSpec]) -> Session:
        return _WatchedSession(self, self._provider.start(system, tools))


@dataclass
class _WatchedSession:
    owner: _Watched
    session: Session

    async def send(
        self, message: str | Sequence[ToolResult], *, force_tool: str | None = None
    ) -> Turn:
        try:
            turn = await self.session.send(message, force_tool=force_tool)
        except ProviderError as error:
            self.owner.last_error = error
            self.owner.errors += 1
            raise
        self.owner.last_error = None
        # Counted once accepted: a message that failed is sent again, and
        # would otherwise be counted twice.
        self.owner.count(message)
        return turn


def _write(path: Path, record: RunRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(record.model_dump_json(indent=2) + "\n", encoding="utf-8")
    # A whole file or none: an interrupted write is never mistaken for a run.
    partial.replace(path)


def _line(record: RunRecord) -> str:
    score = record.score
    bugs = f"bugs {len(score.bugs_found)}/{score.bugs_total}" if score.bugs_total else ""
    verdict = "ok" if score.status_correct else "wrong"
    return (
        f"{record.scenario} | {record.agent} {record.model or ''} #{record.run} | "
        f"{record.stop_reason}, verdict {verdict} {bugs} | {record.duration_seconds:.1f}s"
    )
