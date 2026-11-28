"""Shared body of the opt-in live provider tests (never part of CI).

They send only redacted data from a fake fixture project, use a little quota,
and can fail for reasons outside StackDoctor (quota, model changes), so they
assert little about the model's wording.
"""

import asyncio

from agent_fakes import UNKNOWN_HOST, fixture_server
from stackdoctor.agent.diagnosis import Diagnosis
from stackdoctor.agent.loop import Limits, run_agent
from stackdoctor.agent.providers import PROVIDER_SPECS
from stackdoctor.agent.providers.base import LLMProvider


def diagnose_unknown_host(provider: LLMProvider) -> Diagnosis:
    """Run the agent on the unknown-host fixture with the provider's run defaults."""
    spec = PROVIDER_SPECS[provider.name]
    return asyncio.run(
        run_agent(
            provider,
            fixture_server(UNKNOWN_HOST),
            project_dir=str(UNKNOWN_HOST),
            limits=Limits(
                max_tool_calls=5,
                timeout_seconds=spec.max_time_seconds,
                max_backoff_seconds=spec.max_backoff_seconds,
                max_cost_usd=None,
            ),
        )
    )


def assert_diagnosed(diagnosis: Diagnosis) -> None:
    assert diagnosis.run.stop_reason == "submitted", diagnosis.run.stop_detail
    assert diagnosis.status == "diagnosed"
    assert diagnosis.root_cause is not None
    cited = {ref.path[-1] for ref in diagnosis.root_cause.evidence}
    assert "DATABASE_URL" in cited
    assert diagnosis.run.tool_calls >= 1
