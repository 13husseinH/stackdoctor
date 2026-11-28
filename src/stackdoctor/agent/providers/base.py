"""The interface between the agent loop and an LLM provider.

The loop only sees the neutral types below. Each provider (Gemini first)
translates them to and from its own SDK, so providers stay interchangeable
and no SDK type leaks into the loop.

A conversation is a `Session` that keeps the provider's **native** history.
Some providers require the model's own turns to be sent back unchanged (Gemini
3 attaches thought signatures to function calls and rejects a request whose
history was rebuilt without them), so the loop never reconstructs history
itself: it only hands the session the next message.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import JsonValue


@dataclass(frozen=True)
class ToolSpec:
    """A tool the model may call, described with a JSON Schema for its arguments."""

    name: str
    description: str
    parameters: Mapping[str, JsonValue] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )


@dataclass(frozen=True)
class ToolCall:
    """A tool call requested by the model.

    ``id`` is the provider's call ID when it has one; results must echo it.
    """

    name: str
    arguments: Mapping[str, JsonValue]
    id: str | None = None


@dataclass(frozen=True)
class ToolResult:
    """The result of one `ToolCall`, sent back to the model.

    ``content`` is already redacted and wrapped by the loop; providers send it
    as it is.
    """

    call: ToolCall
    content: Mapping[str, JsonValue]


@dataclass(frozen=True)
class Usage:
    """Tokens used by one model call. Thinking tokens are counted separately."""

    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens + self.thinking_tokens


@dataclass(frozen=True)
class Turn:
    """One model response: text, tool calls, or both."""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = Usage()
    finish_reason: str | None = None


@dataclass(frozen=True)
class Price:
    """USD per million tokens. Thinking tokens are billed at the output price."""

    input_per_million: float
    output_per_million: float

    def cost(self, usage: Usage) -> float:
        billed_output = usage.output_tokens + usage.thinking_tokens
        return (
            usage.input_tokens * self.input_per_million + billed_output * self.output_per_million
        ) / 1_000_000


class ProviderError(Exception):
    """A model call failed.

    ``retryable`` is True for rate limits (429) and server errors (5xx), which
    the loop retries with backoff. The message must already be redacted.
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.retry_after = retry_after


class ProviderUnavailableError(Exception):
    """The provider cannot be used at all: SDK not installed, no API key, unknown name."""


class Session(Protocol):
    """One conversation with the model."""

    async def send(
        self,
        message: str | Sequence[ToolResult],
        *,
        force_tool: str | None = None,
    ) -> Turn:
        """Send a user message or tool results, and return the model's reply.

        With ``force_tool``, the model must call that tool (and only that one).
        If this raises, the session's history must be unchanged, so the loop
        can retry the same message.

        Raises:
            ProviderError: if the call fails.
        """
        ...


class LLMProvider(Protocol):
    """A model behind one provider's API."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def settings(self) -> Mapping[str, str]:
        """Model settings worth reporting, for example ``{"thinking_level": "low"}``."""
        ...

    def price(self) -> Price | None:
        """The model's price, or None when it is not known."""
        ...

    def start(self, system: str, tools: Sequence[ToolSpec]) -> Session:
        """Start a conversation with a system instruction and the tools on offer."""
        ...
