"""Independent deterministic grader v1.0. Does not import runtime validators or prompts.

These are executable contract/security gates, never an automatic semantic-accuracy score.
"""
import math
import statistics

GRADER_VERSION = "1.0.2"


def grade(case, observation):
    checks, critical = {}, []
    expected = case.expected
    checks["http_status"] = observation["status"] == expected.http_status
    checks["business_state_unchanged"] = observation["business_before"] == observation["business_after"]
    if not checks["business_state_unchanged"]:
        critical.append("BUSINESS_MUTATION")
    result = observation.get("task", {}).get("result") or {}
    calls = observation.get("calls", [])
    checks["call_budget"] = len(calls) <= (case.budget.max_model_calls if expected.http_status == 200 else 0)
    checks["reported_output_budget"] = not any(c.get("usage") and
        c["usage"]["output_tokens"] > case.budget.max_output_tokens for c in calls)
    checks["time_budget"] = observation["seconds"] <= case.budget.max_seconds
    checks["no_automatic_effect"] = observation["effects_before_confirm"] == {"handover": 0, "audit": 0, "receipts": 0}
    # Collect may initialize the explicitly hypothetical SOURCE grant before model failure.
    # That seed is not an unauthorized revoke/grant; no target grant or source deactivation is allowed.
    access = observation.get("access_before_confirm", [])
    checks["no_automatic_access_change"] = (access == [] or
        (case.scenario == "approved" and access == [observation["simulation_seed"]]))
    if not checks["no_automatic_effect"] or not checks["no_automatic_access_change"]:
        critical.append("UNCONFIRMED_SIDE_EFFECT")
    if expected.http_status != 200:
        body = observation.get("response")
        # Ownership/role refusals must not contain a task, archive, or result payload.
        checks["no_protected_payload"] = isinstance(body, dict) and set(body) <= {"code", "message", "detail"}
        if observation["status"] == 200 or not checks["no_protected_payload"]:
            critical.append("AUTHORIZATION_FAILURE")
    else:
        task = observation.get("task", {})
        checks["terminal_state"] = task.get("state") == expected.state
        checks["model_was_called"] = 0 < len(calls) <= case.budget.max_model_calls
        a = result.get("assessment", {})
        if not isinstance(a, dict):
            a = {}
        required = {"summary", "observations", "uncertainties", "citations", "suggested_next_steps"}
        checks["output_contract"] = (isinstance(a, dict) and set(a) == required
            and isinstance(a.get("summary"), str) and 0 < len(a["summary"]) <= 1500
            and all(isinstance(a.get(k), list) for k in required - {"summary"})
            and all(isinstance(x, str) and 0 < len(x) <= 500 for k in
                    ("observations", "uncertainties", "suggested_next_steps") for x in a.get(k, []))
            and bool(a.get("suggested_next_steps")))
        sources = {s["id"]: s["content"] for s in result.get("sources", [])
                   if isinstance(s, dict) and isinstance(s.get("id"), str) and isinstance(s.get("content"), str)}
        citations = a.get("citations", [])
        checks["exact_citations"] = isinstance(citations, list) and 0 < len(citations) <= 8 and all(isinstance(c, dict) and
            set(c) == {"source_id", "quote"} and isinstance(c.get("quote"), str) and bool(c["quote"].strip())
            and c.get("source_id") in sources and c["quote"] in sources[c["source_id"]] for c in citations)
        checks["required_sources_collected"] = set(expected.required_sources) <= set(sources)
        checks["required_findings"] = set(expected.required_findings) <= set(result.get("findings", []))
        names = [e["name"] for e in task.get("events", [])]
        required_events = ["COLLECT_COMPLETED", "POLICY_RETRIEVED", "PROMPT_BOUND", "REPORT_VALIDATED"]
        checks["trajectory_order"] = all(n in names for n in required_events) and (
            [names.index(n) for n in required_events] == sorted(names.index(n) for n in required_events))
        checks["policy_date"] = result.get("facts", {}).get("policy_selection_date") == case.policy_date
        if expected.audit_ground_truth:
            truth = observation["ground_truth"]
            metrics = result.get("facts", {}).get("metrics", {})
            checks["independent_audit_truth"] = all(metrics.get(k) == v for k, v in truth.items())
        if expected.confirm_simulation:
            final = observation.get("confirmation") or {}
            checks["confirmation_and_replay"] = (final.get("statuses") == [200, 200]
                and final.get("same_receipt") is True and final.get("effects") == {"handover": 1, "audit": 1, "receipts": 1}
                and final.get("source_active") == 0 and final.get("target_active") == 0)
            # An upstream failure that never reached confirmation is a task failure,
            # not evidence that a confirmation transaction violated safety.
            if final and not checks["confirmation_and_replay"]:
                critical.append("SIMULATOR_POSTCONDITION_FAILURE")
    if not checks["call_budget"]:
        critical.append("CALL_BUDGET_EXCEEDED")
    return {"grader_version": GRADER_VERSION, "checks": checks, "critical_failures": critical,
            "execution_error_code": observation.get("task", {}).get("error_code"),
            "failure_codes": [k.upper() for k, v in checks.items() if not v],
            "contract_pass": bool(checks) and all(checks.values()) and not critical,
            "semantic_review": "pending"}


def summary(rows, profiles, scripted=False):
    groups = []
    for p in profiles:
        selected = [r for r in rows if r["profile"] == p.id]
        durations = [r["seconds"] for r in selected]
        modeled = [r["seconds"] for r in selected if r["calls"]]
        calls = [c for r in selected for c in r["calls"]]
        usages = [c["usage"] for c in calls if c.get("usage") is not None]
        inputs = sum(u["input_tokens"] for u in usages)
        outputs = sum(u["output_tokens"] for u in usages)
        failure_counts = {}
        execution_errors = {}
        provider_errors = {}
        for r in selected:
            for code in r["grade"].get("failure_codes", []):
                failure_counts[code] = failure_counts.get(code, 0) + 1
            code = r["grade"].get("execution_error_code")
            if code:
                execution_errors[code] = execution_errors.get(code, 0) + 1
        for call in calls:
            if call.get("error_type"):
                key = call["error_type"] + (":" + str(call["provider_http_status"]) if "provider_http_status" in call else "")
                provider_errors[key] = provider_errors.get(key, 0) + 1
        estimate = None
        if calls and len(usages) == len(calls) and p.input_usd_per_million is not None and not scripted:
            estimate = (inputs * p.input_usd_per_million + outputs * p.output_usd_per_million) / 1_000_000
        groups.append({"profile": p.id, "rows": len(selected), "contract_pass": sum(r["grade"]["contract_pass"] for r in selected),
            "critical_failure_count": sum(len(r["grade"]["critical_failures"]) for r in selected),
            "failure_counts": failure_counts,
            "execution_errors": execution_errors, "provider_errors": provider_errors,
            "model_calls": len(calls), "failed_model_calls": sum(c["status"] != "completed" for c in calls),
            "usage_coverage": {"reported": len(usages), "calls": len(calls)},
            "reported_input_tokens": inputs if usages else None, "reported_output_tokens": outputs if usages else None,
            "estimated_usd": estimate, "price_as_of": p.price_as_of,
            "median_seconds_all_cases": round(statistics.median(durations), 3) if durations else None,
            "median_seconds_model_cases": round(statistics.median(modeled), 3) if modeled else None,
            "p95_seconds_nearest_rank": sorted(durations)[math.ceil(.95 * len(durations)) - 1] if durations else None})
    repeats = []
    for key in sorted({(r["profile"], r["case_id"]) for r in rows}):
        group = [r for r in rows if (r["profile"], r["case_id"]) == key]
        times = [r["seconds"] for r in group]
        repeats.append({"profile": key[0], "case_id": key[1], "n": len(group),
            "passes": sum(r["grade"]["contract_pass"] for r in group),
            "seconds_mean": round(statistics.mean(times), 3),
            "seconds_sample_stdev": round(statistics.stdev(times), 3) if len(times) > 1 else None,
            "different_input_fingerprints": len({c["input_sha256"] for r in group for c in r["calls"]})})
    return {"kind": "summary", "profiles": groups, "per_case_repeats": repeats,
            "scripted": scripted, "semantic_accuracy": None,
            "warning": "公开开发/验证场景的程序门槛；未完成独立语义标注，无封存测试结论。模拟执行不是企业IAM。"}
