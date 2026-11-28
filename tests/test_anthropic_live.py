"""Opt-in checks against the real Anthropic API (`--run-anthropic` and ANTHROPIC_API_KEY).

Never in CI. Uses the default model, claude-haiku-5-5.
"""

import pytest

from live_agent import assert_diagnosed, diagnose_unknown_host
from stackdoctor.agent.providers import create_provider

pytestmark = pytest.mark.anthropic


def test_anthropic_diagnoses_the_unknown_host_fixture() -> None:
    diagnosis = diagnose_unknown_host(create_provider("anthropic"))

    assert_diagnosed(diagnosis)
    assert diagnosis.run.input_tokens > 0
    assert diagnosis.run.estimated_cost_usd is not None
