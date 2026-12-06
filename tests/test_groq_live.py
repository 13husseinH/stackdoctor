"""Opt-in checks against the real Groq API (`--run-groq` and STACKDOCTOR_GROQ_API_KEY).

Never in CI.

The free tier allows 8K tokens per minute, so a run waits for the limit to
reset and can take a few minutes.
"""

import pytest

from live_agent import assert_diagnosed, diagnose_unknown_host
from stackdoctor.agent.providers import create_provider

pytestmark = pytest.mark.groq


@pytest.mark.parametrize("model", ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
def test_groq_diagnoses_the_unknown_host_fixture(model: str) -> None:
    diagnosis = diagnose_unknown_host(create_provider("groq", model=model))

    assert_diagnosed(diagnosis)
    assert diagnosis.run.input_tokens > 0
    assert diagnosis.run.estimated_cost_usd is not None
