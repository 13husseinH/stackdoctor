"""Opt-in checks against any OpenAI-compatible endpoint (`--run-openai-compatible`).

Never in CI. Set STACKDOCTOR_LIVE_BASE_URL and STACKDOCTOR_LIVE_MODEL, and
STACKDOCTOR_LIVE_API_KEY_ENV to the name of the variable holding the key if
the server needs one (for OpenAI: OPENAI_API_KEY).
"""

import os

import pytest

from live_agent import assert_diagnosed, diagnose_unknown_host
from stackdoctor.agent.providers import create_provider

pytestmark = pytest.mark.openai_compatible


def test_openai_compatible_endpoint_diagnoses_the_unknown_host_fixture() -> None:
    provider = create_provider(
        "openai-compatible",
        model=os.environ["STACKDOCTOR_LIVE_MODEL"],
        base_url=os.environ["STACKDOCTOR_LIVE_BASE_URL"],
        api_key_variable=os.environ.get("STACKDOCTOR_LIVE_API_KEY_ENV") or None,
    )

    assert_diagnosed(diagnose_unknown_host(provider))
