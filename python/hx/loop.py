"""The agent loop: model call -> parse tool calls -> run them via hxd -> repeat.

Independent tool calls from one model turn are executed concurrently. Tool
results are appended (capped) and a compact meter line follows each turn.
When the model stops calling tools, the verifier gate decides whether the run
is finished or the failures are fed back for another turn.
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .broker import BrokerError, BrokerHost
from .cap import cap_text
from .context import Context
from .format import (
    format_bash,
    format_broker_push,
    format_edit,
    format_error,
    format_read,
    format_repo_map,
    format_search,
)
from .gateway import GatewayError, ModelGateway
from .hxd import RpcError, ToolHost
from .models import (
    BashArgs,
    BrokerArgs,
    DelegateArgs,
    EditArgs,
    ReadArgs,
    SearchArgs,
    SkillArgs,
)
from .prompt import SUBAGENT_TOOLS, TOOLS, TOOLS_WITH_SKILLS
from .router import ModelRouter
from .skills import SkillError, Skills
from .telemetry import Telemetry
from .tools import KNOWN_TOOLS, ToolArgsError, parse_tool_arguments
from .types import Reply, RunResult, ToolCall, TurnMetrics, Usage
from .verifier import Verifier

OnEvent = Callable[[str], None]
OnDelta = Callable[[str], None]
OnTurn = Callable[[TurnMetrics], None]


@dataclass(slots=True)
class _ToolRun:
    text: str
    ok: bool
    hint: str = ""
    child: RunResult | None = None


class Harness:
    def __init__(
        self,
        gateway: ModelGateway,
        hxd: ToolHost,
        system_prompt: str,
        model: str | None = None,
        max_turns: int = 30,
        max_tokens: int | None = None,
        max_result_chars: int = 24_000,
        verifier: Verifier | None = None,
        telemetry: Telemetry | None = None,
        broker: BrokerHost | None = None,
        on_event: OnEvent | None = None,
        skills: Skills | None = None,
        allow_delegate: bool = True,
        tools: list[dict[str, Any]] | None = None,
        delegate_max_turns: int = 6,
        router: ModelRouter | None = None,
        on_delta: OnDelta | None = None,
        on_turn: OnTurn | None = None,
    ) -> None:
        self.gateway = gateway
        self.hxd = hxd
        self.system_prompt = system_prompt
        self.model = model
        self.router = router
        self.max_turns = max(1, max_turns)
        self.max_tokens = max_tokens
        self.max_result_chars = max_result_chars
        self.verifier = verifier
        self.telemetry = telemetry or Telemetry()
        self.broker = broker
        self.on_event = on_event
        self.on_delta = on_delta
        self.on_turn = on_turn
        self.skills = skills
        self.allow_delegate = allow_delegate
        if tools is None:
            tools = TOOLS_WITH_SKILLS if skills is not None else TOOLS
        self.tools = tools
        self._tool_names = frozenset(
            str(tool["function"]["name"]) for tool in self.tools if "function" in tool
        )
        self.delegate_max_turns = max(1, delegate_max_turns)

    def _event(self, text: str) -> None:
        if self.on_event is not None:
            self.on_event(text)

    async def run(self, task: str) -> RunResult:
        run_started = time.monotonic()
        if self.router is not None:
            self.router.reset()
        ctx = Context(self.system_prompt, self.max_result_chars)
        ctx.append_user(task)
        if self.skills is not None:
            index = self.skills.index_message()
            if index:
                ctx.append_system(index)
        last_text = ""
        tool_calls_total = 0
        tool_ms_total = 0
        cost_usd = 0.0
        model_turns: dict[str, int] = {}
        escalations = 0
        last_request: list[dict[str, Any]] | None = None

        for turn in range(1, self.max_turns + 1):
            started = time.monotonic()
            routed = self.router.pick() if self.router is not None else None
            requested_model = routed if routed is not None else self.model
            # The gateway receives a deep copy so a provider adapter cannot
            # mutate the append-only context; the runtime check verifies the
            # previous request is still an exact prefix of this one.
            request_messages = copy.deepcopy(ctx.messages)
            if last_request is not None and request_messages[: len(last_request)] != last_request:
                ctx.cache_violations += 1
                self.telemetry.record({"event": "cache_prefix_violation", "turn": turn})
                self._event("[cache] request prefix changed mid-session")
            last_request = copy.deepcopy(request_messages)
            try:
                if self.on_delta is not None:
                    reply = await self.gateway.call(
                        request_messages,
                        self.tools,
                        model=requested_model,
                        max_tokens=self.max_tokens,
                        on_text=self.on_delta,
                    )
                else:
                    reply = await self.gateway.call(
                        request_messages,
                        self.tools,
                        model=requested_model,
                        max_tokens=self.max_tokens,
                    )
            except GatewayError as exc:
                self._event(f"[turn {turn}] gateway error: {exc}")
                self.telemetry.record({"event": "error", "turn": turn, "message": str(exc)[:500]})
                return self._result(
                    False,
                    last_text,
                    f"gateway error: {exc}",
                    turn,
                    ctx,
                    tool_calls_total,
                    run_started,
                    tool_ms_total,
                    cost_usd,
                    model_turns,
                    escalations,
                )

            elapsed_ms = int((time.monotonic() - started) * 1000)
            turn_cost = self.telemetry.cost(reply.usage, model=requested_model or reply.model)
            cost_usd += turn_cost
            model_name = requested_model or reply.model or "unknown"
            model_turns[model_name] = model_turns.get(model_name, 0) + 1
            ctx.record_usage(reply.usage)
            ctx.append_assistant(reply)
            if reply.text:
                last_text = reply.text
            tool_calls_total += len(reply.tool_calls)
            meter = self._meter_line(ctx, reply, turn, elapsed_ms, turn_cost, cost_usd)

            self.telemetry.record(
                {
                    "event": "turn",
                    "turn": turn,
                    "requested_model": requested_model,
                    "model": reply.model,
                    "input_tokens": reply.usage.input_tokens,
                    "output_tokens": reply.usage.output_tokens,
                    "cached_tokens": reply.usage.cached_tokens,
                    "cached_share": round(reply.usage.cached_share, 4),
                    "tool_calls": [c.name for c in reply.tool_calls],
                    "elapsed_ms": elapsed_ms,
                    "turn_cost_usd": round(turn_cost, 6),
                    "context_chars": ctx.size_chars(),
                }
            )
            if self.on_turn is not None:
                self.on_turn(
                    TurnMetrics(
                        turn=turn,
                        model=model_name,
                        requested_model=requested_model,
                        usage=Usage(
                            input_tokens=reply.usage.input_tokens,
                            output_tokens=reply.usage.output_tokens,
                            cached_tokens=reply.usage.cached_tokens,
                        ),
                        cumulative=Usage(
                            input_tokens=ctx.usage.input_tokens,
                            output_tokens=ctx.usage.output_tokens,
                            cached_tokens=ctx.usage.cached_tokens,
                        ),
                        cost_usd=turn_cost,
                        total_cost_usd=cost_usd,
                        context_chars=ctx.size_chars(),
                        elapsed_ms=elapsed_ms,
                        tool_calls=tuple(call.name for call in reply.tool_calls),
                    )
                )

            if reply.tool_calls:
                names = ", ".join(c.name for c in reply.tool_calls)
                self._event(f"[turn {turn}] {len(reply.tool_calls)} tool call(s): {names}")
                tool_results = await asyncio.gather(
                    *(self._execute_tool(call, turn) for call in reply.tool_calls)
                )
                for call, (text, elapsed_ms, tool_run) in zip(
                    reply.tool_calls, tool_results, strict=True
                ):
                    ctx.append_tool_result(call.id, text, tool_run.hint)
                    tool_ms_total += elapsed_ms
                    child = tool_run.child
                    if child is not None:
                        ctx.record_usage(child.usage)
                        cost_usd += child.cost_usd
                        for name, count in child.model_turns.items():
                            model_turns[name] = model_turns.get(name, 0) + count
                        escalations += child.escalations
                ctx.append_system(meter)
                continue

            # No tool calls: this is a candidate final answer.
            if self.verifier is None:
                return self._result(
                    True,
                    reply.text or last_text,
                    "done",
                    turn,
                    ctx,
                    tool_calls_total,
                    run_started,
                    tool_ms_total,
                    cost_usd,
                    model_turns,
                    escalations,
                )

            gate = await self.verifier.check()
            self.telemetry.record({"event": "gate", "turn": turn, "passed": gate.passed})
            self._event(f"[turn {turn}] gate {'passed' if gate.passed else 'FAILED'}")
            if gate.passed:
                return self._result(
                    True,
                    reply.text or last_text,
                    "done",
                    turn,
                    ctx,
                    tool_calls_total,
                    run_started,
                    tool_ms_total,
                    cost_usd,
                    model_turns,
                    escalations,
                )

            feedback, _ = cap_text(gate.feedback, self.max_result_chars)
            # Feedback goes in as a user-role message: the model must act on
            # it, and it keeps the preceding prefix (assistant reply) intact.
            ctx.append_user(f"{feedback}\n{meter}")
            if self.router is not None and self.router.record_gate_failure():
                escalations += 1
                self.telemetry.record(
                    {
                        "event": "route",
                        "turn": turn,
                        "from": self.router.cheap,
                        "to": self.router.strong,
                        "reason": self.router.reason,
                    }
                )
                self._event(
                    f"[turn {turn}] router escalated to {self.router.strong} "
                    f"after {self.router.gate_failures} failed gate runs"
                )
            continue

        self._event(f"[gate] reached max_turns={self.max_turns} without passing")
        return self._result(
            False,
            last_text,
            "max_turns",
            self.max_turns,
            ctx,
            tool_calls_total,
            run_started,
            tool_ms_total,
            cost_usd,
            model_turns,
            escalations,
        )

    def _meter_line(
        self,
        ctx: Context,
        reply: Reply,
        turn: int,
        elapsed_ms: int,
        turn_cost: float,
        total_cost: float,
    ) -> str:
        return (
            f"[meter] turn={turn} ctx_chars={ctx.size_chars()} "
            f"in={reply.usage.input_tokens} out={reply.usage.output_tokens} "
            f"cached={reply.usage.cached_share * 100:.0f}% "
            f"turn_cost=${turn_cost:.4f} total_cost=${total_cost:.4f} "
            f"elapsed_ms={elapsed_ms}"
        )

    def _result(
        self,
        ok: bool,
        text: str,
        reason: str,
        turns: int,
        ctx: Context,
        tool_calls: int,
        run_started: float,
        tool_ms: int,
        cost_usd: float,
        model_turns: dict[str, int],
        escalations: int,
    ) -> RunResult:
        duration_ms = int((time.monotonic() - run_started) * 1000)
        context_chars = ctx.size_chars()
        turns_used = dict(model_turns)
        self.telemetry.record(
            {
                "event": "result",
                "ok": ok,
                "reason": reason,
                "turns": turns,
                "tool_calls": tool_calls,
                "duration_ms": duration_ms,
                "tool_ms": tool_ms,
                "input_tokens": ctx.usage.input_tokens,
                "output_tokens": ctx.usage.output_tokens,
                "cached_tokens": ctx.usage.cached_tokens,
                "cached_share": round(ctx.usage.cached_share, 4),
                "cost_usd": round(cost_usd, 6),
                "context_chars": context_chars,
                "pruned_chars": ctx.pruned_chars,
                "cache_violations": ctx.cache_violations,
                "model_turns": turns_used,
                "escalations": escalations,
            }
        )
        return RunResult(
            ok=ok,
            text=text,
            reason=reason,
            turns=turns,
            usage=ctx.usage,
            cost_usd=cost_usd,
            tool_calls=tool_calls,
            duration_ms=duration_ms,
            context_chars=context_chars,
            pruned_chars=ctx.pruned_chars,
            tool_ms=tool_ms,
            model_turns=turns_used,
            escalations=escalations,
        )

    async def _execute_tool(self, call: ToolCall, turn: int) -> tuple[str, int, _ToolRun]:
        """Run one tool call; return text, latency and the tool outcome."""
        started = time.monotonic()
        tool_run = await self._run_tool(call)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        event: dict[str, Any] = {
            "event": "tool",
            "turn": turn,
            "tool": call.name,
            "call_id": call.id,
            "ok": tool_run.ok,
            "duration_ms": elapsed_ms,
            "result_chars": len(tool_run.text),
        }
        child = tool_run.child
        if child is not None:
            event["subagent_input_tokens"] = child.usage.input_tokens
            event["subagent_output_tokens"] = child.usage.output_tokens
            event["subagent_cached_tokens"] = child.usage.cached_tokens
            event["subagent_cost_usd"] = round(child.cost_usd, 6)
        self.telemetry.record(event)
        return tool_run.text, elapsed_ms, tool_run

    async def _run_tool(self, call: ToolCall) -> _ToolRun:
        if call.error:
            return _ToolRun(format_error(call.error), False)
        if call.name not in self._tool_names and call.name in KNOWN_TOOLS:
            return _ToolRun(format_error(f"{call.name} is not available in this session"), False)
        try:
            args = parse_tool_arguments(call.name, call.raw_arguments)
        except ToolArgsError as exc:
            self._event(f"  {call.name}: invalid arguments: {exc}")
            return _ToolRun(format_error(str(exc)), False)

        try:
            if isinstance(args, ReadArgs):
                result = await self.hxd.read(args.path, args.start, args.end)
                self._event(
                    f"  read {args.path} "
                    f"({result.start_line}-{result.end_line} of {result.total_lines})"
                )
                return _ToolRun(format_read(result), True, f", full output at {result.path}")
            if isinstance(args, EditArgs):
                edit_result = await self.hxd.edit(args.path, args.old, args.new, args.replace_all)
                self._event(f"  edit {args.path} ({edit_result.replacements} replacement(s))")
                return _ToolRun(format_edit(edit_result), True)
            if isinstance(args, SearchArgs):
                if args.pattern is None:
                    map_result = await self.hxd.repo_map(
                        glob=args.glob,
                        path=args.path,
                        max_files=args.max_results,
                    )
                    self._event(
                        f"  repo map: {len(map_result.files)} file(s), "
                        f"{map_result.symbols} symbol(s)"
                    )
                    return _ToolRun(format_repo_map(map_result, args.glob, args.path), True)
                search_result = await self.hxd.search(
                    args.pattern,
                    args.glob,
                    args.path,
                    args.max_results,
                    args.case_sensitive,
                )
                self._event(
                    f"  search {args.pattern[:60]!r}: {len(search_result.matches)} match(es)"
                )
                return _ToolRun(
                    format_search(search_result, args.pattern, args.glob, args.path), True
                )
            if isinstance(args, BrokerArgs):
                if self.broker is None:
                    return _ToolRun(format_error("broker is not available in this session"), False)
                push = await self.broker.git_push(args.remote, args.branch)
                self._event(
                    f"  broker git_push {push.remote} {push.branch} -> exit {push.exit_code}"
                )
                return _ToolRun(format_broker_push(push), push.exit_code == 0)
            if isinstance(args, DelegateArgs):
                if not self.allow_delegate:
                    return _ToolRun(
                        format_error("delegate is not available in this session"), False
                    )
                self._event(f"  delegate: {args.task[:80]}")
                summary, child = await self._run_delegate(args.task)
                return _ToolRun(summary, True, child=child)
            if isinstance(args, SkillArgs):
                if self.skills is None:
                    return _ToolRun(format_error("no skills are available in this session"), False)
                try:
                    content = self.skills.load(args.name)
                except SkillError as exc:
                    return _ToolRun(format_error(str(exc)), False)
                self._event(f"  skill {args.name} loaded")
                return _ToolRun(f"skill {args.name} (trusted instructions):\n{content}", True)
            if isinstance(args, BashArgs):
                bash_result = await self.hxd.bash(args.cmd, args.cwd, args.timeout_ms)
                timeout_note = " TIMEOUT" if bash_result.timed_out else ""
                self._event(
                    f"  bash: {args.cmd[:80]} -> exit {bash_result.exit_code}{timeout_note}"
                )
                hint = (
                    ", full output at " + ", ".join(bash_result.output_files)
                    if bash_result.output_files
                    else ""
                )
                return _ToolRun(format_bash(bash_result), True, hint)
            return _ToolRun(format_error(f"unknown tool '{call.name}'"), False)
        except RpcError as exc:
            self._event(f"  {call.name}: {exc.message}")
            return _ToolRun(format_error(exc.message), False)
        except BrokerError as exc:
            self._event(f"  broker: {exc}")
            return _ToolRun(format_error(str(exc)), False)
        except Exception as exc:  # never let one bad tool call crash the whole run
            self._event(f"  {call.name}: internal error: {type(exc).__name__}: {exc}")
            return _ToolRun(
                format_error(f"internal error in {call.name}: {type(exc).__name__}: {exc}"),
                False,
            )

    async def _run_delegate(self, task: str) -> tuple[str, RunResult]:
        child_prompt = self.system_prompt + (
            "\n\nSub-agent mode: investigate using read, search and bash only. No verifier "
            "gate runs here; do not edit files, delegate or load skills. Return a concise "
            "summary (about 200 tokens), with file:line references when useful."
        )
        child_router = self.router.clone() if self.router is not None else None
        child = Harness(
            gateway=self.gateway,
            hxd=self.hxd,
            system_prompt=child_prompt,
            model=self.model,
            max_turns=self.delegate_max_turns,
            max_tokens=self.max_tokens,
            max_result_chars=self.max_result_chars,
            verifier=None,
            telemetry=self.telemetry.without_path(),
            broker=None,
            on_event=None,
            skills=None,
            allow_delegate=False,
            tools=SUBAGENT_TOOLS,
            delegate_max_turns=1,
            router=child_router,
        )
        result = await child.run(task)
        summary = result.text.strip() or f"(sub-agent ended: {result.reason})"
        capped, _ = cap_text(summary, 800)
        header = f"delegate {result.reason} turns={result.turns} tool_calls={result.tool_calls}\n"
        return header + capped, result
