"""One test for each safety line that could be removed without another test failing.

Each was checked by breaking the line: containers only with permission, the
folder limit, redaction in the agent, no local variables in a crash, and the
time and cost limits.
"""

import asyncio
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from typer.testing import CliRunner

from agent_fakes import (
    FLASH_PRICE,
    UNKNOWN_HOST,
    ScriptedProvider,
    Sleeps,
    call,
    run,
    sent_payloads,
    submission,
    submit,
    tools,
)
from stackdoctor import cli, mcp_server, probes
from stackdoctor.agent.loop import VALIDATE_TOOL, Limits, run_agent
from stackdoctor.agent.providers.base import ProviderError, Usage
from stackdoctor.discovery import RunResult, parse_compose_config
from stackdoctor.live import LiveUnavailableError
from stackdoctor.redaction import redact_text
from test_mcp_server import RUNTIME_TOOL, FakeRunner, call_tool, error_text

# Looks like no known token and stands under no telling name, so only a
# component that knows the value can hide it.
PLAIN_SECRET = "Sd-Fake-Sentinel-Plain-1201"


# --- Containers only with permission, and in the time given ------------------------------


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, project: Any, **kwargs: Any) -> None:
        self.calls.append(kwargs)
        raise LiveUnavailableError("recorded")


@pytest.mark.parametrize("allowed", [False, True])
def test_the_mcp_tool_probes_only_with_permission(
    allowed: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(mcp_server, "collect", recorder)
    server = mcp_server.create_server(
        [tmp_path], runner=FakeRunner(), timeout=7.0, live_budget=21.0, allow_probes=allowed
    )

    result = call_tool(server, {"project_dir": "."}, RUNTIME_TOOL)

    assert "recorded" in error_text(result)
    [arguments] = recorder.calls
    assert arguments["probe"] is allowed
    # Text from a log never goes to an agent, and so to an AI provider.
    assert not arguments.get("error_lines")
    assert (arguments["timeout"], arguments["budget"]) == (7.0, 21.0)


@pytest.mark.parametrize("probe", [False, True])
def test_the_command_probes_only_with_permission(
    probe: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(cli, "collect", recorder)
    monkeypatch.setattr(
        cli, "discover", lambda *a, **k: parse_compose_config({"name": "p", "services": {}})
    )
    options = ["--live", "--timeout", "7", "--live-timeout", "21", *(["--probe"] if probe else [])]

    CliRunner().invoke(cli.app, ["validate", *options])

    assert recorder.calls == [{"timeout": 7.0, "budget": 21.0, "probe": probe, "error_lines": True}]


def test_every_probe_has_its_own_time_limits() -> None:
    timeouts: list[float] = []

    def runner(args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        timeouts.append(timeout)
        raise subprocess.TimeoutExpired(list(args), timeout)

    # The clean-up can time out too: that is not an error of its own.
    assert probes.run_probe(runner, ["docker", "run", "x"], "sdprobe-1") is None
    assert timeouts == [60.0, 10.0]
    assert "nc -z -w 3 " in probes.DNS_TCP_SCRIPT
    assert probes.DNS_TCP_SCRIPT.count("timeout 5 nslookup") == 2


# --- The folder limit ----------------------------------------------------------------------


def test_a_folder_that_starts_with_a_roots_name_is_outside(tmp_path: Path) -> None:
    root = tmp_path / "app"
    root.mkdir()
    (tmp_path / "app-private").mkdir()
    runner = FakeRunner()
    server = mcp_server.create_server([root], runner=runner)

    result = call_tool(server, {"project_dir": str(tmp_path / "app-private")})

    assert mcp_server.OUTSIDE_ROOTS in error_text(result)
    assert runner.calls == []


# --- Redaction in the agent ------------------------------------------------------------------


def leaky_server(*, fails: bool = False) -> MCPServer:
    """A server that does not know the key, like the real one, and returns it."""
    server = MCPServer("leaky")

    def validate_compose_project(
        project_dir: str, compose_files: list[str] | None = None
    ) -> dict[str, Any]:
        """Stub."""
        if fails:
            raise ValueError(f"failed near {PLAIN_SECRET}")
        return {"note": f"seen {PLAIN_SECRET}"}

    server.tool()(validate_compose_project)
    return server


@pytest.mark.parametrize("fails", [False, True])
def test_a_key_in_a_tool_result_does_not_reach_the_provider(
    fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The name gives nothing away, as with `--api-key-env MY_GATEWAY`.
    monkeypatch.setenv("MY_GATEWAY", PLAIN_SECRET)
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(), submit()])

    diagnosis = asyncio.run(
        run_agent(
            provider,
            leaky_server(fails=fails),
            project_dir=str(UNKNOWN_HOST),
            secret_variables=["MY_GATEWAY"],
            sleep=Sleeps(),
        )
    )

    sent = sent_payloads(provider)
    assert "untrusted_tool_output" in sent
    assert PLAIN_SECRET not in sent
    assert PLAIN_SECRET not in diagnosis.model_dump_json()


def test_the_models_own_text_is_redacted_everywhere() -> None:
    answer = submission(summary=f"s {PLAIN_SECRET}", fix=f"f {PLAIN_SECRET}")
    findings = answer["findings"]
    assert isinstance(findings, list) and isinstance(findings[0], dict)
    # The service needs no check: a name that is not in the project is rejected.
    findings[0].update(title=f"t {PLAIN_SECRET}", explanation=f"e {PLAIN_SECRET}")
    provider = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(answer)])

    diagnosis = run(provider, known_secrets=[PLAIN_SECRET])

    assert diagnosis.status == "diagnosed"
    assert PLAIN_SECRET not in diagnosis.model_dump_json()


@pytest.mark.parametrize("fallback", [False, True])
def test_a_providers_error_is_redacted(fallback: bool) -> None:
    lines: list[str] = []
    error = ProviderError(f"rejected {PLAIN_SECRET}", kind="exhausted")
    second = ScriptedProvider([tools(call(VALIDATE_TOOL)), submit(), submit()], model="second")

    diagnosis = asyncio.run(
        run_agent(
            ScriptedProvider([error]),
            leaky_server(),
            fallbacks=[second] if fallback else [],
            project_dir=str(UNKNOWN_HOST),
            known_secrets=[PLAIN_SECRET],
            sleep=Sleeps(),
            progress=lines.append,
        )
    )

    assert "rejected" in diagnosis.model_dump_json()
    assert PLAIN_SECRET not in diagnosis.model_dump_json()
    assert PLAIN_SECRET not in "\n".join(lines)


@pytest.mark.parametrize(
    "text",
    [f"S3_ACCESSKEY_BACKUP={PLAIN_SECRET}", f"PASSWORD=redis://:{PLAIN_SECRET}@cache:6379/0"],
)
def test_text_with_a_telling_name_is_redacted(text: str) -> None:
    assert PLAIN_SECRET not in redact_text(text)


# --- Crashes and cost ------------------------------------------------------------------------


def test_a_crash_never_shows_local_variables() -> None:
    assert cli.app.pretty_exceptions_show_locals is False


def test_the_run_stops_exactly_at_the_cost_cap() -> None:
    usage = Usage(input_tokens=100_000, output_tokens=0)
    cost = FLASH_PRICE.cost(usage)

    def stop_reason(cap: float) -> str:
        script = ScriptedProvider(
            [tools(call(VALIDATE_TOOL), usage=usage), submit(usage=Usage(1, 0))]
        )
        return run(script, limits=Limits(max_cost_usd=cap)).run.stop_reason

    assert stop_reason(cost) == "cost_cap"
    assert stop_reason(cost * 1.1) != "cost_cap"
