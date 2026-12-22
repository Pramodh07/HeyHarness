"""Model-router tests: cheap start, escalation on evidence, per-model costs."""

from __future__ import annotations

import asyncio
import json

import pytest
from helpers import FakeGateway, FakeHxd, FakeVerifier, make_reply
from hx.loop import Harness
from hx.router import ModelRouter
from hx.telemetry import Telemetry
from hx.types import GateResult


def run(coro):
    return asyncio.run(coro)


def make_harness(gateway, hxd, **kwargs) -> Harness:
    kwargs.setdefault("system_prompt", "SYS")
    return Harness(gateway=gateway, hxd=hxd, **kwargs)


def test_router_starts_cheap_and_escalates_after_two_evidence_points():
    router = ModelRouter(cheap="cheap", strong="strong")
    assert router.active
    assert router.pick() == "cheap"
    assert router.record_gate_failure() is False
    assert router.pick() == "cheap"
    assert router.record_gate_failure() is True
    assert router.escalated is True
    assert router.reason == "gate_failures"
    assert router.pick() == "strong"
    # Once escalated, further failures do not report another transition.
    assert router.record_gate_failure() is False
    assert router.gate_failures == 3


def test_router_ignores_unconfigured_or_identical_models():
    assert not ModelRouter().active
    assert ModelRouter().pick() is None
    assert ModelRouter(cheap="same", strong="same").active is False
    assert ModelRouter(cheap="same", strong="same").pick() == "same"
    only_cheap = ModelRouter(cheap="cheap")
    assert only_cheap.pick() == "cheap"
    assert only_cheap.escalate("planning") is False
    only_strong = ModelRouter(strong="strong")
    assert only_strong.pick() == "strong"
    assert only_strong.record_gate_failure() is False


def test_router_supports_planning_escalation_and_independent_clones():
    router = ModelRouter(cheap="cheap", strong="strong", escalate_after=3)
    clone = router.clone()
    assert clone is not router
    assert clone.cheap == "cheap" and clone.strong == "strong"
    assert clone.escalate_after == 3
    assert router.escalate("planning") is True
    assert router.reason == "planning"
    assert router.pick() == "strong"
    assert clone.pick() == "cheap"
    assert clone.escalated is False
    clone.reset()
    assert clone.gate_failures == 0 and clone.escalated is False and clone.reason is None


def test_loop_escalates_after_two_failed_gate_runs_and_reports_cost(tmp_path):
    telemetry_path = tmp_path / "telemetry.jsonl"
    gw = FakeGateway(
        [
            make_reply("attempt one"),
            make_reply("attempt two"),
            make_reply("attempt three"),
        ]
    )
    verifier = FakeVerifier(
        [
            GateResult(False, "gate failed 1"),
            GateResult(False, "gate failed 2"),
            GateResult(True, ""),
        ]
    )
    router = ModelRouter(cheap="cheap", strong="strong")
    telemetry = Telemetry(
        telemetry_path,
        price_in_per_mtok=1.0,
        price_out_per_mtok=2.0,
        model_prices={"strong": (10.0, 20.0)},
    )
    events: list[str] = []
    harness = make_harness(
        gw,
        FakeHxd(),
        model="default-model",
        verifier=verifier,
        router=router,
        telemetry=telemetry,
        on_event=events.append,
    )
    result = run(harness.run("fix it"))

    assert result.ok and result.reason == "done"
    assert result.text == "attempt three"
    assert gw.models == ["cheap", "cheap", "strong"]
    assert result.turns == 3
    assert result.model_turns == {"cheap": 2, "strong": 1}
    assert result.escalations == 1
    # 100 input (40 cached) / 20 output per turn:
    # cheap (1,2): (60*1 + 40*0.1 + 20*2) / 1e6 = 0.000104
    # strong (10,20): (60*10 + 40*1 + 20*20) / 1e6 = 0.00104
    assert result.cost_usd == pytest.approx(2 * 0.000104 + 0.00104)
    assert any("router escalated to strong" in line for line in events)

    recorded = [json.loads(line) for line in telemetry_path.read_text().splitlines()]
    route_events = [e for e in recorded if e.get("event") == "route"]
    assert route_events == [
        {"event": "route", "turn": 2, "from": "cheap", "to": "strong", "reason": "gate_failures"}
    ]
    turn_models = [e["requested_model"] for e in recorded if e.get("event") == "turn"]
    assert turn_models == ["cheap", "cheap", "strong"]
    result_event = [e for e in recorded if e.get("event") == "result"][-1]
    assert result_event["model_turns"] == {"cheap": 2, "strong": 1}
    assert result_event["escalations"] == 1
    assert result_event["cost_usd"] == pytest.approx(result.cost_usd, abs=1e-6)


def test_loop_stays_on_cheap_model_when_gate_recovers_before_two_failures():
    gw = FakeGateway([make_reply("try one"), make_reply("try two")])
    verifier = FakeVerifier([GateResult(False, "fail once"), GateResult(True, "")])
    router = ModelRouter(cheap="cheap", strong="strong")
    result = run(
        make_harness(gw, FakeHxd(), model="default-model", verifier=verifier, router=router).run(
            "t"
        )
    )
    assert result.ok
    assert gw.models == ["cheap", "cheap"]
    assert result.model_turns == {"cheap": 2}
    assert result.escalations == 0
    assert router.escalated is False
