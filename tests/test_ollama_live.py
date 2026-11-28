"""Opt-in checks against a local Ollama server (`--run-ollama`). Never in CI.

Uses STACKDOCTOR_OLLAMA_MODEL, or else the first model the server lists. Small
local models may not follow the tool protocol, so the run is only expected to
end within its limits; a diagnosis is checked when one comes back.
"""

import json
import os
import urllib.request

import pytest

from conftest import OLLAMA_MODELS_URL
from live_agent import assert_diagnosed, diagnose_unknown_host
from stackdoctor.agent.providers import create_provider

pytestmark = pytest.mark.ollama


def local_model() -> str:
    chosen = os.environ.get("STACKDOCTOR_OLLAMA_MODEL")
    if chosen:
        return chosen
    with urllib.request.urlopen(OLLAMA_MODELS_URL, timeout=3) as response:
        models = json.load(response).get("data") or []
    if not models:
        pytest.skip("the Ollama server has no models; run 'ollama pull <model>'")
    return str(models[0]["id"])


def test_ollama_runs_the_agent_locally() -> None:
    diagnosis = diagnose_unknown_host(create_provider("ollama", model=local_model()))

    assert diagnosis.run.estimated_cost_usd == 0.0
    assert diagnosis.run.stop_reason != "provider_error", diagnosis.run.stop_detail
    if diagnosis.status == "diagnosed":
        assert_diagnosed(diagnosis)
