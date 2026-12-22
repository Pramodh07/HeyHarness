"""Small data types shared across the harness."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    raw_arguments: str
    # Set when the provider sent arguments that are not a JSON object.
    error: str | None = None


@dataclass(slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cached_tokens += other.cached_tokens

    @property
    def cached_share(self) -> float:
        return self.cached_tokens / self.input_tokens if self.input_tokens else 0.0


@dataclass(slots=True)
class Reply:
    text: str
    tool_calls: list[ToolCall]
    usage: Usage
    model: str = ""
    finish_reason: str | None = None


@dataclass(slots=True)
class GateResult:
    passed: bool
    feedback: str = ""


@dataclass(slots=True)
class RunResult:
    ok: bool
    text: str
    reason: str
    turns: int
    usage: Usage
    cost_usd: float
    tool_calls: int = 0
    duration_ms: int = 0
    context_chars: int = 0
    pruned_chars: int = 0
    tool_ms: int = 0
    model_turns: dict[str, int] = field(default_factory=dict)
    escalations: int = 0


@dataclass(slots=True)
class TurnMetrics:
    """Per-turn structured status delivered to a UI after each model reply."""

    turn: int
    model: str
    requested_model: str | None
    usage: Usage
    cumulative: Usage
    cost_usd: float
    total_cost_usd: float
    context_chars: int
    elapsed_ms: int
    tool_calls: tuple[str, ...] = ()
