"""Append-only conversation context with usage accounting.

History is never rewritten: turns are only appended. That keeps the provider's
prompt cache warm on the stable prefix. Tool results are capped before they
enter the context, and a compact meter line is appended after each turn so the
model can see context size, cache share and cost.
"""

from __future__ import annotations

from typing import Any

from .cap import cap_text
from .types import Reply, Usage


class Context:
    def __init__(self, system_prompt: str, max_result_chars: int = 24_000) -> None:
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        self.max_result_chars = max_result_chars
        self.usage = Usage()
        self.calls = 0
        self.tool_results = 0
        self.pruned_chars = 0
        self.cache_violations = 0

    def append_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def append_system(self, text: str) -> None:
        self.messages.append({"role": "system", "content": text})

    def append_assistant(self, reply: Reply) -> None:
        message: dict[str, Any] = {"role": "assistant"}
        if reply.tool_calls:
            message["content"] = reply.text or None
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.raw_arguments},
                }
                for call in reply.tool_calls
            ]
        else:
            message["content"] = reply.text
        self.messages.append(message)

    def append_tool_result(self, call_id: str, text: str, hint: str = "") -> None:
        capped, omitted = cap_text(text, self.max_result_chars, hint)
        self.pruned_chars += omitted
        self.tool_results += 1
        self.messages.append({"role": "tool", "tool_call_id": call_id, "content": capped})

    def record_usage(self, usage: Usage) -> None:
        self.usage.add(usage)
        self.calls += 1

    def size_chars(self) -> int:
        total = 0
        for message in self.messages:
            content = message.get("content")
            if isinstance(content, str):
                total += len(content)
            tool_calls: list[dict[str, Any]] = message.get("tool_calls") or []
            for call in tool_calls:
                function: dict[str, Any] = call.get("function") or {}
                arguments: object = function.get("arguments")
                if isinstance(arguments, str):
                    total += len(arguments)
        return total

    def summary(self) -> str:
        total = self.size_chars()
        return f"messages={len(self.messages)} ctx_chars={total} pruned_chars={self.pruned_chars}"
