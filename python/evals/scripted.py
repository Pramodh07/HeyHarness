"""Deterministic scripted model provider for offline eval runs and self-tests.

This is not a model-quality baseline. It follows each task's scripted tool plan
so the harness plumbing (hxd loop, capping, telemetry, verifier, cost
accounting) can be exercised without network access or an API key.

Usage is estimated from the serialized conversation messages, matching the
historical baseline accounting. Cache hits estimate the stable system-prompt
plus tool-schema prefix and only fire when the exact same prefix (same model,
same system prompt, same tools) was seen in an earlier call, so a fresh
sub-agent context or a strong-model escalation does not get a free hit.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from hx.types import Reply, ToolCall, Usage

from evals.models import ScriptedCall


class ScriptedGateway:
    def __init__(self, plan: list[list[ScriptedCall]], model: str = "scripted") -> None:
        self._plan = plan
        self._turn = 0
        self._seq = 0
        self.model = model
        self._seen_prefixes: set[tuple[str, str, str]] = set()

    async def call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> Reply:
        del max_tokens
        effective_model = model or self.model
        if self._turn < len(self._plan):
            calls: list[ToolCall] = []
            for step in self._plan[self._turn]:
                self._seq += 1
                calls.append(
                    ToolCall(
                        id=f"call_{self._seq}",
                        name=step.tool,
                        raw_arguments=json.dumps(step.args, ensure_ascii=False),
                    )
                )
            self._turn += 1
            text = ""
            finish_reason = "tool_calls"
        else:
            calls = []
            text = "Done."
            finish_reason = "stop"

        if text and on_text is not None:
            on_text(text)
        return Reply(
            text=text,
            tool_calls=calls,
            usage=_estimate_usage(
                messages, tools, text, calls, self._seen_prefixes, effective_model
            ),
            model=effective_model,
            finish_reason=finish_reason,
        )

    async def aclose(self) -> None:
        return None


def _estimate_usage(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    text: str,
    tool_calls: list[ToolCall],
    seen_prefixes: set[tuple[str, str, str]],
    model: str,
) -> Usage:
    serialized = json.dumps(messages, ensure_ascii=False)
    input_tokens = max(1, len(serialized) // 4)
    first = messages[0].get("content") if messages else ""
    system = first if isinstance(first, str) else ""
    tools_json = json.dumps(tools, ensure_ascii=False) if tools else ""
    # Cache namespaces are per model: a cheap-model prefix does not warm a
    # strong-model call after escalation.
    prefix_key = (model, system, tools_json)
    prefix_tokens = (len(system) + len(tools_json)) // 4
    cached_tokens = min(prefix_tokens, input_tokens) if prefix_key in seen_prefixes else 0
    seen_prefixes.add(prefix_key)
    output_chars = len(text) + sum(len(call.raw_arguments) + len(call.name) for call in tool_calls)
    return Usage(
        input_tokens=input_tokens,
        output_tokens=max(1, output_chars // 4),
        cached_tokens=cached_tokens,
    )
