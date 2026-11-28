"""A scripted fake LLM provider and helpers for agent tests (no network, no API key).

The provider replays a script of turns and records every request it receives,
exactly as the loop sent it, so tests can check what would have reached a
real provider.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from pydantic import JsonValue

from stackdoctor.agent.diagnosis import SUBMIT_TOOL, Diagnosis
from stackdoctor.agent.loop import Limits, run_agent
from stackdoctor.agent.providers.base import (
    Price,
    ProviderError,
    Session,
    ToolCall,
    ToolResult,
    ToolSpec,
    Turn,
    Usage,
)
from stackdoctor.discovery import RunResult
from stackdoctor.mcp_server import create_server

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "compose"
FAULTS_DIR = FIXTURES_DIR / "faults"
UNKNOWN_HOST = FAULTS_DIR / "unknown-host"
DATABASE_URL = ["services", "api", "environment", "DATABASE_URL"]
FLASH_PRICE = Price(input_per_million=0.75, output_per_million=3.75)


@dataclass(frozen=True)
class Request:
    """One `Session.send` call, as the provider received it."""

    system: str
    tools: tuple[ToolSpec, ...]
    message: str | tuple[ToolResult, ...]
    force_tool: str | None


Step = Turn | ProviderError | Callable[[Request], Awaitable[Turn]]


@dataclass
class ScriptedProvider:
    """Replays ``steps``: a Turn is returned, a ProviderError raised, a callable awaited."""

    steps: list[Step]
    price_value: Price | None = FLASH_PRICE
    name: str = "fake"
    model: str = "fake-model"
    can_force_tool: bool = True
    max_request_tokens: int | None = None
    settings: Mapping[str, str] = field(default_factory=lambda: {"thinking_level": "low"})
    requests: list[Request] = field(default_factory=list)

    def price(self) -> Price | None:
        return self.price_value

    def start(self, system: str, tools: Sequence[ToolSpec]) -> Session:
        return _Session(self, system, tuple(tools))


@dataclass
class _Session:
    provider: ScriptedProvider
    system: str
    tools: tuple[ToolSpec, ...]

    async def send(
        self, message: str | Sequence[ToolResult], *, force_tool: str | None = None
    ) -> Turn:
        sent = message if isinstance(message, str) else tuple(message)
        request = Request(self.system, self.tools, sent, force_tool)
        self.provider.requests.append(request)
        if not self.provider.steps:
            raise AssertionError("the script has no more steps")
        step = self.provider.steps.pop(0)
        if isinstance(step, ProviderError):
            raise step
        if isinstance(step, Turn):
            return step
        return await step(request)


USAGE = Usage(input_tokens=100, output_tokens=20, thinking_tokens=7)


def call(name: str, arguments: Mapping[str, JsonValue] | None = None, id: str = "") -> ToolCall:
    return ToolCall(name=name, arguments=dict(arguments or {}), id=id or f"call-{name}")


def tools(*calls: ToolCall, usage: Usage = USAGE) -> Turn:
    return Turn(tool_calls=calls, usage=usage)


def text(content: str, usage: Usage = USAGE) -> Turn:
    return Turn(text=content, usage=usage)


def cite(item: str = "config", path: Sequence[str | int] = tuple(DATABASE_URL)) -> dict[str, Any]:
    return {"item": item, "path": list(path)}


def submission(
    *,
    root: Sequence[dict[str, Any]] | None = None,
    findings: Sequence[Sequence[dict[str, Any]]] = (),
    fix: str | None = "Rename the host in DATABASE_URL to postgres.",
    summary: str = "DATABASE_URL names host postgress; the service is postgres.",
) -> dict[str, JsonValue]:
    args: dict[str, Any] = {
        "status": "problem_found",
        "root_cause": {"summary": summary, "evidence": list(root or [cite()])},
        "findings": [
            {
                "title": f"Finding {index}",
                "explanation": "The host does not match any service.",
                "service": "api",
                "evidence": list(refs),
            }
            for index, refs in enumerate(findings or [[cite()]])
        ],
    }
    if fix is not None:
        args["suggested_fix"] = fix
    return args


def submit(arguments: Mapping[str, JsonValue] | None = None, usage: Usage = USAGE) -> Turn:
    return tools(
        call(SUBMIT_TOOL, arguments if arguments is not None else submission()), usage=usage
    )


def fixture_server(
    compose_dir: Path, *, live_tools: bool = False, result: RunResult | None = None
) -> MCPServer:
    """An in-process MCP server whose `docker compose config` is the fixture's capture."""
    captured = result or RunResult(0, (compose_dir / "config.json").read_text(encoding="utf-8"), "")

    def runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        return captured

    return create_server([compose_dir], runner=runner, live_tools=live_tools)


@dataclass
class Sleeps:
    delays: list[float] = field(default_factory=list)

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def run(
    provider: ScriptedProvider,
    compose_dir: Path = UNKNOWN_HOST,
    *,
    live: bool = False,
    live_tools: bool | None = None,
    limits: Limits | None = None,
    known_secrets: Sequence[str] | None = (),
    sleep: Sleeps | None = None,
    result: RunResult | None = None,
    fallbacks: Sequence[ScriptedProvider] = (),
) -> Diagnosis:
    server = fixture_server(
        compose_dir, live_tools=live if live_tools is None else live_tools, result=result
    )
    return asyncio.run(
        run_agent(
            provider,
            server,
            fallbacks=fallbacks,
            project_dir=str(compose_dir),
            live=live,
            limits=limits or Limits(),
            known_secrets=known_secrets,
            sleep=sleep or Sleeps(),
        )
    )


def sent_payloads(provider: ScriptedProvider) -> str:
    """Everything the provider received, as one JSON string."""

    def encode(value: object) -> object:
        if is_dataclass(value) and not isinstance(value, type):
            return asdict(value)
        raise TypeError(type(value).__name__)

    return json.dumps([asdict(request) for request in provider.requests], default=encode)


def results(request: Request) -> tuple[ToolResult, ...]:
    assert not isinstance(request.message, str)
    return request.message


async def never_answers(request: Request) -> Turn:
    await asyncio.sleep(60)
    raise AssertionError("not reached")  # pragma: no cover
