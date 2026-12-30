"""Reviewed procedural memories, never employee facts or arbitrary model prose."""
from collections import Counter

from enterprise_agents.knowledge import tokens
from enterprise_agents.store import digest


CATALOG = {
    "VERIFY_QUOTES_AND_IDENTITY": {"business": "material_review", "title": "核对身份与原句",
        "text": "先核实唯一身份，再逐字核对引用；缺项不能猜测。", "version": "1"},
    "RECHECK_APPROVED_TRANSFER": {"business": "access_handover", "title": "提交前重新核验",
        "text": "提交前重读审批状态、当前任职与模拟权限版本；目标权限不自动授予。", "version": "1"},
    "STATE_SAMPLE_LIMIT": {"business": "audit_analysis", "title": "标明审计样本范围",
        "text": "审计计数仅代表给定样本，必须标明范围与上限。", "version": "1"},
    "DISTINGUISH_TRANSFER_DEPARTMENTS": {"business": "access_handover", "title": "区分当前、来源与目标部门",
        "text": "分别读取员工当前部门、调岗来源部门和目标部门；不得混淆人员编号与部门编号。依据实际字段说明关系，不根据阻断代码猜测比较对象。", "version": "1"},
    "FOLLOW_RULE_BLOCKERS": {"business": "access_handover", "title": "不增加办理前提",
        "text": "已批准且当前部门等于目标部门、规则无阻断时，当前部门不同于来源部门是正常调岗后状态。不得要求两者相等后才能人工确认。", "version": "1"},
    "NO_INVENTED_REQUIRED_FIELDS": {"business": "material_review", "title": "不编造材料缺项",
        "text": "必填项以规则与制度为准；建议核验不等于已经缺项，不把姓名联系方式等未要求字段擅自列为硬性阻断。", "version": "1"},
    "SEPARATE_SAMPLE_AND_TOTAL": {"business": "audit_analysis", "title": "区分上限与样本数",
        "text": "样本上限不等于实际样本数；任职记录数不等于访问次数，缺来源不等于违规，重叠数量按程序结果解释。", "version": "1"},
}
DEFAULTS = {"material_review": "VERIFY_QUOTES_AND_IDENTITY", "access_handover": "RECHECK_APPROVED_TRANSFER",
            "audit_analysis": "STATE_SAMPLE_LIMIT"}


def spec(code):
    value = CATALOG.get(code)
    return {**value, "code": code, "sha256": digest(value)} if value else None


def as_memory(code, valid_from="2026-01-01"):
    """Expose a reviewed recipe as a `memory_policy.Memory` of kind `procedural`.

    One representation, not two: consolidation and the resolve rules then work on the
    project's real recipes instead of only on synthetic ones. A recipe carries no facts by
    construction, which is exactly the boundary `memory_policy` enforces.
    """
    from enterprise_agents.memory_policy import Memory
    value = spec(code)
    if value is None:
        raise KeyError(code)
    return Memory(kind="procedural", key=code, text=value["text"], source=f"procedures:{code}",
                  user_scope=f"business:{value['business']}", valid_from=valid_from)


def retrieve_memories(rows, query, business, limit=3, max_chars=1400):
    query_tokens = Counter(tokens(query))
    ranked = []
    for row in rows:
        value = spec(row["code"])
        if not value or value["business"] != business or row.get("recipe_sha256") != value["sha256"]:
            continue
        # Lightweight lexical retrieval over approved recipes, not vector RAG.
        score = sum((query_tokens & Counter(tokens(value["title"] + value["text"]))).values())
        ranked.append({**row, **value, "score": score})
    selected, length = [], 0
    for value in sorted(ranked, key=lambda r: (-r["score"], r["code"])):
        if len(selected) >= limit:
            break
        if length + len(value["text"]) <= max_chars:
            selected.append(value)
            length += len(value["text"])
    return selected
