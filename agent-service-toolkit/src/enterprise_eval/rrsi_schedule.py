"""Annealed edit budget, ported from RRSI's `rrsi/schedule.py` (Apache-2.0).

The formula is the paper's Eq. (anneal):

    b_t = ceil( b_min + (b_max - b_min) · ½(1 + cos(πt/T)) ),  t = 0..T-1

Early rounds may bundle several coordinated edits in one candidate; late rounds become
sparse and attributable. What it bounds is `||z_t||_0` — how many independent edits one
proposal may carry — and nothing else. The set of mechanisms the harness may eventually
contain stays open.

Reimplemented rather than imported: the upstream module is 20 lines of arithmetic with a
float guard, and vendoring a whole package for it would add a dependency to a project that
does not otherwise have one.
"""
from __future__ import annotations

import math


def edit_budget(t: int, total: int, b_min: int = 1, b_max: int = 3) -> int:
    """`b_t` for round `t` (0-indexed) of a `total`-round run."""
    if total <= 0:
        return int(b_max)
    t = max(0, min(int(t), int(total)))
    value = b_min + (b_max - b_min) * 0.5 * (1.0 + math.cos(math.pi * t / total))
    # Guard against 1.0000000002 -> 2 from floating error at t = T.
    return int(math.ceil(round(value, 9)))


def budget_table(total: int, b_min: int = 1, b_max: int = 3) -> list[int]:
    return [edit_budget(t, total, b_min, b_max) for t in range(total)]
