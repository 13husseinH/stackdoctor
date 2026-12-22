"""Claude, through Anthropic's official anthropic SDK (the Messages API).

Only this module imports the SDK, and only `create_provider("anthropic")`
imports this module. (It is not called ``anthropic.py`` so that it never
shadows the SDK.)

Choices worth knowing:

- **API key and endpoint.** The key is read only from ``ANTHROPIC_API_KEY``
  and passed to the client together with an explicit base URL, so neither
  ``ANTHROPIC_BASE_URL`` nor another credential the SDK could find on its
  own (an auth token, a stored profile) changes where the data goes or
  which account pays.
- **History.** The model's content blocks are sent back exactly as returned,
  thinking blocks included: the API requires that.
- **Retries.** The SDK's own retries are disabled (``max_retries=0``); the
  agent loop retries 429, 529 (overloaded) and 5xx itself.
- **Thinking.** Adaptive thinking, with ``--thinking-level`` as the effort.
  ``output_tokens`` includes the thinking tokens; the response's breakdown
  splits them out.
- **No forced tool calls.** Claude Opus and Sonnet 5.5 and later reject a
  forced ``tool_choice``, so for every Claude model the loop's
  instruction to call ``submit_diagnosis`` is the only steer, and the loop
  checks what the model did.
- **Refusals.** A ``refusal`` stop ends the run with that reason. It is not
  retried with another model.
- **No server-side fallbacks.** The API can switch to another model on a
  refusal; StackDoctor does not enable that, because the run report must
  name the model that produced the answer.
"""

import contextlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import anthropic
from anthropic import AsyncAnthropic

from stackdoctor.agent.providers import ANTHROPIC, THINKING_LEVELS, find_key, key_names
from stackdoctor.agent.providers.base import (
    ErrorKind,
    Price,
    ProviderError,
    ProviderUnavailableError,
    ToolCall,
    ToolResult,
    ToolSpec,
    Turn,
    Usage,
)
from stackdoctor.agent.providers.prices import price_for

BASE_URL = "https://api.anthropic.com"
# Seconds allowed for one model call. The loop's wall-clock limit bounds the run.
REQUEST_TIMEOUT_SECONDS = 120.0
# Room for thinking plus a full submission. Non-streaming requests stay well
# within the SDK's timeout at this size.
MAX_OUTPUT_TOKENS = 16_000
# Longest provider error message kept, in characters.
MAX_ERROR_MESSAGE = 300

# Out of credit or over a spend limit: waiting will not help within the run.
_EXHAUSTED_ERRORS: tuple[type[anthropic.APIStatusError], ...] = (
    anthropic.EnforcedSpendLimitReachedError,
    anthropic.ContractSpendLimitReachedError,
    anthropic.PaymentRequiredError,
)


class ClaudeProvider:
    """`LLMProvider` for Claude models."""

    name = ANTHROPIC.name
    can_force_tool = False
    max_request_tokens = None

    def __init__(
        self,
        *,
        model: str,
        thinking_level: str,
        price: Price | None = None,
        client: Any = None,
        request_timeout: float = REQUEST_TIMEOUT_SECONDS,
        max_output_tokens: int | None = None,
    ) -> None:
        """Create the provider.

        Raises:
            ProviderUnavailableError: if no client is given and the API key
                is not set.
            ValueError: if the thinking level is not supported.
        """
        if thinking_level not in THINKING_LEVELS:
            raise ValueError(f"thinking_level must be one of {', '.join(THINKING_LEVELS)}")
        if max_output_tokens is not None and max_output_tokens < 1:
            raise ValueError("max_output_tokens must be at least 1")
        self._model = model
        self._thinking_level = thinking_level
        self._price = price
        self._max_output_tokens = max_output_tokens
        self._client = client if client is not None else _default_client(request_timeout)

    @property
    def model(self) -> str:
        return self._model

    @property
    def settings(self) -> Mapping[str, str]:
        settings = {"effort": self._thinking_level}
        if self._max_output_tokens is not None:
            settings["max_output_tokens"] = str(self._max_output_tokens)
        return settings

    def price(self) -> Price | None:
        return self._price or price_for(self.name, self._model)

    def start(self, system: str, tools: Sequence[ToolSpec]) -> "ClaudeSession":
        return ClaudeSession(
            client=self._client,
            model=self._model,
            system=system,
            tools=[
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": dict(tool.parameters),
                }
                for tool in tools
            ],
            effort=self._thinking_level,
            # The Messages API requires max_tokens: a lower cap replaces the
            # default, never a higher one. Thinking counts toward it.
            max_tokens=min(self._max_output_tokens or MAX_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS),
        )


@dataclass
class ClaudeSession:
    """One conversation. ``history`` holds Messages API messages."""

    client: Any
    model: str
    system: str
    tools: list[dict[str, Any]]
    effort: str
    max_tokens: int = MAX_OUTPUT_TOKENS
    history: tuple[dict[str, Any], ...] = field(default=())

    def request(self, messages: Sequence[dict[str, Any]]) -> dict[str, Any]:
        """The arguments of one ``messages.create`` call (``tool_choice`` stays auto)."""
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": self.system,
            "messages": list(messages),
            "tools": self.tools,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.effort},
        }

    async def send(
        self, message: str | Sequence[ToolResult], *, force_tool: str | None = None
    ) -> Turn:
        # force_tool cannot be enforced (see the module docstring); the
        # loop's message already names the tool.
        messages = (*self.history, _user_message(message))
        try:
            response = await self.client.messages.create(**self.request(messages))
        except anthropic.APIStatusError as error:
            raise _provider_error(error) from None
        except anthropic.APIConnectionError as error:
            # Timeouts and connection failures: worth retrying.
            raise ProviderError(
                f"Claude request failed: {type(error).__name__}", retryable=True
            ) from None

        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            raise ProviderError(
                "Claude declined the request (stop reason: refusal"
                + (f", category: {category}" if category else "")
                + ").",
                kind="fatal",
            )
        # Only after success, so a failed call can be sent again unchanged.
        # The content blocks are kept as returned (thinking blocks included).
        self.history = (*messages, {"role": "assistant", "content": response.content})
        return Turn(
            text="".join(block.text for block in response.content if block.type == "text"),
            tool_calls=tuple(
                _tool_call(block) for block in response.content if block.type == "tool_use"
            ),
            usage=_usage(response.usage),
            finish_reason=response.stop_reason,
        )


def _default_client(request_timeout: float) -> AsyncAnthropic:
    api_key = find_key(ANTHROPIC.key_variables)
    if not api_key:
        raise ProviderUnavailableError(
            f"Set {key_names(ANTHROPIC.key_variables)} to use the Anthropic provider. "
            "Create a key at https://platform.claude.com/settings/keys"
        )
    return AsyncAnthropic(
        api_key=api_key,
        base_url=BASE_URL,
        max_retries=0,
        timeout=request_timeout,
    )


def _user_message(message: str | Sequence[ToolResult]) -> dict[str, Any]:
    if isinstance(message, str):
        return {"role": "user", "content": message}
    return {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": result.call.id or "",
                "content": json.dumps(result.content, ensure_ascii=False),
            }
            for result in message
        ],
    }


def _tool_call(block: Any) -> ToolCall:
    arguments = block.input
    if not isinstance(arguments, dict):
        return ToolCall(block.name, {}, id=block.id, error="the arguments are not a JSON object")
    return ToolCall(block.name, arguments, id=block.id)


def _usage(usage: Any) -> Usage:
    if usage is None:
        return Usage()
    details = getattr(usage, "output_tokens_details", None)
    thinking = (details.thinking_tokens or 0) if details is not None else 0
    output = usage.output_tokens or 0
    # Cache reads and writes are input too (StackDoctor sets no cache breakpoints).
    prompt = (
        (usage.input_tokens or 0)
        + (usage.cache_read_input_tokens or 0)
        + (usage.cache_creation_input_tokens or 0)
    )
    # output_tokens includes the thinking tokens.
    return Usage(
        input_tokens=prompt,
        output_tokens=max(output - thinking, 0),
        thinking_tokens=min(thinking, output),
    )


def _provider_error(error: anthropic.APIStatusError) -> ProviderError:
    status = error.status_code
    body = error.body if isinstance(error.body, dict) else {}
    detail = body.get("error", body)
    detail = detail if isinstance(detail, dict) else {}
    text = str(detail.get("message") or error.message or "no message")
    kind: ErrorKind
    if isinstance(error, _EXHAUSTED_ERRORS):
        kind = "exhausted"
    elif status == 413:
        kind = "too_large"
    elif status in (408, 409, 429) or status >= 500:
        # 529 is "overloaded".
        kind = "transient"
    else:
        kind = "fatal"
    message = f"Anthropic API error {status}: {text[:MAX_ERROR_MESSAGE]}"
    return ProviderError(message, kind=kind, status=status, retry_after=_retry_after(error))


def _retry_after(error: anthropic.APIStatusError) -> float | None:
    value = error.response.headers.get("retry-after")
    if value:
        with contextlib.suppress(ValueError):
            return float(value)
    return None
