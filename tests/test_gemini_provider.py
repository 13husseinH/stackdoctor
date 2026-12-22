"""The Gemini provider, with a fake client and real google-genai types (no network)."""

import asyncio
import re
import sys
from collections.abc import Sequence
from datetime import date
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from google import genai
from google.genai import errors, types

from stackdoctor.agent import providers
from stackdoctor.agent.diagnosis import SUBMIT_PARAMETERS, SUBMIT_TOOL
from stackdoctor.agent.loop import VALIDATE_TOOL
from stackdoctor.agent.providers.base import (
    Price,
    ProviderError,
    ProviderUnavailableError,
    ToolCall,
    ToolResult,
    ToolSpec,
)
from stackdoctor.agent.providers.gemini import GeminiProvider, GeminiSession
from stackdoctor.agent.providers.prices import price_for

SENTINEL = re.compile(r"SD_FAKE_SENTINEL_[A-Z0-9_]+")
FAKE_KEY = "SD_FAKE_SENTINEL_GEMINI_API_KEY_1001"
SIGNATURE = b"opaque-thought-signature"
TOOLS = [
    ToolSpec(VALIDATE_TOOL, "Check the project."),
    ToolSpec(SUBMIT_TOOL, "Submit.", SUBMIT_PARAMETERS),
]


class FakeModels:
    def __init__(self, replies: Sequence[types.GenerateContentResponse | Exception]) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def generate_content(
        self, *, model: str, contents: list[types.Content], config: types.GenerateContentConfig
    ) -> types.GenerateContentResponse:
        self.calls.append({"model": model, "contents": list(contents), "config": config})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeClient:
    def __init__(self, *replies: types.GenerateContentResponse | Exception) -> None:
        self.models = FakeModels(replies)
        self.aio = SimpleNamespace(models=self.models)


def reply(
    *parts: dict[str, Any], usage: dict[str, int] | None = None
) -> types.GenerateContentResponse:
    return types.GenerateContentResponse.model_validate(
        {
            "candidates": [
                {"content": {"role": "model", "parts": list(parts)}, "finish_reason": "STOP"}
            ],
            "usage_metadata": usage
            or {
                "prompt_token_count": 100,
                "tool_use_prompt_token_count": 5,
                "candidates_token_count": 20,
                "thoughts_token_count": 30,
                "total_token_count": 155,
            },
        }
    )


def function_call(name: str, args: dict[str, Any], id: str = "fc-1") -> dict[str, Any]:
    return {
        "function_call": {"name": name, "args": args, "id": id},
        "thought_signature": SIGNATURE,
    }


def session(client: FakeClient, thinking_level: str = "low") -> GeminiSession:
    provider = GeminiProvider(
        model="gemini-3.8-flash", thinking_level=thinking_level, client=client
    )
    return provider.start("system text", TOOLS)


def send(chat: GeminiSession, message: str | list[ToolResult], force: str | None = None) -> Any:
    return asyncio.run(chat.send(message, force_tool=force))


def api_error(code: int, response: Any = None, details: list[Any] | None = None) -> errors.APIError:
    body = {"error": {"code": code, "message": "quota", "status": "X", "details": details or []}}
    cls = errors.ServerError if code >= 500 else errors.ClientError
    return cls(code, body, response)


# --- Requests -------------------------------------------------------------------


def test_request_configuration() -> None:
    client = FakeClient(reply({"text": "hello"}))
    chat = session(client, thinking_level="medium")

    send(chat, "Diagnose it.")

    (sent,) = client.models.calls
    assert sent["model"] == "gemini-3.8-flash"
    config: types.GenerateContentConfig = sent["config"]
    assert config.system_instruction == "system text"
    assert config.automatic_function_calling is not None
    assert config.automatic_function_calling.disable is True
    assert config.thinking_config is not None
    assert config.thinking_config.thinking_level == types.ThinkingLevel.MEDIUM
    assert config.tool_config is None  # AUTO: the model chooses
    assert config.max_output_tokens is None  # no cap unless asked for
    assert config.tools is not None
    (tool,) = config.tools
    assert isinstance(tool, types.Tool)
    validate, submit = tool.function_declarations or []
    assert (validate.name, validate.description) == (VALIDATE_TOOL, "Check the project.")
    assert validate.parameters_json_schema is None  # no arguments, no schema
    assert submit.parameters_json_schema == SUBMIT_PARAMETERS
    (content,) = sent["contents"]
    assert content.role == "user"
    assert content.parts[0].text == "Diagnose it."


def test_forced_tool_uses_mode_any_with_one_name() -> None:
    client = FakeClient(reply({"text": "x"}))

    send(session(client), "Submit now.", force=SUBMIT_TOOL)

    config = client.models.calls[0]["config"]
    calling = config.tool_config.function_calling_config
    assert calling.mode == types.FunctionCallingConfigMode.ANY
    assert calling.allowed_function_names == [SUBMIT_TOOL]


def test_function_calls_usage_and_history() -> None:
    model_turn = reply(
        {"text": "thinking out loud", "thought": True},
        {"text": "Let me check."},
        function_call(VALIDATE_TOOL, {}),
    )
    client = FakeClient(model_turn, reply({"text": "done"}))
    chat = session(client)

    turn = send(chat, "Diagnose it.")

    assert turn.text == "Let me check."  # thoughts are not answer text
    assert turn.tool_calls == (ToolCall(name=VALIDATE_TOOL, arguments={}, id="fc-1"),)
    assert (turn.usage.input_tokens, turn.usage.output_tokens, turn.usage.thinking_tokens) == (
        105,
        20,
        30,
    )
    assert turn.finish_reason == "STOP"

    result = ToolResult(turn.tool_calls[0], {"untrusted_tool_output": {"project": "demo"}})
    send(chat, [result])

    _, model, tool_results = client.models.calls[1]["contents"]
    # The model's turn is sent back exactly as returned, thought signature included.
    assert model_turn.candidates is not None
    original = model_turn.candidates[0].content
    assert original is not None
    assert original.parts is not None
    assert model is original
    assert original.parts[2].thought_signature == SIGNATURE
    assert tool_results.role == "user"
    response = tool_results.parts[0].function_response
    assert (response.id, response.name) == ("fc-1", VALIDATE_TOOL)
    assert response.response == {"untrusted_tool_output": {"project": "demo"}}


def test_missing_usage_and_empty_candidates() -> None:
    empty = types.GenerateContentResponse.model_validate({"candidates": []})
    client = FakeClient(empty)
    chat = session(client)

    turn = send(chat, "Diagnose it.")

    assert (turn.text, turn.tool_calls, turn.usage.total, turn.finish_reason) == ("", (), 0, None)
    assert len(chat.history) == 1  # only the user message


# --- Errors ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "retryable"), [(429, True), (500, True), (503, True), (400, False), (402, False)]
)
def test_api_errors(code: int, retryable: bool) -> None:
    chat = session(FakeClient(api_error(code)))

    with pytest.raises(ProviderError) as raised:
        send(chat, "Diagnose it.")

    assert raised.value.retryable is retryable
    assert raised.value.status == code
    assert str(raised.value) == f"Gemini API error {code} X: quota"
    assert chat.history == ()  # unchanged, so the same message can be retried


def test_retry_delay_from_header_or_error_details() -> None:
    header = api_error(429, response=SimpleNamespace(headers={"retry-after": "3"}))
    detail = api_error(
        429,
        details=[{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "12.5s"}],
    )
    neither = api_error(429, response=SimpleNamespace(headers={"retry-after": "soon"}))
    unparsable = api_error(
        429,
        details=[
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo"},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "later"},
        ],
    )

    delays = []
    for error in (header, detail, neither, unparsable):
        with pytest.raises(ProviderError) as raised:
            send(session(FakeClient(error)), "x")
        delays.append(raised.value.retry_after)

    assert delays == [3.0, 12.5, None, None]


@pytest.mark.parametrize(
    "error",
    [
        httpx2.ReadTimeout("timed out"),
        httpx2.ConnectError("refused"),
        TimeoutError(),
        ConnectionResetError(),
    ],
)
def test_network_errors_are_retryable(error: Exception) -> None:
    with pytest.raises(ProviderError) as raised:
        send(session(FakeClient(error)), "x")

    assert raised.value.retryable is True
    assert "timed out" not in str(raised.value)  # the class name only


def test_other_errors_are_not_hidden() -> None:
    with pytest.raises(KeyError):
        send(session(FakeClient(KeyError("bug"))), "x")


# --- Construction ---------------------------------------------------------------


def test_default_client_uses_only_the_stackdoctor_key(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, Any]] = []
    monkeypatch.setattr(genai, "Client", lambda **kwargs: created.append(kwargs))
    monkeypatch.setenv("STACKDOCTOR_GEMINI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("GEMINI_API_KEY", "SD_FAKE_SENTINEL_GEMINI_API_KEY_1003")
    monkeypatch.setenv("GOOGLE_API_KEY", "SD_FAKE_SENTINEL_GOOGLE_KEY_1002")

    provider = GeminiProvider(request_timeout=45)

    (kwargs,) = created
    assert kwargs["api_key"] == FAKE_KEY
    assert kwargs["enterprise"] is False
    options: types.HttpOptions = kwargs["http_options"]
    assert options.timeout == 45_000  # milliseconds
    assert options.retry_options is not None
    assert options.retry_options.attempts == 1  # the loop owns retries
    assert FAKE_KEY not in repr(vars(provider))


@pytest.mark.parametrize("stackdoctor_key", [None, ""])
def test_gemini_api_key_is_never_used(
    monkeypatch: pytest.MonkeyPatch, stackdoctor_key: str | None
) -> None:
    created: list[dict[str, Any]] = []
    monkeypatch.setattr(genai, "Client", lambda **kwargs: created.append(kwargs))
    if stackdoctor_key is None:
        monkeypatch.delenv("STACKDOCTOR_GEMINI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("STACKDOCTOR_GEMINI_API_KEY", stackdoctor_key)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("GOOGLE_API_KEY", "SD_FAKE_SENTINEL_GOOGLE_KEY_1002")

    with pytest.raises(ProviderUnavailableError) as raised:
        GeminiProvider()

    message = str(raised.value)
    assert message.startswith("Set STACKDOCTOR_GEMINI_API_KEY to use the Gemini provider")
    assert "GEMINI_API_KEY" not in message.replace("STACKDOCTOR_GEMINI_API_KEY", "")
    assert FAKE_KEY not in message
    assert created == []


def test_thinking_level_must_be_supported() -> None:
    with pytest.raises(ValueError, match="low, medium, high"):
        GeminiProvider(thinking_level="minimal", client=FakeClient())


def test_settings_and_defaults() -> None:
    provider = GeminiProvider(client=FakeClient())

    assert provider.name == "gemini"
    assert provider.model == "gemini-3.5-flash-lite"
    assert provider.settings == {"thinking_level": "low"}


def test_prices_follow_the_published_schedule() -> None:
    assert price_for("gemini", "gemini-3.8-flash", date(2026, 11, 27)) == Price(0.75, 3.75)
    assert price_for("gemini", "gemini-3.8-flash", date(2027, 1, 1)) == Price(1.50, 7.50)
    assert price_for("gemini", "gemini-3.5-flash-lite", date(2026, 11, 28)) == Price(0.30, 2.50)
    assert price_for("gemini", "gemini-unknown", date(2026, 11, 27)) is None
    custom = GeminiProvider(model="gemini-unknown", client=FakeClient(), price=Price(1, 2))
    assert custom.price() == Price(1, 2)
    assert GeminiProvider(model="gemini-unknown", client=FakeClient()).price() is None


def test_create_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STACKDOCTOR_GEMINI_API_KEY", FAKE_KEY)
    monkeypatch.setattr(genai, "Client", lambda **kwargs: FakeClient())

    provider = providers.create_provider("gemini", model="gemini-x", thinking_level="high")

    assert (provider.name, provider.model, provider.settings) == (
        "gemini",
        "gemini-x",
        {"thinking_level": "high"},
    )
    assert providers.create_provider().model == providers.GEMINI_DEFAULT_MODEL
    with pytest.raises(ProviderUnavailableError, match="Unknown provider 'openai'"):
        providers.create_provider("openai")


def test_create_provider_without_the_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    # A None entry makes the import fail, as if google-genai were not installed.
    monkeypatch.setitem(sys.modules, "stackdoctor.agent.providers.gemini", None)

    with pytest.raises(ProviderUnavailableError, match="uv sync --extra gemini"):
        providers.create_provider("gemini")


def test_install_hint_names_stackdoctor_cli_never_stackdoctor() -> None:
    # PyPI's "stackdoctor" is an unrelated project: installing it from there
    # would give users someone else's code. StackDoctor is "stackdoctor-cli".
    hint = providers.install_hint(providers.GEMINI)

    assert re.search(r"(?<![\w-])stackdoctor\[", hint) is None
    assert "pip install" not in hint
    assert 'uv tool install "stackdoctor-cli[gemini]"' in hint
    assert providers.REPOSITORY_URL in hint
    assert "uv sync --extra gemini" in hint


def test_the_output_cap_is_sent_and_recorded() -> None:
    client = FakeClient(reply({"text": "hello"}))
    provider = GeminiProvider(
        model="gemini-3.8-flash", thinking_level="low", client=client, max_output_tokens=900
    )

    send(provider.start("system text", TOOLS), "Diagnose it.")

    (sent,) = client.models.calls
    assert sent["config"].max_output_tokens == 900
    assert provider.settings == {"thinking_level": "low", "max_output_tokens": "900"}


def test_a_gemini_output_cap_below_one_is_refused() -> None:
    with pytest.raises(ValueError, match="max_output_tokens"):
        GeminiProvider(client=FakeClient(), max_output_tokens=0)
