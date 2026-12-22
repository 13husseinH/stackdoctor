"""LLM providers behind the neutral interface in `stackdoctor.agent.providers.base`.

`PROVIDER_SPECS` is the registry: one `ProviderSpec` per ``--provider``
value, with the API key variables, the default model, the optional extra that
installs its SDK, and run defaults that suit the provider.

`create_provider` imports a provider's SDK only when that provider is chosen,
so StackDoctor works without any provider SDK installed.
"""

import os
from dataclasses import dataclass

from stackdoctor.agent.providers.base import LLMProvider, Price, ProviderUnavailableError

REPOSITORY_URL = "https://github.com/13husseinH/stackdoctor"

# Thinking levels every provider accepts. Each maps them to its own setting
# (Gemini's thinking level, Groq's reasoning effort, ...).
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
    # Who receives the data, as named to the user.
    recipient: str
    # The optional extra that installs the provider's SDK: stackdoctor-cli[<extra>],
    # and the SDK's package name.
    extra: str
    package: str
    # The environment variables that can hold the API key, checked in order;
    # empty if none is needed.
    key_variables: tuple[str, ...]
    # None: the provider has no sensible default, so --model is required.
    default_model: str | None
    # The OpenAI-compatible endpoint, for providers that use one. None for
    # providers with their own SDK, and for `openai-compatible` (--base-url).
    base_url: str | None = None
    # Whether the provider can require one specific tool call.
    can_force_tool: bool = True
    # Whether --thinking-level is sent as the request's reasoning effort.
    sends_reasoning_effort: bool = False
    # Whether the model's reasoning (the response's ``reasoning`` field) is
    # sent back after a tool call, as gpt-oss requires (see openai_compat).
    returns_reasoning: bool = False
    # A model running on this machine: its price is zero.
    local: bool = False
    # The largest request the provider accepts, in tokens; None for no
    # limit. Tool results are compacted to stay under it.
    max_request_tokens: int | None = None
    # For OpenAI-compatible providers: the request field that caps the
    # reply's tokens (--max-output-tokens). Groq and OpenAI deprecate
    # ``max_tokens`` for it; every Ollama version supports ``max_tokens``.
    output_cap_field: str = "max_completion_tokens"
    max_time_seconds: float = DEFAULT_MAX_TIME_SECONDS
    max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS


# A stable model ID: no "-latest" alias, no preview model.
# The benchmark's Gemini model: gemini-3.8-flash was too often unavailable on
# the free tier.
GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"
# Only StackDoctor's own name: a key exported for other tools under the
# standard name (GEMINI_API_KEY) is never used.
GEMINI_KEY_VARIABLES = ("STACKDOCTOR_GEMINI_API_KEY",)

GEMINI = ProviderSpec(
    name="gemini",
    title="Gemini",
    recipient="Google",
    extra="gemini",
    package="google-genai",
    key_variables=GEMINI_KEY_VARIABLES,
    default_model=GEMINI_DEFAULT_MODEL,
)

GROQ = ProviderSpec(
    name="groq",
    title="Groq",
    recipient="Groq",
    extra="openai",
    package="openai",
    # Only StackDoctor's own name, as for Gemini; GROQ_API_KEY is never used.
    key_variables=("STACKDOCTOR_GROQ_API_KEY",),
    default_model="openai/gpt-oss-120b",
    base_url="https://api.groq.com/openai/v1",
    sends_reasoning_effort=True,
    returns_reasoning=True,
    # The free tier allows 8K tokens per minute, and every request carries the
    # whole conversation, so a run waits for the per-minute limit to reset
    # (Retry-After up to a minute) several times.
    max_time_seconds=600.0,
    max_backoff_seconds=65.0,
    # Leaves room for the reply within the free tier's 8K tokens per minute.
    max_request_tokens=6000,
)

ANTHROPIC = ProviderSpec(
    name="anthropic",
    title="Anthropic",
    recipient="Anthropic",
    extra="anthropic",
    package="anthropic",
    key_variables=("ANTHROPIC_API_KEY",),
    # Fits the default $0.10 cost cap. Larger models (claude-opus-5-5, at
    # $4 / $20 per million tokens) need a higher --max-cost.
    default_model="claude-haiku-5-5",
    # Claude Opus and Sonnet 5.5 and later reject a forced tool_choice. Haiku
    # accepts it, but every model is asked in text, the same way.
    can_force_tool=False,
)

OLLAMA = ProviderSpec(
    name="ollama",
    title="Ollama",
    recipient="Ollama",
    extra="openai",
    package="openai",
    key_variables=(),
    default_model=None,
    base_url="http://localhost:11434/v1",
    # Ollama's OpenAI-compatible API does not support tool_choice.
    can_force_tool=False,
    local=True,
    output_cap_field="max_tokens",
    # Local models can be slow on a laptop.
    max_time_seconds=600.0,
)

OPENAI_COMPATIBLE = ProviderSpec(
    name="openai-compatible",
    title="OpenAI-compatible",
    recipient="the server",
    extra="openai",
    package="openai",
    key_variables=(),
    default_model=None,
)

PROVIDER_SPECS: dict[str, ProviderSpec] = {
    spec.name: spec for spec in (GEMINI, GROQ, ANTHROPIC, OLLAMA, OPENAI_COMPATIBLE)
}
PROVIDERS = tuple(PROVIDER_SPECS)
DEFAULT_PROVIDER = GEMINI.name

# Key variables StackDoctor never reads: the standard names of providers it
# reads only under its own names, those of providers it does not support
# (yet), and those an SDK reads on its own. Like the registered keys, they
# are removed from the MCP server's and HolmesGPT's environments and
# redacted from output: those processes never need them.
OTHER_KEY_VARIABLES = (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENROUTER_API_KEY",
)


def key_variables() -> tuple[str, ...]:
    """Every API key variable StackDoctor knows of, registered or not."""
    registered = (name for spec in PROVIDER_SPECS.values() for name in spec.key_variables)
    return tuple(dict.fromkeys((*registered, *OTHER_KEY_VARIABLES)))


def find_key(variables: tuple[str, ...]) -> str | None:
    """The value of the first of ``variables`` that is set and not empty."""
    for variable in variables:
        if value := os.environ.get(variable):
            return value
    return None


def key_names(variables: tuple[str, ...]) -> str:
    """The variables for a message: ``A``, or ``A (or B)``."""
    first, *others = variables
    return f"{first} (or {' or '.join(others)})" if others else first


def install_hint(spec: ProviderSpec) -> str:
    """How to install a provider's SDK, with StackDoctor's extra.

    StackDoctor's distribution is "stackdoctor-cli". The unrelated
    "stackdoctor" package on PyPI must never be suggested.
    """
    return (
        f"The {spec.title} provider needs the {spec.package} package from StackDoctor's "
        f"{spec.extra} extra. For the stackdoctor command, run "
        f"'uv tool install \"stackdoctor-cli[{spec.extra}]\"'; in a clone of "
        f"{REPOSITORY_URL}, run 'uv sync --extra {spec.extra}' (for uv run). "
        "StackDoctor's package on PyPI is stackdoctor-cli: the 'stackdoctor' package "
        "there is a different project."
    )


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
    base_url: str | None = None,
    api_key_variable: str | None = None,
    max_request_tokens: int | None = None,
    max_output_tokens: int | None = None,
) -> LLMProvider:
    """Create a provider by name.

    Args:
        name: A registered provider.
        model: The model ID; defaults to the provider's default model.
        thinking_level: One of `THINKING_LEVELS`.
        price: Overrides the provider's published price (for a model it
            does not know).
        base_url: For OpenAI-compatible providers: the endpoint, instead of
            the preset's. Required for ``openai-compatible``.
        api_key_variable: For ``openai-compatible``: the environment
            variable holding the API key, if the server needs one.
        max_request_tokens: For OpenAI-compatible providers: the request
            limit, instead of the preset's.
        max_output_tokens: The most tokens one reply may use, sent to the
            provider; None (the default) sends no cap. On Groq, a cap keeps
            each request's expected output under the model's output tokens
            per minute.

    Raises:
        ProviderUnavailableError: if the name is unknown, the provider's SDK
            is not installed, its API key is not set, its server cannot be
            reached, or it needs a model or a base URL and none was given.
    """
    spec = provider_spec(name)
    chosen = model or spec.default_model
    if chosen is None:
        raise ProviderUnavailableError(f"The {spec.title} provider needs --model.")
    if spec is GEMINI:
        try:
            from stackdoctor.agent.providers.gemini import GeminiProvider
        except ImportError:
            raise ProviderUnavailableError(install_hint(spec)) from None
        return GeminiProvider(
            model=chosen,
            thinking_level=thinking_level,
            price=price,
            max_output_tokens=max_output_tokens,
        )
    if spec is ANTHROPIC:
        try:
            from stackdoctor.agent.providers.claude import ClaudeProvider
        except ImportError:
            raise ProviderUnavailableError(install_hint(spec)) from None
        return ClaudeProvider(
            model=chosen,
            thinking_level=thinking_level,
            price=price,
            max_output_tokens=max_output_tokens,
        )
    try:
        from stackdoctor.agent.providers.openai_compat import create_openai_compatible
    except ImportError:
        raise ProviderUnavailableError(install_hint(spec)) from None
    return create_openai_compatible(
        spec,
        model=chosen,
        thinking_level=thinking_level,
        price=price,
        base_url=base_url,
        api_key_variable=api_key_variable,
        max_request_tokens=max_request_tokens,
        max_output_tokens=max_output_tokens,
    )
