"""Opt-in checks against the real Gemini API (`--run-gemini` and GEMINI_API_KEY). Never in CI."""

import pytest

from live_agent import assert_diagnosed, diagnose_unknown_host
from stackdoctor.agent.providers import create_provider

pytestmark = pytest.mark.gemini


def test_gemini_diagnoses_the_unknown_host_fixture() -> None:
    diagnosis = diagnose_unknown_host(create_provider("gemini"))

    assert_diagnosed(diagnosis)
    assert diagnosis.run.input_tokens > 0
