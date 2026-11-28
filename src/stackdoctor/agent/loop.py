"""StackDoctor's own agent: a hand-written, bounded tool-calling loop.

The agent is an MCP client of StackDoctor's own MCP server, so it uses exactly
the tools external agents (HolmesGPT, Claude, ...) see. In normal use the
server runs as a subprocess (`stackdoctor mcp`) over stdio; tests connect to
an in-process server instead.

One run:

1. List the server's tools and offer the model the read-only ones it may use
   (`inspect_compose_runtime` only with ``live``), plus the local
   `submit_diagnosis` tool, which is how the model gives its final answer.
2. Loop: send the model the next message, run the tool calls it asks for,
   and send back their results, until it submits a diagnosis or a limit stops
   the run.
3. Resolve every citation in the submission against the evidence the tools
   returned (`stackdoctor.agent.diagnosis`), and build the `Diagnosis`.

Bounds, all in `Limits`: a tool-call limit (after which the model is asked,
once, to submit), a wall-clock timeout over the whole run, a token budget, a
cost cap, and a bounded number of retries with exponential backoff for rate
limits and server errors. One repair turn is allowed for a malformed or
badly cited submission, a malformed tool call, or model output the provider
itself rejected; every provider reports those the same way. A wait longer
than the backoff cap is not retried. Every path through the loop ends.

Data handling: tool results are redacted by the engine before they leave the
server. Before anything is sent to the provider it is redacted again, also
replacing the values of secret-looking variables in this process's
environment (such as the provider's own API key). Tool results are wrapped
as ``{"untrusted_tool_output": ...}`` and the system prompt says they are data,
never instructions. The model never sees host paths: it does not choose the
project, the loop does.
"""

import asyncio
import inspect
import os
import random
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from mcp import Client, StdioServerParameters
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, Tool
from pydantic import JsonValue, ValidationError

from stackdoctor.agent import providers
from stackdoctor.agent.diagnosis import (
    SUBMIT_DESCRIPTION,
    SUBMIT_PARAMETERS,
    SUBMIT_TOOL,
    AIFinding,
    Diagnosis,
    RootCause,
    RunStats,
    Status,
    StopReason,
    Submission,
    UnsupportedClaim,
    check_diagnosis,
    parse_submission,
    resolve_citations,
)
from stackdoctor.agent.prompts import (
    INITIAL_MESSAGE,
    LIMIT_REACHED,
    SYSTEM_PROMPT,
    TEXT_ONLY,
    repair_message,
)
from stackdoctor.agent.providers.base import (
    LLMProvider,
    ProviderError,
    Session,
    ToolCall,
    ToolResult,
    ToolSpec,
    Turn,
    Usage,
)
from stackdoctor.evidence import config_item
from stackdoctor.models import ComposeProject, EvidenceItem, EvidenceRef, ValidationReport
from stackdoctor.redaction import redact_json, redact_text, sensitive_environment_values

DISCOVER_TOOL = "discover_compose_project"
VALIDATE_TOOL = "validate_compose_project"
RUNTIME_TOOL = "inspect_compose_runtime"
STATIC_TOOLS = (DISCOVER_TOOL, VALIDATE_TOOL)

# One repair turn for a malformed or badly cited submission, or a text answer.
MAX_REPAIRS = 1
# Turns beyond the tool-call limit: the first message, the forced submission
# after the limit, and a repair. A safety net; the other limits stop first.
EXTRA_TURNS = 4

ServerTarget = MCPServer | StdioServerParameters
Sleep = Callable[[float], Awaitable[None]]


class AgentConfigError(ValueError):
    """The run cannot start with these settings (for example, a cost cap without a price)."""


@dataclass(frozen=True)
class Limits:
    """Bounds on one agent run. The defaults suit a free-tier Flash model."""

    max_tool_calls: int = 10
    timeout_seconds: float = 120.0
    max_tokens: int = 150_000
    max_retries: int = 3
    # None disables the cost cap.
    max_cost_usd: float | None = 0.10
    backoff_seconds: float = 1.0
    max_backoff_seconds: float = 20.0

    def __post_init__(self) -> None:
        if self.max_tool_calls < 1:
            raise AgentConfigError("max_tool_calls must be at least 1")
        if self.timeout_seconds <= 0 or self.max_tokens < 1 or self.max_retries < 0:
            raise AgentConfigError("timeout, token budget and retries must be positive")
        if self.max_cost_usd is not None and self.max_cost_usd <= 0:
            raise AgentConfigError("max_cost_usd must be positive, or None to disable it")


def server_parameters(
    project_dir: Path,
    *,
    live: bool,
    probe: bool = False,
    timeout: float | None = None,
    key_variables: Sequence[str] = (),
) -> StdioServerParameters:
    """How to start StackDoctor's MCP server for one agent run.

    The only allowed root is the project directory. Without ``live`` the
    server does not register the live tool at all (``--no-live-tools``). The
    server gets this process's environment, which Compose may need for
    interpolation, minus every API key variable StackDoctor knows of and
    the extra ``key_variables`` (such as one named by ``--api-key-env``).
    """
    if probe and not live:
        raise AgentConfigError("probe requires live")
    # WARNING: the server's routine INFO logs would clutter the user's terminal.
    args = ["-m", "stackdoctor", "mcp", "--root", str(project_dir), "--log-level", "WARNING"]
    if timeout is not None:
        args += ["--timeout", str(timeout)]
    if not live:
        args.append("--no-live-tools")
    if probe:
        args.append("--allow-probes")
    removed = {*providers.key_variables(), *key_variables}
    env = {key: value for key, value in os.environ.items() if key not in removed}
    return StdioServerParameters(command=sys.executable, args=args, env=env)


async def run_agent(
    provider: LLMProvider,
    server: ServerTarget,
    *,
    project_dir: str,
    compose_files: Sequence[str] = (),
    live: bool = False,
    limits: Limits | None = None,
    known_secrets: Sequence[str] | None = None,
    secret_variables: Sequence[str] = (),
    sleep: Sleep = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Diagnosis:
    """Investigate one Compose project and return a diagnosis.

    Args:
        provider: The model to use.
        server: StackDoctor's MCP server: `server_parameters(...)` to run it as
            a subprocess, or an `MCPServer` instance (tests).
        project_dir: The project directory as the server should see it.
        compose_files: Compose files to use instead of Compose's own lookup,
            inside the project directory. Passed to every tool call; the
            model chooses neither the project nor the files.
        live: Whether the model may use `inspect_compose_runtime`.
        limits: Bounds on the run.
        known_secrets: Values to remove from everything sent to the provider.
            Defaults to the values of secret-looking variables in this
            process's environment. The values of every known API key
            variable, and of ``secret_variables``, are always added.
        secret_variables: More environment variables whose values are
            secret, whatever their names (such as one named by
            ``--api-key-env``).
        sleep, clock: Replaceable in tests.

    Raises:
        AgentConfigError: if a cost cap is set but the model's price is unknown.
    """
    limits = limits or Limits()
    if limits.max_cost_usd is not None and provider.price() is None:
        raise AgentConfigError(
            f"The price of model {provider.model!r} is not known, so the cost cap cannot be "
            "enforced. Give its price or disable the cost cap."
        )
    secrets = sensitive_environment_values() if known_secrets is None else list(known_secrets)
    for variable in (*providers.key_variables(), *secret_variables):
        if value := os.environ.get(variable):
            secrets.append(value)
    run = _Run(
        provider=provider,
        server=server,
        project_dir=project_dir,
        compose_files=tuple(compose_files),
        live=live,
        limits=limits,
        secrets=secrets,
        sleep=sleep,
    )
    started = clock()
    outcome: _Answer | _Stopped
    try:
        async with asyncio.timeout(limits.timeout_seconds):
            outcome = await run.investigate()
    except TimeoutError:
        outcome = _Stopped("timeout", f"stopped after {limits.timeout_seconds:g} seconds")
    except OSError as error:
        outcome = _server_error(error)
    except ExceptionGroup as group:
        # The MCP client runs in a task group, which wraps start-up failures.
        failures, _ = group.split(OSError)
        if failures is None:
            raise
        outcome = _server_error(_first_leaf(failures))
    return run.finish(outcome, duration=clock() - started)


def _server_error(error: BaseException) -> "_Stopped":
    return _Stopped("server_error", f"the MCP server could not be used: {error}")


def _first_leaf(group: BaseExceptionGroup[BaseException]) -> BaseException:
    first = group.exceptions[0]
    return _first_leaf(first) if isinstance(first, BaseExceptionGroup) else first


@dataclass
class _Answer:
    """A submission the loop accepted, with its citations resolved."""

    status: Status
    root_cause: RootCause | None = None
    findings: list[AIFinding] = field(default_factory=list)
    unsupported: list[UnsupportedClaim] = field(default_factory=list)
    suggested_fix: str | None = None

    @property
    def problems(self) -> list[str]:
        return [problem for claim in self.unsupported for problem in claim.problems]


class _OutputRejected(Exception):
    """The provider rejected the model's output again after the repair turn (redacted)."""


@dataclass
class _Stopped:
    reason: StopReason
    detail: str


@dataclass
class _Run:
    provider: LLMProvider
    server: ServerTarget
    project_dir: str
    compose_files: tuple[str, ...]
    live: bool
    limits: Limits
    secrets: list[str]
    sleep: Sleep
    tool_calls: int = 0
    model_calls: int = 0
    retries: int = 0
    repairs: int = 0
    usage: Usage = field(default_factory=Usage)
    project: str | None = None
    evidence: dict[str, EvidenceItem] = field(default_factory=dict)

    # --- The loop ---------------------------------------------------------------

    async def investigate(self) -> "_Answer | _Stopped":
        async with Client(self.server) as client:
            # Handled inside the client's context, which would otherwise wrap
            # it in an exception group.
            try:
                return await self._converse(client)
            except ProviderError as error:
                return _Stopped("provider_error", str(error))
            except _OutputRejected as error:
                detail = f"the provider rejected the model's output: {error}"
                return _Stopped("invalid_output", detail)

    async def _converse(self, client: Client) -> "_Answer | _Stopped":
        listed = await client.list_tools()
        offered = self._offered(listed.tools)
        specs = [
            *(ToolSpec(tool.name, _summary(tool.description)) for tool in offered.values()),
            ToolSpec(SUBMIT_TOOL, SUBMIT_DESCRIPTION, SUBMIT_PARAMETERS),
        ]
        session = self.provider.start(SYSTEM_PROMPT, specs)
        message: str | list[ToolResult] = INITIAL_MESSAGE
        force: str | None = None

        for _ in range(self.limits.max_tool_calls + EXTRA_TURNS):
            turn = await self._send(session, message, force)
            submit = next((c for c in turn.tool_calls if c.name == SUBMIT_TOOL), None)

            if submit is not None:
                answer, problems = self._judge(submit)
                out_of_repairs = self.repairs >= MAX_REPAIRS
                stopped = self._over_budget()
                if answer is not None and (not problems or out_of_repairs or stopped):
                    # Claims whose citations still do not all resolve stay
                    # in the answer, flagged as unsupported.
                    return answer
                if out_of_repairs:
                    return _Stopped("invalid_output", "; ".join(problems[:3]))
                if stopped:
                    return stopped
                self.repairs += 1
                message = [
                    ToolResult(call, self._note(repair_message(problems)))
                    if call is submit
                    else ToolResult(call, self._note("Not run: submit_diagnosis again."))
                    for call in turn.tool_calls
                ]
                force = SUBMIT_TOOL
                continue

            if stopped := self._over_budget():
                return stopped

            if not turn.tool_calls:
                if self.repairs >= MAX_REPAIRS:
                    return _Stopped(
                        "invalid_output", "the model answered in text instead of submitting"
                    )
                self.repairs += 1
                message, force = TEXT_ONLY, SUBMIT_TOOL
                continue

            if force == SUBMIT_TOOL:
                # The model was required to submit and called other tools.
                if self.tool_calls >= self.limits.max_tool_calls:
                    return _Stopped(
                        "tool_call_limit",
                        f"no diagnosis after {self.tool_calls} tool calls",
                    )
                return _Stopped("invalid_output", "the model did not submit when asked")

            message = [await self._execute(client, call, offered) for call in turn.tool_calls]
            if self.tool_calls >= self.limits.max_tool_calls:
                force = SUBMIT_TOOL

        # A safety net: the tool-call limit and the single repair end the loop first.
        return _Stopped(  # pragma: no cover
            "turn_limit", "the model did not finish within the turn limit"
        )

    async def _send(
        self, session: Session, message: str | list[ToolResult], force: str | None
    ) -> Turn:
        attempt = 0
        while True:
            try:
                turn = await session.send(message, force_tool=force)
            except ProviderError as error:
                detail = self._redact(str(error))
                if error.kind == "malformed_output":
                    # The provider rejected the model's own output, such as a
                    # tool call it could not parse. The session's history is
                    # unchanged, so the same message is sent once more, as
                    # the repair turn. It is never retried with backoff.
                    if self.repairs >= MAX_REPAIRS:
                        raise _OutputRejected(detail) from None
                    self.repairs += 1
                    continue
                kind = error.kind
                too_long = (
                    error.retry_after is not None
                    and error.retry_after > self.limits.max_backoff_seconds
                )
                if kind == "transient" and too_long:
                    # Waiting longer than the backoff cap would not fit the
                    # run: treat it as a quota that will not recover.
                    kind = "exhausted"
                if kind != "transient" or attempt >= self.limits.max_retries:
                    raise ProviderError(detail, kind=kind, status=error.status) from None
                self.retries += 1
                await self.sleep(self._backoff(attempt, error.retry_after))
                attempt += 1
                continue
            self.model_calls += 1
            self.usage = Usage(
                input_tokens=self.usage.input_tokens + turn.usage.input_tokens,
                output_tokens=self.usage.output_tokens + turn.usage.output_tokens,
                thinking_tokens=self.usage.thinking_tokens + turn.usage.thinking_tokens,
            )
            return turn

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        cap = self.limits.max_backoff_seconds
        delay = min(cap, self.limits.backoff_seconds * 2.0**attempt) * random.uniform(0.5, 1.0)
        if retry_after is not None:
            delay = max(delay, min(retry_after, cap))
        return delay

    def _over_budget(self) -> _Stopped | None:
        if self.usage.total > self.limits.max_tokens:
            return _Stopped(
                "token_budget",
                f"{self.usage.total} tokens used, budget {self.limits.max_tokens}",
            )
        cost = self._cost()
        cap = self.limits.max_cost_usd
        if cap is not None and cost is not None and cost >= cap:
            return _Stopped("cost_cap", f"estimated ${cost:.4f}, cap ${cap:g}")
        return None

    def _cost(self) -> float | None:
        price = self.provider.price()
        return price.cost(self.usage) if price is not None else None

    # --- Tools --------------------------------------------------------------------

    def _offered(self, tools: Sequence[Tool]) -> dict[str, Tool]:
        # Defense in depth: even if the server listed the live tool, it is
        # only offered with `live`.
        allowed = (*STATIC_TOOLS, RUNTIME_TOOL) if self.live else STATIC_TOOLS
        return {tool.name: tool for tool in tools if tool.name in allowed}

    async def _execute(
        self, client: Client, call: ToolCall, offered: Mapping[str, Tool]
    ) -> ToolResult:
        if self.tool_calls >= self.limits.max_tool_calls:
            return ToolResult(call, self._note(LIMIT_REACHED))
        self.tool_calls += 1
        if call.name not in offered:
            name = _printable(call.name)[:100]
            available = ", ".join([*offered, SUBMIT_TOOL])
            return ToolResult(call, self._note(f"Unknown tool {name!r}. Available: {available}."))
        if call.error is not None:
            # The tools take no arguments from the model, but a call the
            # provider could not decode is reported, not run: the model
            # should learn that its output was malformed.
            return ToolResult(call, self._note(f"Not run: {call.error}"))
        # The model does not choose the project or the Compose files.
        arguments: dict[str, Any] = {"project_dir": self.project_dir}
        if self.compose_files:
            arguments["compose_files"] = list(self.compose_files)
        result = await client.call_tool(call.name, arguments)
        return ToolResult(call, self._wrap(result))

    def _wrap(self, result: CallToolResult) -> dict[str, JsonValue]:
        if result.is_error or result.structured_content is None:
            text = "\n".join(c.text for c in result.content if isinstance(c, TextContent))
            payload: JsonValue = {"error": text or "the tool failed"}
        else:
            payload = cast(JsonValue, result.structured_content)
            self._collect(result.structured_content)
        return {"untrusted_tool_output": self._redact_json(payload)}

    def _collect(self, data: dict[str, Any]) -> None:
        """Keep the evidence a tool returned, re-validated (and so re-redacted)."""
        items: Sequence[EvidenceItem]
        try:
            if "evidence" in data:
                report = ValidationReport.model_validate(data)
                self.project, items = report.project, report.evidence
            else:
                project = ComposeProject.model_validate(data)
                self.project, items = project.name, (config_item(project),)
        except ValidationError:
            return
        for item in items:
            self.evidence[item.id] = item

    def _note(self, text: str) -> dict[str, JsonValue]:
        # A message from the loop itself, not tool output.
        return {"error": self._redact(text)}

    # --- The answer ---------------------------------------------------------------

    def _judge(self, submit: ToolCall) -> tuple[_Answer | None, list[str]]:
        if submit.error is not None:
            return None, [self._redact(submit.error)]
        parsed = parse_submission(submit.arguments)
        if isinstance(parsed, list):
            return None, parsed
        answer = self._resolve(parsed)
        return answer, answer.problems

    def _resolve(self, submission: Submission) -> _Answer:
        fix = self._redact(submission.suggested_fix) if submission.suggested_fix else None
        if submission.status == "no_problem_found":
            return _Answer("no_problem_found", suggested_fix=fix)
        answer = _Answer("unsupported", suggested_fix=fix)
        cause = submission.root_cause
        assert cause is not None  # Submission requires it for problem_found
        refs, problems = resolve_citations(cause.evidence, self.evidence)
        summary = self._redact(cause.summary)
        if problems:
            answer.unsupported.append(
                UnsupportedClaim(
                    kind="root_cause",
                    title="Root cause",
                    explanation=summary,
                    problems=tuple(problems),
                )
            )
        else:
            answer.root_cause = RootCause(summary=summary, evidence=tuple(refs))
            answer.status = "diagnosed"
        for finding in submission.findings:
            refs, problems = resolve_citations(finding.evidence, self.evidence)
            title, explanation = self._redact(finding.title), self._redact(finding.explanation)
            if problems:
                answer.unsupported.append(
                    UnsupportedClaim(
                        kind="finding",
                        title=title,
                        explanation=explanation,
                        problems=tuple(problems),
                    )
                )
            else:
                answer.findings.append(
                    AIFinding(
                        title=title,
                        explanation=explanation,
                        service=self._redact(finding.service) if finding.service else None,
                        evidence=tuple(refs),
                    )
                )
        return answer

    def finish(self, outcome: "_Answer | _Stopped", *, duration: float) -> Diagnosis:
        if isinstance(outcome, _Stopped):
            diagnosis = Diagnosis(
                project=self.project,
                status="incomplete",
                run=self._stats(duration, outcome.reason, self._redact(outcome.detail)),
            )
        else:
            refs: list[EvidenceRef] = [
                *(outcome.root_cause.evidence if outcome.root_cause else ()),
                *(ref for finding in outcome.findings for ref in finding.evidence),
            ]
            cited = list(dict.fromkeys(ref.item for ref in refs))
            diagnosis = Diagnosis(
                project=self.project,
                status=outcome.status,
                root_cause=outcome.root_cause,
                findings=tuple(outcome.findings),
                unsupported=tuple(outcome.unsupported),
                suggested_fix=outcome.suggested_fix,
                evidence=tuple(self.evidence[item] for item in cited),
                run=self._stats(duration, "submitted", None),
            )
        check_diagnosis(diagnosis)
        return diagnosis

    def _stats(self, duration: float, reason: StopReason, detail: str | None) -> RunStats:
        return RunStats(
            provider=self.provider.name,
            model=self.provider.model,
            settings=dict(self.provider.settings),
            live=self.live,
            tool_calls=self.tool_calls,
            model_calls=self.model_calls,
            retries=self.retries,
            repairs=self.repairs,
            duration_seconds=round(duration, 3),
            input_tokens=self.usage.input_tokens,
            output_tokens=self.usage.output_tokens,
            thinking_tokens=self.usage.thinking_tokens,
            estimated_cost_usd=self._cost(),
            stop_reason=reason,
            stop_detail=detail,
        )

    # --- Redaction ----------------------------------------------------------------

    def _redact(self, text: str) -> str:
        return redact_text(text, self.secrets)

    def _redact_json(self, value: JsonValue) -> JsonValue:
        redacted: JsonValue = redact_json(value, self.secrets)
        return redacted


def _summary(description: str | None) -> str:
    """A tool's description without its argument list: the model passes no arguments."""
    text = inspect.cleandoc(description or "")
    return text.split("\nArgs:")[0].strip()


def _printable(text: str) -> str:
    return "".join(char if char.isprintable() else "?" for char in text)
