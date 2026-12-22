"""Evidence-based model routing: start cheap, escalate on repeated gate failures.

The router only selects a model name; the gateway sends it on the request. The
tool schemas and system prompt are unchanged by routing, so the only cache
impact is the provider's own per-model cache namespace when escalating.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class ModelRouter:
    cheap: str | None = None
    strong: str | None = None
    escalate_after: int = 2
    gate_failures: int = 0
    escalated: bool = False
    reason: str | None = None

    def __post_init__(self) -> None:
        self.escalate_after = max(1, self.escalate_after)
        self.cheap = self.cheap or None
        self.strong = self.strong or None

    @property
    def active(self) -> bool:
        return bool(self.cheap and self.strong and self.cheap != self.strong)

    def reset(self) -> None:
        self.gate_failures = 0
        self.escalated = False
        self.reason = None

    def clone(self) -> ModelRouter:
        return ModelRouter(
            cheap=self.cheap,
            strong=self.strong,
            escalate_after=self.escalate_after,
        )

    def pick(self) -> str | None:
        if self.escalated and self.strong:
            return self.strong
        return self.cheap or self.strong

    def escalate(self, reason: str) -> bool:
        """Switch to the strong model; return True only if routing changed."""
        if self.escalated or not self.strong:
            return False
        previous = self.pick()
        if previous == self.strong:
            return False
        self.escalated = True
        self.reason = reason
        return True

    def record_gate_failure(self) -> bool:
        self.gate_failures += 1
        if self.gate_failures < self.escalate_after:
            return False
        return self.escalate("gate_failures")
