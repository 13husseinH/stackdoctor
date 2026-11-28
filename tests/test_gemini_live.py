"""Opt-in checks against the real Gemini API (`--run-gemini` and GEMINI_API_KEY).

Never part of CI. They send only redacted data from a fake fixture project, use
a little free-tier quota, and can fail for reasons outside StackDoctor (quota,
model changes), so they assert little about the model's wording.
"""

import asyncio

import pytest

from agent_fakes import UNKNOWN_HOST, fixture_server
from stackdoctor.agent.loop import Limits, run_agent
from stackdoctor.agent.providers import create_provider

pytestmark = pytest.mark.gemini


def test_gemini_diagnoses_the_unknown_host_fixture() -> None:
    provider = create_provider("gemini")

    diagnosis = asyncio.run(
        run_agent(
            provider,
            fixture_server(UNKNOWN_HOST),
            project_dir=str(UNKNOWN_HOST),
            limits=Limits(max_tool_calls=5, timeout_seconds=120),
        )
    )

    assert diagnosis.run.stop_reason == "submitted", diagnosis.run.stop_detail
    assert diagnosis.status == "diagnosed"
    assert diagnosis.root_cause is not None
    cited = {ref.path[-1] for ref in diagnosis.root_cause.evidence}
    assert "DATABASE_URL" in cited
    assert diagnosis.run.tool_calls >= 1
    assert diagnosis.run.input_tokens > 0
