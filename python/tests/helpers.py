"""Test doubles for the gateway, hxd client and verifier."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from hx.models import BashResult, EditResult, ReadResult, RepoMapResult, SearchResult
from hx.types import GateResult, Reply, ToolCall, Usage


def make_reply(
    text: str = "",
    calls: list[tuple[str, dict[str, Any]]] | None = None,
    *,
    usage: Usage | None = None,
) -> Reply:
    """Build a Reply with tool calls given as (name, arguments) pairs."""
    tool_calls: list[ToolCall] = []
    for index, (name, args) in enumerate(calls or []):
        raw = json.dumps(args)
        tool_calls.append(ToolCall(id=f"call_{index + 1}", name=name, raw_arguments=raw))
    return Reply(
        text=text,
        tool_calls=tool_calls,
        usage=usage or Usage(input_tokens=100, output_tokens=20, cached_tokens=40),
        model="fake-model",
    )


class FakeGateway:
    """Returns scripted replies (Reply objects or exceptions) and records requests."""

    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.requests: list[list[dict[str, Any]]] = []
        self.tools: list[list[dict[str, Any]] | None] = []
        self.models: list[str | None] = []
        self.streamed: list[bool] = []

    async def call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        on_text: Any = None,
    ) -> Reply:
        del max_tokens
        self.requests.append([dict(m) for m in messages])
        self.tools.append(tools)
        self.models.append(model)
        self.streamed.append(on_text is not None)
        if not self.replies:
            raise AssertionError("FakeGateway ran out of scripted replies")
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if on_text is not None and reply.text:
            on_text(reply.text)
        return reply

    async def aclose(self) -> None:
        pass


class FakeHxd:
    """In-memory hxd stand-in. `results` maps a method name to a dict or callable."""

    def __init__(self, results: dict[str, Any] | None = None, *, delay: float = 0.0) -> None:
        self.results = results or {}
        self.delay = delay
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.active = 0
        self.max_active = 0

    async def _run(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            result = self.results.get(method, {})
            if callable(result):
                result = result(params)
            if isinstance(result, BaseException):
                raise result
            return dict(result)
        finally:
            self.active -= 1

    async def read(self, path: str, start: int | None = None, end: int | None = None) -> ReadResult:
        params: dict[str, Any] = {"path": path}
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end
        return ReadResult.model_validate(await self._run("read", params))

    async def edit(self, path: str, old: str, new: str, replace_all: bool = False) -> EditResult:
        result = await self._run(
            "edit", {"path": path, "old": old, "new": new, "replace_all": replace_all}
        )
        return EditResult.model_validate(result)

    async def bash(
        self, cmd: str, cwd: str | None = None, timeout_ms: int | None = None
    ) -> BashResult:
        result = await self._run("bash", {"cmd": cmd, "cwd": cwd, "timeout_ms": timeout_ms})
        return BashResult.model_validate(result)

    async def search(
        self,
        pattern: str,
        glob: str | None = None,
        path: str | None = None,
        max_results: int | None = None,
        case_sensitive: bool = False,
    ) -> SearchResult:
        params: dict[str, Any] = {"pattern": pattern, "glob": glob, "path": path}
        if max_results is not None:
            params["max_results"] = max_results
        if case_sensitive:
            params["case_sensitive"] = True
        return SearchResult.model_validate(await self._run("search", params))

    async def repo_map(
        self,
        glob: str | None = None,
        path: str | None = None,
        max_files: int | None = None,
        max_symbols: int | None = None,
    ) -> RepoMapResult:
        params: dict[str, Any] = {
            "glob": glob,
            "path": path,
            "max_files": max_files,
            "max_symbols": max_symbols,
        }
        return RepoMapResult.model_validate(await self._run("repo_map", params))


class FakeVerifier:
    def __init__(self, results: list[GateResult]) -> None:
        self.results = list(results)
        self.checks = 0

    async def check(self) -> GateResult:
        self.checks += 1
        if not self.results:
            raise AssertionError("FakeVerifier ran out of scripted results")
        return self.results.pop(0)
