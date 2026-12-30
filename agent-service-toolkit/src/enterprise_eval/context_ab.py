"""Frozen development-context experiment, no business calls, tools or writes."""
import asyncio
import hashlib
import json
from pathlib import Path
import time

from langchain_core.messages import HumanMessage, SystemMessage

from enterprise_agents.context_facts import with_department_relations
from enterprise_agents.engine import validate_assessment
from enterprise_agents.store import digest, encode
from enterprise_eval.contracts import sha_file
from enterprise_eval.providers import Meter


def freeze_cases(folder):
    folder = Path(folder)
    metadata = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    if metadata.get("split") != "dev" or metadata.get("scripted") is not False:
        raise ValueError("Only real development contexts may feed candidate selection")
    rows = [json.loads(line) for line in (folder / "cases.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    cases = []
    for case_id in ("D01", "D02", "D03", "D04", "D05"):
        # Predeclare selection: repeat 1, one source profile. No choice based on answer quality.
        matched = [r for r in rows if r["case_id"] == case_id and r["repeat"] == 1]
        if len(matched) != 1:
            raise ValueError("Need exactly one profile and one first-repeat record per D01-D05")
        row = matched[0]
        result = row["observation"].get("task", {}).get("result") or {}
        if not all(k in result for k in ("facts", "sources", "metrics")):
            raise ValueError("Source run must preserve complete authorized facts and prompt")
        payload = {"facts": result["facts"], "sources": result["sources"], "procedural_recipes": []}
        if "department_relations" in payload["facts"]:
            raise ValueError("Baseline already contains candidate relations")
        if len(encode(with_department_relations(payload))) > 24000:
            raise ValueError("Frozen context exceeds existing character budget")
        system = result["metrics"]["prompt_snapshot"]
        if digest(system) != result["metrics"]["system_sha256"]:
            raise ValueError("Source system prompt hash mismatch")
        original_input = hashlib.sha256(json.dumps(
            [("system", system), ("human", encode(payload))], ensure_ascii=False).encode()).hexdigest()
        if not row["calls"] or original_input != row["calls"][0]["input_sha256"]:
            raise ValueError("Cannot reconstruct exact original first-attempt input")
        cases.append({"id": case_id, "system": system, "payload": payload,
                      "system_sha256": digest(system), "original_context_sha256": digest(payload),
                      "ground_truth": row["observation"].get("ground_truth")})
    return cases


async def compare_contexts(model, cases, repeats, log_path):
    if len(cases) != 5 or not 1 <= repeats <= 5:
        raise ValueError("Expected five development cases and 1..5 repeats")
    rows = []
    with Path(log_path).open("x", encoding="utf-8") as stream:
        for repeat in range(1, repeats + 1):
            for index, case in enumerate(cases):
                variants = ["baseline", "structured"]
                if (repeat + index) % 2 == 0:
                    variants.reverse()
                for variant in variants:
                    payload = case["payload"] if variant == "baseline" else with_department_relations(case["payload"])
                    meter = Meter(model, 1)  # One attempt in BOTH arms; no repair/fallback selection.
                    messages = [SystemMessage(content=case["system"]), HumanMessage(content=encode(payload))]
                    start = time.monotonic()
                    answer, error = None, None
                    try:
                        response = await asyncio.wait_for(meter.ainvoke(messages, config={"callbacks": []}), 35)
                        try:
                            answer = validate_assessment(response.content, payload["sources"]).model_dump()
                        except (ValueError, TypeError):
                            error = "OUTPUT_INVALID"
                    except Exception:
                        error = "MODEL_UNAVAILABLE"  # No exception text, credentials or headers saved.
                    row = {"id": f'{case["id"]}/r{repeat}/{variant}', "case_id": case["id"],
                        "repeat": repeat, "variant": variant, "system_sha256": case["system_sha256"],
                        "context_sha256": digest(payload), "sources_sha256": digest(payload["sources"]),
                        "context_changed": digest(payload) != case["original_context_sha256"],
                        "format_and_citation_pass": answer is not None, "answer": answer,
                        "error_code": error, "seconds": round(time.monotonic() - start, 4), "calls": meter.calls}
                    rows.append(row)
                    stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                    stream.flush()
                    print(f'{row["id"]}: format={answer is not None}, error={error}', flush=True)
    return rows


def format_summary(rows):
    groups = []
    for variant in ("baseline", "structured"):
        for name, ids in (("all_five", {"D01", "D02", "D03", "D04", "D05"}),
                          ("department_tasks", {"D02", "D03"}),
                          ("unchanged_controls", {"D01", "D04", "D05"})):
            selected = [r for r in rows if r["variant"] == variant and r["case_id"] in ids]
            calls = [c for r in selected for c in r["calls"]]
            usage = [c["usage"] for c in calls if c["usage"] is not None]
            groups.append({"variant": variant, "subset": name, "rows": len(selected),
                "format_passes": sum(r["format_and_citation_pass"] for r in selected),
                "format_rate": sum(r["format_and_citation_pass"] for r in selected) / len(selected) if selected else None,
                "failed_calls": sum(c["status"] != "completed" for c in calls),
                "usage_reported_calls": len(usage), "calls": len(calls),
                "reported_input_tokens": sum(u["input_tokens"] for u in usage) if usage else None,
                "reported_output_tokens": sum(u["output_tokens"] for u in usage) if usage else None,
                "mean_seconds_including_failures": sum(r["seconds"] for r in selected) / len(selected) if selected else None,
                "semantic_accuracy": None})
    return groups
