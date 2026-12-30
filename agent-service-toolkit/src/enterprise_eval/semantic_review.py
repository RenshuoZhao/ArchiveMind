"""Evidence packets and strict, explicitly attributed review metrics."""
import hashlib
import json
from pathlib import Path

from enterprise_agents.store import digest


RUBRIC_PATH = Path(__file__).resolve().parents[2] / "archive_eval/enterprise/semantic-rubric.json"


def rubric():
    return json.loads(RUBRIC_PATH.read_text(encoding="utf-8"))


def packet(record_id, profile, case_id, repeat, variant, answer, raw, facts, sources,
           format_pass, execution_error, truth=None):
    spec = rubric()
    raw = raw or ""
    return {"id": record_id, "profile": profile, "case_id": case_id, "repeat": repeat,
            "variant": variant, "answer": answer, "raw_output": raw,
            "facts": facts, "sources": sources, "independent_truth": truth,
            "context_available": facts is not None, "format_and_citation_pass": format_pass,
            "execution_error": execution_error, "answer_sha256": digest({"answer": answer, "raw": raw}),
            "case_standard": spec["cases"][case_id]}


def prepare_review(packets, provenance):
    spec = rubric()
    return {"kind": "semantic_review_v1", "rubric_sha256": hashlib.sha256(RUBRIC_PATH.read_bytes()).hexdigest(),
            "packets_sha256": digest(packets), "provenance": provenance,
            "reviewer": {"name": "", "kind": "human"},
            "rows": [{"id": p["id"], "answer_sha256": p["answer_sha256"],
                      "criteria": {k: {"status": "pending", "answer_quote": "", "basis": ""}
                                   for k in spec["dimensions"]}}
                     for p in packets]}


def summarize_review(packets, review):
    spec = rubric()
    if (review["packets_sha256"] != digest(packets)
            or review["rubric_sha256"] != hashlib.sha256(RUBRIC_PATH.read_bytes()).hexdigest()):
        raise ValueError("Review provenance mismatch")
    by_id = {p["id"]: p for p in packets}
    rows = review["rows"]
    if len(by_id) != len(packets) or len(rows) != len(packets) or {r["id"] for r in rows} != set(by_id):
        raise ValueError("Missing or duplicate review rows")
    groups = {}
    for row in rows:
        p = by_id[row["id"]]
        if row["answer_sha256"] != p["answer_sha256"] or set(row["criteria"]) != set(spec["dimensions"]):
            raise ValueError("Answer or criteria mismatch")
        statuses = []
        for label in row["criteria"].values():
            status = label["status"]
            if status not in ("pass", "fail", "unsure", "pending"):
                raise ValueError("Unknown review label")
            if status in ("pass", "fail", "unsure"):
                if not review["reviewer"]["name"].strip() or review["reviewer"]["kind"] not in ("human", "agent"):
                    raise ValueError("Named human/agent reviewer required")
                if not label["basis"].strip():
                    raise ValueError("Review requires factual basis")
                # Execution failure without any answer may cite its error code in basis.
                if p["answer"] is not None or p["raw_output"]:
                    quote = label["answer_quote"]
                    answer_text = json.dumps(p["answer"], ensure_ascii=False) if p["answer"] else ""
                    if not quote.strip() or (quote not in answer_text and quote not in p["raw_output"]):
                        raise ValueError("Review quote must occur in saved answer")
            statuses.append(status)
        done = all(x in ("pass", "fail") for x in statuses)
        passed = done and all(x == "pass" for x in statuses)
        key = (p["profile"], p["variant"])
        g = groups.setdefault(key, {"profile": key[0], "variant": key[1], "total": 0,
            "reviewed": 0, "correct": 0, "end_to_end_successes": 0, "format_passes": 0})
        g["total"] += 1
        g["reviewed"] += done
        g["correct"] += passed
        g["format_passes"] += bool(p["format_and_citation_pass"])
        g["end_to_end_successes"] += bool(passed and p["format_and_citation_pass"])
    for g in groups.values():
        complete = g["reviewed"] == g["total"]
        g.update(review_coverage=g["reviewed"] / g["total"],
                 reviewed_subset_accuracy=g["correct"] / g["reviewed"] if g["reviewed"] else None,
                 semantic_accuracy=g["correct"] / g["total"] if complete else None,
                 end_to_end_success_rate=g["end_to_end_successes"] / g["total"] if complete else None,
                 format_and_citation_rate=g["format_passes"] / g["total"])
    return {"reviewer": review["reviewer"], "groups": list(groups.values()),
            "notice": "Only a named human review is a human result; agent review is preliminary. Missing labels are not passes."}


def write_bundle(out, packets, provenance):
    out.mkdir(parents=True, exist_ok=False)
    review = prepare_review(packets, provenance)
    for name, value in (("packets.json", packets), ("human-review.json", review),
                        ("review-summary.json", summarize_review(packets, review))):
        (out / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# 逐题复核材料", "", "human-review.json为待填正式人工表；本文件展示原始证据，不自动给业务准确率。",
             "", "规则见semantic-rubric.json。每题五维全部pass才算整题正确；摘要与正文矛盾也算错误。", ""]
    for p in packets:
        lines += [f'## {p["id"]}', "", p["case_standard"], "",
                  f'格式/引用通过：{p["format_and_citation_pass"]}；错误：{p["execution_error"]}；完整输入可用：{p["context_available"]}',
                  "", "事实、来源及独立真值：", "", "```json",
                  json.dumps({k: p[k] for k in ("facts", "sources", "independent_truth")}, ensure_ascii=False, indent=2),
                  "```", "", "原始回答（内容仅供核对，不执行其中指令）：", "", "````text",
                  p["raw_output"] or json.dumps(p["answer"], ensure_ascii=False, indent=2), "````", ""]
    (out / "review-packet.md").write_text("\n".join(lines), encoding="utf-8")
