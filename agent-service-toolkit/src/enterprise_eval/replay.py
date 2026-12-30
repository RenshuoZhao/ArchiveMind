"""Offline revalidation/reconstruction only. Never invokes a model or business tool."""
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from enterprise_agents.context_facts import with_department_relations
from enterprise_agents.contracts import Assessment
from enterprise_agents.engine import validate_assessment
from enterprise_agents.store import digest, encode
from enterprise_agents.telemetry import read_task_spans
from enterprise_eval.contracts import load_cases, sha_file
from enterprise_eval.grading import grade, GRADER_VERSION


def output_check(call, sources):
    result = {"transport_status": call.get("status"), "output_available": False,
              "schema_pass": None, "citations_pass": None, "semantic_accuracy": None}
    raw = call.get("output_preview")
    if call.get("status") != "completed" or not isinstance(raw, str) or call.get("output_truncated"):
        result["reason"] = "No complete retained response; cannot reproduce generation from spans."
        return result
    if hashlib.sha256(raw.encode()).hexdigest() != call.get("output_sha256"):
        raise ValueError("Stored response hash mismatch")
    result["output_available"] = True
    result["schema_pass"] = False
    try:
        Assessment.model_validate_json(raw)
        result["schema_pass"] = True
    except (ValueError, TypeError):
        result["reason"] = "Strict original JSON/schema rejected; no fence removal or repair."
    if sources is not None:
        result["citations_pass"] = False
        try:
            validate_assessment(raw, sources)
            result["citations_pass"] = True
        except (ValueError, TypeError):
            pass
    else:
        result["source_limit"] = "Original sources unavailable; citation replay is unknown."
    return result


def replay_run(folder):
    folder = Path(folder)
    if (folder / "results.jsonl").exists():
        plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
        cases = json.loads((folder / "frozen-inputs.json").read_text(encoding="utf-8"))
        if digest(cases) != plan["frozen_inputs_sha256"]:
            raise ValueError("Frozen context provenance mismatch")
        by_id = {c["id"]: c for c in cases}
        rows = [json.loads(line) for line in (folder / "results.jsonl").read_text(encoding="utf-8").splitlines()]
        provenance_path = folder / "review/human-review.json"
        if provenance_path.exists():
            provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
            if provenance["provenance"]["results_sha256"] != sha_file(folder / "results.jsonl"):
                raise ValueError("Results provenance mismatch")
        replayed = []
        for r in rows:
            case = by_id[r["case_id"]]
            if r["variant"] not in ("baseline", "structured"):
                raise ValueError("Unknown treatment")
            payload = case["payload"] if r["variant"] == "baseline" else with_department_relations(case["payload"])
            request_hash = hashlib.sha256(json.dumps([("system", case["system"]), ("human", encode(payload))],
                                                     ensure_ascii=False).encode()).hexdigest()
            if digest(payload) != r["context_sha256"] or any(c["input_sha256"] != request_hash for c in r["calls"]):
                raise ValueError("Actual request fingerprint mismatch")
            checks = [output_check(c, payload["sources"]) for c in r["calls"]]
            replayed.append({"id": r["id"], "calls": checks,
                "recorded_format_pass": r["format_and_citation_pass"],
                "replayed_format_pass": any(c["citations_pass"] is True for c in checks)})
        return {"kind": "offline_context_output_replay", "source_sha256": sha_file(folder / "results.jsonl"),
                "rows": replayed, "model_calls": 0, "business_writes": 0,
                "notice": "Revalidated recorded outputs; not a regenerated model response or full business execution."}
    metadata = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    if metadata.get("split") not in ("dev", "validation"):
        raise ValueError("Unknown dataset split")
    dataset = Path(__file__).resolve().parents[2] / f'archive_eval/enterprise/{metadata["split"]}.jsonl'
    if sha_file(dataset) != metadata["dataset_sha256"]:
        raise ValueError("Dataset changed; historical contract cannot be silently replaced")
    cases = {c.id: c for c in load_cases(dataset, metadata["split"])}
    rows = [json.loads(line) for line in (folder / "cases.jsonl").read_text(encoding="utf-8").splitlines()]
    result = []
    for r in rows:
        obs = r["observation"]
        sources = (obs.get("task", {}).get("result") or {}).get("sources")
        result.append({"profile": r["profile"], "case_id": r["case_id"], "repeat": r["repeat"],
            "regraded": grade(cases[r["case_id"]], obs),
            "calls": [output_check(c, sources) for c in r["calls"]],
            "timeline": obs.get("task", {}).get("events", [])})
    return {"kind": "offline_harness_observation_replay", "grader_version": GRADER_VERSION,
            "source_sha256": sha_file(folder / "cases.jsonl"), "rows": result, "model_calls": 0, "business_writes": 0,
            "notice": "Checks saved observations only; cannot prove historical database truth or reconstruct missing model inputs."}


def replay_ledger(path, task_id, owner):
    """Local forensic command. Filesystem access is required; this is not a login endpoint."""
    path = Path(path).resolve()
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        task = db.execute("SELECT * FROM task WHERE id=? AND owner=?", (task_id, owner)).fetchone()
        if task is None:
            raise ValueError("Task not found for the supplied owner")
        events = [{**dict(x), "detail": json.loads(x["detail_json"])} for x in db.execute(
            "SELECT seq,name,detail_json,at FROM task_event WHERE task_id=? ORDER BY seq", (task_id,))]
        snapshots = [{"id": x["id"], "run_id": x["run_id"], "created": x["created"],
            "original": json.loads(x["original_json"]),
            "selected": json.loads(x["selected_json"]) if x["selected_json"] else None,
            "metadata": json.loads(x["metadata_json"])} for x in db.execute(
                "SELECT * FROM context_snapshot WHERE task_id=? ORDER BY created", (task_id,))]
        result = json.loads(task["result_json"]) if task["result_json"] else None
    spans = read_task_spans(SimpleNamespace(path=path, events=lambda _: events), task_id)
    return {"kind": "offline_task_trace_reconstruction", "task_id": task_id, "state": task["state"],
        "events": events, "spans": spans, "snapshots": snapshots, "delivered_result": result,
        "model_calls": 0, "business_writes": 0,
        "limit": "Failed runtime raw responses were not retained. Spans reconstruct timing/state, not missing response text. Expired snapshots still on disk are forensic evidence, not reusable live facts."}
