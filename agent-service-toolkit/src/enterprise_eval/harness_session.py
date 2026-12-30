"""A multi-round session with an edit budget, a targeting check and an out-of-distribution set.

This is the part that has to stay honest when the loop starts working. Three specific ways an
improvement loop lies to itself, and what is done about each:

* **It fits the cases it was shown.** `targeted()` compares per-case outcomes and refuses to
  call an edit targeted when it changed a case that was already passing. An edit that moves
  every case is not an improvement, it is a rewrite.
* **It edits without limit.** `EditBudget` caps rounds and total characters changed, and the
  session stops at the cap rather than continuing to find things to change.
* **It tunes on the test set.** Cases with `split="ood"` are scored every round but never fed
  to `propose`. Their failures are recorded, not optimised.

What this is not: a reproduction of RRSI. The official work is about self-referential edit
loops with a specific evaluation protocol; this is a small, offline, deterministic loop that
borrows the *shape* — edit history, per-round budget, targeted checks — and none of its
claims. Calling it "reference RRSI" is the most this can honestly be called, and only after
the numbers in the run record say something improved.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from enterprise_agents.store import digest
from enterprise_eval.harness_loop import (HarnessCase, LoopError, Workspace, compare, diagnose,
                                          evaluate, propose)
from enterprise_eval.rrsi_schedule import edit_budget
from enterprise_eval.rrsi_selection import RrsiConfig, judge

# RRSI's component vocabulary mapped onto this project's five surfaces. Only `skill` is a
# structural component there, so the novelty term is at most 1 here.
SURFACE_TO_COMPONENT = {"prompt": "prompt", "tool_description": "client_tool",
                        "skill": "skill", "context": "context_mgmt", "retrieval": "config"}

SPLITS = ("dev", "regression", "ood")


@dataclass(frozen=True)
class EditBudget:
    max_rounds: int = 3
    max_total_chars: int = 800
    max_edit_chars: int = 400

    def __post_init__(self):
        if not 1 <= self.max_rounds <= 10:
            raise LoopError("BUDGET_INVALID", "max_rounds must be 1..10")
        if not 1 <= self.max_total_chars <= 5000:
            raise LoopError("BUDGET_INVALID", "max_total_chars must be 1..5000")

    def spent(self, edits):
        return sum(len(entry["diff"]) for entry in edits)

    def allows(self, edits):
        return len(edits) < self.max_rounds and self.spent(edits) < self.max_total_chars


def targeted(before, after):
    """Did the edit change only what was failing, and change it in the right direction?

    `improved` — cases that were failing and now pass. `regressed` — cases that were passing
    and now fail. `collateral` — cases that were already passing and whose outcome changed in
    any way that is not a pass. An edit is targeted when it improved something and left every
    passing case passing.
    """
    prior = {row["id"]: row["passed"] for row in before["rows"]}
    now = {row["id"]: row["passed"] for row in after["rows"]}
    improved = sorted(cid for cid, ok in now.items() if ok and not prior.get(cid, False))
    regressed = sorted(cid for cid, ok in now.items() if not ok and prior.get(cid, False))
    untouched = sorted(cid for cid in now if prior.get(cid) == now[cid])
    return {"improved": improved, "regressed": regressed, "untouched": untouched,
            "targeted": bool(improved) and not regressed}


def candidate_hash(workspace: Workspace) -> str:
    return digest(json.dumps(workspace.as_dict(), ensure_ascii=False, sort_keys=True))


def freeze_candidate(root: str | Path, workspace: Workspace, *, approver: str,
                     note: str = "", candidate_sha256: str | None = None) -> dict:
    """Explicit freeze gate. OOD evaluation is forbidden until this has been called."""
    if not isinstance(approver, str) or not approver.strip():
        raise LoopError("OOD_APPROVER_REQUIRED", "explicit approver is required to freeze")
    sha = candidate_sha256 or candidate_hash(workspace)
    if len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha.lower()):
        raise LoopError("OOD_HASH_INVALID", "candidate_sha256 must be 64 hex characters")
    payload = {
        "frozen": True,
        "candidate_hash": sha,
        "workspace": workspace.as_dict(),
        "approver": approver,
        "note": note,
        "frozen_at": datetime.now(timezone.utc).isoformat(),
    }
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "freeze.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    return payload


def evaluate_ood_after_freeze(root: str | Path, workspace: Workspace, cases) -> dict | None:
    """Evaluate OOD once, only after an explicit freeze with a matching candidate hash."""
    root = Path(root)
    freeze_path = root / "freeze.json"
    if not freeze_path.exists():
        raise LoopError("OOD_NOT_FROZEN", "freeze_candidate must be called before OOD evaluation")
    frozen = json.loads(freeze_path.read_text(encoding="utf-8"))
    if frozen.get("frozen") is not True or not str(frozen.get("approver", "")).strip():
        raise LoopError("OOD_NOT_FROZEN", "freeze record is not an explicit approval")
    expected = candidate_hash(workspace)
    if frozen.get("candidate_hash") != expected:
        raise LoopError("OOD_HASH_MISMATCH",
                        f"frozen={frozen.get('candidate_hash')} current={expected}")
    ood_cases = [case for case in cases if case.split == "ood"]
    if not ood_cases:
        return None
    result = evaluate(workspace, ood_cases)
    payload = {
        "evaluated_after_freeze": True,
        "frozen_candidate_hash": expected,
        "approver": frozen.get("approver"),
        "passed": result.get("ood_passed", 0),
        "total": result.get("ood_total", 0),
        "rows": result["rows"],
    }
    (root / "ood-eval.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    return payload


def run_session(cases, baseline: Workspace, root: Path, budget: EditBudget = EditBudget(),
                decision: dict | None = None, rrsi: RrsiConfig | None = None, b_max: int = 2,
                *, diagnoser=None, proposer=None, evaluator=None):
    """Run rounds until nothing is left to try, the budget runs out, or an edit fails.

    OOD cases are never scored by this function. The summary contains no OOD numbers.
    OOD can only be evaluated by `evaluate_ood_after_freeze` after an explicit
    `freeze_candidate` with a matching candidate hash.

    Optional `diagnoser`, `proposer`, and `evaluator` hooks default to the offline
    deterministic functions in `harness_loop`, allowing callers to plug in `llm_advisor`
    and real-model evaluators while preserving identical RRSI and isolation constraints.
    """
    diagnose_fn = diagnoser or diagnose
    propose_fn = proposer or propose
    evaluate_fn = evaluator or evaluate

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    workspace = baseline
    edits = []
    # OOD is not scored per round. It is evaluated once after the candidate set is frozen
    # (i.e. when the session stops), and written to a separate file. Showing an OOD score
    # every round would turn it into an indirect tuning signal.
    non_ood = [case for case in cases if case.split != "ood"]
    current = evaluate_fn(workspace, non_ood)
    baseline_result = evaluate_fn(baseline, non_ood)
    stopped_by = "dev_clean"
    # S* only ever rises: RRSI keeps the best score seen, not the latest one.
    s_star = _score(current)
    incumbent_counts: dict[str, int] = {}

    while True:
        if len(edits) >= budget.max_rounds:
            stopped_by = "budget_rounds"
            break
        problems = diagnose_fn(current["rows"])
        # With RRSI's annealed budget a candidate may bundle b_t edits; without it, one.
        b_t = (edit_budget(len(edits), budget.max_rounds, 1, b_max) if rrsi else 1)
        hypotheses = propose_fn(problems, workspace, limit=b_t)
        if not hypotheses:
            stopped_by = "dev_clean" if not problems else "no_hypothesis"
            break
        # Two edits on the same surface would fight each other; keep the first of each.
        chosen, seen = [], set()
        for hypothesis in hypotheses:
            surface = hypothesis["patch"].surface
            if surface in seen:
                continue
            seen.add(surface)
            chosen.append(hypothesis)
        candidate = workspace
        for hypothesis in chosen:
            candidate = hypothesis["patch"].apply(candidate)
        after = evaluate_fn(candidate, non_ood)
        delta = compare(current, after)

        verdict = None
        if rrsi is not None:
            guards = []
            if after["regression_passed"] < current["regression_passed"]:
                guards.append(f"回归退化 {current['regression_passed']}"
                              f"→{after['regression_passed']}")
            cost_after = after["cost"].get(rrsi.cost_unit, after["cost"]["instruction_chars"])
            cost_before = current["cost"].get(rrsi.cost_unit, current["cost"]["instruction_chars"])
            verdict = judge(_score(after), cost_after,
                            _score(current), cost_before,
                            s_star, [SURFACE_TO_COMPONENT[h["patch"].surface] for h in chosen],
                            rrsi, incumbent_counts, guards)
            accepted = verdict.admissible
            reason = "rrsi_admissible" if accepted else "rrsi_rejected"
        else:
            accepted = delta["dev"]["delta"] > 0
            reason = "dev_gain" if accepted else "no_dev_gain"

        entry = _entry(len(edits) + 1, chosen, delta, targeted(current, after),
                       accepted=accepted, reason=reason, verdict=verdict, budget_t=b_t)
        # The character budget is a cap on what a round may add, not a threshold to cross:
        # a budget of one character must stop the first edit, not permit it.
        if budget.spent(edits) + len(entry["diff"]) > budget.max_total_chars:
            stopped_by = "budget_chars"
            break
        edits.append(entry)
        if not accepted:
            # A hypothesis that does not clear the bar is recorded and the session stops,
            # rather than spending the rest of the budget on variations of the same idea.
            stopped_by = "no_dev_gain" if rrsi is None else "rrsi_rejected"
            break
        for hypothesis in chosen:
            component = SURFACE_TO_COMPONENT[hypothesis["patch"].surface]
            incumbent_counts[component] = incumbent_counts.get(component, 0) + 1
        s_star = max(s_star, _score(after))
        workspace, current = candidate, after

    _append(root, edits)
    summary = {"rounds": len(edits), "chars_spent": budget.spent(edits),
               "stopped_by": stopped_by,
               "dev": f"{current['dev_passed']}/{current['dev_total']}",
               "regression": f"{current['regression_passed']}/{current['regression_total']}",
               "ood_status": "not_evaluated",
               "freeze_required": True,
               "baseline_dev": f"{baseline_result['dev_passed']}/{baseline_result['dev_total']}",
               "s_star": round(s_star, 4),
               "rrsi": ({"delta": rrsi.delta, "beta0": rrsi.beta0, "beta1": rrsi.beta1,
                         "w_s": rrsi.w_s, "w_c": rrsi.w_c, "w_n": rrsi.w_n,
                         "cost_unit": rrsi.cost_unit, "b_max": b_max}
                        if rrsi is not None else None),
               "workspace": workspace.as_dict(), "decision": decision,
               "note": "本轮不发布；接受的编辑只记录在案，不改动 src/；OOD 需显式冻结后单独评估。"}
    (root / "session.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2,
                                                  default=str), encoding="utf-8")
    return summary


def _score(result):
    """S: the dev pass rate. RRSI uses a weighted trial reward; a rate is the same shape."""
    return round(result["dev_passed"] / result["dev_total"], 4) if result["dev_total"] else 0.0


def _entry(index, hypotheses, delta, targeting, accepted, reason, verdict=None, budget_t=1):
    hypotheses = hypotheses if isinstance(hypotheses, list) else [hypotheses]
    diff = "\n".join(hypothesis["patch"].diff() for hypothesis in hypotheses)
    entry = {"round": index, "b_t": budget_t,
             "surface": hypotheses[0]["patch"].surface,
             "surfaces": [hypothesis["patch"].surface for hypothesis in hypotheses],
             "diagnosis": hypotheses[0]["diagnosis"],
             "diagnoses": [hypothesis["diagnosis"] for hypothesis in hypotheses],
             "cases": [case for hypothesis in hypotheses for case in hypothesis["cases"]],
             "diff": diff, "delta": delta, "targeting": targeting,
             "accepted": accepted, "reason": reason,
             "diff_sha256": digest(diff)}
    if verdict is not None:
        entry["rrsi"] = verdict.as_dict()
    return entry


def _append(root, edits):
    path = root / "edits.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        for entry in edits:
            stream.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def load_edits(root):
    path = Path(root) / "edits.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def edit_history(root):
    """The edit history as a reviewer needs it: what changed, what it bought, what it cost."""
    edits = load_edits(root)
    return {"edits": len(edits), "surfaces": sorted({e["surface"] for e in edits}),
            "accepted": sum(1 for e in edits if e["accepted"]),
            "rejected": sum(1 for e in edits if not e["accepted"]),
            "targeted": sum(1 for e in edits if e["targeting"]["targeted"]),
            "chars": sum(len(e["diff"]) for e in edits),
            "entries": [{"round": e["round"], "surface": e["surface"],
                         "accepted": e["accepted"], "reason": e["reason"],
                         "improved": e["targeting"]["improved"],
                         "regressed": e["targeting"]["regressed"]} for e in edits]}
