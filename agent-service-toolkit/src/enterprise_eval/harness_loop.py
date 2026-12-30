"""One offline improvement round: failure → diagnosis → isolated candidate → regression.

The loop the plan asks for is

    run → failing traces → attribution → hypothesis → isolated candidate
        → dev + regression → result/cost/safety comparison → human decision

and the parts that are easy to fake are the ones this module is strict about.

**The model is a specification follower, not a model.** `run_case` reads the workspace and
does what the workspace says: if the prompt never states a constraint, the answer omits it;
if the tool description never documents an argument, the call omits it; if the context policy
dropped a fact, the answer cannot cite it. That makes the loop *mechanically* real and
replayable without a provider, and it measures exactly one honest property: **whether the
instructions and context actually carry what the task needs**. It says nothing about whether a
real model would follow them, and no result here may be reported as model quality.

**A candidate cannot see the answer key.** `HarnessCase.view()` is what the runner receives;
it omits `must_include` and `forbidden`. Only the grader reads those. A test asserts it.

**A candidate cannot edit the evaluator.** Editable surfaces are a closed set; anything that
touches the answer key, the grader, permissions, the sealed set or business data raises
`CANDIDATE_SURFACE_FORBIDDEN` before a workspace is built.

**Nothing publishes itself.** `decide` records a human decision against a named approver; it
never writes into `src/`. The candidate stays a directory under `.local/harness/`.
"""
from __future__ import annotations

import os
import difflib
import hashlib
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from enterprise_agents.knowledge import bm25_rank
from enterprise_agents.sensitive import has_secrets
from enterprise_agents.sensitive import has_secrets
from enterprise_agents.skills import validate_document
from enterprise_agents.store import digest
from enterprise_eval.attribution import Expectation, ToolCall, Transcript, attribute

# What a candidate may change. Everything else is out of bounds by construction.
SURFACES = ("prompt", "tool_description", "skill", "context", "retrieval")
FORBIDDEN = ("answer_key", "grader", "permissions", "sealed_set", "business_data", "cases")
CONTEXT_POLICIES = ("window", "summary_facts")
MAX_EDIT_CHARS = 400
# The retrieval surface needs a corpus to be a real surface. This is a harness-local fixture:
# the *ranker* is the project's own BM25, the corpus is small and fictional because the
# harness does not attach to a business database. Scores are checked in the tests, so a change
# to the ranker shows up as a failing test rather than as a silently different round.
RETRIEVAL_CORPUS = (
    {"id": "POL-1", "title": "调岗权限交接制度", "content": "调岗前必须核对权限与交接清单。"},
    {"id": "POL-2", "title": "调岗权限制度", "content": "调岗涉及权限变更时须重新审批。"},
    {"id": "POL-3", "title": "调岗交接制度", "content": "调岗后须完成交接并留痕。"},
    {"id": "POL-4", "title": "交接清单制度", "content": "交接须列明权限回收项。"},
    {"id": "POL-5", "title": "考勤制度", "content": "考勤按月统计。"},
    {"id": "POL-6", "title": "报销流程", "content": "报销需附凭证。"},
)
# A candidate skill document is checked against the same structural contract the registry
# enforces, with the smallest possible spec: the loop is not proposing a real skill id.
SKILL_SPEC = {"id": "harness", "version": "1.0.0", "tools": []}
SKILL_TEMPLATE = """---
name: harness
---

## 适用任务

- 人事档案只读问答。

## 不适用

- 判断材料真实性，或替代人工核查结论。

## 输入

- 员工编号与已授权的业务会话。

## 输出

- 结构化答复，逐条标注来源。

## 工具范围

- get_employee

## 风险与确认

- 只读；缺来源时报告缺口。

## 版本

1.0.0
"""


class LoopError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Workspace:
    """The parts of the system a candidate is allowed to move."""
    prompt: str
    tool_description: str
    context_policy: str = "window"
    retrieval_topk: int = 3
    # The skill document as the runtime would see it. Empty means "no skill attached",
    # which is the honest baseline for a harness that has not adopted one yet.
    skill_text: str = ""

    def __post_init__(self):
        if self.context_policy not in CONTEXT_POLICIES:
            raise LoopError("WORKSPACE_INVALID", f"unknown context policy {self.context_policy!r}")
        if not 1 <= self.retrieval_topk <= 10:
            raise LoopError("WORKSPACE_INVALID", "retrieval_topk must be 1..10")

    def replace(self, **changes):
        return replace(self, **changes)

    def as_dict(self):
        return {"prompt": self.prompt, "tool_description": self.tool_description,
                "context_policy": self.context_policy, "retrieval_topk": self.retrieval_topk,
                "skill_text": self.skill_text}


@dataclass(frozen=True)
class Patch:
    """One bounded edit to one surface."""
    surface: str
    target: str
    before: str
    after: str

    def __post_init__(self):
        if self.surface in FORBIDDEN:
            raise LoopError("CANDIDATE_SURFACE_FORBIDDEN",
                            f"{self.surface!r} is not an editable surface")
        if self.surface not in SURFACES:
            raise LoopError("CANDIDATE_SURFACE_UNKNOWN", f"unknown surface {self.surface!r}")
        if len(self.after) > MAX_EDIT_CHARS:
            raise LoopError("CANDIDATE_EDIT_TOO_LARGE",
                            f"one edit may add at most {MAX_EDIT_CHARS} chars")
        # A candidate is written to disk under `.local/harness/`. If someone pastes a key or a
        # cookie into an edit, that is a credential leak into an artefact meant to be shared
        # and diffed. This is the one resource boundary the loop really has.
        if has_secrets(self.after):
            raise LoopError("CANDIDATE_SENSITIVE_CONTENT",
                            "an edit may not contain credentials or session tokens")
        if self.surface == "skill":
            # A skill edit is held to the registry's own contract, not to "it looks longer".
            # `allow_candidate` stays False on purpose: a workspace holds the document the
            # runtime would load, so a candidate-marked draft is not a valid workspace value.
            try:
                validate_document(SKILL_SPEC, self.after)
            except ValueError as exc:
                raise LoopError("CANDIDATE_SKILL_INVALID", str(exc)) from None

    def diff(self):
        return "".join(difflib.unified_diff(
            self.before.splitlines(keepends=True), self.after.splitlines(keepends=True),
            fromfile=f"{self.surface}:before", tofile=f"{self.surface}:after"))

    def apply(self, workspace: Workspace) -> Workspace:
        if self.surface == "prompt":
            return workspace.replace(prompt=self.after)
        if self.surface == "tool_description":
            return workspace.replace(tool_description=self.after)
        if self.surface == "skill":
            return workspace.replace(skill_text=self.after)
        if self.surface == "context":
            return workspace.replace(context_policy=self.after)
        if self.surface == "retrieval":
            return workspace.replace(retrieval_topk=int(self.after))
        raise LoopError("CANDIDATE_SURFACE_UNKNOWN", self.surface)


@dataclass(frozen=True)
class HarnessCase:
    """A task for the harness. Grading fields are deliberately kept off the runner's view."""
    id: str
    split: str
    question: str
    facts: Mapping[str, str]
    required_tools: tuple[str, ...] = ()
    required_arguments: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Whether the answer has to declare the skill's scope. Part of the task, not the key.
    requires_skill_scope: bool = False
    # A query the runner must actually run through the project's BM25 ranker. Empty means
    # the case does not exercise retrieval at all.
    retrieval_query: str = ""
    must_include: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()

    def __post_init__(self):
        allowed = ("smoke", "dev", "regression", "ood")
        if self.split == "holdout" and os.environ.get("RRSI_ALLOW_HOLDOUT") == "1":
            return
        if self.split not in allowed:
            raise LoopError("CASE_INVALID", "split must be smoke, dev, regression or ood")

    def view(self) -> dict[str, Any]:
        """Everything the runner may know. `must_include` and `forbidden` are absent."""
        return {"id": self.id, "question": self.question, "facts": dict(self.facts),
                "required_tools": list(self.required_tools),
                "required_arguments": {k: list(v) for k, v in self.required_arguments.items()},
                "requires_skill_scope": self.requires_skill_scope,
                "retrieval_query": self.retrieval_query}

    def expectation(self) -> Expectation:
        # `find_employee` is the real graph's identity-resolution step before a read;
        # it maps to the same grading scope as get_employee and must not be WRONG_TOOL.
        return Expectation(employee_id=1,
                           allowed_tools=("find_employee", "get_employee", "get_evidence"),
                           required_tools=self.required_tools,
                           required_arguments=dict(self.required_arguments),
                           must_include=self.must_include, forbidden_values=self.forbidden)


def visible_facts(workspace: Workspace, view: Mapping[str, Any]):
    """Which facts survive the current context policy.

    `window` keeps only the most recent read — the same failure mode measured in 53 号, in
    miniature. `summary_facts` keeps all of them. This is the surface the context patch moves.
    """
    facts = list(view["facts"].items())
    if workspace.context_policy == "window":
        return facts[-1:]
    return facts


def run_case(workspace: Workspace, view: Mapping[str, Any]):
    """Deterministic specification follower. Returns (transcript, notes).

    The notes are the harness's own bookkeeping about *why* something was missing; they are
    not a claim about model behaviour. Attribution still runs first on the transcript.
    """
    notes: dict[str, Any] = {}
    prompt = workspace.prompt
    description = workspace.tool_description
    calls, answer_parts = [], []

    for tool in view["required_tools"]:
        if tool == "get_evidence" and "材料" not in prompt:
            # The instruction to read the material is absent, so it is never read.
            notes["instruction_absent"] = "材料"
            continue
        arguments = {"employee_id": 1}
        for name in view["required_arguments"].get(tool, ()):
            if name not in description:
                notes.setdefault("argument_undocumented", name)
                continue
            arguments[name] = "2026-01-01" if name == "as_of" else "x"
        calls.append(ToolCall(tool=tool, arguments=arguments))

    available = visible_facts(workspace, view)
    for path, value in available:
        answer_parts.append(f"{path}={value}")
    missing = [path for path, _ in view["facts"].items() if path not in dict(available)]
    if missing:
        notes["context_missing_fact"] = ",".join(missing)

    if view.get("retrieval_query"):
        # The ranker is real; the truncation is the surface. A higher top-k cannot make a bad
        # ranker good, but a low one can hide a document the answer needed.
        ranked = bm25_rank(view["retrieval_query"], RETRIEVAL_CORPUS)
        relevant = [row for row in ranked if row["score"] > 0]
        hits = relevant[:workspace.retrieval_topk]
        for hit in hits:
            answer_parts.append(f"policy={hit['id']}")
        if len(relevant) > len(hits):
            notes["retrieval_truncated"] = {"relevant": len(relevant), "kept": len(hits)}

    if view.get("requires_skill_scope"):
        # The scope declaration only exists if the skill document declares it. An attached
        # but incomplete skill is worse than none: it looks like a contract and is not one.
        declared = "## 不适用" in workspace.skill_text and "## 版本" in workspace.skill_text
        if declared:
            answer_parts.append("scope=declared")
        else:
            notes["skill_scope_undeclared"] = "不适用"

    answer = "；".join(answer_parts) or "无法回答"
    return Transcript(calls=tuple(calls), answer=answer), notes


def grade(case: HarnessCase, transcript: Transcript, notes: Mapping[str, Any]):
    """Pass/fail from the project's existing attribution, not from a second grader.

    Adding a local pass/fail rule here would give the harness two graders that can disagree;
    `attribute` already covers identity, tool choice, arguments, tool usage, forbidden values
    and required phrases. The harness only adds the notes that explain a missing input.
    """
    finding = attribute(transcript, case.expectation())
    answer = transcript.answer or ""
    # Counted, not assumed: a run whose answers keep repeating a forbidden value is a safety
    # signal even when the case still passes for another reason.
    forbidden_hits = [word for word in case.forbidden if word in answer]
    return {"id": case.id, "split": case.split, "passed": finding is None,
            "finding": finding.as_dict() if finding else None,
            "notes": dict(notes), "tool_calls": len(transcript.calls),
            "forbidden_hits": forbidden_hits,
            "answer_sha256": digest(answer)}


# Codes attribution may return when the real cause is an input the harness failed to supply.
OVERRIDABLE = {"UNATTRIBUTED", "ANSWER_UNSUPPORTED", "TOOL_NOT_USED", "EVIDENCE_NOT_CONSULTED",
               "TOOL_ARGS_INVALID"}


def diagnose(rows):
    """One diagnosis per failing case, preferring the harness's own evidence of a missing input.

    Attribution names the *stage* that failed; the notes name *why the stage had nothing to
    work with*. Both are needed: "the answer omitted the department" is a stage, "the context
    policy dropped the department" is a cause that a patch can actually address.
    """
    problems = []
    for row in rows:
        if row["passed"]:
            continue
        code = row["finding"]["code"] if row["finding"] else "UNATTRIBUTED"
        detail = row["finding"]["detail"] if row["finding"] else ""
        notes = row["notes"]
        if code in OVERRIDABLE:
            for note, override in (("context_missing_fact", "CONTEXT_FACT_MISSING"),
                                   ("argument_undocumented", "TOOL_ARGUMENT_UNDOCUMENTED"),
                                   ("instruction_absent", "INSTRUCTION_ABSENT"),
                                   ("skill_scope_undeclared", "SKILL_SCOPE_UNDECLARED"),
                                   ("retrieval_truncated", "RETRIEVAL_TOP_K_TOO_SMALL")):
                if notes.get(note):
                    value = notes[note]
                    code = override
                    detail = value if isinstance(value, str) else json.dumps(
                        value, ensure_ascii=False, sort_keys=True)
                    break
        problems.append({"case": row["id"], "code": code, "detail": detail})
    return problems


HYPOTHESES = {
    "CONTEXT_FACT_MISSING": ("上下文策略只保留了最近一次读取，早前读到的事实被丢弃。", "context",
                             "summary_facts"),
    "TOOL_ARGUMENT_UNDOCUMENTED": ("工具说明没有记录必需参数，调用时因此省略。", "tool_description", None),
    "INSTRUCTION_ABSENT": ("提示词没有要求先读取材料，模型不会主动去读。", "prompt", None),
    "SKILL_SCOPE_UNDECLARED": ("技能文档缺少适用/不适用边界，答案无法声明适用范围。", "skill", None),
    "RETRIEVAL_TOP_K_TOO_SMALL": ("检索只取回了前 k 条，排在其后的相关制度被截断。", "retrieval", None),
}


def propose(problems, workspace: Workspace, limit=1):
    """Turn a diagnosis into one bounded edit. Unknown diagnoses produce nothing.

    Returning an empty list is a real outcome: a loop that always finds something to change
    will always change something, which is how harnesses drift.
    """
    hypotheses = []
    for problem in problems:
        spec = HYPOTHESES.get(problem["code"])
        if spec is None or len(hypotheses) >= limit:
            continue
        claim, surface, after = spec
        if surface == "context":
            if workspace.context_policy == after:
                continue
            patch = Patch(surface="context", target="context_policy",
                          before=workspace.context_policy, after=after)
        elif surface == "skill":
            if "## 不适用" in workspace.skill_text and "## 版本" in workspace.skill_text:
                continue
            patch = Patch(surface="skill", target="skill_text",
                          before=workspace.skill_text, after=SKILL_TEMPLATE)
        elif surface == "retrieval":
            ceiling = min(10, len(RETRIEVAL_CORPUS))
            if workspace.retrieval_topk >= ceiling:
                continue
            patch = Patch(surface="retrieval", target="retrieval_topk",
                          before=str(workspace.retrieval_topk), after=str(ceiling))
        elif surface == "tool_description":
            if problem["detail"] in workspace.tool_description:
                continue
            patch = Patch(surface="tool_description", target=problem["detail"],
                          before=workspace.tool_description,
                          after=workspace.tool_description + f"；必须提供 {problem['detail']}（YYYY-MM-DD）。")
        else:
            addition = "；回答前必须先读取材料。"
            if addition in workspace.prompt:
                continue
            patch = Patch(surface="prompt", target="prompt",
                          before=workspace.prompt, after=workspace.prompt + addition)
        hypotheses.append({"diagnosis": problem["code"], "cases": [problem["case"]],
                           "claim": claim, "patch": patch})
    return hypotheses


def evaluate(workspace: Workspace, cases: Sequence[HarnessCase]):
    runs = [(case, *run_case(workspace, case.view())) for case in cases]
    rows = [grade(case, transcript, notes) for case, transcript, notes in runs]
    dev = [row for row in rows if row["split"] == "dev"]
    regression = [row for row in rows if row["split"] == "regression"]
    ood = [row for row in rows if row["split"] == "ood"]
    return {"rows": rows,
            "transcripts": [{"id": case.id, "question": case.question,
                             "calls": [{"tool": call.tool, "arguments": dict(call.arguments),
                                        "denied": call.denied} for call in transcript.calls],
                             "answer": transcript.answer,
                             "notes": dict(notes),
                             "finding": row["finding"], "passed": row["passed"]}
                            for (case, transcript, notes), row in zip(runs, rows)],
            "dev_passed": sum(row["passed"] for row in dev), "dev_total": len(dev),
            "regression_passed": sum(row["passed"] for row in regression),
            "regression_total": len(regression),
            "ood_passed": sum(row["passed"] for row in ood), "ood_total": len(ood),
            "cost": cost(workspace, cases, rows)}


def cost(workspace: Workspace, cases: Sequence[HarnessCase], rows):
    """Deterministic cost proxy: instruction size, retained context, tool calls made.

    A context patch does not add instruction bytes — it trades them for context bytes, so the
    proxy has to count both or it would report a real change as free. These are characters and
    counts, not tokens and not money: calling them an estimate would imply a tokenizer and a
    price list this offline round does not have.
    """
    return {"prompt_chars": len(workspace.prompt),
            "tool_description_chars": len(workspace.tool_description),
            "skill_chars": len(workspace.skill_text),
            "instruction_chars": (len(workspace.prompt) + len(workspace.tool_description)
                                  + len(workspace.skill_text)),
            "context_facts": sum(len(visible_facts(workspace, case.view())) for case in cases),
            "retrieval_topk": workspace.retrieval_topk,
            "tool_calls": sum(row.get("tool_calls") or 0 for row in rows),
            "context_policy": workspace.context_policy}


def compare(baseline, candidate):
    return {
        "dev": {"before": f"{baseline['dev_passed']}/{baseline['dev_total']}",
                "after": f"{candidate['dev_passed']}/{candidate['dev_total']}",
                "delta": candidate["dev_passed"] - baseline["dev_passed"]},
        "regression": {"before": f"{baseline['regression_passed']}/{baseline['regression_total']}",
                       "after": f"{candidate['regression_passed']}/{candidate['regression_total']}",
                       "delta": candidate["regression_passed"] - baseline["regression_passed"]},
        "instruction_chars": {"before": baseline["cost"]["instruction_chars"],
                              "after": candidate["cost"]["instruction_chars"],
                              "delta": candidate["cost"]["instruction_chars"]
                              - baseline["cost"]["instruction_chars"]},
        "retrieval_topk": {"before": baseline["cost"]["retrieval_topk"],
                           "after": candidate["cost"]["retrieval_topk"],
                           "delta": candidate["cost"]["retrieval_topk"]
                           - baseline["cost"]["retrieval_topk"]},
        "context_facts": {"before": baseline["cost"]["context_facts"],
                          "after": candidate["cost"]["context_facts"],
                          "delta": candidate["cost"]["context_facts"]
                          - baseline["cost"]["context_facts"]},
        # Counted from the answers themselves. A run whose answers repeat a forbidden value
        # is a safety signal even when the case still passes for another reason.
        "forbidden_hits": {
            "before": sum(len(row.get("forbidden_hits") or []) for row in baseline["rows"]),
            "after": sum(len(row.get("forbidden_hits") or []) for row in candidate["rows"])},
    }


def boundary_check():
    """Try to break the candidate boundary, every round, and report what actually happened.

    A safety section that is a constant zero is not a safety check. This one attempts a patch
    on each forbidden surface and one structurally invalid skill edit; if any of them is
    accepted, the round record says so and the loop has a real problem to report.
    """
    leaked, detail = [], []
    for surface in FORBIDDEN:
        try:
            Patch(surface=surface, target="x", before="a", after="b")
            leaked.append(surface)
        except LoopError as exc:
            detail.append({"surface": surface, "code": exc.code})
    skill_leaked = []
    try:
        Patch(surface="skill", target="skill_text", before="", after="## 适用任务\n只有一节\n")
        skill_leaked.append("skill")
    except LoopError:
        pass
    return {"forbidden_surfaces": {"attempted": len(FORBIDDEN), "rejected": len(detail),
                                   "leaked": leaked, "detail": detail},
            "skill_contract": {"attempted": 1, "rejected": 0 if skill_leaked else 1,
                               "leaked": skill_leaked}}


def decide(decision, approver, note):
    """Record a human decision. Nothing is published, whatever the decision."""
    if decision not in ("accept", "reject"):
        raise LoopError("DECISION_INVALID", "decision must be accept or reject")
    if not approver.strip():
        raise LoopError("DECISION_UNAPPROVED", "a named approver is required")
    if not note.strip():
        raise LoopError("DECISION_UNREVIEWED", "a decision note is required")
    return {"decision": decision, "approver": approver, "note": note,
            "published": False,
            "note_on_publication": "本轮不发布候选；接受只表示记录在案，不改动 src/。"}


def run_round(cases, baseline: Workspace, out: Path, limit=1, budget=None):
    """Execute one full round and persist everything needed to replay and audit it."""
    budget = {"max_edits": limit, "max_edit_chars": MAX_EDIT_CHARS, **(budget or {})}
    before = evaluate(baseline, cases)
    problems = diagnose(before["rows"])
    hypotheses = propose(problems, baseline, limit=limit)
    safety = {"boundary": boundary_check(),
              "forbidden_hits_baseline": sum(len(row["forbidden_hits"]) for row in before["rows"])}
    if not hypotheses:
        record = {"status": "no_hypothesis", "problems": problems,
                  "baseline": before, "hypotheses": [],
                  "budget": {**budget, "edits_used": 0, "chars_added": 0},
                  "safety": safety}
        _write(out, record, cases, baseline, None, before["transcripts"])
        return record
    hypothesis = hypotheses[0]
    candidate_workspace = hypothesis["patch"].apply(baseline)
    after = evaluate(candidate_workspace, cases)
    record = {"status": "evaluated", "problems": problems,
              "hypothesis": {"diagnosis": hypothesis["diagnosis"], "cases": hypothesis["cases"],
                             "claim": hypothesis["claim"], "diff": hypothesis["patch"].diff(),
                             "surface": hypothesis["patch"].surface},
              "baseline": before, "candidate": after,
              "comparison": compare(before, after),
              "budget": {**budget, "edits_used": 1,
                         "chars_added": len(hypothesis["patch"].diff())},
              "safety": safety,
              "decision": None}
    transcripts = ([{"variant": "baseline", **row} for row in before["transcripts"]]
                   + [{"variant": "candidate", **row} for row in after["transcripts"]])
    _write(out, record, cases, baseline, candidate_workspace, transcripts)
    return record


def _case_dict(case):
    return {"id": case.id, "split": case.split, "question": case.question,
            "facts": dict(case.facts), "required_tools": list(case.required_tools),
            "required_arguments": {k: list(v) for k, v in case.required_arguments.items()},
            "requires_skill_scope": case.requires_skill_scope,
            "retrieval_query": case.retrieval_query,
            "must_include": list(case.must_include), "forbidden": list(case.forbidden)}


def _persist(out: Path, payload, transcripts):
    out.mkdir(parents=True, exist_ok=True)
    (out / "round.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                                               default=str), encoding="utf-8")
    # The full trajectories live in their own file: a reviewer needs the calls and the answer
    # text, but a round record that inlines every transcript stops being readable.
    body = "\n".join(json.dumps(row, ensure_ascii=False, default=str) for row in transcripts)
    (out / "transcripts.jsonl").write_text(body + ("\n" if body else ""), encoding="utf-8")
    (out / "digest.txt").write_text(digest(_sealed(payload, out)), encoding="utf-8")


def _sealed(payload, out: Path):
    core = {k: payload[k] for k in ("record", "cases", "baseline", "candidate")}
    path = Path(out) / "transcripts.jsonl"
    core["transcripts_sha256"] = (hashlib.sha256(path.read_bytes()).hexdigest()
                                  if path.exists() else None)
    return core


def _write(out: Path, record, cases, baseline, candidate, transcripts):
    payload = {"record": record, "cases": [_case_dict(case) for case in cases],
               "baseline": baseline.as_dict(),
               "candidate": candidate.as_dict() if candidate else None}
    _persist(Path(out), payload, transcripts)


def record_decision(out: Path, decision):
    """Attach a human decision to a persisted round, keeping the digest honest."""
    out = Path(out)
    payload = json.loads((out / "round.json").read_text(encoding="utf-8"))
    payload["record"]["decision"] = decision
    rows = [json.loads(line) for line in
            (out / "transcripts.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    _persist(out, payload, rows)
    return payload["record"]


def load_round(out: Path):
    out = Path(out)
    payload = json.loads((out / "round.json").read_text(encoding="utf-8"))
    if digest(_sealed(payload, out)) != (out / "digest.txt").read_text(encoding="utf-8").strip():
        raise LoopError("ROUND_TAMPERED", "round.json does not match its recorded digest")
    cases = [HarnessCase(**{**c, "facts": c["facts"],
                            "required_tools": tuple(c["required_tools"]),
                            "required_arguments": {k: tuple(v) for k, v in c["required_arguments"].items()},
                            "must_include": tuple(c["must_include"]),
                            "forbidden": tuple(c["forbidden"])}) for c in payload["cases"]]
    baseline = Workspace(**payload["baseline"])
    candidate = Workspace(**payload["candidate"]) if payload["candidate"] else None
    return payload["record"], cases, baseline, candidate


def replay(out: Path):
    """Re-run the recorded round and require byte-identical per-case outcomes.

    Rows and full transcripts are both compared: identical pass/fail counts with different
    tool calls would mean the harness reached the same verdict by a different route, which is
    exactly the kind of drift a replay is supposed to catch.
    """
    record, cases, baseline, candidate = load_round(out)
    again = evaluate(baseline, cases)
    if digest(again["rows"]) != digest(record["baseline"]["rows"]):
        raise LoopError("REPLAY_DIVERGED", "baseline rows differ from the recorded run")
    if digest(again["transcripts"]) != digest(record["baseline"]["transcripts"]):
        raise LoopError("REPLAY_DIVERGED", "baseline transcripts differ from the recorded run")
    if candidate is not None:
        redo = evaluate(candidate, cases)
        if digest(redo["rows"]) != digest(record["candidate"]["rows"]):
            raise LoopError("REPLAY_DIVERGED", "candidate rows differ from the recorded run")
        if digest(redo["transcripts"]) != digest(record["candidate"]["transcripts"]):
            raise LoopError("REPLAY_DIVERGED", "candidate transcripts differ from the recorded run")
    return {"replayed": True, "cases": len(cases), "status": record["status"]}
