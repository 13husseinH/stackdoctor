"""Fitting tool results into a provider's request-size limit without losing citations.

Some providers accept only small requests (Groq's free tier allows 8K tokens
per minute, and every request carries the whole conversation). When new tool
results would push a request over the provider's limit, the loop compacts
them here before sending.

Compaction only shortens long **string values**. Every key, every list item
and every evidence ID stays, so every path the model could cite still
exists, and citations resolve against the full evidence the loop keeps
locally: excerpts in the diagnosis are never shortened.

If results do not fit even so, `fit_most` leaves whole results out, the least
useful first, and the model is told.

Token counts are estimated from the JSON text: providers tokenize
differently, so the estimate is deliberately conservative.
"""

import json
from collections.abc import Sequence

from pydantic import JsonValue

# Characters per token, on the safe side for JSON-heavy text.
CHARS_PER_TOKEN = 3.0
# Longest string kept, tried in order until the results fit.
STRING_LIMITS = (2000, 800, 300, 120, 48)
# Values under these keys are identifiers the model cites: never shortened.
PROTECTED_KEYS = frozenset({"id", "item"})

NOTE = (
    "Long text values in this result were shortened to fit the model's request limit. "
    "Every key, list item and evidence ID is kept, so citations still resolve."
)

LEFT_OUT = (
    "This result was left out: it does not fit the model's request limit. Do not call this "
    "tool again. Submit your diagnosis from the results you have."
)


def estimate_tokens(value: object) -> int:
    """A conservative token estimate for ``value`` as sent (JSON, or the text itself)."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return int(len(text) / CHARS_PER_TOKEN) + 1


def shorten(value: JsonValue, limit: int, *, key: str | None = None) -> JsonValue:
    """``value`` with every string longer than ``limit`` cut, except identifiers."""
    if isinstance(value, str):
        if key in PROTECTED_KEYS or len(value) <= limit:
            return value
        return f"{value[:limit]}…[truncated {len(value) - limit} chars]"
    if isinstance(value, dict):
        return {name: shorten(item, limit, key=name) for name, item in value.items()}
    if isinstance(value, list):
        return [shorten(item, limit) for item in value]
    return value


def fit(results: Sequence[JsonValue], budget_tokens: int) -> list[JsonValue] | None:
    """The results, shortened just enough to fit ``budget_tokens`` together.

    Returns them unchanged when they already fit, and None when even the
    shortest strings do not fit.
    """
    if estimate_tokens(list(results)) <= budget_tokens:
        return list(results)
    for limit in STRING_LIMITS:
        shortened = [shorten(result, limit) for result in results]
        if estimate_tokens(shortened) <= budget_tokens:
            return shortened
    return None


def fit_most(
    results: Sequence[JsonValue], budget_tokens: int, order: Sequence[int]
) -> list[JsonValue | None] | None:
    """The results, shortened, with None for each one that must be left out.

    ``order`` lists the indexes that may be left out, the first to go first.
    None if the results do not fit even without all of them.
    """
    for count in range(len(order) + 1):
        gone = set(order[:count])
        kept = [result for index, result in enumerate(results) if index not in gone]
        note = estimate_tokens({"error": LEFT_OUT}) * count
        fitted = fit(kept, budget_tokens - note)
        if fitted is not None:
            rest = iter(fitted)
            return [None if index in gone else next(rest) for index in range(len(results))]
    return None
