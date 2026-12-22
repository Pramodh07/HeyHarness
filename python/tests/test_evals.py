"""Tests for the eval suite models, scripted provider, runner and CLI."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from evals.models import EvalTask, ScriptedCall, TaskOutcome
from evals.run import load_suite, main, run_suite, summarize
from evals.scripted import ScriptedGateway
from hx.hxd import resolve_binary
from pydantic import ValidationError


def _binary():
    try:
        return resolve_binary()
    except FileNotFoundError as exc:
        pytest.skip(str(exc))


def _outcome(
    task_id: str,
    solved: bool,
    *,
    cost_usd: float = 0.015,
    input_tokens: int = 100,
    output_tokens: int = 20,
    cached_tokens: int = 40,
    duration_ms: int = 10,
    tool_calls: int = 1,
    tool_ms: int = 5,
    context_chars: int = 50,
    pruned_chars: int = 2,
) -> TaskOutcome:
    return TaskOutcome(
        id=task_id,
        solved=solved,
        reason="done" if solved else "max_turns",
        cost_usd=cost_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        duration_ms=duration_ms,
        tool_calls=tool_calls,
        tool_ms=tool_ms,
        context_chars=context_chars,
        pruned_chars=pruned_chars,
    )


def test_default_suite_loads_twenty_tasks_with_scripted_plans():
    tasks = load_suite("default")
    assert len(tasks) == 20
    assert len({task.id for task in tasks}) == 20
    for task in tasks:
        assert task.prompt
        assert task.verify
        assert task.files
        assert task.scripted


@pytest.mark.parametrize("name", ["missing", "../default", "Default", ""])
def test_load_suite_rejects_unknown_or_invalid_names(name):
    with pytest.raises(ValueError):
        load_suite(name)


@pytest.mark.parametrize(
    "rel",
    ["../escape.txt", "..\\escape.txt", "/abs.txt", "C:/abs.txt", "file.txt:stream"],
)
def test_eval_task_rejects_paths_outside_the_workspace(rel):
    with pytest.raises(ValidationError):
        EvalTask(id="bad", prompt="p", verify="true", files={rel: "x"})


def test_summary_aggregates_metrics():
    outcomes = [
        _outcome("a", True, cost_usd=0.01, input_tokens=100, output_tokens=20, cached_tokens=40),
        _outcome(
            "b",
            False,
            cost_usd=0.02,
            input_tokens=200,
            output_tokens=40,
            cached_tokens=80,
            context_chars=150,
            tool_calls=2,
            tool_ms=10,
            pruned_chars=10,
        ),
    ]
    summary = summarize(
        suite="mini",
        provider="scripted",
        model="scripted",
        backend="windows-identity",
        price_in_per_mtok=2.0,
        price_out_per_mtok=8.0,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        outcomes=outcomes,
    )
    assert summary.total == 2
    assert summary.solved == 1
    assert summary.solve_rate == 0.5
    assert summary.total_input_tokens == 300
    assert summary.total_output_tokens == 60
    assert summary.total_cached_tokens == 120
    assert summary.cached_share == 0.4
    assert summary.total_cost_usd == 0.03
    assert summary.cost_per_solved_task == 0.03
    assert summary.total_duration_ms == 20
    assert summary.avg_duration_ms == 10.0
    assert summary.total_tool_calls == 3
    assert summary.total_tool_ms == 15
    assert summary.avg_tool_call_ms == 5.0
    assert summary.avg_input_tokens_per_task == 150.0
    assert summary.avg_output_tokens_per_task == 30.0
    assert summary.avg_context_chars == 100.0
    assert summary.total_pruned_chars == 12
    assert [outcome.id for outcome in summary.outcomes] == ["a", "b"]


def test_summary_with_no_solves_has_no_cost_per_solved_task():
    summary = summarize(
        suite="mini",
        provider="scripted",
        model="scripted",
        backend="windows-identity",
        price_in_per_mtok=2.0,
        price_out_per_mtok=8.0,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        outcomes=[_outcome("a", False)],
    )
    assert summary.solved == 0
    assert summary.solve_rate == 0.0
    assert summary.cost_per_solved_task is None


def test_scripted_gateway_follows_plan_and_estimates_usage():
    gateway = ScriptedGateway([[ScriptedCall(tool="read", args={"path": "a.txt"})]])
    system = "S" * 400
    first = asyncio.run(
        gateway.call([{"role": "system", "content": system}, {"role": "user", "content": "go"}])
    )
    assert [call.name for call in first.tool_calls] == ["read"]
    assert first.tool_calls[0].raw_arguments == '{"path": "a.txt"}'
    assert first.text == ""
    assert first.finish_reason == "tool_calls"
    assert first.usage.input_tokens > 0
    assert first.usage.cached_tokens == 0

    second = asyncio.run(
        gateway.call(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": "go"},
                {"role": "assistant", "content": None},
                {"role": "tool", "content": "x"},
            ]
        )
    )
    assert second.tool_calls == []
    assert second.text == "Done."
    assert second.finish_reason == "stop"
    assert second.usage.cached_tokens > 0


def test_run_suite_scripted_with_real_hxd(tmp_path):
    binary = _binary()
    tasks = [
        EvalTask(
            id="fix-file",
            prompt="Fix a.txt",
            verify="grep -qx fixed a.txt",
            files={"a.txt": "broken\n"},
            scripted=[
                [
                    ScriptedCall(
                        tool="edit",
                        args={"path": "a.txt", "old": "broken", "new": "fixed"},
                    )
                ]
            ],
        ),
        EvalTask(
            id="unfixed",
            prompt="Fix b.txt",
            verify="grep -qx fixed b.txt",
            files={"b.txt": "broken\n"},
            scripted=[],
        ),
    ]
    progress: list[str] = []
    summary = asyncio.run(
        run_suite(
            tasks,
            suite="mini",
            provider="scripted",
            binary=binary,
            work_dir=tmp_path / "work",
            backend="identity",
            max_turns=2,
            price_in=2.0,
            price_out=8.0,
            on_task=lambda outcome: progress.append(outcome.id),
        )
    )
    assert summary.total == 2
    assert summary.solved == 1
    assert summary.solve_rate == 0.5
    assert summary.backend == "windows-identity"
    assert summary.provider == "scripted"
    assert summary.model == "scripted"
    assert [outcome.id for outcome in summary.outcomes] == ["fix-file", "unfixed"]
    assert progress == ["fix-file", "unfixed"]
    solved, failed = summary.outcomes
    assert solved.solved is True
    assert solved.reason == "done"
    assert solved.tool_calls == 1
    assert solved.input_tokens > 0
    assert solved.output_tokens > 0
    assert failed.solved is False
    assert failed.reason == "max_turns"
    assert summary.total_input_tokens == solved.input_tokens + failed.input_tokens
    assert summary.total_cost_usd > 0
    assert summary.cost_per_solved_task is not None
    assert (tmp_path / "work" / "mini" / "fix-file" / "a.txt").read_text(
        encoding="utf-8"
    ) == "fixed\n"
    assert (tmp_path / "work" / "mini" / "fix-file" / ".hx" / "telemetry.jsonl").is_file()


def test_cli_scripted_default_suite_writes_summary(tmp_path):
    binary = _binary()
    out = tmp_path / "summary.json"
    rc = main(
        [
            "--suite",
            "default",
            "--provider",
            "scripted",
            "--backend",
            "identity",
            "--hxd",
            str(binary),
            "--work-dir",
            str(tmp_path / "work"),
            "--out",
            str(out),
            "--price-in",
            "0.15",
            "--price-out",
            "0.60",
            "--quiet",
        ]
    )
    assert rc == 0
    summary = json.loads(out.read_text(encoding="utf-8"))
    assert summary["total"] == 20
    assert summary["solved"] == 20
    assert summary["solve_rate"] == 1.0
    assert summary["provider"] == "scripted"
    assert summary["backend"] == "windows-identity"
    assert summary["total_input_tokens"] > 0
    assert summary["total_output_tokens"] > 0
    assert summary["total_cached_tokens"] > 0
    assert summary["total_cost_usd"] > 0
    assert summary["cost_per_solved_task"] is not None
    assert summary["total_pruned_chars"] > 0
    assert len(summary["outcomes"]) == 20
    assert all(outcome["solved"] for outcome in summary["outcomes"])


def test_cli_unknown_suite_returns_2(capsys):
    assert main(["--suite", "does-not-exist"]) == 2
    assert "unknown suite" in capsys.readouterr().err


def test_scripted_router_escalates_after_two_failed_gates(tmp_path):
    task = EvalTask(
        id="escalate-after-gates",
        prompt="Make a.txt say fixed",
        verify="grep -qx fixed a.txt",
        files={"a.txt": "broken\n"},
        scripted=[
            [ScriptedCall(tool="edit", args={"path": "a.txt", "old": "broken", "new": "still"})],
            [],
            [],
            [ScriptedCall(tool="edit", args={"path": "a.txt", "old": "still", "new": "fixed"})],
            [],
        ],
    )
    summary = asyncio.run(
        run_suite(
            [task],
            suite="route",
            provider="scripted",
            binary=_binary(),
            work_dir=tmp_path / "work",
            backend="identity",
            model="cheap",
            strong_model="strong",
            price_in=1.0,
            price_out=2.0,
            strong_price_in=10.0,
            strong_price_out=20.0,
            max_turns=8,
        )
    )
    assert summary.solved == 1
    outcome = summary.outcomes[0]
    assert outcome.solved is True
    assert outcome.turns == 5
    assert outcome.escalations == 1
    assert outcome.model_turns == {"cheap": 3, "strong": 2}
    assert summary.model == "cheap"
    assert summary.strong_model == "strong"
    assert summary.total_escalations == 1
    assert summary.escalated_tasks == 1
    assert summary.model_turns == {"cheap": 3, "strong": 2}
    assert summary.strong_price_in_per_mtok == 10.0
    assert summary.strong_price_out_per_mtok == 20.0
    assert outcome.cost_usd > 0
    assert (tmp_path / "work" / "route" / task.id / "a.txt").read_text(
        encoding="utf-8"
    ) == "fixed\n"

    events = [
        json.loads(line)
        for line in (tmp_path / "work" / "route" / task.id / ".hx" / "telemetry.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    route_events = [event for event in events if event.get("event") == "route"]
    assert route_events == [
        {
            "event": "route",
            "turn": 3,
            "from": "cheap",
            "to": "strong",
            "reason": "gate_failures",
        }
    ]
    turns = [event for event in events if event.get("event") == "turn"]
    assert [event["requested_model"] for event in turns] == [
        "cheap",
        "cheap",
        "cheap",
        "strong",
        "strong",
    ]
    # The first strong-model call does not inherit the cheap model's cache key;
    # the second strong-model call does get a cache hit.
    assert turns[3]["cached_tokens"] == 0
    assert turns[4]["cached_tokens"] > 0


def test_scripted_routing_lowers_cost_for_routine_tasks(tmp_path):
    task = EvalTask(
        id="routine-edit",
        prompt="Fix a.txt",
        verify="grep -qx fixed a.txt",
        files={"a.txt": "broken\n"},
        scripted=[
            [ScriptedCall(tool="edit", args={"path": "a.txt", "old": "broken", "new": "fixed"})]
        ],
    )

    async def run_once(suite: str, **kwargs):
        return await run_suite(
            [task],
            suite=suite,
            provider="scripted",
            binary=_binary(),
            work_dir=tmp_path / "work",
            backend="identity",
            max_turns=3,
            **kwargs,
        )

    routed = asyncio.run(
        run_once(
            "routed",
            model="cheap",
            strong_model="strong",
            price_in=0.05,
            price_out=0.20,
            strong_price_in=0.15,
            strong_price_out=0.60,
        )
    )
    legacy = asyncio.run(
        run_once(
            "legacy",
            model="strong",
            price_in=0.15,
            price_out=0.60,
        )
    )
    assert routed.solved == 1 and legacy.solved == 1
    assert routed.outcomes[0].model_turns == {"cheap": 2}
    assert legacy.outcomes[0].model_turns == {"strong": 2}
    assert routed.total_escalations == 0
    assert routed.cost_per_solved_task is not None
    assert legacy.cost_per_solved_task is not None
    assert routed.cost_per_solved_task < legacy.cost_per_solved_task * 0.5


def test_parallel_eval_tasks_keep_order_and_do_not_cross_talk(tmp_path):
    order = ["zeta", "alpha", "mid", "beta"]
    tasks = [
        EvalTask(
            id=task_id,
            prompt=f"Write done-{task_id}",
            verify=f"grep -qx done-{task_id} note.txt",
            files={"note.txt": f"seed-{task_id}\n"},
            scripted=[
                [
                    ScriptedCall(
                        tool="edit",
                        args={
                            "path": "note.txt",
                            "old": f"seed-{task_id}",
                            "new": f"done-{task_id}",
                        },
                    )
                ]
            ],
        )
        for task_id in order
    ]
    progress: list[str] = []
    summary = asyncio.run(
        run_suite(
            tasks,
            suite="parmini",
            provider="scripted",
            binary=_binary(),
            work_dir=tmp_path / "work",
            backend="identity",
            workers=4,
            model_concurrency=2,
            max_turns=3,
            price_in=0.05,
            price_out=0.20,
            on_task=lambda outcome: progress.append(outcome.id),
        )
    )
    assert summary.solved == 4
    assert summary.workers == 4
    assert summary.model_concurrency == 2
    assert [outcome.id for outcome in summary.outcomes] == order
    assert sorted(progress) == sorted(order)
    for task_id in order:
        task_dir = tmp_path / "work" / "parmini" / task_id
        assert (task_dir / "note.txt").read_text(encoding="utf-8") == f"done-{task_id}\n"
        assert sorted(item.name for item in task_dir.iterdir()) == [".hx", "note.txt"]
        events = [
            json.loads(line)
            for line in (task_dir / ".hx" / "telemetry.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert any(event.get("event") == "result" and event.get("ok") for event in events)


def test_run_suite_rejects_duplicate_task_ids():
    task = EvalTask(
        id="dup",
        prompt="p",
        verify="true",
        files={"a.txt": "a\n"},
        scripted=[],
    )
    with pytest.raises(ValueError, match="unique"):
        asyncio.run(
            run_suite(
                [task, task],
                suite="dup",
                provider="scripted",
                binary=Path("unused-hxd"),
                workers=2,
            )
        )


def test_cli_scripted_parallel_routing_flags(tmp_path):
    binary = _binary()
    out = tmp_path / "summary.json"
    rc = main(
        [
            "--suite",
            "default",
            "--provider",
            "scripted",
            "--backend",
            "identity",
            "--hxd",
            str(binary),
            "--work-dir",
            str(tmp_path / "work"),
            "--out",
            str(out),
            "--workers",
            "4",
            "--model-concurrency",
            "2",
            "--model",
            "cheap",
            "--strong-model",
            "strong",
            "--price-in",
            "0.05",
            "--price-out",
            "0.20",
            "--strong-price-in",
            "0.15",
            "--strong-price-out",
            "0.60",
            "--quiet",
        ]
    )
    assert rc == 0
    summary = json.loads(out.read_text(encoding="utf-8"))
    assert summary["total"] == 20
    assert summary["solved"] == 20
    assert summary["provider"] == "scripted"
    assert summary["model"] == "cheap"
    assert summary["strong_model"] == "strong"
    assert summary["workers"] == 4
    assert summary["model_concurrency"] == 2
    assert summary["price_in_per_mtok"] == 0.05
    assert summary["strong_price_in_per_mtok"] == 0.15
    assert summary["model_turns"].get("cheap", 0) > 0
    assert [outcome["id"] for outcome in summary["outcomes"]] == [
        task.id for task in load_suite("default")
    ]
    assert all(outcome["solved"] for outcome in summary["outcomes"])
