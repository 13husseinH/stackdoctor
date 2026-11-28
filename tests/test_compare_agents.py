"""scripts/compare_agents.py, with fake runners: no network, no Gemini, no HolmesGPT."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "compare_agents.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("compare_agents", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["compare_agents"] = module
    spec.loader.exec_module(module)
    return module


compare = load()

DIAGNOSIS: dict[str, Any] = {
    "status": "diagnosed",
    "root_cause": {
        "summary": "DATABASE_URL names postgress.",
        "evidence": [
            {"item": "config", "path": ["services", "api", "environment", "DATABASE_URL"]}
        ],
    },
    "findings": [],
    "run": {
        "tool_calls": 1,
        "model_calls": 2,
        "input_tokens": 900,
        "output_tokens": 80,
        "thinking_tokens": 40,
        "estimated_cost_usd": 0.0011,
        "stop_reason": "submitted",
    },
}
HOLMES_RESULT: dict[str, Any] = {
    "result": "The host postgress | does not exist.",
    "tool_calls": [{"tool_name": "validate_compose_project"}, {"tool_name": "x"}],
    "num_llm_calls": 3,
    "prompt_tokens": 5000,
    "completion_tokens": 300,
    "reasoning_tokens": 120,
    "total_cost": 0.004,
    "finish_reason": "stop",
}


def test_every_scenario_has_an_expected_root_cause() -> None:
    assert sorted(compare.ROOT_CAUSES) == compare.scenarios()
    assert len(compare.scenarios()) == 8


def test_summarize_stackdoctor() -> None:
    row = compare.summarize_stackdoctor("unknown-host", DIAGNOSIS, 3.21)

    assert (row.agent, row.outcome, row.expected_evidence_cited) == (
        "stackdoctor",
        "diagnosed",
        True,
    )
    assert (row.tool_calls, row.input_tokens, row.thinking_tokens) == (1, 900, 40)
    assert row.duration_seconds == 3.2
    assert row.correct_root_cause == "?"


def test_summarize_stackdoctor_incomplete_and_wrong_evidence() -> None:
    incomplete = {**DIAGNOSIS, "status": "incomplete", "root_cause": None}
    incomplete["run"] = {**DIAGNOSIS["run"], "stop_reason": "timeout"}

    row = compare.summarize_stackdoctor("credential-mismatch", incomplete, 1.0)

    assert row.outcome == "incomplete (timeout)"
    assert row.expected_evidence_cited is False


def test_summarize_holmes() -> None:
    row = compare.summarize_holmes("unknown-host", HOLMES_RESULT, 9.0)

    assert (row.agent, row.tool_calls, row.model_calls, row.cost_usd) == ("holmesgpt", 2, 3, 0.004)
    assert row.expected_evidence_cited is None  # judged by a person
    assert row.thinking_tokens == 120


def test_holmes_config_uses_the_verified_stdio_format() -> None:
    config = compare.holmes_config("/usr/bin/uv")

    assert config.splitlines()[2:6] == [
        "mcp_servers:",
        "  stackdoctor:",
        '    description: "StackDoctor: read-only Docker Compose discovery and validation"',
        "    config:",
    ]
    assert "      mode: stdio" in config
    assert '      command: "/usr/bin/uv"' in config
    assert '        - "--no-live-tools"' in config
    assert json.dumps(str(compare.FAULTS_DIR)) in config
    assert "    llm_instructions: " in config


def test_markdown_escapes_cells_and_lists_answers() -> None:
    rows = [
        compare.summarize_stackdoctor("unknown-host", DIAGNOSIS, 1.0),
        compare.summarize_holmes("unknown-host", HOLMES_RESULT, 2.0),
    ]

    text = compare.markdown(rows, "gemini-3.8-flash")

    assert "| unknown-host | stackdoctor | diagnosed | ? | ? | yes | 1 | 2 | 1 |" in text
    assert "| unknown-host | holmesgpt | answered (stop) | ? | ? | n/a | 2 | 3 | 2 |" in text
    assert "Expected: SD101" in text
    assert "The host postgress | does not exist." in text  # answers are not table cells


class FakeRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        self.commands.append(command)
        if command[1] == "ask":
            output = Path(command[command.index("--json-output-file") + 1])
            output.write_text(json.dumps(HOLMES_RESULT), encoding="utf-8")
            assert kwargs["env"]["TOOL_SCHEMA_NO_PARAM_OBJECT_IF_NO_PARAMS"] == "true"
            return subprocess.CompletedProcess(command, 0, "answer", "")
        return subprocess.CompletedProcess(command, 0, json.dumps(DIAGNOSIS), "")


def test_main_runs_both_agents(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "SD_FAKE_SENTINEL_COMPARE_KEY_1101")
    monkeypatch.setattr(compare.shutil, "which", lambda name: f"/bin/{name}")
    runner = FakeRunner()

    code = compare.main(
        ["--scenarios", "unknown-host", "--out", str(tmp_path), "--model", "gemini-x"], runner
    )

    assert code == 0
    stackdoctor, holmes = runner.commands
    assert stackdoctor[1:4] == ["-m", "stackdoctor", "diagnose"]
    assert stackdoctor[-2:] == ["--model", "gemini-x"]
    assert holmes[0] == "/bin/holmes"
    assert holmes[holmes.index("--model") + 1] == "gemini/gemini-x"
    assert "--no-interactive" in holmes
    assert "--bash-always-deny" in holmes
    rows = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert [row["agent"] for row in rows] == ["stackdoctor", "holmesgpt"]
    assert (tmp_path / "results.md").exists()
    assert (tmp_path / "raw" / "holmes-config.yaml").exists()
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert "SD_FAKE_SENTINEL_COMPARE_KEY_1101" not in path.read_text(encoding="utf-8")


def test_failed_runs_are_recorded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setattr(compare.shutil, "which", lambda name: f"/bin/{name}")

    def failing(command: list[str], **kwargs: Any) -> "subprocess.CompletedProcess[str]":
        return subprocess.CompletedProcess(command, 6, "", "Error: Set GEMINI_API_KEY")

    compare.main(["--scenarios", "unknown-host", "--out", str(tmp_path)], failing)

    rows = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert [row["outcome"] for row in rows] == ["failed (exit 6)", "failed (exit 6)"]


@pytest.mark.parametrize(
    ("args", "env", "message"),
    [
        (["--agents", "claude"], {"GEMINI_API_KEY": "x"}, "unknown agents: claude"),
        ([], {}, "GEMINI_API_KEY is not set"),
    ],
)
def test_usage_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    env: dict[str, str],
    message: str,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(SystemExit):
        compare.main(args, FakeRunner())

    assert message in capsys.readouterr().err


def test_missing_holmes_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setattr(compare.shutil, "which", lambda name: None)

    with pytest.raises(SystemExit):
        compare.main([], FakeRunner())

    assert "holmes CLI is not on PATH" in capsys.readouterr().err


def test_holmes_config_parses_as_yaml() -> None:
    yaml = pytest.importorskip("yaml")  # installed with pre-commit in the dev group

    parsed = yaml.safe_load(compare.holmes_config(r"C:\tools\uv.exe"))

    server = parsed["mcp_servers"]["stackdoctor"]
    assert set(server) == {"description", "config", "llm_instructions"}
    assert server["config"]["mode"] == "stdio"
    assert server["config"]["command"] == r"C:\tools\uv.exe"
    assert server["config"]["args"][-5:] == [
        "--root",
        str(compare.FAULTS_DIR),
        "--no-live-tools",
        "--log-level",
        "WARNING",
    ]
