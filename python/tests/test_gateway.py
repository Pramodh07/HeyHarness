"""Gateway tests against a mocked HTTP transport (no network, no API key)."""

from __future__ import annotations

import asyncio
import json

import httpx
import hx.gateway as gateway_mod
import pytest
from hx.gateway import (
    GatewayConfig,
    GatewayError,
    OpenAICompatGateway,
    backoff_delay,
    parse_completion,
)


def run(coro):
    return asyncio.run(coro)


def make_gateway(handler):
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport, base_url="https://api.test/v1/")
    cfg = GatewayConfig(
        base_url="https://api.test/v1", api_key="sk-test", model="test-model", max_tokens=256
    )
    return OpenAICompatGateway(cfg, client=client)


def ok_body(content=None, tool_calls=None, usage=None):
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "model": "test-model-2026",
        "choices": [{"message": message, "finish_reason": "tool_calls" if tool_calls else "stop"}],
        "usage": usage
        or {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "prompt_tokens_details": {"cached_tokens": 60},
        },
    }


def test_request_shape_and_response_parsing():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json=ok_body(
                "let me look",
                [
                    {
                        "id": "call_a",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"path": "a.txt"}'},
                    }
                ],
            ),
        )

    async def scenario():
        gw = make_gateway(handler)
        try:
            return await gw.call([{"role": "user", "content": "hi"}], [{"type": "function"}])
        finally:
            await gw.aclose()

    reply = run(scenario())
    assert seen["auth"] == "Bearer sk-test"
    assert seen["path"] == "/v1/chat/completions"
    assert seen["body"]["model"] == "test-model"
    assert seen["body"]["max_tokens"] == 256
    assert seen["body"]["tool_choice"] == "auto"
    assert reply.text == "let me look"
    assert reply.model == "test-model-2026"
    assert reply.finish_reason == "tool_calls"
    assert reply.usage.input_tokens == 120
    assert reply.usage.output_tokens == 30
    assert reply.usage.cached_tokens == 60
    call = reply.tool_calls[0]
    assert (call.id, call.name, call.raw_arguments) == (
        "call_a",
        "read",
        '{"path": "a.txt"}',
    )
    assert call.error is None


def test_deepseek_style_cache_field_is_understood():
    reply = parse_completion(
        ok_body(
            "x", usage={"prompt_tokens": 10, "completion_tokens": 2, "prompt_cache_hit_tokens": 7}
        )
    )
    assert reply.usage.cached_tokens == 7


def test_invalid_tool_arguments_become_a_call_error_not_a_crash():
    body = ok_body(
        None,
        [
            {"id": "1", "type": "function", "function": {"name": "edit", "arguments": "{not json"}},
            {"id": "2", "type": "function", "function": {"name": "read", "arguments": "[1,2]"}},
            {
                "id": "3",
                "type": "function",
                "function": {"name": "bash", "arguments": {"cmd": "ls"}},
            },
        ],
    )
    reply = parse_completion(body)
    assert reply.tool_calls[0].error and "not valid JSON" in reply.tool_calls[0].error
    assert reply.tool_calls[1].error and "JSON object" in reply.tool_calls[1].error
    # Non-string arguments are serialised rather than rejected.
    assert json.loads(reply.tool_calls[2].raw_arguments) == {"cmd": "ls"}
    assert reply.tool_calls[2].error is None


def test_content_parts_and_missing_choices():
    body = ok_body([{"type": "text", "text": "hel"}, {"type": "text", "text": "lo"}])
    assert parse_completion(body).text == "hello"
    with pytest.raises(GatewayError):
        parse_completion({"choices": []})
    with pytest.raises(GatewayError):
        parse_completion({"error": {"message": "nope"}})


def test_retries_429_then_succeeds(monkeypatch):
    monkeypatch.setattr(gateway_mod, "backoff_delay", lambda *a, **k: 0.0)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, text="slow down")
        return httpx.Response(200, json=ok_body("ok"))

    async def scenario():
        gw = make_gateway(handler)
        try:
            return await gw.call([{"role": "user", "content": "hi"}])
        finally:
            await gw.aclose()

    assert run(scenario()).text == "ok"
    assert calls["n"] == 2


def test_retries_transport_errors_then_raises(monkeypatch):
    monkeypatch.setattr(gateway_mod, "backoff_delay", lambda *a, **k: 0.0)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("connection refused", request=request)

    async def scenario():
        gw = make_gateway(handler)
        try:
            await gw.call([{"role": "user", "content": "hi"}])
        finally:
            await gw.aclose()

    with pytest.raises(GatewayError) as info:
        run(scenario())
    assert "after 6 attempts" in str(info.value)
    assert calls["n"] == 6


def test_non_retryable_error_fails_immediately():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, text="bad request")

    async def scenario():
        gw = make_gateway(handler)
        try:
            await gw.call([{"role": "user", "content": "hi"}])
        finally:
            await gw.aclose()

    with pytest.raises(GatewayError) as info:
        run(scenario())
    assert "HTTP 400" in str(info.value)
    assert calls["n"] == 1


def test_backoff_is_bounded_and_honours_retry_after():
    assert backoff_delay(0, "3") == 3.0
    assert backoff_delay(0, "garbage") >= 0.5
    for attempt in range(10):
        assert 0.4 <= backoff_delay(attempt) <= 37.5


def _sse_body(chunks: list[dict]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


def test_streaming_call_emits_text_and_assembles_tool_calls_and_usage():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["accept"] = request.headers.get("accept")
        chunks = [
            {
                "model": "test-model-stream",
                "choices": [
                    {"delta": {"role": "assistant", "content": "Hel"}, "finish_reason": None}
                ],
            },
            {"choices": [{"delta": {"content": "lo"}, "finish_reason": None}]},
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_a",
                                    "type": "function",
                                    "function": {"name": "edit", "arguments": '{"path":'},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": ' "a.txt", "old": "x", "new": "y"}'},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 30,
                    "prompt_tokens_details": {"cached_tokens": 60},
                },
            },
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_body(chunks),
        )

    deltas: list[str] = []

    async def scenario():
        gw = make_gateway(handler)
        try:
            return await gw.call(
                [{"role": "user", "content": "hi"}],
                [{"type": "function"}],
                on_text=deltas.append,
            )
        finally:
            await gw.aclose()

    reply = run(scenario())
    assert seen["body"]["stream"] is True
    assert seen["body"]["stream_options"] == {"include_usage": True}
    assert seen["accept"] == "text/event-stream"
    assert deltas == ["Hel", "lo"]
    assert reply.text == "Hello"
    assert reply.model == "test-model-stream"
    assert reply.finish_reason == "tool_calls"
    assert reply.usage.input_tokens == 120
    assert reply.usage.output_tokens == 30
    assert reply.usage.cached_tokens == 60
    assert len(reply.tool_calls) == 1
    call = reply.tool_calls[0]
    assert (call.id, call.name) == ("call_a", "edit")
    assert json.loads(call.raw_arguments) == {"path": "a.txt", "old": "x", "new": "y"}
    assert call.error is None


def test_streaming_retries_before_output_without_duplicate_deltas(monkeypatch):
    monkeypatch.setattr(gateway_mod, "backoff_delay", lambda *a, **k: 0.0)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(request.content)
        assert body["stream"] is True
        if calls["n"] == 1:
            return httpx.Response(503, text="busy")
        chunks = [
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}},
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_body(chunks)
        )

    deltas: list[str] = []

    async def scenario():
        gw = make_gateway(handler)
        try:
            return await gw.call([{"role": "user", "content": "hi"}], on_text=deltas.append)
        finally:
            await gw.aclose()

    reply = run(scenario())
    assert calls["n"] == 2
    assert deltas == ["ok"]
    assert reply.text == "ok"
    assert reply.finish_reason == "stop"


def test_streaming_rejects_invalid_chunk_and_empty_stream():
    def invalid_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"data: {not json}\n\ndata: [DONE]\n\n",
        )

    def empty_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"data: [DONE]\n\n",
        )

    async def call(handler):
        gw = make_gateway(handler)
        try:
            await gw.call([{"role": "user", "content": "hi"}], on_text=lambda _text: None)
        finally:
            await gw.aclose()

    with pytest.raises(GatewayError, match="invalid stream chunk"):
        run(call(invalid_handler))
    with pytest.raises(GatewayError, match="empty stream"):
        run(call(empty_handler))


def test_plain_request_does_not_enable_streaming():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=ok_body("plain"))

    async def scenario():
        gw = make_gateway(handler)
        try:
            return await gw.call([{"role": "user", "content": "hi"}])
        finally:
            await gw.aclose()

    assert run(scenario()).text == "plain"
    assert "stream" not in seen["body"]
    assert "stream_options" not in seen["body"]


def test_limited_gateway_forwards_stream_callback():
    from hx.gateway import ModelCallLimiter
    from hx.types import Reply, Usage

    class Streamer:
        async def call(self, messages, tools=None, *, model=None, max_tokens=None, on_text=None):
            del messages, tools, model, max_tokens
            if on_text is not None:
                on_text("a")
                on_text("b")
            return Reply(text="ab", tool_calls=[], model="m", usage=Usage())

        async def aclose(self) -> None:
            return None

    seen: list[str] = []
    wrapped = ModelCallLimiter(2).wrap(Streamer())
    reply = run(wrapped.call([{"role": "user", "content": "hi"}], on_text=seen.append))
    assert reply.text == "ab"
    assert seen == ["a", "b"]


def test_model_call_limiter_caps_concurrency_across_wrappers():
    from hx.gateway import ModelCallLimiter
    from hx.types import Reply, Usage

    class SlowGateway:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0
            self.calls = 0

        async def call(self, messages, tools=None, *, model=None, max_tokens=None):
            del messages, tools, max_tokens
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0.05)
                return Reply(text="ok", tool_calls=[], model=model or "m", usage=Usage())
            finally:
                self.active -= 1

        async def aclose(self) -> None:
            raise AssertionError("shared gateway must be closed by its owner")

    async def scenario():
        base = SlowGateway()
        limiter = ModelCallLimiter(limit=2)
        # Each worker gets its own wrapper but they share one global semaphore.
        wrappers = [limiter.wrap(base) for _ in range(3)]
        replies = await asyncio.gather(
            *(
                wrapper.call([{"role": "user", "content": str(i)}])
                for i, wrapper in enumerate(wrappers)
            )
        )
        assert [reply.text for reply in replies] == ["ok", "ok", "ok"]
        await wrappers[0].aclose()
        return base

    base = run(scenario())
    assert base.calls == 3
    assert base.max_active == 2
    assert base.active == 0


def test_model_call_limiter_global_cap_with_many_calls():
    from hx.gateway import ModelCallLimiter
    from hx.types import Reply, Usage

    class SlowGateway:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0

        async def call(self, messages, tools=None, *, model=None, max_tokens=None):
            del messages, tools, max_tokens
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(0.02)
                return Reply(text="ok", tool_calls=[], model=model or "m", usage=Usage())
            finally:
                self.active -= 1

    async def scenario():
        base = SlowGateway()
        limiter = ModelCallLimiter(limit=3)
        wrapped = limiter.wrap(base)
        await asyncio.gather(
            *(wrapped.call([{"role": "user", "content": str(i)}]) for i in range(9))
        )
        return base

    base = run(scenario())
    assert base.max_active == 3
