"""Cache-discipline audit: stable system/tool prefix and append-only requests."""

from __future__ import annotations

import asyncio
import json

from helpers import FakeGateway, FakeHxd, FakeVerifier, make_reply
from hx.loop import Harness
from hx.prompt import (
    SUBAGENT_TOOLS,
    TOOLS,
    TOOLS_WITH_SKILLS,
    build_system_prompt,
    stable_prefix_tokens,
    tools_for_session,
)
from hx.telemetry import Telemetry
from hx.types import GateResult


def run(coro):
    return asyncio.run(coro)


def test_system_prompt_and_tool_schemas_are_deterministic_and_compact():
    prompt = build_system_prompt("bash", "pytest -q")
    assert prompt == build_system_prompt("bash", "pytest -q")
    assert prompt != build_system_prompt("bash", "ruff check")
    assert "2026" not in prompt  # no date or other volatile data in the prefix

    names = [tool["function"]["name"] for tool in TOOLS]
    assert names == ["read", "edit", "search", "bash", "delegate", "broker"]
    assert [tool["function"]["name"] for tool in TOOLS_WITH_SKILLS] == [
        *names,
        "skill",
    ]
    assert [tool["function"]["name"] for tool in SUBAGENT_TOOLS] == [
        "read",
        "search",
        "bash",
    ]
    assert tools_for_session(False) is TOOLS
    assert tools_for_session(True) is TOOLS_WITH_SKILLS

    tools_json = json.dumps(TOOLS, ensure_ascii=False)
    assert tools_json == json.dumps(TOOLS, ensure_ascii=False)
    assert stable_prefix_tokens(prompt) == (len(prompt) + len(tools_json)) // 4
    # Every added character is paid on every request; keep the prefix tight.
    assert len(prompt) + len(tools_json) <= 3_400
    skill_prompt = build_system_prompt("bash", "pytest -q", skills=True)
    skill_tools = json.dumps(TOOLS_WITH_SKILLS, ensure_ascii=False)
    assert len(skill_prompt) + len(skill_tools) <= 3_700


def test_requests_are_exact_prefix_extensions_across_tools_and_gate_retry(tmp_path):
    gw = FakeGateway(
        [
            make_reply(
                calls=[
                    ("read", {"path": "a.txt"}),
                    ("search", {"pattern": "needle", "glob": "*.txt"}),
                ]
            ),
            make_reply("first answer"),
            make_reply("second answer"),
        ]
    )
    hxd = FakeHxd(
        {
            "read": {
                "path": "a.txt",
                "content": "     1| x\n",
                "start_line": 1,
                "end_line": 1,
                "total_lines": 1,
            },
            "search": {
                "matches": [{"path": "a.txt", "line": 1, "text": "x"}],
                "files_scanned": 1,
            },
        }
    )
    telemetry_path = tmp_path / "telemetry.jsonl"
    harness = Harness(
        gateway=gw,
        hxd=hxd,
        system_prompt=build_system_prompt("bash", "true"),
        verifier=FakeVerifier([GateResult(False, "gate failed"), GateResult(True, "")]),
        telemetry=Telemetry(telemetry_path, 0.15, 0.60),
    )
    result = run(harness.run("do the task"))

    assert result.ok and result.turns == 3
    assert len(gw.requests) == 3
    for previous, current in zip(gw.requests, gw.requests[1:], strict=False):
        assert current[: len(previous)] == previous
        assert current[0] == gw.requests[0][0]
    assert gw.requests[0][0]["role"] == "system"
    assert gw.tools[0] is gw.tools[1] is gw.tools[2]

    events = [json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines()]
    assert not [event for event in events if event.get("event") == "cache_prefix_violation"]
    final = [event for event in events if event.get("event") == "result"][-1]
    assert final["cache_violations"] == 0
