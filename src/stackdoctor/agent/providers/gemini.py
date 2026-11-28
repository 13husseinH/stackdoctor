"""Gemini, through Google's official google-genai SDK (the generate_content API).

Only this module imports the SDK, and only `create_provider("gemini")`
imports this module.

Choices worth knowing:

- **API key.** Read only from ``GEMINI_API_KEY`` and passed to the client
  explicitly, so the SDK's own ``GOOGLE_API_KEY`` lookup is never used. It is
  not stored on the provider, logged or put in any output. The client is
  pinned to the Gemini Developer API (``enterprise=False``), so an
  environment variable cannot switch it to another backend.
- **History.** The model's turns are appended to the history exactly as
  returned. Gemini 3 attaches thought signatures to function calls and rejects
  a request whose history lost them.
- **Retries.** The SDK's own retries are disabled (``attempts=1``); the agent
  loop retries 429 and 5xx itself, so the retry count stays bounded and
  visible.
- **Thinking.** A low thinking level by default. Thinking tokens are reported
  separately and billed as output.
- **Function calling.** Automatic function calling is disabled: the loop runs
  every tool call itself. A forced call uses mode ``ANY`` with one allowed name.
- **Network errors** (timeouts, connection failures) are retryable, like 429
  and 5xx responses.
"""

import contextlib
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from google import genai
from google.genai import errors, types

from stackdoctor.agent.providers import (
    DEFAULT_THINKING_LEVEL,
    GEMINI_API_KEY_VARIABLE,
    GEMINI_DEFAULT_MODEL,
    THINKING_LEVELS,
)
from stackdoctor.agent.providers.base import (
    Price,
    ProviderError,
    ProviderUnavailableError,
    ToolCall,
    ToolResult,
    ToolSpec,
    Turn,
    Usage,
)

# Seconds allowed for one model call. The loop's wall-clock limit bounds the run.
REQUEST_TIMEOUT_SECONDS = 60.0

# Standard (paid) tier, USD per million tokens, from
# https://ai.google.dev/gemini-api/docs/pricing (checked 2026-11-27).
# Thinking tokens are billed as output. The free tier costs nothing, but its
# limits are lower and Google may use free-tier content to improve its
# products. Each entry lists (first day it applies, price).
PRICES: dict[str, tuple[tuple[date, Price], ...]] = {
    "gemini-3.8-flash": (
        (date.min, Price(input_per_million=0.75, output_per_million=3.75)),
        (date(2027, 1, 1), Price(input_per_million=1.50, output_per_million=7.50)),
    ),
}

_RETRY_DELAY = re.compile(r"^(\d+(?:\.\d+)?)s$")


def price_for(model: str, today: date | None = None) -> Price | None:
    """The published price of ``model`` on ``today`` (UTC), or None if unknown."""
    day = today or datetime.now(UTC).date()
    current = None
    for since, price in PRICES.get(model, ()):
        if since <= day:
            current = price
    return current


class GeminiProvider:
    """`LLMProvider` for Gemini models."""

    name = "gemini"

    def __init__(
        self,
        *,
        model: str = GEMINI_DEFAULT_MODEL,
        thinking_level: str = DEFAULT_THINKING_LEVEL,
        client: Any = None,
        price: Price | None = None,
        request_timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        """Create the provider.

        Args:
            model: Gemini model ID.
            thinking_level: "low", "medium" or "high".
            client: A `genai.Client` (or a stand-in, in tests). By default one
                is created with the key from ``GEMINI_API_KEY``.
            price: Overrides the published price, for models not in `PRICES`.
            request_timeout: Seconds allowed for one model call.

        Raises:
            ProviderUnavailableError: if no client is given and the API key is
                not set.
            ValueError: if the thinking level is not supported.
        """
        if thinking_level not in THINKING_LEVELS:
            raise ValueError(f"thinking_level must be one of {', '.join(THINKING_LEVELS)}")
        self._model = model
        self._thinking_level = thinking_level
        self._price = price
        self._client = client if client is not None else _default_client(request_timeout)

    @property
    def model(self) -> str:
        return self._model

    @property
    def settings(self) -> Mapping[str, str]:
        return {"thinking_level": self._thinking_level}

    def price(self) -> Price | None:
        return self._price or price_for(self._model)

    def start(self, system: str, tools: Sequence[ToolSpec]) -> "GeminiSession":
        declarations = [
            types.FunctionDeclaration(
                name=tool.name,
                description=tool.description,
                # Gemini rejects an object schema without properties; a tool
                # without arguments has no schema at all.
                parameters_json_schema=dict(tool.parameters)
                if tool.parameters.get("properties")
                else None,
            )
            for tool in tools
        ]
        return GeminiSession(
            client=self._client,
            model=self._model,
            system=system,
            tools=types.Tool(function_declarations=declarations),
            thinking_level=types.ThinkingLevel(self._thinking_level.upper()),
        )


@dataclass
class GeminiSession:
    """One conversation. ``history`` is the SDK's own `Content` list."""

    client: Any
    model: str
    system: str
    tools: types.Tool
    thinking_level: types.ThinkingLevel
    history: tuple[types.Content, ...] = ()

    def config(self, force_tool: str | None) -> types.GenerateContentConfig:
        """The request configuration; with ``force_tool``, that tool must be called."""
        tool_config = None
        if force_tool is not None:
            tool_config = types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(
                    mode=types.FunctionCallingConfigMode.ANY,
                    allowed_function_names=[force_tool],
                )
            )
        return types.GenerateContentConfig(
            system_instruction=self.system,
            tools=[self.tools],
            tool_config=tool_config,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(thinking_level=self.thinking_level),
        )

    async def send(
        self, message: str | Sequence[ToolResult], *, force_tool: str | None = None
    ) -> Turn:
        contents = (*self.history, _user_content(message))
        try:
            response = await self.client.aio.models.generate_content(
                model=self.model, contents=list(contents), config=self.config(force_tool)
            )
        except errors.APIError as error:
            raise _provider_error(error) from None
        except Exception as error:
            if not _is_network_error(error):
                raise
            # Timeouts and connection failures: worth retrying.
            raise ProviderError(
                f"Gemini request failed: {type(error).__name__}", retryable=True
            ) from None

        candidate = response.candidates[0] if response.candidates else None
        content = candidate.content if candidate is not None else None
        # Only after success, so a failed call can be retried unchanged. The
        # model's content is kept as returned (thought signatures included).
        self.history = (*contents, content) if content is not None else contents
        return Turn(
            text=_text(content),
            tool_calls=_tool_calls(content),
            usage=_usage(response.usage_metadata),
            finish_reason=_finish_reason(candidate),
        )


def _default_client(request_timeout: float) -> genai.Client:
    api_key = os.environ.get(GEMINI_API_KEY_VARIABLE)
    if not api_key:
        raise ProviderUnavailableError(
            f"Set {GEMINI_API_KEY_VARIABLE} to use the Gemini provider. Create a key at "
            "https://aistudio.google.com/apikey"
        )
    return genai.Client(
        api_key=api_key,
        enterprise=False,
        http_options=types.HttpOptions(
            timeout=int(request_timeout * 1000),  # milliseconds
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def _user_content(message: str | Sequence[ToolResult]) -> types.Content:
    if isinstance(message, str):
        return types.Content(role="user", parts=[types.Part(text=message)])
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=result.call.id, name=result.call.name, response=dict(result.content)
                )
            )
            for result in message
        ],
    )


def _text(content: types.Content | None) -> str:
    parts = content.parts if content is not None and content.parts else []
    return "".join(part.text for part in parts if part.text and not part.thought)


def _tool_calls(content: types.Content | None) -> tuple[ToolCall, ...]:
    parts = content.parts if content is not None and content.parts else []
    return tuple(
        ToolCall(
            name=part.function_call.name or "",
            arguments=dict(part.function_call.args or {}),
            id=part.function_call.id,
        )
        for part in parts
        if part.function_call is not None
    )


def _usage(metadata: types.GenerateContentResponseUsageMetadata | None) -> Usage:
    if metadata is None:
        return Usage()
    return Usage(
        input_tokens=(metadata.prompt_token_count or 0)
        + (metadata.tool_use_prompt_token_count or 0),
        output_tokens=metadata.candidates_token_count or 0,
        thinking_tokens=metadata.thoughts_token_count or 0,
    )


def _finish_reason(candidate: types.Candidate | None) -> str | None:
    if candidate is None or candidate.finish_reason is None:
        return None
    return str(candidate.finish_reason.value)


# The SDK's HTTP stack has changed between releases (httpx, httpx2, aiohttp), so
# its network errors are recognized by class name rather than imported.
_NETWORK_ERROR_BASES = {"TransportError", "ClientError", "ServerTimeoutError"}
_NETWORK_ERROR_MODULES = ("httpx", "httpx2", "aiohttp")


def _is_network_error(error: Exception) -> bool:
    if isinstance(error, TimeoutError | ConnectionError):
        return True
    return any(
        cls.__name__ in _NETWORK_ERROR_BASES
        and cls.__module__.split(".")[0] in _NETWORK_ERROR_MODULES
        for cls in type(error).__mro__
    )


def _provider_error(error: errors.APIError) -> ProviderError:
    code = error.code
    retryable = code == 429 or code >= 500
    status = f" {error.status}" if error.status else ""
    message = f"Gemini API error {code}{status}: {error.message or 'no message'}"
    return ProviderError(message, retryable=retryable, status=code, retry_after=_retry_after(error))


def _retry_after(error: errors.APIError) -> float | None:
    """Seconds to wait, from a Retry-After header or a RetryInfo error detail."""
    headers = getattr(error.response, "headers", None)
    if headers is not None and headers.get("retry-after"):
        with contextlib.suppress(ValueError):
            return float(headers["retry-after"])
    details = (
        error.details.get("error", {}).get("details", []) if isinstance(error.details, dict) else []
    )
    for detail in details if isinstance(details, list) else []:
        if isinstance(detail, dict) and str(detail.get("@type", "")).endswith("RetryInfo"):
            match = _RETRY_DELAY.match(str(detail.get("retryDelay", "")))
            if match:
                return float(match[1])
    return None
