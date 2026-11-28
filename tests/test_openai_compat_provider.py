"""The OpenAI-compatible provider (groq, ollama, openai-compatible), with fake clients.

No network: most tests use a fake client that returns real openai SDK types;
the wire tests run the real SDK client against an httpx2 mock transport.
"""

import asyncio
import io
import json
import sys
import urllib.request
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import httpx2
import openai
import pytest
from openai.types.chat import ChatCompletion

from stackdoctor.agent import providers
from stackdoctor.agent.diagnosis import SUBMIT_PARAMETERS, SUBMIT_TOOL
from stackdoctor.agent.loop import VALIDATE_TOOL
from stackdoctor.agent.providers import GROQ, OLLAMA, OPENAI_COMPATIBLE, ProviderSpec
from stackdoctor.agent.providers import openai_compat as oc
from stackdoctor.agent.providers.base import (
    Price,
    ProviderError,
    ProviderUnavailableError,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
)

FAKE_KEY = "SD_FAKE_SENTINEL_GROQ_API_KEY_1201"
TOOLS = [
    ToolSpec(VALIDATE_TOOL, "Check the project."),
    ToolSpec(SUBMIT_TOOL, "Submit.", SUBMIT_PARAMETERS),
]


class FakeCompletions:
    def __init__(self, replies: Sequence[ChatCompletion | Exception]) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> ChatCompletion:
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeClient:
    def __init__(self, *replies: ChatCompletion | Exception) -> None:
        self.completions = FakeCompletions(replies)
        self.chat = SimpleNamespace(completions=self.completions)


def completion(
    content: str | None = None,
    *calls: dict[str, Any],
    usage: dict[str, Any] | None = None,
    reasoning: str | None = None,
) -> ChatCompletion:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = list(calls)
    if reasoning is not None:
        message["reasoning"] = reasoning  # Groq's extra field for gpt-oss
    body: dict[str, Any] = {
        "id": "cmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": message}],
    }
    body["usage"] = usage or {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "completion_tokens_details": {"reasoning_tokens": 30},
    }
    return ChatCompletion.model_validate(body)


def function_call(name: str, arguments: str, id: str = "call-1") -> dict[str, Any]:
    return {"id": id, "type": "function", "function": {"name": name, "arguments": arguments}}


def provider(
    spec: ProviderSpec = GROQ,
    client: FakeClient | None = None,
    *,
    model: str = "openai/gpt-oss-120b",
    base_url: str | None = None,
    price: Price | None = None,
    thinking_level: str = "low",
) -> oc.OpenAICompatibleProvider:
    url = base_url or spec.base_url or "https://llm.example.com/v1"
    return oc.OpenAICompatibleProvider(
        spec=spec,
        model=model,
        base_url=url,
        shown_url=oc.check_base_url(url),
        thinking_level=thinking_level,
        price=price,
        client=client or FakeClient(),
    )


def send(
    session: oc.OpenAICompatibleSession,
    message: str | list[ToolResult],
    force: str | None = None,
) -> Any:
    return asyncio.run(session.send(message, force_tool=force))


def status_error(status: int, body: Any, headers: dict[str, str] | None = None) -> Exception:
    response = httpx2.Response(
        status, headers=headers or {}, request=httpx2.Request("POST", "https://x/v1")
    )
    message = "error"
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        message = str(body["error"].get("message", "error"))
    classes: dict[int, type[openai.APIStatusError]] = {
        400: openai.BadRequestError,
        401: openai.AuthenticationError,
        429: openai.RateLimitError,
    }
    cls = classes.get(
        status, openai.InternalServerError if status >= 500 else openai.APIStatusError
    )
    return cls(message, response=response, body=body)


# --- Requests -------------------------------------------------------------------


def test_groq_request() -> None:
    client = FakeClient(completion("hello"))
    session = provider(GROQ, client, thinking_level="medium").start("system text", TOOLS)

    send(session, "Diagnose.")

    (request,) = client.completions.calls
    assert request["model"] == "openai/gpt-oss-120b"
    assert request["messages"] == [
        {"role": "system", "content": "system text"},
        {"role": "user", "content": "Diagnose."},
    ]
    assert request["reasoning_effort"] == "medium"
    assert "tool_choice" not in request
    assert request["extra_headers"] == oc.ACCOUNT_HEADERS
    assert request["tools"][1] == {
        "type": "function",
        "function": {
            "name": SUBMIT_TOOL,
            "description": "Submit.",
            "parameters": SUBMIT_PARAMETERS,
        },
    }
    assert request["tools"][0]["function"]["parameters"] == {"type": "object", "properties": {}}


def test_forced_tool_names_the_function() -> None:
    client = FakeClient(completion(None, function_call(SUBMIT_TOOL, "{}")))
    session = provider(GROQ, client).start("s", TOOLS)

    send(session, "Submit.", force=SUBMIT_TOOL)

    assert client.completions.calls[0]["tool_choice"] == {
        "type": "function",
        "function": {"name": SUBMIT_TOOL},
    }


def test_ollama_cannot_force_a_tool_and_sends_no_reasoning_effort() -> None:
    client = FakeClient(completion("ok"))
    chosen = provider(OLLAMA, client, model="llama3.2")
    session = chosen.start("s", TOOLS)

    send(session, "Submit.", force=SUBMIT_TOOL)

    request = client.completions.calls[0]
    assert chosen.can_force_tool is False
    assert "tool_choice" not in request
    assert "reasoning_effort" not in request


# --- Responses and history --------------------------------------------------------


def test_tool_calls_usage_and_history() -> None:
    client = FakeClient(
        completion(
            "Checking.",
            function_call(VALIDATE_TOOL, "", id="c1"),
            reasoning="long private reasoning",
        ),
        completion("done"),
    )
    session = provider(GROQ, client).start("s", TOOLS)

    turn = send(session, "Diagnose.")

    assert turn.text == "Checking."
    assert turn.tool_calls == (ToolCall(VALIDATE_TOOL, {}, id="c1"),)
    # completion_tokens includes the reasoning tokens.
    assert turn.usage == Usage(input_tokens=100, output_tokens=20, thinking_tokens=30)
    assert turn.finish_reason == "tool_calls"

    result = ToolResult(turn.tool_calls[0], {"untrusted_tool_output": {"ok": True}})
    send(session, [result])

    messages = client.completions.calls[1]["messages"]
    assert messages[2] == {
        "role": "assistant",
        "content": "Checking.",
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": VALIDATE_TOOL, "arguments": ""}}
        ],
    }
    assert "long private reasoning" not in json.dumps(messages)
    assert messages[3] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": '{"untrusted_tool_output": {"ok": true}}',
    }


@pytest.mark.parametrize(
    ("arguments", "parsed", "error"),
    [
        ('{"status": "no_problem_found"}', {"status": "no_problem_found"}, None),
        ("", {}, None),
        ('{"status": ', {}, "the arguments are not valid JSON"),
        ("[1, 2]", {}, "the arguments are not a JSON object"),
    ],
)
def test_tool_call_arguments(arguments: str, parsed: dict[str, Any], error: str | None) -> None:
    session = provider(GROQ, FakeClient(completion(None, function_call(SUBMIT_TOOL, arguments))))

    (call,) = send(session.start("s", TOOLS), "x").tool_calls

    assert (call.name, dict(call.arguments), call.error) == (SUBMIT_TOOL, parsed, error)


def test_custom_tool_calls_are_malformed() -> None:
    custom = {"id": "c9", "type": "custom", "custom": {"name": "shell", "input": "rm -rf /"}}
    session = provider(GROQ, FakeClient(completion(None, custom))).start("s", TOOLS)

    (call,) = send(session, "x").tool_calls

    assert call.name == "shell"
    assert call.error == "the call is not a function call"


def test_missing_usage_and_empty_choices() -> None:
    empty = ChatCompletion.model_validate(
        {"id": "x", "object": "chat.completion", "created": 0, "model": "m", "choices": []}
    )
    client = FakeClient(
        empty,
        completion("hi", usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}),
    )
    session = provider(GROQ, client).start("s", TOOLS)

    turn = send(session, "x")
    second = send(session, "y")

    assert (turn.text, turn.tool_calls, turn.usage, turn.finish_reason) == ("", (), Usage(), None)
    assert second.usage == Usage(input_tokens=3, output_tokens=2, thinking_tokens=0)
    # The empty reply added nothing to the history.
    assert [m["role"] for m in client.completions.calls[1]["messages"]] == [
        "system",
        "user",
        "user",
    ]


def test_a_failed_call_leaves_the_history_unchanged() -> None:
    client = FakeClient(status_error(503, {"error": {"message": "busy"}}), completion("hi"))
    session = provider(GROQ, client).start("s", TOOLS)

    with pytest.raises(ProviderError):
        send(session, "x")
    send(session, "x")

    first, second = (call["messages"] for call in client.completions.calls)
    assert first == second


# --- Errors -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (
            400,
            {"error": {"message": "Invalid tool call generated", "failed_generation": "<x>"}},
            "malformed_output",
        ),
        (400, {"error": {"message": "bad", "code": "tool_use_failed"}}, "malformed_output"),
        (400, {"error": {"message": "unknown parameter"}}, "fatal"),
        (401, {"error": {"message": "Invalid API Key"}}, "fatal"),
        (404, {"error": {"message": "model not found"}}, "fatal"),
        (413, {"error": {"message": "Request too large for model"}}, "too_large"),
        (429, {"error": {"message": "Limit reached on tokens per minute (TPM)"}}, "transient"),
        (429, {"error": {"message": "Limit reached on tokens per day (TPD)"}}, "exhausted"),
        (498, {"error": {"message": "flex tier at capacity"}}, "transient"),
        (500, {"error": {"message": "internal"}}, "transient"),
        (503, "Service Unavailable", "transient"),
    ],
)
def test_api_errors(status: int, body: Any, kind: str) -> None:
    session = provider(GROQ, FakeClient(status_error(status, body))).start("s", TOOLS)

    with pytest.raises(ProviderError) as raised:
        send(session, "x")

    assert raised.value.kind == kind
    assert raised.value.status == status
    assert str(raised.value).startswith(f"Groq API error {status}: ")
    assert "<x>" not in str(raised.value)  # the failed generation is not repeated


def test_retry_after_header() -> None:
    error = status_error(429, {"error": {"message": "slow down"}}, {"retry-after": "12.5"})
    session = provider(GROQ, FakeClient(error)).start("s", TOOLS)

    with pytest.raises(ProviderError) as raised:
        send(session, "x")

    assert raised.value.retry_after == 12.5


def test_unparsable_retry_after_is_ignored() -> None:
    error = status_error(429, {"error": {"message": "slow"}}, {"retry-after": "soon"})
    session = provider(GROQ, FakeClient(error)).start("s", TOOLS)

    with pytest.raises(ProviderError) as raised:
        send(session, "x")

    assert raised.value.retry_after is None


def test_long_error_messages_are_shortened() -> None:
    error = status_error(400, {"error": {"message": "x" * 5000}})
    session = provider(GROQ, FakeClient(error)).start("s", TOOLS)

    with pytest.raises(ProviderError) as raised:
        send(session, "x")

    assert len(str(raised.value)) < 400


@pytest.mark.parametrize(
    "error",
    [
        openai.APIConnectionError(request=httpx2.Request("POST", "https://x")),
        openai.APITimeoutError(request=httpx2.Request("POST", "https://x")),
    ],
)
def test_network_errors_are_retryable(error: Exception) -> None:
    session = provider(GROQ, FakeClient(error)).start("s", TOOLS)

    with pytest.raises(ProviderError) as raised:
        send(session, "x")

    assert raised.value.kind == "transient"


def test_other_errors_are_not_hidden() -> None:
    session = provider(GROQ, FakeClient(KeyError("bug"))).start("s", TOOLS)

    with pytest.raises(KeyError):
        send(session, "x")


# --- Base URLs --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://api.groq.com/openai/v1", "https://api.groq.com"),
        ("https://openrouter.ai/api/v1", "https://openrouter.ai"),
        ("http://localhost:11434/v1", "http://localhost:11434"),
        ("http://127.0.0.1:8000/v1", "http://127.0.0.1:8000"),
        ("http://[::1]:8000/v1", "http://::1:8000"),
        ("https://gateway.example.com:8443/v1", "https://gateway.example.com:8443"),
    ],
)
def test_allowed_base_urls(url: str, shown: str) -> None:
    assert oc.check_base_url(url) == shown


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("ftp://example.com/v1", "http:// or https://"),
        ("https:///v1", "http:// or https://"),
        ("https://user:pass@example.com/v1", "must not contain credentials"),
        ("https://key@example.com/v1", "must not contain credentials"),
        ("https://example.com/v1?api_key=abc", "query or a fragment"),
        ("https://example.com/v1#frag", "query or a fragment"),
        ("http://example.com/v1", "Plain http is only allowed"),
        ("http://10.0.0.5:8000/v1", "Plain http is only allowed"),
    ],
)
def test_rejected_base_urls(url: str, message: str) -> None:
    with pytest.raises(oc.BaseUrlError, match=message):
        oc.check_base_url(url)


# --- Creating providers -----------------------------------------------------------


def create(spec: ProviderSpec, **kwargs: Any) -> oc.OpenAICompatibleProvider:
    arguments: dict[str, Any] = {
        "model": "m",
        "thinking_level": "low",
        "price": None,
        "base_url": None,
        "api_key_variable": None,
        "client": FakeClient(),
    }
    arguments.update(kwargs)
    return oc.create_openai_compatible(spec, **arguments)


def test_groq_needs_its_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    with pytest.raises(ProviderUnavailableError, match=r"Set GROQ_API_KEY.*console.groq.com/keys"):
        create(GROQ)


def test_openai_compatible_needs_a_base_url() -> None:
    with pytest.raises(ProviderUnavailableError, match="needs --base-url"):
        create(OPENAI_COMPATIBLE)


def test_bad_base_url_is_unavailable() -> None:
    with pytest.raises(ProviderUnavailableError, match="Plain http"):
        create(OPENAI_COMPATIBLE, base_url="http://example.com/v1")


def test_named_key_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MY_GATEWAY_TOKEN", raising=False)
    with pytest.raises(ProviderUnavailableError, match="Set MY_GATEWAY_TOKEN"):
        create(
            OPENAI_COMPATIBLE,
            base_url="https://gw.example.com/v1/",
            api_key_variable="MY_GATEWAY_TOKEN",
        )

    monkeypatch.setenv("MY_GATEWAY_TOKEN", FAKE_KEY)
    made = create(
        OPENAI_COMPATIBLE,
        base_url="https://gw.example.com/v1/",
        api_key_variable="MY_GATEWAY_TOKEN",
    )
    assert made.settings == {"base_url": "https://gw.example.com"}
    assert FAKE_KEY not in repr(vars(made))


def test_settings_and_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    groq = create(GROQ, model="openai/gpt-oss-120b", thinking_level="high")
    elsewhere = create(GROQ, model="qwen/qwen3.8-27b", base_url="https://proxy.example.com/v1")

    assert (groq.name, groq.model) == ("groq", "openai/gpt-oss-120b")
    assert groq.settings == {"reasoning_effort": "high"}
    assert groq.price() == Price(0.15, 0.60)
    assert elsewhere.settings == {
        "reasoning_effort": "low",
        "base_url": "https://proxy.example.com",
    }
    assert elsewhere.price() == Price(0.80, 4.00)
    assert create(GROQ, model="unknown").price() is None
    assert create(GROQ, model="unknown", price=Price(1, 2)).price() == Price(1, 2)
    assert create(OLLAMA, client=FakeClient()).price() == Price(0.0, 0.0)
    assert create(OPENAI_COMPATIBLE, base_url="https://x.example/v1").price() is None


def test_thinking_level_must_be_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)

    with pytest.raises(ValueError, match="thinking_level"):
        create(GROQ, thinking_level="minimal")


# --- The local server check (Ollama) ---------------------------------------------


def fake_urlopen(monkeypatch: pytest.MonkeyPatch, reply: bytes | Exception) -> list[str]:
    opened: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        opened.append(url)
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(reply)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return opened


def ollama(model: str = "llama3.2", **kwargs: Any) -> oc.OpenAICompatibleProvider:
    return oc.create_openai_compatible(
        OLLAMA,
        model=model,
        thinking_level="low",
        price=None,
        base_url=kwargs.get("base_url"),
        api_key_variable=None,
    )


def test_ollama_server_must_be_running(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_urlopen(monkeypatch, ConnectionRefusedError("refused"))

    with pytest.raises(ProviderUnavailableError, match="not reachable at http://localhost:11434"):
        ollama()


def test_ollama_must_have_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_urlopen(monkeypatch, json.dumps({"data": [{"id": "qwen3:8b"}]}).encode())

    with pytest.raises(
        ProviderUnavailableError, match=r"no model 'llama3.2'.*qwen3:8b.*ollama pull"
    ):
        ollama()


def test_ollama_with_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = fake_urlopen(monkeypatch, json.dumps({"data": [{"id": "llama3.2"}]}).encode())

    made = ollama(base_url="http://127.0.0.1:9999/v1")

    assert opened == ["http://127.0.0.1:9999/v1/models"]
    assert made.settings == {"base_url": "http://127.0.0.1:9999"}
    assert made.can_force_tool is False


def test_ollama_with_an_unexpected_model_list(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_urlopen(monkeypatch, b"[]")

    assert ollama().model == "llama3.2"  # nothing to compare against: allowed


def test_ollama_rejects_a_remote_http_url() -> None:
    with pytest.raises(ProviderUnavailableError, match="Plain http"):
        ollama(base_url="http://192.168.1.20:11434/v1")


# --- The registry -----------------------------------------------------------------


def test_create_provider_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)

    groq = providers.create_provider("groq")

    assert isinstance(groq, oc.OpenAICompatibleProvider)
    assert groq.model == "openai/gpt-oss-120b"
    with pytest.raises(ProviderUnavailableError, match="Ollama provider needs --model"):
        providers.create_provider("ollama")
    with pytest.raises(ProviderUnavailableError, match="needs --base-url"):
        providers.create_provider("openai-compatible", model="m")


def test_create_provider_without_the_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "stackdoctor.agent.providers.openai_compat", None)

    with pytest.raises(ProviderUnavailableError, match="uv sync --extra openai") as raised:
        providers.create_provider("groq")
    assert "pip install" not in str(raised.value)


# --- On the wire: the real SDK client against a mock transport --------------------


def wire(monkeypatch: pytest.MonkeyPatch, *responses: httpx2.Response) -> list[httpx2.Request]:
    seen: list[httpx2.Request] = []
    queue = list(responses)

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return queue.pop(0)

    real = openai.AsyncOpenAI

    def client(**kwargs: Any) -> openai.AsyncOpenAI:
        transport = httpx2.MockTransport(handler)
        return real(http_client=httpx2.AsyncClient(transport=transport), **kwargs)

    monkeypatch.setattr(oc, "AsyncOpenAI", client)
    return seen


def ok_response() -> httpx2.Response:
    return httpx2.Response(200, json=completion("hi").model_dump(mode="json"))


def test_wire_request_has_no_openai_account_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    monkeypatch.setenv("OPENAI_ORG_ID", "org-SD_FAKE_SENTINEL_ORG")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-SD_FAKE_SENTINEL_PROJECT")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.example.com/v1")
    seen = wire(monkeypatch, ok_response())
    session = providers.create_provider("groq").start("s", TOOLS)

    asyncio.run(session.send("x"))

    (request,) = seen
    assert str(request.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
    assert not [name for name in request.headers if name.lower().startswith("openai-")]
    assert "SD_FAKE_SENTINEL_ORG" not in str(request.headers)


def test_wire_sdk_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", FAKE_KEY)
    seen = wire(monkeypatch, httpx2.Response(500, json={"error": {"message": "boom"}}))
    session = providers.create_provider("groq").start("s", TOOLS)

    with pytest.raises(ProviderError) as raised:
        asyncio.run(session.send("x"))

    assert len(seen) == 1  # the loop retries, not the SDK
    assert raised.value.kind == "transient"
