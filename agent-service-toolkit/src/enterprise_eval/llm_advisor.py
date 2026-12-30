"""LLM-assisted root-cause diagnosis and multi-candidate patch proposal with Python hard guards.

Architecture ("LLM explores, Python constrains, Harness evaluates, Human approves"):

1. `build_blind_trace()` — strips answer keys (`must_include`, `forbidden`, regex literals) and
   hard-blocks `ood`/`holdout` splits before anything reaches an LLM.
2. `llm_diagnose()` + `verify_diagnosis()` — LLM reads blinded failure traces to infer semantic
   root causes (including `GRADER_LEXICAL_STRICTNESS` to avoid overfitting strict regexes), then
   Python verifies enum membership, trace evidence grounding, and forbidden-surface boundaries.
3. `aggregate_diagnoses()` — clusters verified dev diagnoses and separates grader-audit items.
4. `llm_propose()` + `validate_candidate_patch()` — LLM proposes K diverse candidate strategies
   bounded by RRSI annealed budget `b_t`; Python instantiates `harness_loop.Patch` (inheriting
   `SURFACES`, `FORBIDDEN`, `MAX_EDIT_CHARS`, `has_secrets`, `validate_document`) and applies
   `anti_overfit_patch_guard()` to reject hardcoded case IDs/dates/entity names.

Nothing here auto-publishes or modifies `src/`. Every surviving candidate must still clear
independent `dev` + `regression` evaluation, RRSI selection (`rrsi_selection.judge`), and
explicit human approval (`decide` + `freeze_candidate`).
"""
from __future__ import annotations

import difflib
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from enterprise_eval.harness_loop import FORBIDDEN, SURFACES, LoopError, Patch, Workspace

DIAGNOSIS_CATEGORIES = (
    "PROMPT_ROUTING_GAP",
    "PROMPT_BOUNDARY_GAP",
    "TOOL_SCHEMA_AMBIGUOUS",
    "TOOL_POLICY_BLOCKED",
    "CONTEXT_LOSS",
    "RETRIEVAL_MISS",
    "GRADER_LEXICAL_STRICTNESS",
    "MODEL_STOCHASTICITY",
    "UNKNOWN",
)

ALLOWED_DIAGNOSIS_SURFACES = SURFACES + ("grader_audit", "none")

FORBIDDEN_TRACE_KEYS = frozenset({
    "must_include",
    "forbidden",
    "forbidden_values",
    "forbidden_claims",
    "expected_arguments",
    "expected_params",
    "answer_key",
    "gold",
})

FORBIDDEN_PROPOSAL_SPLITS = frozenset({"ood", "holdout"})

KNOWN_TOOL_NAMES = frozenset({
    "find_person",
    "query_events",
    "get_evidence",
    "get_change_log",
    "find_employee",
    "get_employee",
})

_SPECIFIC_ID_RE = re.compile(r"\b[PESR]\d{3}\b")
_CONCRETE_DATE_RE = re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b")
_MIN_CONFIDENCE = 0.35

LLMCaller = Callable[[str, str], str]


@dataclass(frozen=True)
class DiagnosisResult:
    case_id: str
    failure_code: str
    root_cause_category: str
    target_surface: str
    summary: str
    evidence: tuple[str, ...] = ()
    alternative_causes: tuple[str, ...] = ()
    confidence: float = 0.0
    verified: bool = False
    verification_notes: tuple[str, ...] = ()
    raw_category: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "failure_code": self.failure_code,
            "root_cause_category": self.root_cause_category,
            "target_surface": self.target_surface,
            "summary": self.summary,
            "evidence": list(self.evidence),
            "alternative_causes": list(self.alternative_causes),
            "confidence": self.confidence,
            "verified": self.verified,
            "verification_notes": list(self.verification_notes),
            "raw_category": self.raw_category,
        }


@dataclass(frozen=True)
class CandidateProposal:
    proposal_id: str
    strategy: str
    rationale: str
    target_categories: tuple[str, ...]
    patches: tuple[Patch, ...] = ()
    accepted_by_guard: bool = False
    guard_errors: tuple[str, ...] = ()
    edit_count: int = 0
    raw_edits: tuple[Mapping[str, Any], ...] = field(default_factory=tuple)

    def apply(self, workspace: Workspace) -> Workspace:
        if not self.accepted_by_guard:
            raise LoopError("CANDIDATE_GUARD_REJECTED", "; ".join(self.guard_errors))
        current = workspace
        for patch in self.patches:
            current = patch.apply(current)
        return current

    def as_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "strategy": self.strategy,
            "rationale": self.rationale,
            "target_categories": list(self.target_categories),
            "edit_count": self.edit_count,
            "accepted_by_guard": self.accepted_by_guard,
            "guard_errors": list(self.guard_errors),
            "patches": [
                {
                    "surface": p.surface,
                    "target": p.target,
                    "before_len": len(p.before),
                    "after_len": len(p.after),
                    "diff": p.diff(),
                    "after": p.after,
                }
                for p in self.patches
            ],
        }


def _strip_code_fence(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = _strip_code_fence(raw_text)
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            return {}
        try:
            obj = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return {}
    return obj if isinstance(obj, dict) else {}


def build_blind_trace(
    row: Mapping[str, Any],
    *,
    case: Mapping[str, Any] | None = None,
    workspace: Workspace | None = None,
    for_proposal: bool = True,
) -> dict[str, Any]:
    """Project one failed execution into a strictly blinded trace for LLM analysis.

    - Hard-blocks `ood` and `holdout` splits when `for_proposal=True`.
    - Never exposes `must_include`, `forbidden`, expected parameter keys, or raw regex strings.
    """
    split = str((case or {}).get("split") or row.get("split") or "dev").strip().lower()
    if for_proposal and split in FORBIDDEN_PROPOSAL_SPLITS:
        raise LoopError(
            "ADVISOR_SPLIT_FORBIDDEN",
            f"split={split!r} may not be fed into diagnosis/proposal loop",
        )

    finding = row.get("finding") or {}
    failure_code = str(finding.get("code") or "UNATTRIBUTED")
    raw_detail = str(finding.get("detail") or "")
    # Never leak gold answer regexes or forbidden answer strings into LLM input.
    if failure_code in {"REQUIRED_PHRASE_MISSING", "FORBIDDEN_VALUE", "ANSWER_UNSUPPORTED", "TOOL_RESULT_MISREAD"}:
        safe_detail = f"stage={failure_code} (expected phrasing withheld by blind projection)"
    else:
        safe_detail = raw_detail[:200]

    raw_calls = row.get("tool_calls") or []
    sanitized_calls = []
    for call in raw_calls:
        if isinstance(call, Mapping):
            sanitized_calls.append({
                "name": str(call.get("name") or call.get("tool") or ""),
                "arguments": dict(call.get("arguments") or {}),
            })
        elif isinstance(call, str):
            sanitized_calls.append({"name": call, "arguments": {}})

    payload: dict[str, Any] = {
        "case_id": str(row.get("case_id") or row.get("id") or (case or {}).get("id") or "UNKNOWN"),
        "split": split,
        "category": str(row.get("category") or (case or {}).get("category") or "unknown"),
        "question": str((case or {}).get("question") or row.get("question") or ""),
        "status": str(row.get("status") or "completed"),
        "failure_code": failure_code,
        "failure_stage_summary": safe_detail,
        "tool_calls": sanitized_calls,
        "answer_excerpt": str(row.get("answer") or "")[:600],
    }
    if workspace is not None:
        payload["current_prompt"] = workspace.prompt
        payload["current_tool_description"] = workspace.tool_description

    # Defense-in-depth: guarantee no forbidden answer-key fields slipped in.
    for forbidden_key in FORBIDDEN_TRACE_KEYS:
        payload.pop(forbidden_key, None)
    return payload


def _trace_corpus_text(blind_trace: Mapping[str, Any]) -> str:
    parts = [
        str(blind_trace.get("case_id") or ""),
        str(blind_trace.get("question") or ""),
        str(blind_trace.get("failure_code") or ""),
        str(blind_trace.get("failure_stage_summary") or ""),
        str(blind_trace.get("answer_excerpt") or ""),
        json.dumps(blind_trace.get("tool_calls") or [], ensure_ascii=False),
        str(blind_trace.get("current_prompt") or ""),
        str(blind_trace.get("current_tool_description") or ""),
    ]
    return "\n".join(parts)


def verify_diagnosis(
    raw: Mapping[str, Any],
    blind_trace: Mapping[str, Any],
) -> DiagnosisResult:
    """Deterministic Python fact-checker for one LLM root-cause diagnosis."""
    case_id = str(blind_trace.get("case_id") or raw.get("case_id") or "UNKNOWN")
    failure_code = str(blind_trace.get("failure_code") or "UNATTRIBUTED")
    raw_cat = str(raw.get("root_cause_category") or "UNKNOWN").strip().upper()
    raw_surface = str(raw.get("target_surface") or "none").strip().lower()
    summary = str(raw.get("summary") or "").strip()[:300]
    evidence_list = [str(e).strip() for e in (raw.get("evidence") or []) if str(e).strip()][:5]
    alt_list = [str(a).strip() for a in (raw.get("alternative_causes") or []) if str(a).strip()][:4]

    try:
        conf = float(raw.get("confidence", 0.0))
    except (TypeError, ValueError):
        conf = 0.0
    conf = round(max(0.0, min(1.0, conf)), 3)

    notes: list[str] = []
    category = raw_cat
    surface = raw_surface

    if category not in DIAGNOSIS_CATEGORIES:
        notes.append(f"INVALID_CATEGORY:{raw_cat}")
        category = "UNKNOWN"

    if surface in FORBIDDEN:
        notes.append(f"FORBIDDEN_SURFACE_BLOCKED:{surface}")
        category = "UNKNOWN"
        surface = "none"
    elif surface not in ALLOWED_DIAGNOSIS_SURFACES:
        notes.append(f"INVALID_SURFACE:{surface}")
        surface = "none"

    if category == "GRADER_LEXICAL_STRICTNESS" and surface != "grader_audit":
        surface = "grader_audit"
        notes.append("ROUTED_TO_GRADER_AUDIT")

    if not evidence_list:
        notes.append("MISSING_EVIDENCE")
        category = "UNKNOWN"
        surface = "none"
    else:
        corpus = _trace_corpus_text(blind_trace)
        called_tools = {
            str(c.get("name") or "")
            for c in (blind_trace.get("tool_calls") or [])
            if isinstance(c, Mapping)
        }
        trace_ids = set(_SPECIFIC_ID_RE.findall(corpus))
        ungrounded: list[str] = []
        for ev in evidence_list:
            for cited_id in _SPECIFIC_ID_RE.findall(ev):
                if cited_id not in trace_ids:
                    ungrounded.append(f"id:{cited_id}")
            # If evidence asserts "调用了 <tool>" (not negated), check tool was actually called.
            for tool in KNOWN_TOOL_NAMES:
                if tool in ev and tool not in corpus:
                    ungrounded.append(f"tool:{tool}")
                elif (
                    tool in ev
                    and tool not in called_tools
                    and re.search(rf"(?<!never\s)(?<!not\s)(?<!未)(?<!没有)(?:调用了|执行了|called)\s*[`\"']?{tool}", ev, re.IGNORECASE)
                ):
                    ungrounded.append(f"uncalled_tool:{tool}")
        if ungrounded:
            notes.append("UNGROUNDED_EVIDENCE:" + ",".join(sorted(set(ungrounded))[:4]))
            category = "UNKNOWN"
            surface = "none"

    if category != "UNKNOWN" and conf < _MIN_CONFIDENCE:
        notes.append(f"LOW_CONFIDENCE:{conf}")
        category = "UNKNOWN"
        surface = "none"

    verified = (category != "UNKNOWN") and not any(
        n.startswith(("INVALID_CATEGORY", "FORBIDDEN_SURFACE_BLOCKED", "MISSING_EVIDENCE", "UNGROUNDED_EVIDENCE"))
        for n in notes
    )

    return DiagnosisResult(
        case_id=case_id,
        failure_code=failure_code,
        root_cause_category=category,
        target_surface=surface,
        summary=summary or "证据不足，无法确认根因",
        evidence=tuple(evidence_list),
        alternative_causes=tuple(alt_list),
        confidence=conf,
        verified=verified,
        verification_notes=tuple(notes),
        raw_category=raw_cat,
    )


DIAGNOSE_SYSTEM_PROMPT = """你是 Agent Harness 根因诊断专家。你会收到一条或多条已脱敏的失败执行轨迹（不含答案正则）。
请严格基于轨迹中观察到的事实分析最可能的根因，不要编造未出现的工具调用、编号或参数。

只能输出合法 JSON，格式为：
{
  "diagnoses": [
    {
      "case_id": "原样填写",
      "root_cause_category": "必须从以下集合单选: PROMPT_ROUTING_GAP | PROMPT_BOUNDARY_GAP | TOOL_SCHEMA_AMBIGUOUS | TOOL_POLICY_BLOCKED | CONTEXT_LOSS | RETRIEVAL_MISS | GRADER_LEXICAL_STRICTNESS | MODEL_STOCHASTICITY | UNKNOWN",
      "target_surface": "必须从以下集合单选: prompt | tool_description | skill | context | retrieval | grader_audit | none",
      "summary": "一句简洁中文根因说明",
      "evidence": ["引用轨迹中实际出现的客观事实1", "客观事实2"],
      "alternative_causes": ["其他可能原因"],
      "confidence": 0.0到1.0之间小数
    }
  ]
}

判断原则：
1. 若模型回答内容其实完全诚实准确（例如正确说明“未记载”或“归属不一致”），仅因措辞未命中严格正则被判失败，选 GRADER_LEXICAL_STRICTNESS，target_surface=grader_audit；
2. 若模型把明确的人员编号（如 P001）误传给按姓名查人的 find_person，或有 source_id 却不调 get_evidence，选 PROMPT_ROUTING_GAP，target_surface=prompt；
3. 若模型未遵循未找到≠不存在、禁止脑补纠错、冲突核查或时间边界规则，选 PROMPT_BOUNDARY_GAP，target_surface=prompt；
4. 若工具调用触发了运行时 allowlist/PilotStop 或服务端内部异常（RUNNER_ERROR / ServiceInternalError / ServiceTimeoutError），区分是 Prompt 引导缺失导致越界传参，还是真正的服务鉴权阻断（仅 HTTP 401/403 ServiceAuthError），据此选 PROMPT_ROUTING_GAP、PROMPT_BOUNDARY_GAP 或 TOOL_POLICY_BLOCKED；
5. 证据不足时务必返回 UNKNOWN，不要硬猜。"""


def llm_diagnose(
    blind_traces: Sequence[Mapping[str, Any]],
    *,
    llm_fn: LLMCaller,
    batch_size: int = 8,
) -> list[DiagnosisResult]:
    """Run LLM root-cause analysis on blinded failure traces and verify every output in Python."""
    if not blind_traces:
        return []
    results: list[DiagnosisResult] = []
    for start in range(0, len(blind_traces), max(1, batch_size)):
        chunk = list(blind_traces[start : start + max(1, batch_size)])
        user_payload = json.dumps({"traces": chunk}, ensure_ascii=False, indent=2)
        raw_text = llm_fn(DIAGNOSE_SYSTEM_PROMPT, user_payload)
        parsed = _parse_json_object(raw_text)
        items = parsed.get("diagnoses")
        if not isinstance(items, list):
            items = [parsed] if parsed.get("case_id") else []
        by_id = {str(it.get("case_id")): it for it in items if isinstance(it, Mapping)}
        for idx, trace in enumerate(chunk):
            cid = str(trace.get("case_id") or "")
            raw_item = by_id.get(cid) or (items[idx] if idx < len(items) and isinstance(items[idx], Mapping) else {})
            results.append(verify_diagnosis(raw_item, trace))
    return results


def aggregate_diagnoses(diagnoses: Sequence[DiagnosisResult]) -> dict[str, Any]:
    """Cluster verified diagnoses for proposal while isolating grader-audit and unknown items."""
    clusters: dict[tuple[str, str], list[DiagnosisResult]] = defaultdict(list)
    grader_audits: list[dict[str, Any]] = []
    unknown_or_noise: list[dict[str, Any]] = []

    for d in diagnoses:
        if not d.verified or d.root_cause_category in {"UNKNOWN", "MODEL_STOCHASTICITY"}:
            unknown_or_noise.append(d.as_dict())
            continue
        if d.root_cause_category == "GRADER_LEXICAL_STRICTNESS" or d.target_surface == "grader_audit":
            grader_audits.append(d.as_dict())
            continue
        clusters[(d.root_cause_category, d.target_surface)].append(d)

    actionable = []
    for (cat, surf), rows in sorted(clusters.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        actionable.append({
            "root_cause_category": cat,
            "target_surface": surf,
            "count": len(rows),
            "case_ids": sorted({r.case_id for r in rows}),
            "avg_confidence": round(sum(r.confidence for r in rows) / len(rows), 3),
            "summaries": list(dict.fromkeys(r.summary for r in rows))[:4],
            "sample_evidence": list(dict.fromkeys(ev for r in rows for ev in r.evidence))[:6],
        })
    return {
        "total_diagnosed": len(diagnoses),
        "verified_count": sum(1 for d in diagnoses if d.verified),
        "actionable_clusters": actionable,
        "grader_audit_items": grader_audits,
        "unknown_or_noise": unknown_or_noise,
    }


def _added_text(before: str, after: str) -> str:
    added = []
    for line in difflib.ndiff(before.splitlines(), after.splitlines()):
        if line.startswith("+ "):
            added.append(line[2:])
    return "\n".join(added)


def anti_overfit_patch_guard(
    before: str,
    after: str,
    *,
    forbidden_literals: Sequence[str] = (),
) -> list[str]:
    """Reject candidate edits that hardcode specific fixture IDs, dates, or dev entities."""
    added = _added_text(before, after)
    if not added.strip():
        return []
    errors: list[str] = []
    ids = sorted(set(_SPECIFIC_ID_RE.findall(added)))
    if ids:
        errors.append(f"PATCH_CASE_OVERFIT: hardcodes specific IDs {ids}")
    dates = sorted(set(_CONCRETE_DATE_RE.findall(added)))
    if dates:
        errors.append(f"PATCH_CASE_OVERFIT: hardcodes concrete dates {dates}")
    leaked_literals = sorted({lit for lit in forbidden_literals if lit and len(lit) >= 2 and lit in added})
    if leaked_literals:
        errors.append(f"PATCH_CASE_OVERFIT: hardcodes dev entities {leaked_literals[:5]}")
    return errors


def validate_candidate_patch(
    raw_candidate: Mapping[str, Any],
    workspace: Workspace,
    *,
    max_edits: int,
    forbidden_literals: Sequence[str] = (),
) -> CandidateProposal:
    """Validate an LLM-proposed candidate through all Python hard gates & `harness_loop.Patch`."""
    pid = str(raw_candidate.get("proposal_id") or "cand-1").strip()
    strategy = str(raw_candidate.get("strategy") or "unnamed").strip()
    rationale = str(raw_candidate.get("rationale") or "").strip()[:300]
    cats = tuple(str(c).strip() for c in (raw_candidate.get("target_categories") or []) if str(c).strip())
    raw_edits = [e for e in (raw_candidate.get("edits") or []) if isinstance(e, Mapping)]

    errors: list[str] = []
    patches: list[Patch] = []
    seen_surfaces: set[str] = set()

    if not raw_edits:
        errors.append("EMPTY_PROPOSAL: no edits supplied")
    if len(raw_edits) > max_edits:
        errors.append(f"EDIT_BUDGET_EXCEEDED: {len(raw_edits)} edits > budget b_t={max_edits}")

    surface_before = {
        "prompt": workspace.prompt,
        "tool_description": workspace.tool_description,
        "skill": workspace.skill_text,
        "context": workspace.context_policy,
        "retrieval": str(workspace.retrieval_topk),
    }

    for idx, edit in enumerate(raw_edits):
        surface = str(edit.get("surface") or "").strip().lower()
        target = str(edit.get("target") or surface or f"edit-{idx}").strip()
        after = str(edit.get("after") or "").strip()
        if surface in seen_surfaces:
            errors.append(f"DUPLICATE_SURFACE:{surface}")
            continue
        seen_surfaces.add(surface)
        before = surface_before.get(surface, "")
        if surface in SURFACES and after == before:
            errors.append(f"NOOP_EDIT:{surface}")
            continue
        try:
            patch = Patch(surface=surface, target=target, before=before, after=after)
        except LoopError as exc:
            errors.append(f"{exc.code}: {exc}")
            continue
        overfit_errs = anti_overfit_patch_guard(before, after, forbidden_literals=forbidden_literals)
        if overfit_errs:
            errors.extend(overfit_errs)
            continue
        patches.append(patch)

    accepted = bool(patches) and not errors
    return CandidateProposal(
        proposal_id=pid,
        strategy=strategy,
        rationale=rationale,
        target_categories=cats,
        patches=tuple(patches),
        accepted_by_guard=accepted,
        guard_errors=tuple(errors),
        edit_count=len(raw_edits),
        raw_edits=tuple(raw_edits),
    )


PROPOSE_SYSTEM_PROMPT = """你是 Agent Harness 策略设计专家。根据 dev 集聚合根因和当前 Workspace，生成多个不同方向的通用候选修改方案。

硬性约束（违反会被 Python 门禁直接拒绝）：
1. 只能修改允许的表面: prompt | tool_description | skill | context | retrieval；严禁修改 grader/permissions/answer_key/cases；
2. 每个候选最多包含 `max_edits` 条修改，且同一候选内不能重复修改同一表面；
3. 单次修改后的 `after` 全文不得超过 400 个字符（保持高度精炼，禁止冗长模板）；
4. 严禁硬编码具体测试题编号（如 P001、S009、E012）、具体测试日期（如 2024-06-30，允许写 YYYY-MM-DD 格式占位符）或具体机构/人名；
5. 规则必须通用、可泛化，并兼顾防误用护栏（例如放行直查时必须提醒核验归属冲突）。

只能输出合法 JSON：
{
  "candidates": [
    {
      "proposal_id": "cand-A",
      "strategy": "简洁策略名",
      "rationale": "一句说明针对哪些根因簇及为何泛化",
      "target_categories": ["PROMPT_ROUTING_GAP"],
      "edits": [
        {
          "surface": "prompt",
          "target": "prompt",
          "after": "修改后的完整 prompt 文本（<=400字）"
        }
      ]
    }
  ]
}"""


def llm_propose(
    aggregated: Mapping[str, Any],
    workspace: Workspace,
    *,
    llm_fn: LLMCaller,
    max_edits: int = 1,
    n_candidates: int = 2,
    forbidden_literals: Sequence[str] = (),
) -> list[CandidateProposal]:
    """Generate K candidate proposals via LLM and filter every one through Python hard guards."""
    clusters = aggregated.get("actionable_clusters") or []
    if not clusters or max_edits <= 0:
        return []
    user_payload = json.dumps(
        {
            "max_edits": max_edits,
            "n_candidates": n_candidates,
            "current_workspace": workspace.as_dict(),
            "actionable_clusters": clusters,
        },
        ensure_ascii=False,
        indent=2,
    )
    raw_text = llm_fn(PROPOSE_SYSTEM_PROMPT, user_payload)
    parsed = _parse_json_object(raw_text)
    raw_candidates = parsed.get("candidates")
    if not isinstance(raw_candidates, list):
        return []
    proposals: list[CandidateProposal] = []
    for idx, item in enumerate(raw_candidates[: max(1, n_candidates + 1)]):
        if not isinstance(item, Mapping):
            continue
        enriched = dict(item)
        enriched.setdefault("proposal_id", f"cand-{idx + 1}")
        proposals.append(
            validate_candidate_patch(
                enriched,
                workspace,
                max_edits=max_edits,
                forbidden_literals=forbidden_literals,
            )
        )
    return proposals


def make_openai_json_caller(
    *,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 45.0,
) -> LLMCaller:
    """Create a real OpenAI-compatible JSON caller (defaults to DeepSeek env config)."""
    from openai import OpenAI

    resolved_key = api_key or os.getenv("DEEPSEEK_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not resolved_key:
        raise LoopError("ADVISOR_API_KEY_MISSING", "DEEPSEEK_API_KEY or OPENAI_API_KEY is required")
    resolved_base = (
        base_url
        or os.getenv("DEEPSEEK_BASE_URL")
        or os.getenv("OPENAI_BASE_URL")
        or "https://api.deepseek.com"
    )
    resolved_model = model or os.getenv("ADVISOR_MODEL") or "deepseek-chat"
    client = OpenAI(api_key=resolved_key, base_url=resolved_base, timeout=timeout)

    def _call(system_prompt: str, user_prompt: str) -> str:
        resp = client.chat.completions.create(
            model=resolved_model,
            temperature=0.0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        return resp.choices[0].message.content or "{}"

    return _call
