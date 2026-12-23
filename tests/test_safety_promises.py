"""One test for each safety line that could be removed without another test failing.

Each was checked by breaking the line: containers only with permission, the
folder limit, redaction, no local variables in a crash, and the time limits.
"""

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stackdoctor import cli, mcp_server, probes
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
    # Text from a log never goes to an AI app.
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


# --- Redaction -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [f"S3_ACCESSKEY_BACKUP={PLAIN_SECRET}", f"PASSWORD=redis://:{PLAIN_SECRET}@cache:6379/0"],
)
def test_text_with_a_telling_name_is_redacted(text: str) -> None:
    assert PLAIN_SECRET not in redact_text(text)


# --- Crashes ------------------------------------------------------------------------


def test_a_crash_never_shows_local_variables() -> None:
    assert cli.app.pretty_exceptions_show_locals is False
