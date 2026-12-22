"""`scripts/corpus.py run` must fail when it could not check what was reviewed."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "corpus.py"
PROJECT = "angular"


@pytest.fixture
def corpus() -> ModuleType:
    spec = importlib.util.spec_from_file_location("corpus_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run(
    corpus: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stdout: str = "",
    project: str = PROJECT,
) -> int:
    done = subprocess.CompletedProcess([], returncode, stdout, "Error: failed")
    monkeypatch.setattr(corpus, "_stackdoctor", lambda args: done)
    monkeypatch.setattr(sys, "argv", ["corpus.py", "run", project])
    with pytest.raises(SystemExit) as stopped:
        corpus.main()
    assert isinstance(stopped.value.code, int)
    return stopped.value.code


def report(corpus: ModuleType) -> dict[str, Any]:
    capture = corpus.CAPTURES / "awesome-compose" / PROJECT / "config.json"
    project = corpus.parse_compose_config(json.loads(capture.read_text(encoding="utf-8")))
    data: dict[str, Any] = json.loads(corpus.validate_project(project).model_dump_json())
    return data


def test_the_reviewed_result_passes(corpus: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(corpus, monkeypatch, 0, json.dumps(report(corpus))) == 0


def test_a_reviewed_project_that_cannot_be_read_fails(
    corpus: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(corpus, monkeypatch, 3) == 1
    assert "discovery_failed" in capsys.readouterr().out


def test_no_project_at_all_fails(corpus: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(corpus, monkeypatch, 0, project="no-such-project") == 1


def test_a_new_unchecked_connection_fails(
    corpus: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = report(corpus)
    data["unchecked"].append(
        {
            "rule_id": "SD101",
            "service": "web",
            "variable": "API_URL",
            "reason": "new",
            "evidence": [],
        }
    )

    assert run(corpus, monkeypatch, 0, json.dumps(data)) == 1
    assert "API_URL" in capsys.readouterr().out
