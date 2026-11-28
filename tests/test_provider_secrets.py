"""No fixture secret, and no API key, reaches any provider's SDK request.

`test_agent_secrets` checks what the loop hands to a provider. This file goes
one step further for every registered provider: the real adapter runs with
a fake SDK client that records each request exactly as the SDK would send
it, and no fixture secret or key may appear in any of them.

Every provider in the registry must have a case here (the last test checks).
"""

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from agent_fakes import FAULTS_DIR, FIXTURES_DIR, fixture_server
from stackdoctor.agent import providers
from stackdoctor.agent.diagnosis import SUBMIT_TOOL
from stackdoctor.agent.loop import DISCOVER_TOOL, VALIDATE_TOOL, Limits, run_agent
from stackdoctor.agent.providers.base import LLMProvider

SENTINEL = re.compile(r"SD_FAKE_SENTINEL_[A-Z0-9_]+")
FAKE_KEY = "SD_FAKE_SENTINEL_PROVIDER_API_KEY_1101"
COMPOSE_DIRS = [FIXTURES_DIR / "basic", *sorted(p for p in FAULTS_DIR.iterdir() if p.is_dir())]
NO_PROBLEM = {"status": "no_problem_found", "findings": []}


@dataclass
class Case:
    """A real provider with a fake client: the script, and the requests it recorded."""

    provider: LLMProvider
    recorded: Callable[[], str]


def gemini_case() -> Case:
    from stackdoctor.agent.providers.gemini import GeminiProvider
    from test_gemini_provider import FakeClient, function_call, reply

    client = FakeClient(
        reply(function_call(DISCOVER_TOOL, {}, id="c1"), function_call(VALIDATE_TOOL, {}, id="c2")),
        reply(function_call(SUBMIT_TOOL, NO_PROBLEM, id="c3")),
    )

    def recorded() -> str:
        return json.dumps(
            [
                {
                    "contents": [c.model_dump(mode="json") for c in call["contents"]],
                    "config": call["config"].model_dump(mode="json"),
                }
                for call in client.models.calls
            ]
        )

    return Case(GeminiProvider(client=client), recorded)


CASES: dict[str, Callable[[], Case]] = {"gemini": gemini_case}


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.parametrize("compose_dir", COMPOSE_DIRS, ids=lambda p: p.name)
def test_no_fixture_secret_reaches_the_sdk_request(
    name: str, compose_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable in providers.key_variables():
        monkeypatch.setenv(variable, FAKE_KEY)
    secrets = set(SENTINEL.findall((compose_dir / "config.json").read_text("utf-8")))
    assert secrets, f"{compose_dir.name} has no sentinel secrets to test with"
    case = CASES[name]()

    diagnosis = asyncio.run(
        run_agent(
            case.provider,
            fixture_server(compose_dir),
            project_dir=str(compose_dir),
            limits=Limits(),
        )
    )

    assert diagnosis.status == "no_problem_found", diagnosis.run.stop_detail
    requests = case.recorded()
    assert "untrusted_tool_output" in requests  # the tool results were captured
    for secret in {*secrets, FAKE_KEY}:
        assert secret not in requests, f"{secret} reached the {name} request"


def test_every_provider_has_a_case() -> None:
    assert set(CASES) == set(providers.PROVIDERS)
