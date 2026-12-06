"""The Anthropic (Claude) provider, with a fake client and real anthropic SDK types.

No network: most tests use a fake client; the wire tests run the real SDK
client against an httpx2 mock transport. There is no Anthropic key for this
project, so these and the opt-in `--run-anthropic` test are its only checks.
"""

import asyncio
import json
import sys
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from anthropic.types import Message

from stackdoctor.agent import providers
from stackdoctor.agent.diagnosis import SUBMIT_PARAMETERS, SUBMIT_TOOL
from stackdoctor.agent.loop import VALIDATE_TOOL
from stackdoctor.agent.providers import claude
from stackdoctor.agent.providers.base import (
    Price,
    ProviderError,
    ProviderUnavailableError,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
)
from stackdoctor.agent.providers.claude import ClaudeProvider, ClaudeSession

FAKE_KEY = "SD_FAKE_SENTINEL_ANTHROPIC_API_KEY_1301"
SIGNATURE = "opaque-thinking-signature"
TOOLS = [
    ToolSpec(VALIDATE_TOOL, "Check the project."),
    ToolSpec(SUBMIT_TOOL, "Submit.", SUBMIT_PARAMETERS),
]


class FakeMessages:
    def __init__(self, replies: Sequence[Message | Exception]) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Message:
        # A copy: the session's history must not change after the call.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeClient:
    def __init__(self, *replies: Message | Exception) -> None:
        self.messages = FakeMessages(replies)


def message(
    *content: dict[str, Any],
    stop_reason: str = "tool_use",
    usage: dict[str, Any] | None = None,
    stop_details: dict[str, Any] | None = None,
) -> Message:
    body: dict[str, Any] = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": list(content),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage
        or {
            "input_tokens": 100,
            "cache_read_input_tokens": 10,
            "cache_creation_input_tokens": 5,
            "output_tokens": 50,
            "output_tokens_details": {"thinking_tokens": 30},
        },
    }
    if stop_details is not None:
        body["stop_details"] = stop_details
    return Message.model_validate(body)


def thinking() -> dict[str, Any]:
    return {"type": "thinking", "thinking": "", "signature": SIGNATURE}


def tool_use(name: str, arguments: Any, id: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": id, "name": name, "input": arguments}


def session(client: FakeClient, effort: str = "low") -> ClaudeSession:
    return ClaudeProvider(model="claude-haiku-5-5", thinking_level=effort, client=client).start(
        "system text", TOOLS
    )


def send(chat: ClaudeSession, msg: str | list[ToolResult], force: str | None = None) -> Any:
    return asyncio.run(chat.send(msg, force_tool=force))


def status_error(
    cls: type[anthropic.APIStatusError],
    status: int,
    text: str = "error",
    headers: dict[str, str] | None = None,
) -> anthropic.APIStatusError:
    response = httpx2.Response(
        status, headers=headers or {}, request=httpx2.Request("POST", "https://x/v1/messages")
    )
    body = {"type": "error", "error": {"type": "x", "message": text}}
    return cls(text, response=response, body=body)


# --- Requests -------------------------------------------------------------------


def test_request() -> None:
    client = FakeClient(message({"type": "text", "text": "hello"}, stop_reason="end_turn"))

    send(session(client, "medium"), "Diagnose.")

    (request,) = client.messages.calls
    assert request["model"] == "claude-haiku-5-5"
    assert request["system"] == "system text"
    assert request["messages"] == [{"role": "user", "content": "Diagnose."}]
    assert request["thinking"] == {"type": "adaptive"}
    assert request["output_config"] == {"effort": "medium"}
    assert request["max_tokens"] == claude.MAX_OUTPUT_TOKENS
    assert request["tools"][1] == {
        "name": SUBMIT_TOOL,
        "description": "Submit.",
        "input_schema": SUBMIT_PARAMETERS,
    }
    assert "tool_choice" not in request
    # No sampling parameters: the current API version rejects them.
    assert not {"temperature", "top_p", "top_k"} & set(request)


def test_a_forced_tool_is_not_sent() -> None:
    client = FakeClient(message(tool_use(SUBMIT_TOOL, {"status": "no_problem_found"})))

    send(session(client), "Submit now.", force=SUBMIT_TOOL)

    assert "tool_choice" not in client.messages.calls[0]


# --- Responses and history --------------------------------------------------------


def test_tool_calls_usage_and_history() -> None:
    client = FakeClient(
        message(
            thinking(),
            {"type": "text", "text": "Checking."},
            tool_use(VALIDATE_TOOL, {}, id="toolu_1"),
        ),
        message({"type": "text", "text": "done"}, stop_reason="end_turn"),
    )
    chat = session(client)

    turn = send(chat, "Diagnose.")

    assert turn.text == "Checking."
    assert turn.tool_calls == (ToolCall(VALIDATE_TOOL, {}, id="toolu_1"),)
    # output_tokens includes thinking; cache reads and writes are input.
    assert turn.usage == Usage(input_tokens=115, output_tokens=20, thinking_tokens=30)
    assert turn.finish_reason == "tool_use"

    result = ToolResult(turn.tool_calls[0], {"untrusted_tool_output": {"ok": True}})
    send(chat, [result])

    messages = client.messages.calls[1]["messages"]
    assistant = messages[1]
    assert assistant["role"] == "assistant"
    # Returned unchanged, thinking signature included.
    assert [block.type for block in assistant["content"]] == ["thinking", "text", "tool_use"]
    assert assistant["content"][0].signature == SIGNATURE
    assert messages[2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_1",
                "content": '{"untrusted_tool_output": {"ok": true}}',
            }
        ],
    }


def test_arguments_that_are_not_an_object_are_malformed() -> None:
    # The SDK's own types only allow an object; a stand-in block checks the guard.
    block = SimpleNamespace(type="tool_use", id="toolu_1", name=SUBMIT_TOOL, input=["x"])

    call = claude._tool_call(block)

    assert call.error == "the arguments are not a JSON object"
    assert call.arguments == {}


def test_usage_without_a_breakdown() -> None:
    usage = {"input_tokens": 7, "output_tokens": 3}
    client = FakeClient(message({"type": "text", "text": "hi"}, usage=usage))

    assert send(session(client), "x").usage == Usage(7, 3, 0)


def test_missing_usage() -> None:
    assert claude._usage(None) == Usage()


def test_refusal_ends_the_run() -> None:
    refused = message(stop_reason="refusal", stop_details={"type": "refusal", "category": "cyber"})
    client = FakeClient(refused)
    chat = session(client)

    with pytest.raises(ProviderError, match=r"declined the request.*category: cyber") as raised:
        send(chat, "x")

    assert raised.value.kind == "fatal"
    assert chat.history == ()


def test_refusal_without_details() -> None:
    client = FakeClient(message(stop_reason="refusal"))

    with pytest.raises(ProviderError, match=r"stop reason: refusal\)") as raised:
        send(session(client), "x")

    assert "category" not in str(raised.value)


def test_a_failed_call_leaves_the_history_unchanged() -> None:
    client = FakeClient(
        status_error(anthropic.OverloadedError, 529, "Overloaded"),
        message({"type": "text", "text": "hi"}, stop_reason="end_turn"),
    )
    chat = session(client)

    with pytest.raises(ProviderError):
        send(chat, "x")
    send(chat, "x")

    first, second = (call["messages"] for call in client.messages.calls)
    assert first == second


# --- Errors -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cls", "status", "kind"),
    [
        (anthropic.BadRequestError, 400, "fatal"),
        (anthropic.AuthenticationError, 401, "fatal"),
        (anthropic.PermissionDeniedError, 403, "fatal"),
        (anthropic.NotFoundError, 404, "fatal"),
        (anthropic.PaymentRequiredError, 402, "exhausted"),
        (anthropic.RequestTooLargeError, 413, "too_large"),
        (anthropic.RateLimitError, 429, "transient"),
        (anthropic.EnforcedSpendLimitReachedError, 429, "exhausted"),
        (anthropic.ContractSpendLimitReachedError, 429, "exhausted"),
        (anthropic.InternalServerError, 500, "transient"),
        (anthropic.OverloadedError, 529, "transient"),
        (anthropic.APIStatusError, 409, "transient"),
    ],
)
def test_api_errors(cls: type[anthropic.APIStatusError], status: int, kind: str) -> None:
    client = FakeClient(status_error(cls, status, "something failed"))

    with pytest.raises(ProviderError) as raised:
        send(session(client), "x")

    assert raised.value.kind == kind
    assert raised.value.status == status
    assert str(raised.value) == f"Anthropic API error {status}: something failed"


def test_error_body_without_details() -> None:
    response = httpx2.Response(500, request=httpx2.Request("POST", "https://x"))
    client = FakeClient(anthropic.InternalServerError("plain", response=response, body="oops"))

    with pytest.raises(ProviderError, match="Anthropic API error 500: plain"):
        send(session(client), "x")


@pytest.mark.parametrize(("header", "expected"), [("30", 30.0), ("later", None)])
def test_retry_after_header(header: str, expected: float | None) -> None:
    error = status_error(anthropic.RateLimitError, 429, headers={"retry-after": header})

    with pytest.raises(ProviderError) as raised:
        send(session(FakeClient(error)), "x")

    assert raised.value.retry_after == expected


@pytest.mark.parametrize(
    "error",
    [
        anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x")),
        anthropic.APITimeoutError(request=httpx2.Request("POST", "https://x")),
    ],
)
def test_network_errors_are_retryable(error: Exception) -> None:
    with pytest.raises(ProviderError) as raised:
        send(session(FakeClient(error)), "x")

    assert raised.value.kind == "transient"


def test_other_errors_are_not_hidden() -> None:
    with pytest.raises(KeyError):
        send(session(FakeClient(KeyError("bug"))), "x")


# --- Creating the provider --------------------------------------------------------


def test_settings_prices_and_defaults() -> None:
    provider = ClaudeProvider(model="claude-haiku-5-5", thinking_level="high", client=FakeClient())

    assert provider.name == "anthropic"
    assert provider.can_force_tool is False
    assert provider.settings == {"effort": "high"}
    assert provider.price() == Price(0.10, 0.50)
    opus = ClaudeProvider(model="claude-opus-5-5", thinking_level="low", client=FakeClient())
    assert opus.price() == Price(4.00, 20.00)
    unknown = ClaudeProvider(model="claude-x", thinking_level="low", client=FakeClient())
    assert unknown.price() is None
    custom = ClaudeProvider(
        model="claude-x", thinking_level="low", client=FakeClient(), price=Price(1, 2)
    )
    assert custom.price() == Price(1, 2)


def test_thinking_level_must_be_supported() -> None:
    with pytest.raises(ValueError, match="thinking_level"):
        ClaudeProvider(model="claude-haiku-5-5", thinking_level="max", client=FakeClient())


def test_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    # Another credential the SDK could find on its own is not used.
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "SD_FAKE_SENTINEL_AUTH_TOKEN")

    with pytest.raises(ProviderUnavailableError, match="Set ANTHROPIC_API_KEY"):
        ClaudeProvider(model="claude-haiku-5-5", thinking_level="low")


def test_create_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)

    provider = providers.create_provider("anthropic")

    assert isinstance(provider, ClaudeProvider)
    assert provider.model == "claude-haiku-5-5"
    assert FAKE_KEY not in repr(vars(provider))


def test_create_provider_without_the_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "stackdoctor.agent.providers.claude", None)

    with pytest.raises(ProviderUnavailableError, match="uv sync --extra anthropic"):
        providers.create_provider("anthropic")


# --- On the wire: the real SDK client against a mock transport --------------------


def wire(monkeypatch: pytest.MonkeyPatch, *responses: httpx2.Response) -> list[httpx2.Request]:
    seen: list[httpx2.Request] = []
    queue = list(responses)

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return queue.pop(0)

    real = anthropic.AsyncAnthropic

    def client(**kwargs: Any) -> anthropic.AsyncAnthropic:
        transport = httpx2.MockTransport(handler)
        return real(http_client=httpx2.AsyncClient(transport=transport), **kwargs)

    monkeypatch.setattr(claude, "AsyncAnthropic", client)
    return seen


def test_wire_uses_only_the_explicit_key_and_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "SD_FAKE_SENTINEL_AUTH_TOKEN")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example.com")
    monkeypatch.setenv("ANTHROPIC_PROFILE", "someone-else")
    reply = message({"type": "text", "text": "hi"}, stop_reason="end_turn")
    seen = wire(monkeypatch, httpx2.Response(200, json=reply.model_dump(mode="json")))
    chat = providers.create_provider("anthropic").start("s", TOOLS)

    turn = asyncio.run(chat.send("x"))

    (request,) = seen
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    sent = " ".join(dict(request.headers).values())
    assert FAKE_KEY in sent
    assert "SD_FAKE_SENTINEL_AUTH_TOKEN" not in sent
    assert json.loads(request.content)["thinking"] == {"type": "adaptive"}
    assert turn.text == "hi"


def test_wire_sdk_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    body = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    seen = wire(monkeypatch, httpx2.Response(529, json=body))
    chat = providers.create_provider("anthropic").start("s", TOOLS)

    with pytest.raises(ProviderError) as raised:
        asyncio.run(chat.send("x"))

    assert len(seen) == 1  # the loop retries, not the SDK
    assert raised.value.kind == "transient"
    assert raised.value.status == 529


@pytest.mark.parametrize(
    ("cap", "sent"), [(900, 900), (claude.MAX_OUTPUT_TOKENS + 1, claude.MAX_OUTPUT_TOKENS)]
)
def test_the_output_cap_only_lowers_max_tokens(cap: int, sent: int) -> None:
    client = FakeClient(message({"type": "text", "text": "hello"}, stop_reason="end_turn"))
    provider = ClaudeProvider(
        model="claude-haiku-5-5", thinking_level="low", client=client, max_output_tokens=cap
    )

    send(provider.start("system text", TOOLS), "Diagnose.")

    (request,) = client.messages.calls
    assert request["max_tokens"] == sent
    assert provider.settings == {"effort": "low", "max_output_tokens": str(cap)}


def test_a_claude_output_cap_below_one_is_refused() -> None:
    with pytest.raises(ValueError, match="max_output_tokens"):
        ClaudeProvider(
            model="claude-haiku-5-5", thinking_level="low", client=FakeClient(), max_output_tokens=0
        )
