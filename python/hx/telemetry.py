"""Telemetry: append-only JSONL of turns, gate results and cost.

Prices are configured in USD per million tokens (HX_PRICE_IN / HX_PRICE_OUT).
Cached input tokens are billed at 10% of the input price when a price is set.
An optional per-model price table overrides the default prices for routed
models (for example a cheaper exploration model). With no prices configured,
cost is reported as 0.0.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .types import Usage

CACHED_INPUT_DISCOUNT = 0.1


class Telemetry:
    def __init__(
        self,
        path: Path | None = None,
        price_in_per_mtok: float = 0.0,
        price_out_per_mtok: float = 0.0,
        model_prices: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        self.path = path
        self.price_in = price_in_per_mtok
        self.price_out = price_out_per_mtok
        self.model_prices: dict[str, tuple[float, float]] = dict(model_prices or {})

    def prices_for(self, model: str | None = None) -> tuple[float, float]:
        if model and model in self.model_prices:
            return self.model_prices[model]
        return self.price_in, self.price_out

    def cost(self, usage: Usage, model: str | None = None) -> float:
        price_in, price_out = self.prices_for(model)
        if not price_in and not price_out:
            return 0.0
        cached = min(usage.cached_tokens, usage.input_tokens)
        uncached = usage.input_tokens - cached
        dollars = (
            uncached * price_in
            + cached * price_in * CACHED_INPUT_DISCOUNT
            + usage.output_tokens * price_out
        ) / 1_000_000
        return dollars

    def without_path(self) -> Telemetry:
        """A copy with the same price table and no output file (for child agents)."""
        return Telemetry(None, self.price_in, self.price_out, dict(self.model_prices))

    def record(self, event: dict[str, Any]) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            # Telemetry must never break a run.
            pass
