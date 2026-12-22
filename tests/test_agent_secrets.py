"""Known fixture secrets never reach the AI provider or the diagnosis.

The fake provider records every request exactly as the loop sent it: the
system prompt, the tool specs, every message and every tool result. For every
fault fixture and the basic fixture, the agent calls every static tool and
cites every environment variable, and no fixture secret, and no secret from
the process environment (such as the provider's API key), may appear in any
recorded request or in the resulting diagnosis.
"""

import json
import re
from pathlib import Path

import pytest

from agent_fakes import (
    FAULTS_DIR,
    FIXTURES_DIR,
    ScriptedProvider,
    call,
    cite,
    run,
    sent_payloads,
    submission,
    submit,
    tools,
)
from stackdoctor.agent.loop import DISCOVER_TOOL, VALIDATE_TOOL
from stackdoctor.agent.providers.base import ProviderError
from stackdoctor.discovery import RunResult

SENTINEL = re.compile(r"SD_FAKE_SENTINEL_[A-Z0-9_]+")
FAKE_API_KEY = "SD_FAKE_SENTINEL_GEMINI_API_KEY_0904"
FAKE_ENV_TOKEN = "SD_FAKE_SENTINEL_ENV_TOKEN_0905"
# The variables StackDoctor reads keys from, and the standard names it never
# reads but still redacts: a key in any of them must not reach the provider.
KEY_VARIABLES = (
    "STACKDOCTOR_GEMINI_API_KEY",
    "GEMINI_API_KEY",
    "STACKDOCTOR_GROQ_API_KEY",
    "GROQ_API_KEY",
)
COMPOSE_DIRS = [FIXTURES_DIR / "basic", *sorted(p for p in FAULTS_DIR.iterdir() if p.is_dir())]


def fixture_secrets(compose_dir: Path) -> set[str]:
    found = set(SENTINEL.findall((compose_dir / "config.json").read_text(encoding="utf-8")))
    assert found, f"{compose_dir.name} has no sentinel secrets to test with"
    return found


def every_environment_citation(compose_dir: Path) -> list[dict[str, object]]:
    services = json.loads((compose_dir / "config.json").read_text(encoding="utf-8"))["services"]
    return [
        cite("config", ["services", name, "environment", key])
        for name, service in services.items()
        for key in (service.get("environment") or {})
    ]


@pytest.mark.parametrize("key_variable", KEY_VARIABLES)
@pytest.mark.parametrize("compose_dir", COMPOSE_DIRS, ids=lambda p: p.name)
def test_no_fixture_secret_reaches_the_provider(
    compose_dir: Path, key_variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(key_variable, FAKE_API_KEY)
    monkeypatch.setenv("STACKDOCTOR_TEST_TOKEN", FAKE_ENV_TOKEN)
    citations = every_environment_citation(compose_dir)
    answer = submission(root=citations[:1], findings=[[ref] for ref in citations[:10]])
    provider = ScriptedProvider([tools(call(DISCOVER_TOOL), call(VALIDATE_TOOL)), submit(answer)])

    # known_secrets=None: the default, taken from the process environment.
    diagnosis = run(provider, compose_dir, known_secrets=None)

    sent = sent_payloads(provider)
    output = diagnosis.model_dump_json()
    assert diagnosis.status == "diagnosed"
    assert '"untrusted_tool_output"' in sent  # the tool results were captured
    for secret in {*fixture_secrets(compose_dir), FAKE_API_KEY, FAKE_ENV_TOKEN}:
        assert secret not in sent, f"{secret} was sent to the provider"
        assert secret not in output, f"{secret} is in the diagnosis"


@pytest.mark.parametrize("key_variable", KEY_VARIABLES)
def test_environment_secrets_in_tool_errors_are_removed(
    key_variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(key_variable, FAKE_API_KEY)
    failure = RunResult(1, "", f"error: unexpected value {FAKE_API_KEY}")
    provider = ScriptedProvider(
        [
            tools(call(VALIDATE_TOOL)),
            submit({"status": "no_problem_found", "findings": []}),
            submit({"status": "no_problem_found", "findings": []}),
        ]
    )

    run(provider, result=failure, known_secrets=None)

    assert FAKE_API_KEY not in sent_payloads(provider)


@pytest.mark.parametrize("key_variable", KEY_VARIABLES)
def test_provider_errors_are_redacted(key_variable: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(key_variable, FAKE_API_KEY)
    provider = ScriptedProvider(
        [ProviderError(f"API key {FAKE_API_KEY} not valid", retryable=False, status=400)]
    )

    diagnosis = run(provider, known_secrets=None)

    assert diagnosis.run.stop_reason == "provider_error"
    assert FAKE_API_KEY not in diagnosis.model_dump_json()
