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
from typing import Literal, Protocol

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

    ``error`` is set when the provider returned a call it could not decode
    (for example, arguments that are not a JSON object). ``arguments`` is
    then empty. Every provider reports such calls the same way, so the loop
    treats them the same way: a malformed submission gets the repair turn,
    any other malformed call gets an error result.
    """

    name: str
    arguments: Mapping[str, JsonValue]
    id: str | None = None
    error: str | None = None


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


ErrorKind = Literal["transient", "exhausted", "too_large", "malformed_output", "fatal"]
"""Why a model call failed, which decides what the loop does next.

- ``transient``: a rate limit (429), a server error (5xx) or a network
  failure. Retried with backoff.
- ``exhausted``: a quota that will not recover within the run (for example
  a daily limit). Not retried.
- ``too_large``: the request is larger than the provider accepts. Not
  retried.
- ``malformed_output``: the provider rejected the model's own output, for
  example a tool call it could not parse. Handled like a malformed
  submission: one repair turn, never a retry with another model.
- ``fatal``: anything else (a bad key, an unknown model, an invalid
  request). The run stops.
"""


class ProviderError(Exception):
    """A model call failed. The message must already be redacted.

    Give either ``kind`` or ``retryable`` (True means ``transient``, False
    means ``fatal``).
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool | None = None,
        kind: ErrorKind | None = None,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.kind: ErrorKind = kind or ("transient" if retryable else "fatal")
        self.status = status
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.kind == "transient"


class ProviderUnavailableError(Exception):
    """The provider cannot be used at all: SDK not installed, no API key, unknown name."""


class Session(Protocol):
    """One conversation with the model.

    With ``force_tool``, a provider that supports it must make the model call
    that tool (and only that one). A provider that cannot force a tool call
    (`LLMProvider.can_force_tool` is False) sends the request normally; the
    loop has already told the model, in the message, which tool to call, and
    checks what the model did.
    """

    async def send(
        self,
        message: str | Sequence[ToolResult],
        *,
        force_tool: str | None = None,
    ) -> Turn:
        """Send a user message or tool results, and return the model's reply.

        ``force_tool`` names the tool the model must call, where the provider
        can enforce it (see the class docstring). If this raises, the
        session's history must be unchanged, so the loop can send the same
        message again.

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

    @property
    def can_force_tool(self) -> bool:
        """Whether `Session.send` can require one specific tool call."""
        ...

    @property
    def max_request_tokens(self) -> int | None:
        """The largest request the provider accepts, in tokens, or None for no limit.

        The loop compacts tool results to stay under it (see
        `stackdoctor.agent.compaction`).
        """
        ...

    def price(self) -> Price | None:
        """The model's price, or None when it is not known."""
        ...

    def start(self, system: str, tools: Sequence[ToolSpec]) -> Session:
        """Start a conversation with a system instruction and the tools on offer."""
        ...
