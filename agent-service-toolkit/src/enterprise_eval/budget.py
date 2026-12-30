"""CNY budget tracking for the model harness.

The token caps in `cost-caps.json` are not a budget. This module converts actual usage
into CNY using the project's price table and stops before the next sample if the cap
would be crossed.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


class BudgetExceeded(RuntimeError):
    def __init__(self, spent_cny: float, cap_cny: float):
        super().__init__(f"budget exceeded: spent {spent_cny:.4f} CNY, cap {cap_cny:.4f} CNY")
        self.spent_cny = spent_cny
        self.cap_cny = cap_cny


@dataclass
class Usage:
    input_tokens: int = 0
    cache_hit_input_tokens: int = 0
    cache_miss_input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0

    def normalized(self) -> "Usage":
        hit = max(0, min(self.cache_hit_input_tokens, self.input_tokens))
        miss = self.cache_miss_input_tokens or max(self.input_tokens - hit, 0)
        total = self.total_tokens or (self.input_tokens + self.output_tokens)
        return Usage(self.input_tokens, hit, miss, self.output_tokens, total)


@dataclass(frozen=True)
class PriceTable:
    off_peak: Mapping[str, float]
    peak: Mapping[str, float]
    fx_rate_cny_per_usd: float
    pricing_sha256: str = ""

    def price(self, *, peak: bool) -> Mapping[str, float]:
        return self.peak if peak else self.off_peak


@dataclass
class BudgetTracker:
    cap_cny: float
    price_table: PriceTable
    peak: bool = False
    spent_cny: float = 0.0

    @classmethod
    def from_pricing(cls, pricing_path: str | Path, *, mode: str = "pilot",
                     peak: bool = False) -> "BudgetTracker":
        data = json.loads(Path(pricing_path).read_text(encoding="utf-8"))
        flash = data["prices_usd_per_1m_tokens"]["deepseek-flash"]
        table = PriceTable(
            off_peak=flash["off_peak"],
            peak=flash["peak"],
            fx_rate_cny_per_usd=data["fx_rate_cny_per_usd"],
            pricing_sha256=data.get("pricing_source", {}).get("sha256", ""),
        )
        return cls(cap_cny=float(data["budget_caps_cny"][mode]), price_table=table, peak=peak)

    def cost_cny(self, usage: Usage) -> float:
        usage = usage.normalized()
        price = self.price_table.price(peak=self.peak)
        usd = (usage.cache_miss_input_tokens / 1_000_000 * price["cache_miss_input"]
               + usage.cache_hit_input_tokens / 1_000_000 * price["cache_hit_input"]
               + usage.output_tokens / 1_000_000 * price["output"])
        return usd * self.price_table.fx_rate_cny_per_usd

    def record(self, usage: Usage) -> float:
        cost = self.cost_cny(usage)
        self.spent_cny += cost
        return cost

    def worst_case_cny(self, input_tokens: int, output_tokens: int) -> float:
        worst = Usage(input_tokens=max(0, int(input_tokens)), cache_hit_input_tokens=0,
                      cache_miss_input_tokens=max(0, int(input_tokens)),
                      output_tokens=max(0, int(output_tokens)))
        return self.cost_cny(worst)

    def would_exceed(self, input_tokens: int, output_tokens: int) -> bool:
        return self.spent_cny + self.worst_case_cny(input_tokens, output_tokens) > self.cap_cny + 1e-9

    def check_before_sample(self, input_tokens: int, output_tokens: int) -> None:
        if self.would_exceed(input_tokens, output_tokens):
            raise BudgetExceeded(self.spent_cny, self.cap_cny)
