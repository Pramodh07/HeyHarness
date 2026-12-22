"""Batch task loader and JSON result payload tests (no network or sandbox)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hx.batch import BatchError, batch_payload, dump_batch_payload, load_batch_jobs
from hx.types import RunResult, Usage
from hx.workers import WorkerOutcome


def _task_result(*, ok: bool = True, text: str = "done", cost: float = 0.001) -> RunResult:
    return RunResult(
        ok=ok,
        text=text,
        reason="done" if ok else "gateway error: nope",
        turns=2,
        usage=Usage(input_tokens=100, output_tokens=20, cached_tokens=40),
        cost_usd=cost,
        tool_calls=1,
        duration_ms=25,
        context_chars=300,
        pruned_chars=0,
        model_turns={"cheap": 2},
        escalations=0,
    )


def test_load_batch_jobs_defaults_and_explicit_ids(tmp_path: Path):
    tasks = [
        {"prompt": "first task"},
        {"id": "beta", "prompt": "second task"},
    ]
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps(tasks), encoding="utf-8")
    jobs = load_batch_jobs(path)
    assert [(job.id, job.prompt) for job in jobs] == [
        ("task-1", "first task"),
        ("beta", "second task"),
    ]


def test_load_batch_jobs_accepts_utf8_bom(tmp_path: Path):
    path = tmp_path / "tasks.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps([{"prompt": "caf\xe9"}]).encode("utf-8"))
    jobs = load_batch_jobs(path)
    assert [job.prompt for job in jobs] == ["café"]


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("{not json", "not valid JSON"),
        ('{"prompt": "x"}', "non-empty JSON array"),
        ("[]", "non-empty JSON array"),
        ('["just a string"]', "must be a JSON object"),
        ('[{"prompt": "   "}]', "non-empty string 'prompt'"),
        ('[{"prompt": "x", "extra": 1}]', "unknown field"),
        ('[{"id": 3, "prompt": "x"}]', "invalid 'id'"),
        ('[{"id": "../escape", "prompt": "x"}]', "invalid id"),
        ('[{"id": "-bad", "prompt": "x"}]', "invalid id"),
        ('[{"id": "same", "prompt": "a"}, {"id": "same", "prompt": "b"}]', "duplicate task id"),
    ],
)
def test_load_batch_jobs_rejects_invalid_files(tmp_path: Path, content: str, match: str) -> None:
    path = tmp_path / "bad.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(BatchError, match=match):
        load_batch_jobs(path)


def test_load_batch_jobs_reports_missing_file(tmp_path: Path):
    with pytest.raises(BatchError, match="cannot read tasks file"):
        load_batch_jobs(tmp_path / "missing.json")


def test_batch_payload_is_ordered_and_aggregates_totals():
    outcomes = [
        WorkerOutcome(id="one", ok=True, text="first", reason="done", result=_task_result()),
        WorkerOutcome(
            id="two",
            ok=False,
            reason="gateway error: nope",
            result=_task_result(ok=False, text="partial", cost=0.002),
        ),
        WorkerOutcome(id="three", ok=False, reason="error", error="hxd died"),
    ]
    payload = batch_payload(outcomes)
    assert payload["ok"] is False
    assert [task["id"] for task in payload["tasks"]] == ["one", "two", "three"]
    assert payload["tasks"][0]["result"]["turns"] == 2
    assert payload["tasks"][0]["result"]["input_tokens"] == 100
    assert payload["tasks"][2]["result"] is None
    assert payload["tasks"][2]["error"] == "hxd died"
    totals = payload["totals"]
    assert totals == {
        "tasks": 3,
        "succeeded": 1,
        "failed": 2,
        "tool_calls": 2,
        "input_tokens": 200,
        "output_tokens": 40,
        "cached_tokens": 80,
        "cached_share": 0.4,
        "cost_usd": 0.003,
        "model_turns": {"cheap": 4},
        "escalations": 0,
    }
    assert json.loads(dump_batch_payload(payload)) == payload
    assert batch_payload([outcomes[0]])["ok"] is True


def test_batch_payload_handles_zero_tasks():
    payload = batch_payload([])
    assert payload["ok"] is True
    assert payload["tasks"] == []
    assert payload["totals"]["cached_share"] == 0.0
