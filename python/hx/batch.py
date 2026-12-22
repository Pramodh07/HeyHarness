"""Batch task loading and machine-readable results for `hx batch`.

A batch file is a JSON array of task objects with a non-empty `prompt` and an
optional unique `id` (safe as a worktree name). Results are emitted as one
deterministic JSON document in task-file order.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .workers import WorkerJob, WorkerOutcome

MAX_BATCH_BYTES = 1_000_000
MAX_BATCH_TASKS = 256
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class BatchError(ValueError):
    """The batch file is missing, unreadable or does not match the schema."""


def load_batch_jobs(path: Path) -> list[WorkerJob]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise BatchError(f"cannot read tasks file: {exc}") from None
    if len(raw) > MAX_BATCH_BYTES:
        raise BatchError(f"tasks file is larger than {MAX_BATCH_BYTES} bytes")
    try:
        data: object = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BatchError(f"tasks file is not valid JSON: {exc}") from None
    if not isinstance(data, list) or not data:
        raise BatchError("tasks file must contain a non-empty JSON array of task objects")
    if len(data) > MAX_BATCH_TASKS:
        raise BatchError(f"tasks file has too many tasks (max {MAX_BATCH_TASKS})")

    jobs: list[WorkerJob] = []
    seen: set[str] = set()
    for index, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise BatchError(f"task {index} must be a JSON object")
        unknown = sorted(str(key) for key in item if key not in {"id", "prompt"})
        if unknown:
            raise BatchError(f"task {index} has unknown field(s): {', '.join(unknown)}")
        prompt = item.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise BatchError(f"task {index} requires a non-empty string 'prompt'")
        raw_id = item.get("id")
        if raw_id is None:
            job_id = f"task-{index}"
        elif isinstance(raw_id, str) and raw_id:
            job_id = raw_id
        else:
            raise BatchError(f"task {index} has an invalid 'id'")
        if not _ID_RE.fullmatch(job_id):
            raise BatchError(f"task {index} has invalid id: {job_id!r}")
        if job_id in seen:
            raise BatchError(f"duplicate task id: {job_id!r}")
        seen.add(job_id)
        jobs.append(WorkerJob(id=job_id, prompt=prompt))
    return jobs


def _result_payload(outcome: WorkerOutcome) -> dict[str, Any] | None:
    result = outcome.result
    if result is None:
        return None
    usage = result.usage
    return {
        "ok": result.ok,
        "reason": result.reason,
        "turns": result.turns,
        "tool_calls": result.tool_calls,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cached_tokens": usage.cached_tokens,
        "cost_usd": round(result.cost_usd, 6),
        "duration_ms": result.duration_ms,
        "context_chars": result.context_chars,
        "pruned_chars": result.pruned_chars,
        "model_turns": dict(result.model_turns),
        "escalations": result.escalations,
    }


def batch_payload(outcomes: list[WorkerOutcome]) -> dict[str, Any]:
    tasks: list[dict[str, Any]] = []
    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    total_cost = 0.0
    tool_calls = 0
    escalations = 0
    model_turns: dict[str, int] = {}
    for outcome in outcomes:
        tasks.append(
            {
                "id": outcome.id,
                "ok": outcome.ok,
                "reason": outcome.reason,
                "text": outcome.text,
                "error": outcome.error,
                "result": _result_payload(outcome),
            }
        )
        result = outcome.result
        if result is None:
            continue
        input_tokens += result.usage.input_tokens
        output_tokens += result.usage.output_tokens
        cached_tokens += result.usage.cached_tokens
        total_cost += result.cost_usd
        tool_calls += result.tool_calls
        escalations += result.escalations
        for name, count in result.model_turns.items():
            model_turns[name] = model_turns.get(name, 0) + count
    totals: dict[str, Any] = {
        "tasks": len(outcomes),
        "succeeded": sum(1 for outcome in outcomes if outcome.ok),
        "failed": sum(1 for outcome in outcomes if not outcome.ok),
        "tool_calls": tool_calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "cached_share": round(cached_tokens / input_tokens, 4) if input_tokens else 0.0,
        "cost_usd": round(total_cost, 6),
        "model_turns": model_turns,
        "escalations": escalations,
    }
    return {"ok": all(outcome.ok for outcome in outcomes), "tasks": tasks, "totals": totals}


def dump_batch_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)
