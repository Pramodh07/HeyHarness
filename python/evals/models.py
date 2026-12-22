"""Pydantic models for eval tasks, outcomes and suite summaries."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ScriptedCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: Literal["read", "edit", "search", "bash", "delegate", "broker", "skill"]
    args: dict[str, Any]


class EvalTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    prompt: str = Field(min_length=1)
    verify: str = Field(min_length=1)
    files: dict[str, str] = Field(default_factory=dict)
    # Deterministic tool-call plan used only by the scripted provider.
    scripted: list[list[ScriptedCall]] = Field(default_factory=list)

    @field_validator("files")
    @classmethod
    def _files_stay_inside_workspace(cls, files: dict[str, str]) -> dict[str, str]:
        for rel in files:
            parts = rel.replace("\\", "/").split("/")
            if (
                not rel
                or any(part == ".." for part in parts)
                or rel.startswith("/")
                or (len(rel) >= 2 and rel[1] == ":")
                or ":" in rel
                or "\x00" in rel
            ):
                raise ValueError(f"fixture path must be workspace-relative: {rel!r}")
        return files


class TaskOutcome(BaseModel):
    id: str
    solved: bool
    reason: str
    turns: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    tool_ms: int = 0
    context_chars: int = 0
    pruned_chars: int = 0
    model_turns: dict[str, int] = Field(default_factory=dict)
    escalations: int = 0
    error: str | None = None


class SuiteSummary(BaseModel):
    suite: str
    provider: str
    model: str
    strong_model: str | None = None
    backend: str
    price_in_per_mtok: float = 0.0
    price_out_per_mtok: float = 0.0
    strong_price_in_per_mtok: float | None = None
    strong_price_out_per_mtok: float | None = None
    workers: int = 1
    model_concurrency: int = 4
    started_at: datetime
    total: int
    solved: int
    solve_rate: float
    total_input_tokens: int
    total_output_tokens: int
    total_cached_tokens: int
    cached_share: float
    total_cost_usd: float
    cost_per_solved_task: float | None
    total_duration_ms: int
    avg_duration_ms: float
    total_tool_calls: int
    total_tool_ms: int
    avg_tool_call_ms: float | None
    avg_input_tokens_per_task: float
    avg_output_tokens_per_task: float
    avg_context_chars: float
    total_pruned_chars: int
    total_escalations: int = 0
    escalated_tasks: int = 0
    model_turns: dict[str, int] = Field(default_factory=dict)
    outcomes: list[TaskOutcome] = Field(default_factory=list)
