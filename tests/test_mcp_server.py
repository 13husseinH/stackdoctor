"""Tests for the MCP server, using the SDK's in-memory client (no Docker)."""

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from typer.testing import CliRunner

from stackdoctor import cli, mcp_server, rules
from stackdoctor.discovery import RunResult, parse_compose_config
from stackdoctor.evidence import make_evidence
from stackdoctor.mcp_server import (
    COMPOSE_FILE_OUTSIDE_ROOTS,
    INVALID_PATH,
    NOT_FOUND,
    OUTSIDE_ROOTS,
    create_server,
)
from stackdoctor.models import ComposeProject, Finding, Severity
from stackdoctor.validation import validate_project

TOOL = "discover_compose_project"
VALIDATE_TOOL = "validate_compose_project"
RUNTIME_TOOL = "inspect_compose_runtime"
SENTINEL = "SD_FAKE_SENTINEL_MCP_0301"


class FakeRunner:
    def __init__(self, result: RunResult | None = None, error: Exception | None = None) -> None:
        self.result = result or RunResult(0, '{"name": "demo", "services": {}}', "")
        self.error = error
        self.calls: list[tuple[list[str], Path, float]] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append((list(args), cwd, timeout))
        if self.error is not None:
            raise self.error
        return self.result


async def _call(server: MCPServer, arguments: dict[str, Any], tool: str) -> CallToolResult:
    async with Client(server) as client:
        return await client.call_tool(tool, arguments)


def call_tool(server: MCPServer, arguments: dict[str, Any], tool: str = TOOL) -> CallToolResult:
    return asyncio.run(_call(server, arguments, tool))


def error_text(result: CallToolResult) -> str:
    assert result.is_error
    assert result.structured_content is None
    (content,) = result.content
    assert isinstance(content, TextContent)
    return content.text


def all_output(result: CallToolResult) -> str:
    texts = [c.text for c in result.content if isinstance(c, TextContent)]
    return "\n".join(texts) + json.dumps(result.structured_content)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "root"
    (path / "project").mkdir(parents=True)
    return path


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    path = tmp_path / "outside"
    path.mkdir()
    return path


# --- Tool definition -----------------------------------------------------------


def test_tools_are_listed_as_read_only() -> None:
    async def list_tools() -> Any:
        async with Client(create_server([Path.cwd()])) as client:
            return await client.list_tools()

    tools = asyncio.run(list_tools()).tools

    assert sorted(tool.name for tool in tools) == [TOOL, RUNTIME_TOOL, VALIDATE_TOOL]
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert tool.annotations.idempotent_hint is True
        assert tool.annotations.open_world_hint is False
        # The client may choose paths but not the timeout.
        assert set(tool.input_schema["properties"]) == {"project_dir", "compose_files"}
        assert tool.input_schema["required"] == ["project_dir"]
        assert tool.output_schema is not None


def test_create_server_requires_existing_roots(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="At least one root"):
        create_server([])
    with pytest.raises(OSError):
        create_server([tmp_path / "missing"])


# --- Success --------------------------------------------------------------------


def test_returns_same_shape_as_scan_json(
    basic_compose_dir: Path, basic_fixture_secrets: tuple[str, ...]
) -> None:
    stdout = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    server = create_server([basic_compose_dir.parent], runner=FakeRunner(RunResult(0, stdout, "")))

    result = call_tool(server, {"project_dir": "basic"})

    assert not result.is_error
    expected = parse_compose_config(json.loads(stdout)).model_dump(mode="json")
    assert result.structured_content == expected
    (content,) = result.content
    assert isinstance(content, TextContent)
    assert json.loads(content.text) == expected
    for secret in basic_fixture_secrets:
        assert secret not in all_output(result)


def test_paths_are_resolved_and_timeout_is_fixed(root: Path) -> None:
    runner = FakeRunner()
    server = create_server([root], runner=runner, timeout=7)
    (root / "project" / "compose.yaml").touch()

    relative = call_tool(server, {"project_dir": "project", "compose_files": ["compose.yaml"]})
    absolute = call_tool(server, {"project_dir": str(root / "project" / ".." / "project")})

    assert not relative.is_error
    assert not absolute.is_error
    project = (root / "project").resolve()
    compose_file = str(project / "compose.yaml")
    named = ["docker", "compose", "-f", compose_file, "config"]
    default = ["docker", "compose", "config"]
    assert runner.calls == [
        ([*named, "--format", "json"], project, 7),
        ([*named, "--profiles"], project, 7),
        ([*default, "--format", "json"], project, 7),
        ([*default, "--profiles"], project, 7),
    ]


def test_any_configured_root_is_allowed(root: Path, outside: Path) -> None:
    runner = FakeRunner()
    server = create_server([root, outside], runner=runner)

    result = call_tool(server, {"project_dir": str(outside)})

    assert not result.is_error
    assert runner.calls[0][1] == outside.resolve()


# --- Errors ---------------------------------------------------------------------


def test_discovery_error_becomes_redacted_tool_error(root: Path) -> None:
    runner = FakeRunner(RunResult(1, "", f"DB_PASSWORD={SENTINEL} is invalid"))
    server = create_server([root], runner=runner)

    text = error_text(call_tool(server, {"project_dir": "project"}))

    assert text.endswith(
        "docker compose config failed with exit code 1: DB_PASSWORD=[REDACTED] is invalid"
    )
    assert SENTINEL not in text
    assert "Traceback" not in text


def test_docker_missing_becomes_tool_error(root: Path) -> None:
    server = create_server([root], runner=FakeRunner(error=FileNotFoundError("docker")))

    text = error_text(call_tool(server, {"project_dir": "project"}))

    assert text.endswith("Docker CLI not found on PATH. Install Docker with the Compose plugin.")


@pytest.mark.parametrize(
    "project_dir",
    [
        "..",
        "../..",
        "project/../../outside",
        "OUTSIDE_ABSOLUTE",
        # Does not exist and is outside: must report "outside", not "not found",
        # so the tool cannot probe for paths outside the roots.
        "../does-not-exist",
    ],
)
def test_project_dir_outside_roots_is_rejected(root: Path, outside: Path, project_dir: str) -> None:
    runner = FakeRunner()
    server = create_server([root], runner=runner)
    if project_dir == "OUTSIDE_ABSOLUTE":
        project_dir = str(outside)

    text = error_text(call_tool(server, {"project_dir": project_dir}))

    assert text.endswith(OUTSIDE_ROOTS)
    assert str(outside) not in text
    assert str(root) not in text
    assert runner.calls == []


def test_symlink_escaping_roots_is_rejected(root: Path, outside: Path) -> None:
    link = root / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError as error:  # Windows without Developer Mode or admin rights
        pytest.skip(f"cannot create symlinks here: {error}")
    runner = FakeRunner()
    server = create_server([root], runner=runner)

    text = error_text(call_tool(server, {"project_dir": "link"}))

    assert text.endswith(OUTSIDE_ROOTS)
    assert runner.calls == []


@pytest.mark.parametrize("compose_file", ["../../outside/compose.yaml", "OUTSIDE_ABSOLUTE"])
def test_compose_file_outside_roots_is_rejected(
    root: Path, outside: Path, compose_file: str
) -> None:
    runner = FakeRunner()
    server = create_server([root], runner=runner)
    if compose_file == "OUTSIDE_ABSOLUTE":
        compose_file = str(outside / "compose.yaml")

    result = call_tool(server, {"project_dir": "project", "compose_files": [compose_file]})

    assert error_text(result).endswith(COMPOSE_FILE_OUTSIDE_ROOTS)
    assert runner.calls == []


def test_missing_directory_inside_roots(root: Path) -> None:
    runner = FakeRunner()
    server = create_server([root], runner=runner)

    text = error_text(call_tool(server, {"project_dir": "missing"}))

    assert text.endswith(NOT_FOUND)
    assert str(root) not in text
    assert runner.calls == []


def test_path_with_nul_byte_is_rejected(root: Path) -> None:
    server = create_server([root], runner=FakeRunner())

    assert error_text(call_tool(server, {"project_dir": "bad\0path"})).endswith(INVALID_PATH)


def test_unresolvable_path_is_rejected(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = FakeRunner()
    server = create_server([root], runner=runner)  # roots resolve before the patch

    def failing_resolve(self: Path, strict: bool = False) -> Path:
        raise OSError("simulated resolve failure")

    monkeypatch.setattr(Path, "resolve", failing_resolve)

    assert error_text(call_tool(server, {"project_dir": "project"})).endswith(INVALID_PATH)
    assert runner.calls == []


# --- Secret leaks -----------------------------------------------------------------


def test_tool_never_outputs_fixture_secrets(
    basic_compose_dir: Path,
    basic_fixture_secrets: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets = basic_fixture_secrets
    monkeypatch.setenv("STACKDOCTOR_TEST_SECRET", secrets[-1])
    stdout = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    stderr = (
        f"DB_PASSWORD={secrets[0]}\npostgres://app:{secrets[1]}@db:5432\n"
        f'"API_TOKEN": "{secrets[2]}"\n{secrets[-1]}'
    )
    results = [
        RunResult(0, stdout, ""),
        RunResult(1, "", stderr),
        RunResult(0, stdout[:-20], ""),
        RunResult(0, stdout.replace('"target": 8000', f'"target": "{secrets[3]}"'), ""),
    ]

    monkeypatch.setattr(rules, "ALL_RULES", (env_value_rule,))

    for run_result in results:
        server = create_server([basic_compose_dir.parent], runner=FakeRunner(run_result))
        for tool in (TOOL, VALIDATE_TOOL):
            output = all_output(call_tool(server, {"project_dir": "basic"}, tool))
            for secret in secrets:
                assert secret not in output


# --- Validation tool ------------------------------------------------------------------


def env_value_rule(project: ComposeProject) -> list[Finding]:
    """Test-only rule: cites every environment value, so excerpts are exercised."""
    return [
        Finding(
            rule_id="TEST001",
            severity=Severity.WARNING,
            title="Environment value",
            message=f"{service.name} sets {key}",
            service=service.name,
            evidence=(make_evidence(project, "services", service.name, "environment", key),),
        )
        for service in project.services
        for key in service.environment
    ]


def test_validate_tool_returns_report(
    basic_compose_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rules, "ALL_RULES", (env_value_rule,))
    stdout = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    server = create_server([basic_compose_dir.parent], runner=FakeRunner(RunResult(0, stdout, "")))

    result = call_tool(server, {"project_dir": "basic"}, VALIDATE_TOOL)

    assert not result.is_error
    project = parse_compose_config(json.loads(stdout))
    expected = validate_project(project, [env_value_rule]).model_dump(mode="json")
    assert result.structured_content == expected
    assert expected["warning_count"] == 8
    assert expected["dependencies"] == [d.model_dump(mode="json") for d in project.dependencies]


def test_validate_tool_enforces_roots_and_converts_errors(root: Path, outside: Path) -> None:
    runner = FakeRunner(RunResult(1, "", f"DB_PASSWORD={SENTINEL} is invalid"))
    server = create_server([root], runner=runner)

    escaped = call_tool(server, {"project_dir": str(outside)}, VALIDATE_TOOL)
    failed = call_tool(server, {"project_dir": "project"}, VALIDATE_TOOL)

    assert error_text(escaped).endswith(OUTSIDE_ROOTS)
    assert error_text(failed).endswith("exit code 1: DB_PASSWORD=[REDACTED] is invalid")
    assert len(runner.calls) == 1


# --- `stackdoctor mcp` command ------------------------------------------------------


class FakeServer:
    def __init__(self) -> None:
        self.transports: list[str] = []

    def run(self, transport: str) -> None:
        self.transports.append(transport)


log_levels: list[str] = []


def patch_create_server(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, Any]], FakeServer]:
    calls: list[dict[str, Any]] = []
    fake = FakeServer()
    log_levels.clear()

    def fake_create_server(
        roots: Sequence[Path],
        *,
        timeout: float,
        allow_probes: bool,
        live_tools: bool,
        log_level: str,
    ) -> FakeServer:
        calls.append(
            {
                "roots": list(roots),
                "timeout": timeout,
                "allow_probes": allow_probes,
                "live_tools": live_tools,
            }
        )
        log_levels.append(log_level)
        return fake

    monkeypatch.setattr(mcp_server, "create_server", fake_create_server)
    return calls, fake


cli_runner = CliRunner(env={"TERM": "dumb", "NO_COLOR": "1"})


def test_mcp_command_passes_roots_and_timeout(
    monkeypatch: pytest.MonkeyPatch, root: Path, outside: Path
) -> None:
    calls, fake = patch_create_server(monkeypatch)

    result = cli_runner.invoke(
        cli.app, ["mcp", "--root", str(root), "--root", str(outside), "--timeout", "12"]
    )

    assert result.exit_code == 0, result.stderr
    assert calls == [
        {"roots": [root, outside], "timeout": 12.0, "allow_probes": False, "live_tools": True}
    ]
    assert fake.transports == ["stdio"]
    # stdout is the protocol channel: the command itself must not print to it.
    assert result.stdout == ""


def test_mcp_command_defaults_to_current_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, _ = patch_create_server(monkeypatch)

    result = cli_runner.invoke(cli.app, ["mcp"])

    assert result.exit_code == 0, result.stderr
    assert calls == [
        {"roots": [Path.cwd()], "timeout": 30.0, "allow_probes": False, "live_tools": True}
    ]


def test_mcp_command_rejects_missing_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls, _ = patch_create_server(monkeypatch)

    result = cli_runner.invoke(cli.app, ["mcp", "--root", str(tmp_path / "missing")])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr.startswith("Error: root is not a directory:")
    assert calls == []


# --- inspect_compose_runtime ----------------------------------------------------


class DockerRunner(FakeRunner):
    """Answers discovery with the fixture, and live `docker ps` with ``ps``."""

    def __init__(self, config: str, ps: RunResult) -> None:
        super().__init__()
        self.config = config
        self.ps = ps

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: float) -> RunResult:
        self.calls.append((list(args), cwd, timeout))
        return RunResult(0, self.config, "") if args[1] == "compose" else self.ps


def test_runtime_tool_reports_a_project_that_is_not_running(
    basic_compose_dir: Path, basic_fixture_secrets: tuple[str, ...]
) -> None:
    config = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    runner = DockerRunner(config, RunResult(0, "", ""))
    server = create_server([basic_compose_dir.parent], runner=runner, timeout=7)

    result = call_tool(server, {"project_dir": "basic"}, RUNTIME_TOOL)

    assert not result.is_error
    assert result.structured_content is not None
    assert result.structured_content["live"]["status"] == "not_running"
    assert result.structured_content["live"]["containers"] == 0
    assert [call[0][1] for call in runner.calls] == ["compose", "compose", "ps"]
    assert all(call[2] == 7 for call in runner.calls)
    for secret in basic_fixture_secrets:
        assert secret not in all_output(result)


def test_runtime_tool_reports_unreachable_docker_as_a_tool_error(
    basic_compose_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SD_TEST_DOCKER_TOKEN", SENTINEL)
    config = (basic_compose_dir / "config.json").read_text(encoding="utf-8")
    runner = DockerRunner(config, RunResult(1, "", f"cannot connect ({SENTINEL})"))
    server = create_server([basic_compose_dir.parent], runner=runner)

    text = error_text(call_tool(server, {"project_dir": "basic"}, RUNTIME_TOOL))

    assert "Live checks could not run: docker ps failed with exit code 1" in text
    assert SENTINEL not in text


def test_mcp_command_can_allow_probes(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    calls, _ = patch_create_server(monkeypatch)

    result = cli_runner.invoke(cli.app, ["mcp", "--root", str(root), "--allow-probes"])

    assert result.exit_code == 0, result.stderr
    assert calls[0]["allow_probes"] is True


def test_mcp_command_can_hide_the_live_tool(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    calls, _ = patch_create_server(monkeypatch)

    result = cli_runner.invoke(cli.app, ["mcp", "--root", str(root), "--no-live-tools"])

    assert result.exit_code == 0, result.stderr
    assert calls[0]["live_tools"] is False


def test_mcp_command_rejects_probes_without_the_live_tool(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    calls, _ = patch_create_server(monkeypatch)

    result = cli_runner.invoke(
        cli.app, ["mcp", "--root", str(root), "--no-live-tools", "--allow-probes"]
    )

    assert result.exit_code == 2
    assert "--allow-probes requires the live tool" in result.stderr
    assert calls == []


def test_server_without_live_tools_does_not_register_the_runtime_tool(
    basic_compose_dir: Path,
) -> None:
    async def list_names() -> list[str]:
        async with Client(create_server([basic_compose_dir], live_tools=False)) as client:
            return [tool.name for tool in (await client.list_tools()).tools]

    assert asyncio.run(list_names()) == [TOOL, VALIDATE_TOOL]

    result = call_tool(
        create_server([basic_compose_dir], live_tools=False),
        {"project_dir": str(basic_compose_dir)},
        RUNTIME_TOOL,
    )
    assert result.is_error


def test_mcp_command_log_level(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    patch_create_server(monkeypatch)

    default = cli_runner.invoke(cli.app, ["mcp", "--root", str(root)])
    assert default.exit_code == 0, default.stderr
    assert log_levels == ["INFO"]

    quiet = cli_runner.invoke(cli.app, ["mcp", "--root", str(root), "--log-level", "warning"])
    assert quiet.exit_code == 0, quiet.stderr
    assert log_levels == ["INFO", "WARNING"]


def test_create_server_passes_the_log_level(basic_compose_dir: Path) -> None:
    server = create_server([basic_compose_dir], log_level="ERROR")

    assert server.settings.log_level == "ERROR"


def test_validate_tool_shows_what_could_not_be_checked(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment = {"DB_HOST": "postgress", "PUBLIC_URL": f"http://u:{SENTINEL}@localhost:3000"}
    services = {"api": {"environment": environment}, "postgres": {}}
    stdout = json.dumps({"name": "demo", "services": services})
    server = create_server([root], runner=FakeRunner(RunResult(0, stdout, "")))

    result = call_tool(server, {"project_dir": "."}, VALIDATE_TOOL)

    assert not result.is_error
    assert result.structured_content is not None
    assert result.structured_content["findings"] == []
    assert result.structured_content["unchecked_count"] == 2
    assert [
        (item["variable"], item["reason"], item["hint"])
        for item in result.structured_content["unchecked"][:1]
    ] == [("DB_HOST", "unclear_connection", 'Did you mean "postgres"?')]
    # Clients that only read the text see it too.
    assert '"unchecked_count"' in all_output(result)
    assert SENTINEL not in all_output(result)


@pytest.mark.parametrize("password", ["unrelated", "root"])
def test_compose_errors_do_not_name_the_root(
    password: str, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GitHub's Windows runners set PGPASSWORD=root, which hides that part of the path.
    monkeypatch.setenv("PGPASSWORD", password)
    path = root.resolve() / "project" / "missing.env"
    server = create_server([root], runner=FakeRunner(RunResult(1, "", f"{path} not found")))

    text = error_text(call_tool(server, {"project_dir": "project"}))

    assert str(root.resolve().parent) not in text
    assert "<root>" in text
    assert "missing.env not found" in text


async def _tools_of_the_real_server(root: Path, *options: str) -> list[str]:
    """Start the installed command in ``root``, as an AI app does, and ask for its tools."""
    command = shutil.which("stackdoctor", path=str(Path(sys.executable).parent))
    assert command is not None
    arguments = ["mcp", "--root", str(root), *options]
    server = StdioServerParameters(command=command, args=arguments, cwd=root)
    async with asyncio.timeout(60), Client(stdio_client(server)) as client:
        return [tool.name for tool in (await client.list_tools()).tools]


@pytest.mark.parametrize(
    ("options", "tools"),
    [
        ([], [TOOL, VALIDATE_TOOL, RUNTIME_TOOL]),
        (["--no-live-tools"], [TOOL, VALIDATE_TOOL]),
    ],
)
def test_the_real_server_answers_over_stdio(
    options: list[str], tools: list[str], tmp_path: Path
) -> None:
    assert asyncio.run(_tools_of_the_real_server(tmp_path, *options)) == tools


@pytest.mark.parametrize("planted", ["stackdoctor/__init__.py", "secrets.py", "mcp.py"])
def test_python_files_of_the_project_are_never_run(planted: str, tmp_path: Path) -> None:
    # An app may start the server inside the project, which is untrusted.
    module = tmp_path / planted
    module.parent.mkdir(exist_ok=True)
    marker = tmp_path / "was-run"
    module.write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")

    assert asyncio.run(_tools_of_the_real_server(tmp_path))
    assert not marker.exists()
