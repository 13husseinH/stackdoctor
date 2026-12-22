"""The price table: every default model has a dated price with a source."""

from datetime import date

import pytest

from stackdoctor.agent import providers
from stackdoctor.agent.providers.base import Price, Usage
from stackdoctor.agent.providers.prices import PRICES, price_entry, price_for

# Models StackDoctor documents beyond the defaults.
DOCUMENTED = [
    ("gemini", "gemini-3.5-flash-lite"),
    ("groq", "qwen/qwen3.8-27b"),
    ("anthropic", "claude-sonnet-5-5"),
    ("anthropic", "claude-opus-5-5"),
    ("anthropic", "claude-sonnet-5-6"),
    ("anthropic", "claude-opus-5-6"),
    ("gemini", "gemini-3.8-flash"),
]


def default_models() -> list[tuple[str, str]]:
    return [
        (spec.name, spec.default_model)
        for spec in providers.PROVIDER_SPECS.values()
        if spec.default_model is not None
    ]


@pytest.mark.parametrize(("provider", "model"), [*default_models(), *DOCUMENTED])
def test_default_and_documented_models_have_a_price(provider: str, model: str) -> None:
    assert price_for(provider, model) is not None, f"{provider}/{model} has no price"


@pytest.mark.parametrize("key", sorted(PRICES))
def test_every_price_has_a_source_and_a_check_date(key: tuple[str, str]) -> None:
    entries = PRICES[key]
    assert entries, key
    for entry in entries:
        assert entry.source.startswith("https://")
        assert date(2026, 1, 1) <= entry.checked
        assert entry.price.input_per_million >= 0
        assert entry.price.output_per_million >= 0
    starts = [entry.since for entry in entries]
    assert starts == sorted(starts), "entries must be listed in the order they apply"


def test_scheduled_changes_apply_from_their_day() -> None:
    before = price_entry("gemini", "gemini-3.8-flash", date(2026, 12, 31))
    after = price_entry("gemini", "gemini-3.8-flash", date(2027, 1, 1))
    assert before is not None and after is not None
    assert before.price == Price(0.75, 3.75)
    assert after.price == Price(1.50, 7.50)


def test_unknown_models_have_no_price() -> None:
    assert price_for("gemini", "gemini-unknown") is None
    assert price_for("nobody", "gemini-3.8-flash") is None


def test_thinking_tokens_are_billed_as_output() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=500_000, thinking_tokens=500_000)
    assert Price(1.0, 2.0).cost(usage) == 3.0


def test_the_groq_price_matches_its_page() -> None:
    assert price_for("groq", "openai/gpt-oss-120b") == Price(0.33, 0.71)
