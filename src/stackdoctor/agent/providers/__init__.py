"""LLM providers behind the neutral interface in `stackdoctor.agent.providers.base`.

`create_provider` imports a provider's SDK only when that provider is chosen,
so StackDoctor works without any provider SDK installed. Gemini needs the
optional extra: ``stackdoctor[gemini]``.
"""

from stackdoctor.agent.providers.base import LLMProvider, Price, ProviderUnavailableError

PROVIDERS = ("gemini",)
DEFAULT_PROVIDER = "gemini"

# A stable model ID: no "-latest" alias, no preview model.
GEMINI_DEFAULT_MODEL = "gemini-3.8-flash"
GEMINI_API_KEY_VARIABLE = "GEMINI_API_KEY"
# Thinking levels Gemini 3.8 Flash accepts ("minimal" is rejected by that model).
THINKING_LEVELS = ("low", "medium", "high")
DEFAULT_THINKING_LEVEL = "low"

REPOSITORY_URL = "https://github.com/13husseinH/stackdoctor"

# StackDoctor is installed from its repository. It is not on PyPI, and the
# unrelated "stackdoctor" package there must never be suggested.
INSTALL_HINT = (
    "The Gemini provider needs the google-genai package from StackDoctor's gemini extra. "
    f"In a clone of {REPOSITORY_URL}, run 'uv sync --extra gemini' (for uv run) or "
    "'uv tool install \".[gemini]\"' (for the stackdoctor command). "
    "StackDoctor is not on PyPI: the 'stackdoctor' package there is a different project."
)


def create_provider(
    name: str = DEFAULT_PROVIDER,
    *,
    model: str | None = None,
    thinking_level: str = DEFAULT_THINKING_LEVEL,
    price: Price | None = None,
) -> LLMProvider:
    """Create a provider by name.

    ``price`` overrides the provider's published price (for a model it does
    not know).

    Raises:
        ProviderUnavailableError: if the name is unknown, the provider's SDK is
            not installed, or its API key is not set.
    """
    if name not in PROVIDERS:
        raise ProviderUnavailableError(
            f"Unknown provider {name!r}. Available: {', '.join(PROVIDERS)}."
        )
    try:
        from stackdoctor.agent.providers.gemini import GeminiProvider
    except ImportError:
        raise ProviderUnavailableError(INSTALL_HINT) from None
    return GeminiProvider(
        model=model or GEMINI_DEFAULT_MODEL, thinking_level=thinking_level, price=price
    )
