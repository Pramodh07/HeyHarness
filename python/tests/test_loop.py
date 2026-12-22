"""Agent-loop tests using scripted gateways and in-memory hxd stand-ins."""

from __future__ import annotations

import asyncio
import json
import time

from helpers import FakeGateway, FakeHxd, FakeVerifier, make_reply
from hx.broker import BrokerError, PushResult
from hx.gateway import GatewayError
from hx.hxd import RpcError
from hx.loop import Harness
from hx.types import GateResult


def run(coro):
    return asyncio.run(coro)


def make_harness(gateway, hxd, **kwargs) -> Harness:
    kwargs.setdefault("system_prompt", "SYS")
    return Harness(gateway=gateway, hxd=hxd, **kwargs)


def test_tool_calls_roundtrip_and_final_text():
    gw = FakeGateway(
        [
            make_reply(calls=[("read", {"path": "a.txt"})]),
            make_reply("All done."),
        ]
    )
    hxd = FakeHxd(
        {
            "read": {
                "path": "a.txt",
                "content": "     1| hello\n",
                "start_line": 1,
                "end_line": 1,
                "total_lines": 1,
            }
        }
    )
    events: list[str] = []
    result = run(make_harness(gw, hxd, on_event=events.append).run("do it"))

    assert result.ok and result.reason == "done"
    assert result.text == "All done."
    assert result.turns == 2
    assert result.tool_calls == 1
    assert hxd.calls == [("read", {"path": "a.txt"})]
    # Second request must contain the tool result appended after the assistant turn.
    second = gw.requests[1]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "tool", "system"]
    assert second[3] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "a.txt (lines 1-1 of 1)\n     1| hello\n",
    }
    assert second[4]["content"].startswith("[meter] turn=1 ")
    assert any("1 tool call(s): read" in e for e in events)


def test_parallel_tool_calls_run_concurrently():
    gw = FakeGateway(
        [
            make_reply(calls=[("bash", {"cmd": "sleep 0.15"}), ("bash", {"cmd": "sleep 0.15"})]),
            make_reply("done"),
        ]
    )
    hxd = FakeHxd(
        {"bash": {"exit_code": 0, "timed_out": False, "duration_ms": 1, "stdout": ""}}, delay=0.15
    )
    started = time.monotonic()
    result = run(make_harness(gw, hxd).run("parallel"))
    elapsed = time.monotonic() - started
    assert result.ok
    assert hxd.max_active == 2, "tool calls did not overlap"
    assert elapsed < 0.28, f"tool calls ran sequentially ({elapsed:.2f}s)"
    # Results are appended in the original call order.
    tool_msgs = [m for m in gw.requests[1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_1", "call_2"]


def test_verifier_gate_blocks_finish_until_it_passes():
    gw = FakeGateway(
        [
            make_reply("I think it's done."),
            make_reply(calls=[("edit", {"path": "a.txt", "old": "bug", "new": "fixed"})]),
            make_reply("Fixed now."),
        ]
    )
    hxd = FakeHxd({"edit": {"path": "a.txt", "replacements": 1, "bytes": 12}})
    verifier = FakeVerifier(
        [
            GateResult(False, "Verification gate `check` failed.\nexit_code=1"),
            GateResult(True, ""),
        ]
    )
    result = run(make_harness(gw, hxd, verifier=verifier).run("fix the bug"))

    assert result.ok and result.reason == "done"
    assert result.text == "Fixed now."
    assert verifier.checks == 2
    assert result.turns == 3
    # The failed gate feedback was fed back as a user message before turn 2.
    second = gw.requests[1]
    assert second[-1]["role"] == "user"
    assert "Verification gate `check` failed" in second[-1]["content"]
    assert "[meter]" in second[-1]["content"]
    assert hxd.calls == [
        ("edit", {"path": "a.txt", "old": "bug", "new": "fixed", "replace_all": False})
    ]


def test_gate_feedback_is_capped():
    gw = FakeGateway([make_reply("done"), make_reply("ok")])
    verifier = FakeVerifier([GateResult(False, "X" * 5000), GateResult(True, "")])
    result = run(make_harness(gw, FakeHxd(), verifier=verifier, max_result_chars=200).run("t"))
    assert result.ok
    last_user = gw.requests[1][-1]["content"]
    assert "chars (no line breaks) omitted" in last_user
    assert len(last_user) < 500


def test_bad_arguments_and_unknown_tools_become_error_results():
    gw = FakeGateway(
        [
            make_reply(
                calls=[
                    ("read", {"wrong": "key"}),
                    ("delete_everything", {"path": "/"}),
                    ("bash", {"cmd": "ls", "timeout_ms": 0}),
                ]
            ),
            make_reply("sorry"),
        ]
    )
    hxd = FakeHxd()
    result = run(make_harness(gw, hxd).run("oops"))
    assert result.ok
    assert hxd.calls == [], "invalid calls must never reach hxd"
    tool_msgs = [m for m in gw.requests[1] if m["role"] == "tool"]
    assert len(tool_msgs) == 3
    assert all(m["content"].startswith("ERROR: ") for m in tool_msgs)
    assert "unknown tool 'delete_everything'" in tool_msgs[1]["content"]


def test_tool_call_with_parse_error_is_reported_without_execution():
    reply = make_reply(calls=[("read", {"path": "a"})])
    reply.tool_calls[0].error = "arguments are not valid JSON: boom"
    gw = FakeGateway([reply, make_reply("ok")])
    hxd = FakeHxd()
    run(make_harness(gw, hxd).run("t"))
    assert hxd.calls == []
    tool_msg = [m for m in gw.requests[1] if m["role"] == "tool"][0]
    assert "arguments are not valid JSON" in tool_msg["content"]


def test_hxd_rpc_error_is_returned_to_the_model():
    gw = FakeGateway(
        [
            make_reply(calls=[("read", {"path": "../secret"})]),
            make_reply(calls=[("bash", {"cmd": "make test"})]),
            make_reply("giving up gracefully"),
        ]
    )
    hxd = FakeHxd(
        {
            "read": RpcError(-32001, "path resolves outside the workspace: ../secret"),
            "bash": {
                "exit_code": 2,
                "timed_out": False,
                "duration_ms": 5,
                "stdout": "",
                "stderr": "failed\n",
            },
        }
    )
    result = run(make_harness(gw, hxd).run("t"))
    assert result.ok
    tool_msgs = [m for m in gw.requests[1] if m["role"] == "tool"]
    assert tool_msgs[0]["content"] == "ERROR: path resolves outside the workspace: ../secret"
    # After the failed read the loop kept going and executed bash.
    tool_msgs = [m for m in gw.requests[2] if m["role"] == "tool"]
    assert "exit_code=2" in tool_msgs[-1]["content"]


def test_unexpected_tool_exception_becomes_an_error_result():
    gw = FakeGateway(
        [
            make_reply(calls=[("read", {"path": "a"})]),
            make_reply("recovered"),
        ]
    )
    hxd = FakeHxd({"read": ValueError("unexpected shape")})
    result = run(make_harness(gw, hxd).run("t"))
    assert result.ok
    assert result.text == "recovered"
    tool_msg = [m for m in gw.requests[1] if m["role"] == "tool"][0]
    assert tool_msg["content"].startswith("ERROR: internal error in read: ValueError")


def test_max_turns_exits_with_failure():
    replies = [make_reply(calls=[("read", {"path": "a"})]) for _ in range(5)]
    gw = FakeGateway(replies)
    hxd = FakeHxd({"read": {"path": "a", "content": "", "total_lines": 0}})
    result = run(make_harness(gw, hxd, max_turns=3).run("loop forever"))
    assert not result.ok
    assert result.reason == "max_turns"
    assert result.turns == 3
    assert len(gw.requests) == 3


def test_gateway_error_ends_the_run_cleanly():
    gw = FakeGateway([GatewayError("provider returned HTTP 500: boom")])
    result = run(make_harness(gw, FakeHxd()).run("t"))
    assert not result.ok
    assert result.reason.startswith("gateway error")
    assert "HTTP 500" in result.reason


def test_loop_streams_deltas_and_emits_cumulative_turn_metrics():
    gw = FakeGateway(
        [
            make_reply(calls=[("read", {"path": "a"})]),
            make_reply("All done."),
        ]
    )
    hxd = FakeHxd(
        {
            "read": {
                "path": "a",
                "content": "x",
                "start_line": 1,
                "end_line": 1,
                "total_lines": 1,
            }
        }
    )
    deltas: list[str] = []
    turns: list[object] = []
    result = run(make_harness(gw, hxd, on_delta=deltas.append, on_turn=turns.append).run("t"))
    assert result.ok
    assert gw.streamed == [True, True]
    assert deltas == ["All done."]
    assert len(turns) == 2
    first = turns[0]
    second = turns[1]
    assert (first.turn, first.model, first.requested_model) == (1, "fake-model", None)
    assert first.usage.input_tokens == 100
    assert first.cumulative.input_tokens == 100
    assert first.tool_calls == ("read",)
    assert first.context_chars > 0
    assert first.total_cost_usd == 0.0
    assert (second.turn, second.model) == (2, "fake-model")
    assert second.usage.input_tokens == 100
    assert second.cumulative.input_tokens == 200
    assert second.cumulative.output_tokens == 40
    assert second.cumulative.cached_tokens == 80
    assert second.tool_calls == ()


def test_loop_does_not_stream_delegate_child_text_to_parent_ui():
    gw = FakeGateway(
        [
            make_reply(calls=[("delegate", {"task": "look"})]),
            make_reply("child summary"),
            make_reply("parent done"),
        ]
    )
    deltas: list[str] = []
    turns: list[object] = []
    result = run(make_harness(gw, FakeHxd(), on_delta=deltas.append, on_turn=turns.append).run("t"))
    assert result.ok
    # Parent turn with tool calls has no text; the child and final parent turn stream only
    # through whichever harness owns the callback. The child must not call the parent UI.
    assert gw.streamed == [True, False, True]
    assert deltas == ["parent done"]
    assert len(turns) == 2
    assert all(turn.model == "fake-model" for turn in turns)


def test_usage_and_cost_accumulate_across_turns():
    from hx.telemetry import Telemetry

    gw = FakeGateway(
        [
            make_reply(calls=[("read", {"path": "a"})]),
            make_reply("done"),
        ]
    )
    hxd = FakeHxd(
        {"read": {"path": "a", "content": "x", "total_lines": 1, "start_line": 1, "end_line": 1}}
    )
    tel = Telemetry(path=None, price_in_per_mtok=2.0, price_out_per_mtok=8.0)
    result = run(make_harness(gw, hxd, telemetry=tel).run("t"))
    # Two replies of (100 in, 20 out, 40 cached): 60*2 + 40*0.2 + 20*8 = 288 micro-USD each.
    assert result.usage.input_tokens == 200
    assert result.usage.output_tokens == 40
    assert result.usage.cached_tokens == 80
    assert abs(result.cost_usd - 0.000576) < 1e-9


def test_telemetry_writes_jsonl(tmp_path):
    from hx.telemetry import Telemetry

    path = tmp_path / "t.jsonl"
    gw = FakeGateway([make_reply("done")])
    result = run(make_harness(gw, FakeHxd(), telemetry=Telemetry(path)).run("t"))
    assert result.ok
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    events = [line for line in lines]
    assert '"event": "turn"' in events[0]
    assert '"event": "result"' in events[1]
    assert '"ok": true' in events[1]


def test_telemetry_records_tool_latency_wall_time_and_context(tmp_path):
    from hx.telemetry import Telemetry

    path = tmp_path / "t.jsonl"
    gw = FakeGateway([make_reply(calls=[("read", {"path": "a"})]), make_reply("done")])
    hxd = FakeHxd(
        {"read": {"path": "a", "content": "x", "total_lines": 1, "start_line": 1, "end_line": 1}}
    )
    harness = make_harness(
        gw, hxd, telemetry=Telemetry(path, price_in_per_mtok=2.0, price_out_per_mtok=8.0)
    )
    result = run(harness.run("t"))
    assert result.ok
    assert result.duration_ms >= 0
    assert result.context_chars > 0
    assert result.tool_ms >= 0
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    tool_events = [e for e in events if e["event"] == "tool"]
    assert len(tool_events) == 1
    assert tool_events[0]["tool"] == "read"
    assert tool_events[0]["call_id"] == "call_1"
    assert tool_events[0]["ok"] is True
    assert tool_events[0]["duration_ms"] >= 0
    assert tool_events[0]["result_chars"] > 0
    final = events[-1]
    assert final["event"] == "result"
    assert final["duration_ms"] >= 0
    assert final["context_chars"] == result.context_chars
    assert final["pruned_chars"] == 0
    assert final["cached_share"] == 0.4
    assert final["cost_usd"] > 0


def test_telemetry_failure_never_breaks_a_run(tmp_path):
    from hx.telemetry import Telemetry

    # A directory where a file is expected makes every write fail with OSError.
    bad_path = tmp_path / "is_a_dir"
    bad_path.mkdir()
    gw = FakeGateway([make_reply("done")])
    result = run(make_harness(gw, FakeHxd(), telemetry=Telemetry(bad_path)).run("t"))
    assert result.ok


def test_meter_reports_cache_share_and_context_size():
    gw = FakeGateway([make_reply(calls=[("read", {"path": "a"})]), make_reply("done")])
    hxd = FakeHxd(
        {"read": {"path": "a", "content": "x", "total_lines": 1, "start_line": 1, "end_line": 1}}
    )
    run(make_harness(gw, hxd).run("t"))
    meter = [m for m in gw.requests[1] if m["role"] == "system"][-1]["content"]
    assert "cached=40%" in meter
    assert "in=100 out=20" in meter
    assert "ctx_chars=" in meter
    assert "turn_cost=$" in meter
    assert "total_cost=$" in meter


def test_broker_tool_dispatches_git_push():
    class FakeBroker:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        async def git_push(self, remote: str = "origin", branch: str | None = None) -> PushResult:
            self.calls.append((remote, branch))
            return PushResult(remote=remote, branch=branch or "main", exit_code=0, output="pushed")

    broker = FakeBroker()
    gw = FakeGateway(
        [
            make_reply(calls=[("broker", {"action": "git_push", "branch": "main"})]),
            make_reply("Pushed."),
        ]
    )
    harness = make_harness(gw, FakeHxd(), broker=broker)
    result = run(harness.run("push it"))
    assert result.ok
    assert result.tool_calls == 1
    assert broker.calls == [("origin", "main")]
    tool_messages = [m for m in gw.requests[1] if m["role"] == "tool"]
    assert len(tool_messages) == 1
    assert "broker git_push origin main: exit_code=0" in tool_messages[0]["content"]
    assert "pushed" in tool_messages[0]["content"]


def test_search_tool_dispatches_text_search_and_repo_map():
    gw = FakeGateway(
        [
            make_reply(
                calls=[
                    ("search", {"pattern": "needle", "glob": "*.py", "max_results": 5}),
                    ("search", {"glob": "*.py"}),
                ]
            ),
            make_reply("Found it."),
        ]
    )
    hxd = FakeHxd(
        {
            "search": {
                "matches": [{"path": "src/a.py", "line": 2, "text": "needle here"}],
                "files_scanned": 3,
                "truncated": False,
            },
            "repo_map": {
                "files": [
                    {
                        "path": "src/a.py",
                        "symbols": [{"line": 1, "kind": "def", "name": "run"}],
                    }
                ],
                "files_scanned": 5,
                "symbols": 1,
                "truncated": False,
            },
        }
    )
    result = run(make_harness(gw, hxd).run("find it"))
    assert result.ok
    assert hxd.calls[0][0] == "search"
    assert hxd.calls[0][1]["pattern"] == "needle"
    assert hxd.calls[0][1]["glob"] == "*.py"
    assert hxd.calls[1][0] == "repo_map"
    assert hxd.calls[1][1]["max_files"] is None
    tool_msgs = [m for m in gw.requests[1] if m["role"] == "tool"]
    assert tool_msgs[0]["content"] == (
        'search "needle" (glob=*.py): 1 match(es) in 3 file(s)\nsrc/a.py:2: needle here'
    )
    assert tool_msgs[1]["content"] == (
        "repo map (glob=*.py): 1 file(s), 1 symbol(s) in 5 scanned\nsrc/a.py: def run:1"
    )


def test_delegate_runs_a_fresh_restricted_child_and_folds_usage():
    gw = FakeGateway(
        [
            make_reply(calls=[("delegate", {"task": "find where the bug is"})]),
            make_reply(calls=[("read", {"path": "a.txt"})]),
            make_reply("Summary: bug is at a.txt:1."),
            make_reply("Fixed based on the summary."),
        ]
    )
    hxd = FakeHxd(
        {
            "read": {
                "path": "a.txt",
                "content": "     1| bug\n",
                "start_line": 1,
                "end_line": 1,
                "total_lines": 1,
            }
        }
    )
    result = run(make_harness(gw, hxd).run("investigate"))

    assert result.ok
    assert result.text == "Fixed based on the summary."
    assert result.turns == 2
    assert result.tool_calls == 1
    # Parent and child model calls are all in the result usage.
    assert result.usage.input_tokens == 400
    assert result.usage.output_tokens == 80
    assert result.usage.cached_tokens == 160

    parent_tools = [t["function"]["name"] for t in gw.tools[0] or []]
    child_tools = [t["function"]["name"] for t in gw.tools[1] or []]
    assert parent_tools == ["read", "edit", "search", "bash", "delegate", "broker"]
    assert child_tools == ["read", "search", "bash"]
    assert gw.tools[3] is gw.tools[0], "parent tool list must stay byte-stable"

    tool_msgs = [m for m in gw.requests[3] if m["role"] == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["content"].startswith("delegate done turns=2 tool_calls=1\n")
    assert "Summary: bug is at a.txt:1." in tool_msgs[0]["content"]
    assert "read a.txt" not in tool_msgs[0]["content"]


def test_delegate_child_cannot_call_edit_even_if_the_model_asks():
    gw = FakeGateway(
        [
            make_reply(calls=[("delegate", {"task": "change it"})]),
            make_reply(calls=[("edit", {"path": "a.txt", "old": "x", "new": "y"})]),
            make_reply("Sub-agent summary."),
            make_reply("Parent done."),
        ]
    )
    hxd = FakeHxd()
    result = run(make_harness(gw, hxd).run("t"))

    assert result.ok
    child_tools = [t["function"]["name"] for t in gw.tools[1] or []]
    assert child_tools == ["read", "search", "bash"]
    # The edit call was rejected before it reached hxd.
    assert all(method != "edit" for method, _params in hxd.calls)
    child_error = [m for m in gw.requests[2] if m["role"] == "tool"][0]["content"]
    assert child_error == "ERROR: edit is not available in this session"
    parent_result = [m for m in gw.requests[3] if m["role"] == "tool"][0]["content"]
    assert "Sub-agent summary." in parent_result


def test_delegate_can_be_disabled():
    gw = FakeGateway(
        [
            make_reply(calls=[("delegate", {"task": "look"})]),
            make_reply("ok"),
        ]
    )
    result = run(make_harness(gw, FakeHxd(), allow_delegate=False).run("t"))
    assert result.ok
    tool_msg = [m for m in gw.requests[1] if m["role"] == "tool"][0]
    assert tool_msg["content"] == "ERROR: delegate is not available in this session"


def test_skills_are_indexed_in_context_and_loaded_on_request(tmp_path):
    from hx.prompt import tools_for_session
    from hx.skills import Skills

    skill_dir = tmp_path / ".opencode" / "skills" / "review"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review changes carefully\n---\nReview body.\n",
        encoding="utf-8",
    )
    skills = Skills.discover(tmp_path)
    gw = FakeGateway(
        [
            make_reply(calls=[("skill", {"name": "review"})]),
            make_reply("done"),
        ]
    )
    harness = Harness(
        gateway=gw,
        hxd=FakeHxd(),
        system_prompt="SYS",
        skills=skills,
        tools=tools_for_session(bool(skills)),
    )
    result = run(harness.run("review my change"))

    assert result.ok
    assert gw.requests[0][1] == {"role": "user", "content": "review my change"}
    assert gw.requests[0][2]["role"] == "system"
    assert gw.requests[0][2]["content"].startswith("Skills (load with the skill tool):")
    assert "review: Review changes carefully" in gw.requests[0][2]["content"]
    skill_tools = [t["function"]["name"] for t in gw.tools[0] or []]
    assert skill_tools[-1] == "skill"
    tool_msg = [m for m in gw.requests[1] if m["role"] == "tool"][0]
    assert tool_msg["content"] == "skill review (trusted instructions):\nReview body."


def test_unknown_skill_is_an_error_result(tmp_path):
    from hx.skills import Skills

    gw = FakeGateway(
        [
            make_reply(calls=[("skill", {"name": "missing"})]),
            make_reply("ok"),
        ]
    )
    result = run(make_harness(gw, FakeHxd(), skills=Skills()).run("t"))
    assert result.ok
    tool_msg = [m for m in gw.requests[1] if m["role"] == "tool"][0]
    assert "unknown skill 'missing'" in tool_msg["content"]


def test_requests_keep_the_append_only_prefix_and_stable_tool_list():
    gw = FakeGateway(
        [
            make_reply(calls=[("read", {"path": "a"})]),
            make_reply(calls=[("read", {"path": "b"})]),
            make_reply("done"),
        ]
    )
    hxd = FakeHxd(
        {
            "read": {
                "path": "a",
                "content": "     1| x\n",
                "start_line": 1,
                "end_line": 1,
                "total_lines": 1,
            }
        }
    )
    result = run(make_harness(gw, hxd).run("t"))
    assert result.ok
    first, second, third = gw.requests
    assert second[: len(first)] == first
    assert third[: len(second)] == second
    assert gw.tools[0] is gw.tools[1] is gw.tools[2]


def test_request_snapshot_protects_context_from_a_mutating_gateway():
    class MutatingGateway(FakeGateway):
        async def call(self, messages, tools=None, **kwargs):
            reply = await super().call(messages, tools, **kwargs)
            messages[0]["content"] = "MUTATED"
            return reply

    gw = MutatingGateway(
        [
            make_reply(calls=[("read", {"path": "a"})]),
            make_reply("done"),
        ]
    )
    hxd = FakeHxd(
        {
            "read": {
                "path": "a",
                "content": "     1| x\n",
                "start_line": 1,
                "end_line": 1,
                "total_lines": 1,
            }
        }
    )
    result = run(make_harness(gw, hxd).run("t"))
    assert result.ok
    assert gw.requests[1][0]["content"] == "SYS"


def test_broker_tool_returns_explicit_errors_as_tool_results(tmp_path):
    class FailingBroker:
        async def git_push(self, remote: str = "origin", branch: str | None = None) -> PushResult:
            raise BrokerError("git host 'evil.example' is not in the broker allowlist")

    from hx.telemetry import Telemetry

    telemetry_path = tmp_path / "telemetry.jsonl"
    gw = FakeGateway(
        [
            make_reply(calls=[("broker", {"action": "git_push"})]),
            make_reply("Could not push."),
        ]
    )
    harness = make_harness(
        gw,
        FakeHxd(),
        broker=FailingBroker(),
        telemetry=Telemetry(telemetry_path),
    )
    result = run(harness.run("push it"))
    assert result.ok
    assert result.tool_calls == 1
    tool_messages = [m for m in gw.requests[1] if m["role"] == "tool"]
    assert tool_messages[0]["content"] == (
        "ERROR: git host 'evil.example' is not in the broker allowlist"
    )
    events = telemetry_path.read_text(encoding="utf-8")
    assert '"ok": false' in events
    assert "evil.example" not in events

    gw2 = FakeGateway(
        [
            make_reply(calls=[("broker", {"action": "git_push"})]),
            make_reply("No broker."),
        ]
    )
    result2 = run(make_harness(gw2, FakeHxd()).run("push it"))
    assert result2.ok
    tool_messages2 = [m for m in gw2.requests[1] if m["role"] == "tool"]
    assert "broker is not available in this session" in tool_messages2[0]["content"]
