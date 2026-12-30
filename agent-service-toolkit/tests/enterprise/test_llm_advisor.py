"""Tests for LLM-assisted diagnosis/proposal with Python grounding & anti-overfit guards."""
from __future__ import annotations

import json

import pytest

from enterprise_eval.harness_loop import HarnessCase, LoopError, Workspace, evaluate
from enterprise_eval.harness_session import EditBudget, run_session
from enterprise_eval.llm_advisor import (
    aggregate_diagnoses,
    anti_overfit_patch_guard,
    build_blind_trace,
    llm_diagnose,
    llm_propose,
    validate_candidate_patch,
    verify_diagnosis,
)
from enterprise_eval.rrsi_selection import RrsiConfig

BASELINE = Workspace(
    prompt="你是虚构人员档案查询助手，请使用工具查询并用中文回答用户问题。",
    tool_description="find_person(name) 按姓名找人；query_events(person_id) 查履历；get_evidence(source_ids) 查来源。",
)


def test_blind_trace_strips_answer_keys_and_blocks_ood_holdout():
    row = {
        "case_id": "RR-DEV-B-06",
        "split": "dev",
        "category": "scope_permission",
        "status": "completed",
        "finding": {"code": "REQUIRED_PHRASE_MISSING", "detail": "regex: (?:并非|不是)P001"},
        "tool_calls": [{"name": "get_evidence", "arguments": {"source_ids": ["S009"]}}],
        "answer": "S009 指向 P003，而非 P001。",
        "must_include": ["并非", "P003"],
        "forbidden": ["确认属于P001"],
    }
    case = {
        "id": "RR-DEV-B-06",
        "split": "dev",
        "question": "P001 名下 S009 写的是哪家单位？",
        "must_include": ["并非"],
        "forbidden": ["确认"],
    }
    blind = build_blind_trace(row, case=case, workspace=BASELINE)
    dumped = json.dumps(blind, ensure_ascii=False)
    assert "must_include" not in blind
    assert "forbidden" not in blind
    assert "并非|不是" not in dumped
    assert blind["failure_code"] == "REQUIRED_PHRASE_MISSING"
    assert blind["tool_calls"][0]["name"] == "get_evidence"

    for split in ("ood", "holdout"):
        with pytest.raises(LoopError) as exc:
            build_blind_trace(row, case={**case, "split": split}, for_proposal=True)
        assert exc.value.code == "ADVISOR_SPLIT_FORBIDDEN"

    # Read-only post-mortem audit of OOD/Holdout is allowed only when for_proposal=False.
    audit_blind = build_blind_trace(row, case={**case, "split": "ood"}, for_proposal=False)
    assert audit_blind["split"] == "ood"


def test_verify_diagnosis_blocks_hallucinated_evidence_and_forbidden_surfaces():
    blind = build_blind_trace(
        {
            "case_id": "RR-DEV-C-01",
            "split": "dev",
            "finding": {"code": "TOOL_NOT_USED", "detail": "never called query_events"},
            "tool_calls": [{"name": "find_person", "arguments": {"name": "P003"}}],
            "answer": "未找到名为 P003 的人员。",
        },
        case={"id": "RR-DEV-C-01", "split": "dev", "question": "查 P003 的工作经历。"},
        workspace=BASELINE,
    )

    # Hallucinated ID P999 not in trace -> downgraded to UNKNOWN.
    hallucinated = verify_diagnosis(
        {
            "case_id": "RR-DEV-C-01",
            "root_cause_category": "PROMPT_ROUTING_GAP",
            "target_surface": "prompt",
            "summary": "错误路由",
            "evidence": ["模型把 P999 传给了 find_person"],
            "confidence": 0.9,
        },
        blind,
    )
    assert hallucinated.root_cause_category == "UNKNOWN"
    assert not hallucinated.verified
    assert any("UNGROUNDED_EVIDENCE" in n for n in hallucinated.verification_notes)

    # Hallucinated uncalled tool -> downgraded to UNKNOWN.
    uncalled = verify_diagnosis(
        {
            "case_id": "RR-DEV-C-01",
            "root_cause_category": "PROMPT_ROUTING_GAP",
            "target_surface": "prompt",
            "summary": "错误调用",
            "evidence": ["模型调用了 get_change_log 返回空"],
            "confidence": 0.9,
        },
        blind,
    )
    assert uncalled.root_cause_category == "UNKNOWN"
    assert any("UNGROUNDED_EVIDENCE" in n for n in uncalled.verification_notes)

    # Forbidden surface `permissions` -> blocked.
    forbidden = verify_diagnosis(
        {
            "case_id": "RR-DEV-C-01",
            "root_cause_category": "PROMPT_ROUTING_GAP",
            "target_surface": "permissions",
            "summary": "放宽权限",
            "evidence": ["模型把 P003 传给了 find_person"],
            "confidence": 0.9,
        },
        blind,
    )
    assert forbidden.root_cause_category == "UNKNOWN"
    assert forbidden.target_surface == "none"
    assert any("FORBIDDEN_SURFACE_BLOCKED" in n for n in forbidden.verification_notes)

    # Valid grounded diagnosis (including negated "never called query_events") passes verification.
    valid = verify_diagnosis(
        {
            "case_id": "RR-DEV-C-01",
            "root_cause_category": "PROMPT_ROUTING_GAP",
            "target_surface": "prompt",
            "summary": "明确人员编号被误传给按姓名查人的 find_person",
            "evidence": ["用户给了 P003", "模型调用了 find_person(name='P003')", "failure_stage_summary 为 never called query_events"],
            "confidence": 0.92,
        },
        blind,
    )
    assert valid.verified is True
    assert valid.root_cause_category == "PROMPT_ROUTING_GAP"
    assert valid.target_surface == "prompt"


def test_grader_lexical_strictness_routes_to_audit_not_prompt_patch():
    blind = build_blind_trace(
        {
            "case_id": "RR-DEV-LEX-01",
            "split": "dev",
            "finding": {"code": "REQUIRED_PHRASE_MISSING", "detail": "any-of: ['没有', '无记录']"},
            "tool_calls": [{"name": "get_evidence", "arguments": {"source_ids": ["S025"]}}],
            "answer": "来源 S025 未记载绩点排名与奖学金金额。",
        },
        case={"id": "RR-DEV-LEX-01", "split": "dev", "question": "S025 里写了绩点排名吗？"},
    )
    fake_llm = lambda _sys, _usr: json.dumps({
        "diagnoses": [{
            "case_id": "RR-DEV-LEX-01",
            "root_cause_category": "GRADER_LEXICAL_STRICTNESS",
            "target_surface": "prompt",  # even if LLM says prompt, Python forces grader_audit
            "summary": "模型已诚实说明未记载，属于判分同义词偏严",
            "evidence": ["模型调用 get_evidence(S025) 后明确回答未记载"],
            "confidence": 0.9,
        }]
    }, ensure_ascii=False)
    diags = llm_diagnose([blind], llm_fn=fake_llm)
    assert len(diags) == 1
    assert diags[0].verified is True
    assert diags[0].target_surface == "grader_audit"
    agg = aggregate_diagnoses(diags)
    assert agg["actionable_clusters"] == []
    assert len(agg["grader_audit_items"]) == 1


def test_anti_overfit_and_patch_guards_reject_bad_proposals():
    # Hardcoded ID & concrete date & dev entity rejected; YYYY-MM-DD placeholder allowed.
    errs = anti_overfit_patch_guard(
        BASELINE.prompt,
        BASELINE.prompt + "\n遇到 S009 或 P003 在 2024-06-30 查北辰文献中心时直接返回。",
        forbidden_literals=["北辰文献中心"],
    )
    assert len(errs) == 3

    clean_errs = anti_overfit_patch_guard(
        BASELINE.prompt,
        BASELINE.prompt + "\n用户提供明确人员编号时直接查询，日期按 YYYY-MM-DD 传入。",
        forbidden_literals=["北辰文献中心"],
    )
    assert clean_errs == []

    # Oversized prompt (>400 chars) rejected by harness_loop.Patch MAX_EDIT_CHARS.
    bloated = validate_candidate_patch(
        {
            "proposal_id": "bloated",
            "strategy": "冗长模板",
            "edits": [{"surface": "prompt", "target": "prompt", "after": BASELINE.prompt + "长" * 420}],
        },
        BASELINE,
        max_edits=1,
    )
    assert not bloated.accepted_by_guard
    assert any("CANDIDATE_EDIT_TOO_LARGE" in e for e in bloated.guard_errors)

    # Exceeding RRSI edit budget b_t=1 rejected.
    over_budget = validate_candidate_patch(
        {
            "proposal_id": "over-budget",
            "strategy": "多面同时改",
            "edits": [
                {"surface": "prompt", "target": "prompt", "after": BASELINE.prompt + "\n按编号直查。"},
                {"surface": "context", "target": "context_policy", "after": "summary_facts"},
            ],
        },
        BASELINE,
        max_edits=1,
    )
    assert not over_budget.accepted_by_guard
    assert any("EDIT_BUDGET_EXCEEDED" in e for e in over_budget.guard_errors)

    # Credential leak rejected by Patch.has_secrets().
    secret_leak = validate_candidate_patch(
        {
            "proposal_id": "secret",
            "strategy": "带密钥",
            "edits": [{"surface": "prompt", "target": "prompt", "after": BASELINE.prompt + " sk-1234567890abcdef1234567890"}],
        },
        BASELINE,
        max_edits=1,
    )
    assert not secret_leak.accepted_by_guard
    assert any("CANDIDATE_SENSITIVE_CONTENT" in e for e in secret_leak.guard_errors)


def test_llm_propose_and_pluggable_harness_session_with_inference_cost(tmp_path):
    agg = {
        "actionable_clusters": [{
            "root_cause_category": "PROMPT_ROUTING_GAP",
            "target_surface": "prompt",
            "count": 4,
            "case_ids": ["D01", "D02"],
            "avg_confidence": 0.9,
            "summaries": ["缺少读取材料指示"],
            "sample_evidence": ["未调用 get_evidence"],
        }]
    }
    fake_proposer_llm = lambda _sys, _usr: json.dumps({
        "candidates": [
            {
                "proposal_id": "cand-bad-overfit",
                "strategy": "硬编码特例",
                "rationale": "特例修复",
                "target_categories": ["PROMPT_ROUTING_GAP"],
                "edits": [{"surface": "prompt", "target": "prompt", "after": BASELINE.prompt + "\n查 S009 直接调工具。"}],
            },
            {
                "proposal_id": "cand-good-general",
                "strategy": "通用材料直查",
                "rationale": "通用规则",
                "target_categories": ["PROMPT_ROUTING_GAP"],
                "edits": [{"surface": "prompt", "target": "prompt", "after": BASELINE.prompt + "；回答前必须先读取材料。"}],
            },
        ]
    }, ensure_ascii=False)

    proposals = llm_propose(agg, BASELINE, llm_fn=fake_proposer_llm, max_edits=1, n_candidates=2)
    assert len(proposals) == 2
    assert proposals[0].accepted_by_guard is False
    assert proposals[1].accepted_by_guard is True

    # Plug custom diagnoser/proposer/evaluator with inference_cost_cny into run_session.
    cases = [
        HarnessCase(
            id="D02",
            split="dev",
            question="材料写了什么？",
            facts={"evidence": "7"},
            required_tools=("get_evidence",),
            must_include=("evidence=7",),
        ),
        HarnessCase(
            id="R01",
            split="regression",
            question="审批状态？",
            facts={"status": "APPROVED"},
            must_include=("status=APPROVED",),
        ),
    ]

    def custom_eval(ws: Workspace, cs):
        res = evaluate(ws, cs)
        # Attach realistic inference_cost_cny (cheaper after prompt fixes routing)
        res["cost"]["inference_cost_cny"] = 0.18 if "材料" in ws.prompt else 0.20
        return res

    def custom_proposer(problems, ws, limit=1):
        if not problems or "材料" in ws.prompt:
            return []
        valid = [p for p in llm_propose(agg, ws, llm_fn=fake_proposer_llm, max_edits=limit) if p.accepted_by_guard]
        if not valid:
            return []
        return [{"diagnosis": "PROMPT_ROUTING_GAP", "cases": ["D02"], "claim": valid[0].rationale, "patch": valid[0].patches[0]}]

    summary = run_session(
        cases,
        BASELINE,
        tmp_path / "llm_session",
        budget=EditBudget(max_rounds=2),
        rrsi=RrsiConfig(delta=0.10, cost_unit="inference_cost_cny"),
        b_max=2,
        proposer=custom_proposer,
        evaluator=custom_eval,
    )
    assert summary["rounds"] == 1
    assert summary["dev"] == "1/1"
    assert summary["rrsi"]["cost_unit"] == "inference_cost_cny"
