"""Offline prompt-only comparisons. No tools, business writes or automatic publication."""
import asyncio
import json
import time

from langchain_core.messages import HumanMessage, SystemMessage

from enterprise_agents.contracts import Assessment
from enterprise_agents.engine import validate_assessment
from enterprise_agents.skills import registry
from enterprise_agents.store import digest, encode


async def compare(model, baseline, candidate, cases, repeats=1):
    if candidate.id != baseline.id or candidate.id not in registry():
        raise ValueError("Candidate must target the same business prompt")
    if not 1 <= repeats <= 5 or not 1 <= len(cases) <= 20:
        raise ValueError("Experiment budget exceeded")
    results = []
    skills = registry()
    for repeat in range(repeats):
        for case in cases:
            payload = {"facts": case["facts"], "sources": case["sources"], "procedural_recipes": []}
            text = encode(payload)
            if len(text) > 24000:
                raise ValueError("Context budget exceeded")
            # Alternate A/B order to reduce time-window bias for provider aliases.
            variants = [("baseline", baseline), ("candidate", candidate)]
            if repeat % 2:
                variants.reverse()
            for name, prompt in variants:
                messages = [SystemMessage(content=prompt.render(Assessment.model_json_schema()) +
                             "\n\n【本次可信业务技能】\n" + skills[prompt.id]["instructions"]), HumanMessage(content=text)]
                start = time.monotonic()
                error, response, report, error_type = None, None, None, None
                try:
                    response = await asyncio.wait_for(model.ainvoke(messages, config={"callbacks": []}), 35)
                    report = validate_assessment(response.content, case["sources"]).model_dump()
                except Exception as exc:
                    # Never serialize provider exceptions: these may contain headers or credentials.
                    error = "OUTPUT_INVALID" if isinstance(exc, (ValueError, TypeError)) else "MODEL_UNAVAILABLE"
                    error_type = type(exc).__name__
                usage = getattr(response, "usage_metadata", None) or {}
                results.append({"case_id": case["id"], "repeat": repeat, "variant": name,
                                "prompt_sha256": prompt.digest, "context_sha256": digest(payload),
                                "schema_and_citation_pass": report is not None, "seconds": round(time.monotonic() - start, 3),
                                "tokens": {k: usage[k] for k in ("input_tokens", "output_tokens", "total_tokens") if type(usage.get(k)) is int},
                                "error_code": error, "error_type": error_type, "report": report, "manual_semantic_review": "pending"})
    return results


def select_cases(path, business):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    metadata = next((x for x in rows if x.get("kind") == "metadata"), {})
    if "Development" not in metadata.get("warning", ""):
        raise ValueError("Only explicitly marked development runs may feed prompt candidate selection")
    cases = []
    for row in rows:
        task = row.get("task", {})
        result = task.get("result") or {}
        if task.get("business") == business and result.get("sources"):
            cases.append({"id": row["id"], "facts": result["facts"], "sources": result["sources"]})
    return cases
