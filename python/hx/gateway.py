"""Model gateway for any OpenAI-compatible Chat Completions endpoint.

Handles request shaping, response parsing (text + tool calls + usage) and
retries with exponential backoff and jitter on 429/5xx/transport errors.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from .types import Reply, ToolCall, Usage

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class GatewayError(RuntimeError):
    """The model call failed after retries or returned an unusable response."""


class ModelGateway(Protocol):
    """Anything the agent loop can call to get the next model reply."""

    async def call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> Reply: ...


class ModelCallLimiter:
    """A global cap on concurrent model requests shared across workers."""

    def __init__(self, limit: int = 4) -> None:
        self.limit = max(1, limit)
        self._semaphore = asyncio.Semaphore(self.limit)

    def wrap(self, gateway: ModelGateway) -> LimitedGateway:
        return LimitedGateway(gateway, self._semaphore)


class LimitedGateway:
    """A gateway wrapper that acquires a shared semaphore around each call."""

    def __init__(self, gateway: ModelGateway, semaphore: asyncio.Semaphore) -> None:
        self.gateway = gateway
        self._semaphore = semaphore

    async def call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> Reply:
        async with self._semaphore:
            if on_text is None:
                return await self.gateway.call(messages, tools, model=model, max_tokens=max_tokens)
            return await self.gateway.call(
                messages, tools, model=model, max_tokens=max_tokens, on_text=on_text
            )

    async def aclose(self) -> None:
        # The wrapped gateway is owned by the caller and may be shared.
        return None


@dataclass(slots=True)
class GatewayConfig:
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    max_tokens: int | None = None
    timeout_s: float = 180.0
    max_retries: int = 5


def _content_text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    # Some servers return content as a list of parts.
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text: object = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(content)


def _parse_tool_call(raw_call: object, index: int) -> ToolCall | None:
    if not isinstance(raw_call, dict):
        return None
    function: object = raw_call.get("function")
    if not isinstance(function, dict):
        return None
    name: object = function.get("name")
    if not isinstance(name, str) or not name:
        return None
    raw: object = function.get("arguments")
    arguments = raw if isinstance(raw, str) else json.dumps(raw if raw is not None else {})
    raw_id: object = raw_call.get("id")
    call_id = raw_id if isinstance(raw_id, str) and raw_id else f"call_{index}"
    call = ToolCall(id=call_id, name=name, raw_arguments=arguments)
    try:
        parsed: object = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError as exc:
        call.error = f"arguments are not valid JSON: {exc}"
    else:
        if not isinstance(parsed, dict):
            call.error = "arguments must be a JSON object"
    return call


def _parse_usage(data: dict[str, Any]) -> Usage:
    usage_raw: object = data.get("usage")
    usage: dict[str, Any] = usage_raw if isinstance(usage_raw, dict) else {}
    details_raw: object = usage.get("prompt_tokens_details")
    details: dict[str, Any] = details_raw if isinstance(details_raw, dict) else {}
    cached: object = details.get("cached_tokens")
    if cached is None:
        # DeepSeek and some other compatible servers use this field name.
        cached = usage.get("prompt_cache_hit_tokens", 0)
    return Usage(
        input_tokens=int(usage.get("prompt_tokens") or 0),
        output_tokens=int(usage.get("completion_tokens") or 0),
        cached_tokens=int(cached or 0) if isinstance(cached, (int, float, str)) else 0,
    )


def parse_completion(data: dict[str, Any], model_fallback: str = "") -> Reply:
    """Turn a Chat Completions response body into a `Reply`."""
    choices_raw: object = data.get("choices")
    if not isinstance(choices_raw, list) or not choices_raw:
        raise GatewayError(f"provider returned no choices: {str(data)[:300]}")
    first: object = choices_raw[0]
    choice: dict[str, Any] = first if isinstance(first, dict) else {}
    message_raw: object = choice.get("message")
    message: dict[str, Any] = message_raw if isinstance(message_raw, dict) else {}
    text = _content_text(message.get("content"))

    tool_calls: list[ToolCall] = []
    raw_calls: object = message.get("tool_calls")
    if isinstance(raw_calls, list):
        for index, raw_call in enumerate(raw_calls):
            parsed_call = _parse_tool_call(raw_call, index)
            if parsed_call is not None:
                tool_calls.append(parsed_call)

    usage_obj = _parse_usage(data)
    model_raw: object = data.get("model")
    model = model_raw if isinstance(model_raw, str) and model_raw else model_fallback
    finish_raw: object = choice.get("finish_reason")
    finish_reason = finish_raw if isinstance(finish_raw, str) else None
    return Reply(
        text=text,
        tool_calls=tool_calls,
        usage=usage_obj,
        model=model,
        finish_reason=finish_reason,
    )


async def _parse_sse_stream(
    resp: httpx.Response,
    model_fallback: str,
    on_text: Callable[[str], None],
) -> Reply:
    """Consume an OpenAI-style SSE stream and return one completed `Reply`."""
    text_parts: list[str] = []
    tool_state: dict[int, dict[str, str]] = {}
    usage = Usage()
    model = model_fallback
    finish_reason: str | None = None
    saw_data = False
    async for raw_line in resp.aiter_lines():
        line = raw_line.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == "[DONE]":
            break
        try:
            obj: object = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise GatewayError(f"provider sent invalid stream chunk: {exc}") from None
        if not isinstance(obj, dict):
            raise GatewayError("provider sent a non-object stream chunk")
        saw_data = True
        error = obj.get("error")
        if error:
            detail = error.get("message") if isinstance(error, dict) else None
            raise GatewayError(f"provider stream error: {str(detail or error)[:500]}")
        model_raw = obj.get("model")
        if isinstance(model_raw, str) and model_raw:
            model = model_raw
        if isinstance(obj.get("usage"), dict):
            usage = _parse_usage(obj)
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        first: object = choices[0]
        choice: dict[str, Any] = first if isinstance(first, dict) else {}
        delta_raw = choice.get("delta")
        if isinstance(delta_raw, dict):
            delta = delta_raw
        else:
            message_raw = choice.get("message")
            delta = message_raw if isinstance(message_raw, dict) else {}
        text = _content_text(delta.get("content"))
        if text:
            text_parts.append(text)
            on_text(text)
        streamed_calls = delta.get("tool_calls")
        if isinstance(streamed_calls, list):
            for position, raw_call in enumerate(streamed_calls):
                if not isinstance(raw_call, dict):
                    continue
                raw_index = raw_call.get("index")
                index = (
                    raw_index
                    if isinstance(raw_index, int) and not isinstance(raw_index, bool)
                    else position
                )
                state = tool_state.setdefault(index, {"id": "", "name": "", "arguments": ""})
                call_id = raw_call.get("id")
                if isinstance(call_id, str) and call_id:
                    state["id"] = call_id
                function = raw_call.get("function")
                if isinstance(function, dict):
                    name = function.get("name")
                    if isinstance(name, str):
                        state["name"] += name
                    arguments = function.get("arguments")
                    if isinstance(arguments, str):
                        state["arguments"] += arguments
                    elif isinstance(arguments, (dict, list)):
                        state["arguments"] += json.dumps(arguments)
        finish_raw = choice.get("finish_reason")
        if isinstance(finish_raw, str) and finish_raw:
            finish_reason = finish_raw
    if not saw_data:
        raise GatewayError("provider returned an empty stream")
    tool_calls: list[ToolCall] = []
    for index in sorted(tool_state):
        state = tool_state[index]
        if not state["name"]:
            continue
        assembled_call: dict[str, Any] = {
            "function": {
                "name": state["name"],
                "arguments": state["arguments"] or "{}",
            }
        }
        if state["id"]:
            assembled_call["id"] = state["id"]
        parsed_call = _parse_tool_call(assembled_call, index)
        if parsed_call is not None:
            tool_calls.append(parsed_call)
    return Reply(
        text="".join(text_parts),
        tool_calls=tool_calls,
        usage=usage,
        model=model,
        finish_reason=finish_reason,
    )


def backoff_delay(attempt: int, retry_after: str | None = None) -> float:
    """Seconds to wait before retry number `attempt` (0-based)."""
    if retry_after is not None:
        try:
            requested = float(retry_after)
        except ValueError:
            pass
        else:
            return min(30.0, max(0.0, requested))
    base = min(30.0, 0.5 * (2**attempt))
    return base + random.uniform(0.0, base * 0.25)


class OpenAICompatGateway:
    """Async gateway with retry/backoff. `client` may be injected for tests."""

    def __init__(self, config: GatewayConfig, client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(
                base_url=config.base_url.rstrip("/") + "/",
                timeout=config.timeout_s,
            )
        self._client = client

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    async def call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> Reply:
        model = model or self.config.model
        body: dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        limit = max_tokens if max_tokens is not None else self.config.max_tokens
        if limit is not None:
            body["max_tokens"] = limit
        if on_text is not None:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
            return await self._stream_call(body, model, on_text)

        attempts = self.config.max_retries + 1
        last_error = "no attempt made"
        for attempt in range(attempts):
            try:
                resp = await self._client.post(
                    "chat/completions", json=body, headers=self._headers()
                )
            except httpx.TransportError as exc:
                last_error = f"transport error: {exc}"
                if attempt + 1 < attempts:
                    await asyncio.sleep(backoff_delay(attempt))
                    continue
                break
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise GatewayError(f"provider returned invalid JSON: {exc}") from None
                if not isinstance(data, dict):
                    raise GatewayError("provider returned a non-object JSON body")
                return parse_completion(data, model)
            if resp.status_code in RETRYABLE_STATUS and attempt + 1 < attempts:
                last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                await asyncio.sleep(backoff_delay(attempt, resp.headers.get("retry-after")))
                continue
            raise GatewayError(f"provider returned HTTP {resp.status_code}: {resp.text[:500]}")
        raise GatewayError(
            f"provider call failed after {attempts} attempts; last error: {last_error}"
        )

    async def _stream_call(
        self,
        body: dict[str, Any],
        model: str,
        on_text: Callable[[str], None],
    ) -> Reply:
        attempts = self.config.max_retries + 1
        last_error = "no attempt made"
        headers = self._headers()
        headers["Accept"] = "text/event-stream"
        for attempt in range(attempts):
            emitted = False

            def emit(chunk: str) -> None:
                nonlocal emitted
                emitted = True
                on_text(chunk)

            try:
                async with self._client.stream(
                    "POST", "chat/completions", json=body, headers=headers
                ) as resp:
                    if resp.status_code == 200:
                        return await _parse_sse_stream(resp, model, emit)
                    response_text = (await resp.aread()).decode("utf-8", "replace")
                    if resp.status_code in RETRYABLE_STATUS and attempt + 1 < attempts:
                        last_error = f"HTTP {resp.status_code}: {response_text[:300]}"
                        await asyncio.sleep(backoff_delay(attempt, resp.headers.get("retry-after")))
                        continue
                    raise GatewayError(
                        f"provider returned HTTP {resp.status_code}: {response_text[:500]}"
                    )
            except httpx.TransportError as exc:
                if emitted:
                    raise GatewayError(f"stream interrupted after partial output: {exc}") from None
                last_error = f"transport error: {exc}"
                if attempt + 1 < attempts:
                    await asyncio.sleep(backoff_delay(attempt))
                    continue
                break
        raise GatewayError(
            f"provider call failed after {attempts} attempts; last error: {last_error}"
        )
