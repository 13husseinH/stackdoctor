"""LLM providers behind the neutral interface in `stackdoctor.agent.providers.base`.

`PROVIDER_SPECS` is the registry: one `ProviderSpec` per ``--provider``
value, with the API key variable, the default model, the optional extra that
installs its SDK, and run defaults that suit the provider.

`create_provider` imports a provider's SDK only when that provider is chosen,
so StackDoctor works without any provider SDK installed.
"""

from dataclasses import dataclass

from stackdoctor.agent.providers.base import LLMProvider, Price, ProviderUnavailableError

REPOSITORY_URL = "https://github.com/13husseinH/stackdoctor"

# Thinking levels every provider accepts. Each maps them to its own setting
# (Gemini's thinking level, for example).
THINKING_LEVELS = ("low", "medium", "high")
DEFAULT_THINKING_LEVEL = "low"

# Run defaults for providers that do not set their own.
DEFAULT_MAX_TIME_SECONDS = 120.0
DEFAULT_MAX_BACKOFF_SECONDS = 20.0


@dataclass(frozen=True)
class ProviderSpec:
    """What StackDoctor knows about one provider before creating it."""

    name: str
    title: str
    # The optional extra that installs the provider's SDK: stackdoctor[<extra>].
    extra: str
    # The environment variable holding the API key, or None if none is needed.
    key_variable: str | None
    # None: the provider has no sensible default, so --model is required.
    default_model: str | None
    # Where the data goes, for the documentation and `diagnose --help`.
    recipient: str
    max_time_seconds: float = DEFAULT_MAX_TIME_SECONDS
    max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS


# A stable model ID: no "-latest" alias, no preview model.
GEMINI_DEFAULT_MODEL = "gemini-3.8-flash"
GEMINI_API_KEY_VARIABLE = "GEMINI_API_KEY"

GEMINI = ProviderSpec(
    name="gemini",
    title="Gemini",
    extra="gemini",
    key_variable=GEMINI_API_KEY_VARIABLE,
    default_model=GEMINI_DEFAULT_MODEL,
    recipient="Google",
)

PROVIDER_SPECS: dict[str, ProviderSpec] = {spec.name: spec for spec in (GEMINI,)}
PROVIDERS = tuple(PROVIDER_SPECS)
DEFAULT_PROVIDER = GEMINI.name

# Key variables of providers StackDoctor does not support (yet), or that an
# SDK reads on its own. Like the registered keys, they are removed from the
# MCP server's environment: the server never needs them.
OTHER_KEY_VARIABLES = ("GOOGLE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")


def key_variables() -> tuple[str, ...]:
    """Every API key variable StackDoctor knows of, registered or not."""
    registered = (spec.key_variable for spec in PROVIDER_SPECS.values() if spec.key_variable)
    return tuple(dict.fromkeys((*registered, *OTHER_KEY_VARIABLES)))


def install_hint(spec: ProviderSpec, package: str) -> str:
    """How to install a provider's SDK. StackDoctor is installed from its repository.

    It is not on PyPI, and the unrelated "stackdoctor" package there must
    never be suggested.
    """
    return (
        f"The {spec.title} provider needs the {package} package from StackDoctor's "
        f"{spec.extra} extra. In a clone of {REPOSITORY_URL}, run "
        f"'uv sync --extra {spec.extra}' (for uv run) or "
        f"'uv tool install \".[{spec.extra}]\"' (for the stackdoctor command). "
        "StackDoctor is not on PyPI: the 'stackdoctor' package there is a different project."
    )


INSTALL_HINT = install_hint(GEMINI, "google-genai")


def provider_spec(name: str) -> ProviderSpec:
    """The registered provider called ``name``.

    Raises:
        ProviderUnavailableError: if no provider has that name.
    """
    spec = PROVIDER_SPECS.get(name)
    if spec is None:
        raise ProviderUnavailableError(
            f"Unknown provider {name!r}. Available: {', '.join(PROVIDERS)}."
        )
    return spec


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
            not installed, its API key is not set, or it needs a model and
            none was given.
    """
    spec = provider_spec(name)
    chosen = model or spec.default_model
    if chosen is None:  # pragma: no cover - every provider so far has a default
        raise ProviderUnavailableError(f"The {spec.title} provider needs --model.")
    try:
        from stackdoctor.agent.providers.gemini import GeminiProvider
    except ImportError:
        raise ProviderUnavailableError(INSTALL_HINT) from None
    return GeminiProvider(model=chosen, thinking_level=thinking_level, price=price)
