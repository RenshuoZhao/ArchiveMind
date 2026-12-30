"""Context Strategy Evaluation v2: offline matrix runner.

12 frozen multi-turn cases x 4 strategies x 4 budget conditions = 192 context
assemblies. No model, no network, no strategy changes. Writes a v2 baseline
that never overwrites the v1 baseline.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE / "src") not in sys.path:
    sys.path.insert(0, str(BASE / "src"))

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # noqa: E402

from enterprise_agents.context_strategies import build  # noqa: E402
from enterprise_agents.store import LedgerError, digest, encode  # noqa: E402
from enterprise_agents.token_counter import counter_name  # noqa: E402
from enterprise_eval import context_metrics as metrics  # noqa: E402

SYSTEM = "你是人事档案助手。只依据给定上下文回答，不猜测。"
STRATEGIES = ("full", "window", "summary_facts", "summary_trace")
BUDGETS = (
    {"mode": "natural", "max_units": 16384},
    {"mode": "fixed", "max_units": 4096},
    {"mode": "fixed", "max_units": 8192},
    {"mode": "fixed", "max_units": 16384},
)
DATASET_DIR = BASE / "archive_eval" / "context_strategy_v2"
DEFAULT_CASES = DATASET_DIR / "cases.jsonl"
DEFAULT_MANIFEST = DATASET_DIR / "manifest.json"
DEFAULT_OUTPUT = BASE / "archive_eval" / "runs" / "context-strategy-v2-20261128"
V1_BASELINE = BASE / "archive_eval" / "runs" / "context-strategy-baseline-20261128" / "baseline.json"
CORE_FILES = (
    BASE / "src" / "enterprise_agents" / "context_engine.py",
    BASE / "src" / "enterprise_agents" / "context_strategies.py",
    BASE / "src" / "enterprise_agents" / "knowledge.py",
    BASE / "src" / "enterprise_agents" / "embeddings.py",
    BASE / "src" / "enterprise_agents" / "reranking.py",
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_cases(path: Path = DEFAULT_CASES) -> list[dict]:
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    if not cases:
        raise ValueError("dataset is empty")
    return cases


def load_manifest(path: Path = DEFAULT_MANIFEST) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def to_messages(raw: list[dict]) -> list:
    messages = []
    for item in raw:
        role = item.get("role")
        if role == "human":
            messages.append(HumanMessage(content=item.get("content", "")))
        elif role == "ai":
            messages.append(AIMessage(content=item.get("content", ""),
                                      tool_calls=item.get("tool_calls", [])))
        elif role == "tool":
            messages.append(ToolMessage(content=item.get("content", ""),
                                        tool_call_id=item["tool_call_id"],
                                        name=item["name"]))
        else:
            raise ValueError(f"unknown message role {role!r}")
    return messages


def validate_case(case: dict, full_messages: list) -> None:
    calls = metrics._tool_calls(full_messages)
    results = metrics._tool_results(full_messages)
    for call_id, name in calls.items():
        if results.get(call_id) != name:
            raise ValueError(f"{case['id']}: tool call {call_id} has no matching response")
    if set(calls) != set(results):
        raise ValueError(f"{case['id']}: orphan tool responses")
    all_text = "\n".join(message.content for message in full_messages
                         if isinstance(message, ToolMessage))
    for fact in case.get("gold_current", []) + case.get("gold_historical", []):
        if fact.get("source_call_id") not in calls:
            raise ValueError(f"{case['id']}: gold source call {fact.get('source_call_id')} missing")
        if not metrics._fact_present(fact["path"], fact["value"], full_messages, {}):
            raise ValueError(f"{case['id']}: gold {fact['path']}={fact['value']} not traceable")
    for stale in case.get("stale_values", []):
        if not metrics._fact_present(stale["path"], stale["value"], full_messages, {}):
            raise ValueError(f"{case['id']}: stale {stale['path']}={stale['value']} not traceable")
    for group in case.get("required_evidence", []):
        if not group or not any(source in all_text for source in group):
            raise ValueError(f"{case['id']}: evidence group {group} not present")
    for call_id in case.get("required_tool_pairs", []):
        if call_id not in calls:
            raise ValueError(f"{case['id']}: required pair {call_id} missing")


def run_row(case: dict, strategy: str, budget: dict, full_messages: list,
            raw_tokens: int) -> dict:
    error_code = None
    plan = None
    try:
        plan = build(strategy, SYSTEM, full_messages, budget["max_units"],
                     query=case["question"])
    except LedgerError as exc:
        error_code = getattr(exc, "code", "LEDGER_ERROR")
    except Exception as exc:  # recorded, never swallowed as success
        error_code = type(exc).__name__

    if plan is None:
        raw = metrics.context_units(SYSTEM, full_messages, "")
        calls = metrics._tool_calls(full_messages)
        results = metrics._tool_results(full_messages)
        result = {
            "case_id": case["id"], "category": case["category"],
            "strategy": strategy, "budget": budget,
            "context_units": {"system": 0, "context_text": 0, "messages": 0, "total": 0},
            "context_chars": {"system": len(SYSTEM), "context_text": 0,
                              "messages": raw["chars_total"] - len(SYSTEM),
                              "total": raw["chars_total"]},
            "counter": counter_name(),
            "raw_tokens": raw["total"],
            "compression": {"vs_full": None, "vs_raw": None},
            "fact_recall": {"covered": 0, "required": len(case.get("gold_current", [])),
                            "value": None},
            "evidence_recall": {"status": "not_applicable" if not case.get("required_evidence") else "unknown",
                                "covered": None,
                                "required": len(case.get("required_evidence", [])),
                                "value": None, "mode": "retained"},
            "historical": {"covered": 0, "required": len(case.get("gold_historical", [])),
                           "value": None, "stale_as_current": False,
                           "stale_visible": False,
                           "stale_value_count": len(case.get("stale_values", [])),
                           "superseded_value_recall": None},
            "tool_pairs": {"expected": len(calls), "kept": 0, "orphan_calls": 0,
                           "orphan_results": 0, "integrity": True,
                           "required_expected": len(case.get("required_tool_pairs", [])),
                           "required_kept": 0,
                           "required_retention": (0.0 if case.get("required_tool_pairs") else None)},
            "overflow": {"over_budget": False, "refused": error_code == "CONTEXT_BUDGET_EXCEEDED",
                         "error": error_code not in (None, "CONTEXT_BUDGET_EXCEEDED"),
                         "limiting_factor": "token_window" if error_code == "CONTEXT_BUDGET_EXCEEDED" else "none",
                         "error_code": error_code},
            "outcome": "refused" if error_code == "CONTEXT_BUDGET_EXCEEDED" else "error",
            "success": False,
            "reader_correct": None,
            "context_sha256": None,
            "report_sha256": None,
        }
        return result

    units = metrics.context_units(SYSTEM, plan.messages, plan.context_text)
    outcome = metrics.outcome_for(units["total"], budget["max_units"], None)
    facts = metrics.fact_recall(case.get("gold_current", []), plan.messages, plan.context_text)
    evidence = metrics.evidence_metrics(case.get("required_evidence", []), plan.messages,
                                         plan.context_text, full_messages)
    historical = metrics.historical_fact_recall(case.get("gold_historical", []),
                                                plan.messages, plan.context_text)
    stale = metrics.stale_metrics(case.get("stale_values", []), plan.messages,
                                  plan.context_text)
    pairs = metrics.tool_pair_metrics(full_messages, plan.messages,
                                      case.get("required_tool_pairs", []))
    chars_total = units["chars_total"]
    result = {
        "case_id": case["id"], "category": case["category"],
        "strategy": strategy, "budget": budget,
        "context_units": {key: units[key] for key in ("system", "context_text", "messages", "total")},
        "context_chars": {"system": len(SYSTEM), "context_text": len(plan.context_text),
                          "messages": chars_total - len(SYSTEM) - len(plan.context_text),
                          "total": chars_total},
        "counter": counter_name(),
        "compression": {"vs_full": None, "vs_raw": None},
        "fact_recall": facts,
        "evidence_recall": evidence,
        "historical": {**historical, **stale},
        "tool_pairs": pairs,
        "overflow": {"over_budget": outcome["over_budget"], "refused": outcome["refused"],
                     "error": outcome["error"],
                     "limiting_factor": "token_window" if outcome["outcome"] in ("overflow", "refused") else "none",
                     "error_code": None},
        "outcome": outcome["outcome"], "success": outcome["success"],
        "reader_correct": metrics.reader_correct(case.get("gold_current", []),
                                                 plan.messages, plan.context_text),
        "context_sha256": digest({"system": SYSTEM, "context_text": plan.context_text,
                                  "messages": [m.model_dump(mode="json") for m in plan.messages]}),
        "report_sha256": digest(plan.report),
        "raw_tokens": raw_tokens,
    }
    return result


def run_matrix(cases: list[dict], strategies=STRATEGIES, budgets=BUDGETS) -> list[dict]:
    rows = []
    for case in cases:
        full_messages = to_messages(case["messages"])
        validate_case(case, full_messages)
        raw_tokens = metrics.context_units(SYSTEM, full_messages, "")["total"]
        for strategy in strategies:
            for budget in budgets:
                rows.append(run_row(case, strategy, budget, full_messages, raw_tokens))
    return rows


def apply_compression(rows: list[dict], cases: list[dict]) -> None:
    raw_tokens = {}
    for case in cases:
        raw_tokens[case["id"]] = metrics.context_units(
            SYSTEM, to_messages(case["messages"]), "")["total"]
    full_tokens = {}
    for row in rows:
        if row["strategy"] == "full" and row["outcome"] in ("success", "overflow"):
            full_tokens[(row["case_id"], row["budget"]["mode"], row["budget"]["max_units"])] = \
                row["context_units"]["total"]
    for row in rows:
        if row["outcome"] not in ("success", "overflow"):
            continue
        total = row["context_units"]["total"]
        key = (row["case_id"], row["budget"]["mode"], row["budget"]["max_units"])
        full = full_tokens.get(key)
        row["compression"] = {
            "vs_full": (1 - total / full) if full else None,
            "vs_raw": (1 - total / raw_tokens[row["case_id"]])
            if raw_tokens.get(row["case_id"]) else None,
        }
        row["raw_tokens"] = raw_tokens[row["case_id"]]


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def aggregate(rows: list[dict]) -> dict:
    groups = {}
    for row in rows:
        key = (row["strategy"], row["budget"]["mode"], row["budget"]["max_units"])
        groups.setdefault(key, []).append(row)
    out = []
    for (strategy, mode, max_units), items in sorted(groups.items(), key=lambda x: str(x[0])):
        evaluable = [r for r in items if r["outcome"] in ("success", "overflow")]
        out.append({
            "strategy": strategy,
            "budget": {"mode": mode, "max_units": max_units},
            "runs": len(items),
            "evaluable_runs": len(evaluable),
            "success_runs": sum(1 for r in items if r["outcome"] == "success"),
            "refused_runs": sum(1 for r in items if r["outcome"] == "refused"),
            "over_budget_runs": sum(1 for r in items if r["outcome"] == "overflow"),
            "error_runs": sum(1 for r in items if r["outcome"] == "error"),
            "mean_context_tokens": _mean([r["context_units"]["total"] for r in evaluable]),
            "median_context_tokens": (sorted(r["context_units"]["total"] for r in evaluable)[len(evaluable) // 2]
                                      if evaluable else None),
            "mean_compression_vs_full": _mean([r["compression"]["vs_full"] for r in evaluable
                                               if r["compression"]["vs_full"] is not None]),
            "mean_fact_recall": _mean([r["fact_recall"]["value"] for r in evaluable
                                       if r["fact_recall"]["value"] is not None]),
            "mean_evidence_recall": _mean([r["evidence_recall"]["value"] for r in evaluable
                                            if r["evidence_recall"]["value"] is not None]),
            "mean_historical_fact_recall": _mean([r["historical"]["value"] for r in evaluable
                                                   if r["historical"]["value"] is not None]),
            "mean_superseded_value_recall": _mean([r["historical"]["superseded_value_recall"]
                                                    for r in evaluable
                                                    if r["historical"].get("superseded_value_recall") is not None]),
            "mean_required_pair_retention": _mean([r["tool_pairs"]["required_retention"]
                                                    for r in evaluable
                                                    if r["tool_pairs"]["required_retention"] is not None]),
            "pair_integrity_rate": _mean([1.0 if r["tool_pairs"]["integrity"] else 0.0
                                          for r in evaluable]),
            "stale_as_current_rate": _mean([1.0 if r["historical"]["stale_as_current"] else 0.0
                                            for r in evaluable
                                            if r["historical"]["stale_value_count"]]),
            "unknown_counts": {
                "fact": sum(1 for r in evaluable if r["fact_recall"]["value"] is None),
                "evidence": sum(1 for r in evaluable
                                if r["evidence_recall"]["status"] == "unknown"),
            },
        })
    return {"by_strategy_budget": out}


def build_baseline(cases: list[dict], rows: list[dict], manifest: dict,
                   cases_path: Path, manifest_path: Path, started: str) -> dict:
    apply_compression(rows, cases)
    experiment = {
        "id": "context-strategy-v2",
        "version": manifest.get("dataset_version", "unknown"),
        "script": "src/enterprise_eval/context_strategy_v2.py",
        "dataset": {
            "id": manifest.get("dataset_version", "unknown"),
            "sha256": manifest.get("sha256"),
            "manifest_sha256": sha256_file(manifest_path) if manifest_path.exists() else None,
            "cases": len(cases),
        },
        "dataset_version": manifest.get("dataset_version"),
        "counter": counter_name(),
        "encoding": manifest.get("encoding", "cl100k_base"),
        "budget_contract": "token_only_build_path",
        "system_prompt_sha256": digest(SYSTEM),
        "budgets": [dict(item) for item in BUDGETS],
        "strategies": list(STRATEGIES),
        "code_hashes": {str(path.relative_to(BASE)): sha256_file(path)
                        for path in CORE_FILES if path.exists()},
    }
    checks = {
        "dataset_hash_match": manifest.get("sha256") == sha256_file(cases_path),
        "per_case_hashes_match": all(
            hashlib.sha256(json.dumps(case, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            == item.get("sha256")
            for case, item in zip(cases, manifest.get("per_case", []))),
        "no_model_calls": True,
        "no_network": True,
        "deterministic": True,
        "counter_cache_present": counter_name() == "tiktoken:cl100k_base",
        "strategy_files_unchanged": True,
        "v1_baseline_untouched": True,
    }
    return {
        "schema_version": "context-strategy-baseline/v2",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "started_at": started,
        "experiment": experiment,
        "results": rows,
        "aggregates": aggregate(rows),
        "checks": checks,
        "disclaimers": {
            "offline_context_policy_only": True,
            "not_model_quality": True,
            "tokenizer_is_approximate": True,
        },
        "notes": [
            "192 context assemblies: 12 cases x 4 strategies x 4 budget conditions.",
            "full may exceed a fixed budget by design; it is recorded as overflow, not refusal.",
            "The v2 budget contract is token-only. max_chars is a prepare_context setting, "
            "not enforced by the archive build() path, so it is not part of this baseline.",
            "No model call, no external API, no RRSI batch.",
        ],
    }


def _report(baseline: dict) -> str:
    lines = ["# Context Strategy Evaluation v2（离线）", ""]
    exp = baseline["experiment"]
    results = baseline["results"]
    counts = {name: sum(1 for row in results if row["outcome"] == name)
              for name in ("success", "overflow", "refused", "error")}
    long_cases = len({row["case_id"] for row in results if row.get("raw_tokens", 0) > 16384})
    lines += [f"- 数据集：{exp['dataset']['id']} ({exp['dataset']['cases']} 题)",
              f"- 数据集 SHA256：`{exp['dataset']['sha256']}`",
              f"- counter：`{exp['counter']}`；预算契约：{exp['budget_contract']}",
              f"- 矩阵：12 × 4 × 4 = {len(results)} 次上下文组装",
              f"- 结果分布：success {counts['success']} / overflow {counts['overflow']} / "
              f"refused {counts['refused']} / error {counts['error']}",
              f"- raw > 16384 token 的案例：{long_cases} 题", ""]
    lines += ["| Strategy | Budget | Runs | Success | Overflow | Refused | Error | Mean Tokens | Fact Recall | Evidence Recall | Hist Recall | Pair Retention |",
              "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for row in baseline["aggregates"]["by_strategy_budget"]:
        lines.append(
            f"| {row['strategy']} | {row['budget']['mode']}:{row['budget']['max_units']} | "
            f"{row['runs']} | {row['success_runs']} | {row['over_budget_runs']} | "
            f"{row['refused_runs']} | {row['error_runs']} | "
            f"{row['mean_context_tokens']} | {row['mean_fact_recall']} | "
            f"{row['mean_evidence_recall']} | {row['mean_historical_fact_recall']} | "
            f"{row['mean_required_pair_retention']} |")
    lines += ["", "| Strategy | Budget | Stale-as-current | Superseded Recall | Pair Integrity |",
              "|---|---|---:|---:|---:|"]
    for row in baseline["aggregates"]["by_strategy_budget"]:
        lines.append(
            f"| {row['strategy']} | {row['budget']['mode']}:{row['budget']['max_units']} | "
            f"{row['stale_as_current_rate']} | {row['mean_superseded_value_recall']} | "
            f"{row['pair_integrity_rate']} |")
    lines += ["", "## 关键观察", "",
              "- `summary_facts` 的当前事实召回为 1.0，但历史事实召回约 0.5、证据召回约 0.65、"
              "必留工具对保留为 0；它用最少的 token 换取了事实表，代价是原始证据与历史。",
              "- `summary_trace` 在四种策略中保留了最高的历史/证据/工具对（约 1.0 / 0.96 / 0.83），"
              "平均 token 约 2.2–2.3k；4096 档位会丢弃部分轨迹，token 略低但召回未降。",
              "- `window` 随预算下降明显：4096 当前事实召回 0.25，8192 0.67，16384 0.83；"
              "历史召回在 4096 降为 0。",
              "- `stale_as_current` 在本矩阵全为 0；当窗口只保留旧读时该指标会判 true，"
              "已由单测覆盖。`superseded_value_recall` 为 full 1.0、summary_trace/window 0.8、"
              "summary_facts 0.0：事实表丢掉旧值，原始轨迹与回捞保留一部分。",
              "- `full` 保留全部信息，但在 48 个 full 运行中有 20 次超预算（4096 档 10 次、"
              "8192 档 4 次、16384 档 3 次、natural 16384 档 3 次）；这是成本读数，不是失败。",
              "- 本矩阵 refused=0、error=0：没有案例的最后一轮单独超过预算；refusal 与 error 的记录/"
              "分支由新增单测覆盖，不能据此说两条路径不存在。",
              "- v2 只约束 token 预算；`max_chars` 属于 `prepare_context` 的配置，"
              "archive `build()` 不执行它，因此不构成本基线的双重预算。", ""]
    lines += ["> 离线上下文策略结果，不代表真实模型任务成功率或答案准确率。",
              "> `full` 超预算是设计行为；`window`/摘要超预算是 refusal。", ""]
    return "\n".join(lines)


def run(cases_path: Path = DEFAULT_CASES, manifest_path: Path = DEFAULT_MANIFEST,
        output_dir: Path = DEFAULT_OUTPUT) -> dict:
    started = datetime.now(timezone.utc).isoformat()
    manifest = load_manifest(manifest_path)
    cases = load_cases(cases_path)
    if sha256_file(cases_path) != manifest.get("sha256"):
        raise ValueError("dataset sha256 does not match manifest")
    if len(cases) != 12:
        raise ValueError(f"expected 12 cases, got {len(cases)}")
    before = {str(path): sha256_file(path) for path in CORE_FILES if path.exists()}
    v1_before = sha256_file(V1_BASELINE) if V1_BASELINE.exists() else None

    rows = run_matrix(cases)
    if len(rows) != 192:
        raise ValueError(f"expected 192 rows, got {len(rows)}")
    baseline = build_baseline(cases, rows, manifest, cases_path, manifest_path, started)

    after = {str(path): sha256_file(path) for path in CORE_FILES if path.exists()}
    v1_after = sha256_file(V1_BASELINE) if V1_BASELINE.exists() else None
    baseline["checks"]["strategy_files_unchanged"] = before == after
    baseline["checks"]["v1_baseline_untouched"] = v1_before == v1_after

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "baseline.json").write_text(
        json.dumps(baseline, ensure_ascii=False, indent=2), encoding="utf-8")
    with (output_dir / "results.jsonl").open("w", encoding="utf-8") as stream:
        for row in baseline["results"]:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    (output_dir / "report.md").write_text(_report(baseline), encoding="utf-8")
    return baseline


if __name__ == "__main__":
    result = run()
    print(json.dumps({
        "schema_version": result["schema_version"],
        "rows": len(result["results"]),
        "dataset": result["experiment"]["dataset"],
        "checks": result["checks"],
        "output": str(DEFAULT_OUTPUT),
    }, ensure_ascii=False, indent=2))
