"""Selection-side regularization, ported from RRSI's `rrsi/selection.py` (Apache-2.0).

Algorithm 2, as pure functions:

    ΔS = S' - S_t,   ΔC = (C' - C_t) / C_t

    ΔS > δ:      require ΔC <= β0 + β1·ΔS            (token-budget rule)
    otherwise:   require w_s·ΔS - w_c·ΔC + w_n·ν > 0 (shaped rule)

    admissible ⟺ S' >= S* - δ  and the rule above  and domain guards hold

The point of all of it is one sentence: **a gain inside the noise band is not a gain**. The
loop in `harness_session` used to accept anything with `dev delta > 0`, which on a
three-case set means one flipped case — and the variance experiment measured that flip at
13% per run. So the floor is not pedantry; without it the loop would "improve" on noise.

Two adaptations, both stated rather than hidden:

* **δ is estimated, not inherited.** RRSI ships δ = 0.017 for 178 trials; that number says
  nothing about a 3-case set. `estimate_delta` derives it from the observed flip rate, so
  the floor scales with how little evidence the suite actually provides.
* **C is instruction characters, not inference tokens.** This loop never calls a model, so
  there is no token count to charge. The rule's shape is identical; the unit is not, and
  `RrsiConfig.cost_unit` says which one was used so a report cannot quietly compare them.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

# RRSI's structural components. A candidate touching one of these adds machinery rather than
# changing text. Only `skill` exists in this project's surface set, so novelty is at most 1
# here — the mechanism is ported, its effect is not.
K_STR = ("client_tool", "skill", "memory", "subagent")


@dataclass(frozen=True)
class RrsiConfig:
    delta: float = 0.25
    beta0: float = 0.10
    beta1: float = 10.0
    w_s: float = 1.0
    w_c: float = 1.0
    w_n: float = 1.0
    cost_unit: str = "instruction_chars"

    def __post_init__(self):
        if not 0 <= self.delta <= 1:
            raise ValueError("delta must be in [0, 1]")
        if self.beta0 < 0 or self.beta1 < 0:
            raise ValueError("beta must be non-negative")


@dataclass
class Decision:
    admissible: bool
    reason: str
    delta_s: float | None = None
    delta_c: float | None = None
    novelty: int = 0
    floor: float | None = None

    def as_dict(self):
        return {"admissible": self.admissible, "reason": self.reason,
                "delta_s": self.delta_s, "delta_c": self.delta_c,
                "novelty": self.novelty, "floor": self.floor}


def estimate_delta(pass_rate: float, trials: int, z: float = 2.0) -> float:
    """Two standard deviations of the score, from the observed pass rate and trial count.

    `trials` is the number of scored runs behind the score (cases × repeats). With three
    cases and a 13% flip rate this returns something large — which is the honest answer:
    a small suite cannot resolve a small improvement.
    """
    if trials <= 0:
        return 1.0
    rate = min(max(pass_rate, 0.0), 1.0)
    spread = math.sqrt(max(rate * (1 - rate), 1e-9) / trials)
    return round(min(1.0, z * spread), 4)


def novelty(components, incumbent_counts):
    """ν: structural components the candidate touches that no winning edit has touched."""
    return sum(1 for name in set(components)
               if name in K_STR and incumbent_counts.get(name, 0) == 0)


def relative_cost_change(candidate_cost, incumbent_cost):
    if not incumbent_cost:
        return 0.0
    return (candidate_cost - incumbent_cost) / incumbent_cost


def cost_rule(delta_s, delta_c, nov, delta, config):
    """The two-branch condition of Algorithm 2, line 5."""
    if delta_s > delta:
        budget = config.beta0 + config.beta1 * delta_s
        ok = delta_c <= budget
        return ok, (f"增益 {delta_s:+.4f} > δ {delta:.4f}；成本变化 {delta_c:+.3f} "
                    f"{'≤' if ok else '>'} 预算 {budget:.3f}"
                    f"（β0 {config.beta0} + β1 {config.beta1}×ΔS）")
    shaped = config.w_s * delta_s - config.w_c * delta_c + config.w_n * nov
    ok = shaped > 0
    return ok, (f"增益 {delta_s:+.4f} 在 δ {delta:.4f} 内；整形分 "
                f"{config.w_s}×ΔS − {config.w_c}×ΔC + {config.w_n}×ν = {shaped:+.4f} "
                f"{'>' if ok else '≤'} 0（ν={nov}）")


def judge(score, cost, incumbent_score, incumbent_cost, s_star, components, config,
          incumbent_counts=None, guard_failures=None):
    """One candidate against the incumbent. Order matters: floor, then rule, then guards."""
    delta_s = score - incumbent_score
    delta_c = relative_cost_change(cost, incumbent_cost)
    nov = novelty(components, incumbent_counts or {})
    floor = s_star - config.delta
    decision = Decision(False, "", round(delta_s, 4), round(delta_c, 4), nov, round(floor, 4))
    if score < floor:
        decision.reason = (f"低于噪声下限：S' {score:.4f} < S* {s_star:.4f} − δ "
                           f"{config.delta:.4f}")
        return decision
    ok, why = cost_rule(delta_s, delta_c, nov, config.delta, config)
    if not ok:
        decision.reason = f"成本规则未通过：{why}"
        return decision
    if guard_failures:
        decision.reason = "领域守卫未通过：" + "；".join(guard_failures)
        return decision
    decision.admissible = True
    decision.reason = f"可接受：{why}"
    return decision
