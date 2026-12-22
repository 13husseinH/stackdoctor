"""OpenAI-compatible chat APIs, through the official openai SDK (Chat Completions).

One adapter covers every server that speaks the OpenAI Chat Completions API
with function calling: the ``groq`` and ``ollama`` presets, and any other
endpoint through ``--provider openai-compatible --base-url ...`` (OpenAI
itself, OpenRouter, vLLM, ...).

Only this module imports the SDK, and only `create_provider` imports this
module, for those providers.

Choices worth knowing:

- **API key.** Read only from the preset's variable
  (``STACKDOCTOR_GROQ_API_KEY``; never ``GROQ_API_KEY``) or the one named
  with ``--api-key-env``, and passed to the client explicitly.
  Ollama needs none; a placeholder is sent, which Ollama ignores.
- **Base URL.** Always passed explicitly, so ``OPENAI_BASE_URL`` cannot
  redirect the data. It must use https, except for a server on this machine
  (loopback), and must not contain credentials or a query string. Reports
  show only its scheme, host and port.
- **No OpenAI account headers.** The SDK reads ``OPENAI_ORG_ID`` and
  ``OPENAI_PROJECT_ID`` from the environment and sends them as headers to
  any base URL. They are removed: a third-party server never needs them.
- **Retries.** The SDK's own retries are disabled (``max_retries=0``); the
  agent loop retries itself, so the count stays bounded and visible.
- **Reasoning.** Groq's reasoning models take ``--thinking-level`` as
  ``reasoning_effort``. Reasoning tokens are reported inside
  ``completion_tokens`` and are split out as thinking tokens. On Groq, the
  model's reasoning (the response's ``reasoning`` field) is sent back after
  each tool call, until the model answers without one. gpt-oss needs it:
  OpenAI's harmony guide says the chain of thought must be passed back after
  a tool call, and without it gpt-oss-120b at low effort often names its
  next tool call after a format token (``json``, ``commentary``), which Groq
  rejects. The reasoning comes from the same provider and saw only redacted
  data. Other servers get no reasoning back: the field is not standard.
- **Tool calls.** Arguments arrive as a JSON string. A string that is not a
  JSON object becomes a `ToolCall` with ``error`` set, as for every
  provider. A tool call the server itself rejects (Groq: a 400 with
  ``failed_generation``) is reported as ``malformed_output``.
- **Forced calls.** ``tool_choice`` names the tool, except on Ollama, which
  does not support ``tool_choice``.
- **Optional arguments may be null.** Groq checks every tool call against
  the tool's schema on its side, and models often send ``null`` for an
  optional argument they leave empty (gpt-oss: ``"root_cause": null`` with
  no problem found), which Groq rejected in M6. Every optional property is
  sent as nullable (``["string", "null"]``); StackDoctor reads ``null`` as
  absent. Gemini and Anthropic get the schema unchanged.
- **Output cap.** None by default, so the server estimates each reply's size
  itself. ``--max-output-tokens`` sends one, as ``max_completion_tokens``
  (``max_tokens`` on Ollama, which supports only that).
- **Request too large.** Groq rejects a request whose expected output is
  above the model's output tokens per minute with a 429 "Request too
  large". Waiting does not help, so it is ``too_large``, not a rate limit:
  it is not retried, and the next model in the chain is tried. Groq's
  messages name the account's organization (``org_...``); that ID is
  removed from every error message.
"""

import contextlib
import ipaddress
import json
import re
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import openai
from openai import AsyncOpenAI

from stackdoctor.agent.providers import THINKING_LEVELS, ProviderSpec, find_key, key_names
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

# Seconds allowed for one model call. The loop's wall-clock limit bounds the run.
REQUEST_TIMEOUT_SECONDS = 120.0
# Seconds allowed for checking that a local server (Ollama) is running.
PROBE_TIMEOUT_SECONDS = 3.0
# Ollama ignores the key, but the client requires one.
PLACEHOLDER_KEY = "unused"
# OpenAI account headers, removed from every request: a third-party server
# never needs them.
ACCOUNT_HEADERS: dict[str, openai.Omit] = {
    "OpenAI-Organization": openai.omit,
    "OpenAI-Project": openai.omit,
}
# Longest provider error message kept, in characters.
MAX_ERROR_MESSAGE = 300

_LOOPBACK_NAMES = {"localhost"}
# An account's organization ID in an error message, such as Groq's
# "in organization `org_...`".
_ORGANIZATION = re.compile(r"\s*\bin organization `?org_\w+`?|\s*\borg_\w+")


class BaseUrlError(ValueError):
    """The base URL is not allowed (see `check_base_url`)."""


def check_base_url(url: str) -> str:
    """Check a base URL and return the form shown in reports: scheme://host[:port].

    Raises:
        BaseUrlError: if the URL is not http(s), has no host, contains
            credentials, a query or a fragment, or uses plain http for a
            host that is not this machine.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise BaseUrlError("The base URL must be an http:// or https:// URL with a host.")
    if parts.username is not None or parts.password is not None:
        raise BaseUrlError(
            "The base URL must not contain credentials. Put the key in an environment "
            "variable and name it with --api-key-env."
        )
    if parts.query or parts.fragment:
        raise BaseUrlError(
            "The base URL must not contain a query or a fragment. Put a key in an "
            "environment variable and name it with --api-key-env."
        )
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise BaseUrlError(
            "Plain http is only allowed for a server on this machine (localhost). "
            "Use https for any other host."
        )
    port = f":{parts.port}" if parts.port is not None else ""
    return f"{parts.scheme}://{parts.hostname}{port}"


def _is_loopback(host: str) -> bool:
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def create_openai_compatible(
    spec: ProviderSpec,
    *,
    model: str,
    thinking_level: str,
    price: Price | None,
    base_url: str | None,
    api_key_variable: str | None,
    max_request_tokens: int | None = None,
    max_output_tokens: int | None = None,
    client: Any = None,
) -> "OpenAICompatibleProvider":
    """Create the provider for a preset (``groq``, ``ollama``) or ``openai-compatible``.

    Raises:
        ProviderUnavailableError: if the base URL is missing or not allowed,
            the key is not set, or a local server is not running or lacks
            the model.
    """
    url = base_url or spec.base_url
    if url is None:
        raise ProviderUnavailableError(f"The {spec.title} provider needs --base-url.")
    url = url.rstrip("/")
    try:
        shown = check_base_url(url)
    except BaseUrlError as error:
        raise ProviderUnavailableError(str(error)) from None

    variables = (api_key_variable,) if api_key_variable else spec.key_variables
    api_key = PLACEHOLDER_KEY
    if variables:
        api_key = find_key(variables) or ""
        if not api_key:
            raise ProviderUnavailableError(
                f"Set {key_names(variables)} to use the {spec.title} provider."
                + (" Create a key at https://console.groq.com/keys" if spec.name == "groq" else "")
            )
    if spec.local and client is None:
        _check_local_server(spec, url, model)
    return OpenAICompatibleProvider(
        spec=spec,
        model=model,
        base_url=url,
        shown_url=shown,
        thinking_level=thinking_level,
        price=price,
        client=client if client is not None else _client(api_key, url),
        max_request_tokens=max_request_tokens or spec.max_request_tokens,
        max_output_tokens=max_output_tokens,
    )


def _client(api_key: str, base_url: str) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        # Empty here, and the headers removed from every request (see
        # ACCOUNT_HEADERS): otherwise read from OPENAI_ORG_ID and
        # OPENAI_PROJECT_ID and sent to whatever server this is.
        organization="",
        project="",
        max_retries=0,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )


def _check_local_server(spec: ProviderSpec, base_url: str, model: str) -> None:
    """Fail early, with a clear message, if the local server is down or lacks the model."""
    try:
        # The URL was checked by check_base_url. urllib's errors are OSErrors.
        with urllib.request.urlopen(
            f"{base_url}/models", timeout=PROBE_TIMEOUT_SECONDS
        ) as response:
            listed = json.load(response)
    except (OSError, ValueError):
        raise ProviderUnavailableError(
            f"The {spec.title} server is not reachable at {check_base_url(base_url)}. "
            "Start it (for Ollama: 'ollama serve') or give its address with --base-url."
        ) from None
    data = listed.get("data") if isinstance(listed, dict) else None
    names = [str(item.get("id")) for item in data or () if isinstance(item, dict)]
    if names and _tagged(model) not in {_tagged(name) for name in names}:
        raise ProviderUnavailableError(
            f"The {spec.title} server has no model {model!r}. "
            f"Available: {', '.join(names[:20])}. For Ollama: 'ollama pull {model}'."
        )


def _tagged(model: str) -> str:
    """The model with its tag: Ollama lists ``llama3.2`` as ``llama3.2:latest``."""
    return model if ":" in model.rpartition("/")[2] else f"{model}:latest"


class OpenAICompatibleProvider:
    """`LLMProvider` for any OpenAI-compatible Chat Completions API."""

    def __init__(
        self,
        *,
        spec: ProviderSpec,
        model: str,
        base_url: str,
        shown_url: str,
        thinking_level: str,
        price: Price | None,
        client: Any,
        max_request_tokens: int | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        if thinking_level not in THINKING_LEVELS:
            raise ValueError(f"thinking_level must be one of {', '.join(THINKING_LEVELS)}")
        if max_output_tokens is not None and max_output_tokens < 1:
            raise ValueError("max_output_tokens must be at least 1")
        self._spec = spec
        self._model = model
        self._base_url = base_url
        self._shown_url = shown_url
        self._thinking_level = thinking_level
        self._price = price
        self._client = client
        self._max_request_tokens = max_request_tokens
        self._max_output_tokens = max_output_tokens

    @property
    def name(self) -> str:
        return self._spec.name

    @property
    def model(self) -> str:
        return self._model

    @property
    def can_force_tool(self) -> bool:
        return self._spec.can_force_tool

    @property
    def max_request_tokens(self) -> int | None:
        return self._max_request_tokens

    @property
    def settings(self) -> Mapping[str, str]:
        settings: dict[str, str] = {}
        if self._spec.sends_reasoning_effort:
            settings["reasoning_effort"] = self._thinking_level
        if self._spec.base_url is None or self._base_url != self._spec.base_url:
            settings["base_url"] = self._shown_url
        if self._max_output_tokens is not None:
            settings["max_output_tokens"] = str(self._max_output_tokens)
        return settings

    def price(self) -> Price | None:
        if self._price is not None:
            return self._price
        if self._spec.local:
            return Price(0.0, 0.0)
        return price_for(self._spec.name, self._model)

    def start(self, system: str, tools: Sequence[ToolSpec]) -> "OpenAICompatibleSession":
        return OpenAICompatibleSession(
            client=self._client,
            model=self._model,
            title=self._spec.title,
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": nullable_optional(dict(tool.parameters)),
                    },
                }
                for tool in tools
            ],
            reasoning_effort=self._thinking_level if self._spec.sends_reasoning_effort else None,
            can_force_tool=self._spec.can_force_tool,
            returns_reasoning=self._spec.returns_reasoning,
            output_cap=(
                {self._spec.output_cap_field: self._max_output_tokens}
                if self._max_output_tokens is not None
                else {}
            ),
            history=({"role": "system", "content": system},),
        )


@dataclass
class OpenAICompatibleSession:
    """One conversation. ``history`` holds Chat Completions messages."""

    client: Any
    model: str
    title: str
    tools: list[dict[str, Any]]
    reasoning_effort: str | None
    can_force_tool: bool
    returns_reasoning: bool = False
    # The output cap's request field and value; empty for none.
    output_cap: dict[str, int] = field(default_factory=dict)
    history: tuple[dict[str, Any], ...] = field(default=())

    def request(self, messages: Sequence[dict[str, Any]], force_tool: str | None) -> dict[str, Any]:
        """The arguments of one ``chat.completions.create`` call."""
        request: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "tools": self.tools,
            "extra_headers": ACCOUNT_HEADERS,
        }
        if force_tool is not None and self.can_force_tool:
            request["tool_choice"] = {"type": "function", "function": {"name": force_tool}}
        if self.reasoning_effort is not None:
            request["reasoning_effort"] = self.reasoning_effort
        request.update(self.output_cap)
        return request

    async def send(
        self, message: str | Sequence[ToolResult], *, force_tool: str | None = None
    ) -> Turn:
        messages = (*self.history, *_user_messages(message))
        try:
            response = await self.client.chat.completions.create(
                **self.request(messages, force_tool)
            )
        except openai.APIStatusError as error:
            raise _provider_error(self.title, error) from None
        except openai.APIConnectionError as error:
            # Timeouts and connection failures: worth retrying.
            raise ProviderError(
                f"{self.title} request failed: {type(error).__name__}", retryable=True
            ) from None

        choice = response.choices[0] if response.choices else None
        reply = choice.message if choice is not None else None
        calls = _tool_calls(reply)
        # Only after success, so a failed call can be sent again unchanged.
        if reply is None:
            self.history = messages
        elif calls:
            self.history = (*messages, _assistant_message(reply, self.returns_reasoning))
        else:
            # An answer without a tool call ends the model's chain of
            # thought: earlier reasoning is not sent again.
            self.history = (*map(_without_reasoning, messages), _assistant_message(reply, False))
        return Turn(
            text=(reply.content or "") if reply is not None else "",
            tool_calls=calls,
            usage=_usage(response.usage),
            finish_reason=choice.finish_reason if choice is not None else None,
        )


def nullable_optional(schema: Any) -> Any:
    """A copy of a JSON schema whose optional object properties also accept null.

    Only properties with a single ``type`` that are not in ``required`` change,
    at every depth (inside ``properties`` and ``items``).
    """
    if isinstance(schema, list):
        return [nullable_optional(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = {key: nullable_optional(value) for key, value in schema.items()}
    properties = result.get("properties")
    if isinstance(properties, dict):
        required = set(schema.get("required") or ())
        result["properties"] = {
            name: _with_null(value) if name not in required else value
            for name, value in properties.items()
        }
    return result


def _with_null(schema: Any) -> Any:
    if isinstance(schema, dict) and isinstance(schema.get("type"), str):
        return {**schema, "type": [schema["type"], "null"]}
    return schema


def _user_messages(message: str | Sequence[ToolResult]) -> list[dict[str, Any]]:
    if isinstance(message, str):
        return [{"role": "user", "content": message}]
    return [
        {
            "role": "tool",
            "tool_call_id": result.call.id or "",
            "content": json.dumps(result.content, ensure_ascii=False),
        }
        for result in message
    ]


def _assistant_message(reply: Any, with_reasoning: bool) -> dict[str, Any]:
    """The model's turn for the history: its text, tool calls, and reasoning if kept."""
    message: dict[str, Any] = {"role": "assistant", "content": reply.content or ""}
    extra = getattr(reply, "model_extra", None) or {}
    reasoning = extra.get("reasoning") if with_reasoning else None
    if isinstance(reasoning, str) and reasoning:
        message["reasoning"] = reasoning
    calls = [
        {
            "id": call.id,
            "type": "function",
            "function": {"name": call.function.name, "arguments": call.function.arguments},
        }
        for call in reply.tool_calls or ()
        if getattr(call, "type", None) == "function"
    ]
    if calls:
        message["tool_calls"] = calls
    return message


def _without_reasoning(message: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in message.items() if key != "reasoning"}


def _tool_calls(reply: Any) -> tuple[ToolCall, ...]:
    if reply is None:
        return ()
    calls = []
    for call in reply.tool_calls or ():
        if getattr(call, "type", None) != "function":
            # A custom (free-text) tool call: StackDoctor offers none.
            name = str(getattr(getattr(call, "custom", None), "name", "") or "")
            calls.append(ToolCall(name, {}, id=call.id, error="the call is not a function call"))
            continue
        arguments, error = _arguments(call.function.arguments)
        calls.append(ToolCall(call.function.name, arguments, id=call.id, error=error))
    return tuple(calls)


def _arguments(raw: str | None) -> tuple[dict[str, Any], str | None]:
    if not raw:
        return {}, None
    try:
        value = json.loads(raw)
    except ValueError:
        return {}, "the arguments are not valid JSON"
    if not isinstance(value, dict):
        return {}, "the arguments are not a JSON object"
    return value, None


def _usage(usage: Any) -> Usage:
    if usage is None:
        return Usage()
    details = usage.completion_tokens_details
    reasoning = (details.reasoning_tokens or 0) if details is not None else 0
    completion = usage.completion_tokens or 0
    # completion_tokens already includes the reasoning tokens.
    return Usage(
        input_tokens=usage.prompt_tokens or 0,
        output_tokens=max(completion - reasoning, 0),
        thinking_tokens=reasoning,
    )


def _provider_error(title: str, error: openai.APIStatusError) -> ProviderError:
    status = error.status_code
    body = error.body if isinstance(error.body, dict) else {}
    detail = body.get("error", body)
    detail = detail if isinstance(detail, dict) else {}
    text = _without_organization(str(detail.get("message") or error.message or "no message"))
    kind: ErrorKind
    if status == 400 and ("failed_generation" in detail or detail.get("code") == "tool_use_failed"):
        # The model produced a tool call the server could not parse. The
        # failed generation itself is not repeated in the message.
        kind = "malformed_output"
    elif status == 413 or (status == 429 and "request too large" in text.lower()):
        # Groq sends a request whose expected output is above the model's
        # output tokens per minute as a 429: waiting would not help.
        kind = "too_large"
    elif status == 429 and "per day" in text.lower():
        kind = "exhausted"
    elif status in (408, 409, 429, 498) or status >= 500:
        kind = "transient"
    else:
        kind = "fatal"
    message = f"{title} API error {status}: {text[:MAX_ERROR_MESSAGE]}"
    return ProviderError(message, kind=kind, status=status, retry_after=_retry_after(error))


def _without_organization(text: str) -> str:
    """The message without the account's organization ID (Groq names it)."""
    return _ORGANIZATION.sub("", text)


def _retry_after(error: openai.APIStatusError) -> float | None:
    value = error.response.headers.get("retry-after")
    if value:
        with contextlib.suppress(ValueError):
            return float(value)
    return None
