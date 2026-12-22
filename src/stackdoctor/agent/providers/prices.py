"""Published model prices, each with its source and the day it was checked.

Prices are USD per million tokens on the provider's standard (paid) tier.
Thinking tokens are billed at the output price by every provider here. A
free tier costs nothing, but StackDoctor always estimates the paid price so
the cost cap means the same thing on every tier.

Each model lists one or more `PriceEntry` items, in the order they take
effect, so a published price change can be recorded ahead of time.

Prices change: re-check the sources when updating this table, and update
``checked`` with them.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime

from stackdoctor.agent.providers.base import Price


@dataclass(frozen=True)
class PriceEntry:
    """A price that applies from ``since`` (UTC), as published at ``source``."""

    since: date
    price: Price
    source: str
    checked: date


GEMINI_PRICING_URL = "https://aistudio.google.com/docs/pricing"
_GEMINI_CHECKED = date(2026, 12, 21)
ANTHROPIC_PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
_ANTHROPIC_CHECKED = date(2026, 12, 21)

# (provider, model) -> price entries, oldest first.
PRICES: dict[tuple[str, str], tuple[PriceEntry, ...]] = {
    ("gemini", "gemini-3.8-flash"): (
        PriceEntry(date.min, Price(0.75, 3.75), GEMINI_PRICING_URL, _GEMINI_CHECKED),
        PriceEntry(date(2027, 1, 1), Price(1.50, 7.50), GEMINI_PRICING_URL, _GEMINI_CHECKED),
    ),
    ("gemini", "gemini-3.5-flash-lite"): (
        PriceEntry(date.min, Price(0.30, 2.50), GEMINI_PRICING_URL, _GEMINI_CHECKED),
    ),
    # Base input and output prices. Claude Haiku 5.5 costs more for a prompt
    # over 100,000 tokens ($0.50 / $2.50); StackDoctor's requests stay far
    # below that.
    ("anthropic", "claude-haiku-5-5"): (
        PriceEntry(date.min, Price(0.10, 0.50), ANTHROPIC_PRICING_URL, _ANTHROPIC_CHECKED),
    ),
    ("anthropic", "claude-sonnet-5-5"): (
        PriceEntry(date.min, Price(2.00, 10.00), ANTHROPIC_PRICING_URL, _ANTHROPIC_CHECKED),
    ),
    ("anthropic", "claude-opus-5-5"): (
        PriceEntry(date.min, Price(4.00, 20.00), ANTHROPIC_PRICING_URL, _ANTHROPIC_CHECKED),
    ),
    ("anthropic", "claude-sonnet-5-6"): (
        PriceEntry(date.min, Price(2.00, 10.00), ANTHROPIC_PRICING_URL, _ANTHROPIC_CHECKED),
    ),
    ("anthropic", "claude-opus-5-6"): (
        PriceEntry(date.min, Price(4.00, 20.00), ANTHROPIC_PRICING_URL, _ANTHROPIC_CHECKED),
    ),
    # Groq lists each price on the model's own page.
    ("groq", "openai/gpt-oss-120b"): (
        PriceEntry(
            date.min,
            Price(0.33, 0.71),
            "https://console.groq.com/docs/model/openai/gpt-oss-120b",
            date(2026, 12, 21),
        ),
    ),
    ("groq", "qwen/qwen3.8-27b"): (
        PriceEntry(
            date.min,
            Price(0.80, 4.00),
            "https://console.groq.com/docs/model/qwen/qwen3.8-27b",
            date(2026, 12, 21),
        ),
    ),
}


def price_entry(provider: str, model: str, today: date | None = None) -> PriceEntry | None:
    """The entry that applies to ``model`` on ``today`` (UTC), or None if unknown."""
    day = today or datetime.now(UTC).date()
    current = None
    for entry in PRICES.get((provider, model), ()):
        if entry.since <= day:
            current = entry
    return current


def price_for(provider: str, model: str, today: date | None = None) -> Price | None:
    """The published price of ``model`` on ``today`` (UTC), or None if unknown."""
    entry = price_entry(provider, model, today)
    return entry.price if entry is not None else None
