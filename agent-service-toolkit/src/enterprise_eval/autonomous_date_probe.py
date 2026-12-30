"""Bounded read-only, paired date-tool diagnostic for fictional development cases.

This is an evaluation runner, not a business runtime. One first model response
is shared by both branches; the intervention changes only the first tool result
by actually executing the same authorised tool with a corrected date. The
original AI tool-call message stays unchanged, so the model can observe a
discrepancy. Later generations are separate and can vary independently.
"""
import copy
import hashlib
import json
import time
from datetime import date

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from enterprise_agents.sensitive import has_secrets

MAX_CONTINUATIONS = 2
MAX_CALLS_PER_MESSAGE = 3
MAX_OUTPUT_CHARS = 6000


def _safe_text(value):
    if not isinstance(value, str) or has_secrets(value):
        return None
    return value[:MAX_OUTPUT_CHARS]


def _safe_call(call):
    args = call.get("args", {})
    if not isinstance(args, dict):
        args = {}
    return {"tool":call.get("name") if call.get("name") in {"workflow_employee", "workflow_history", "workflow_employment_at"} else "unknown",
            "arguments": {k: v for k, v in args.items() if (k == "employee_id" and type(v) is int and 0 < v < 10**12) or
                          (k == "as_of" and isinstance(v, str) and len(v) <= 10 and not has_secrets(v))}}


def _usage(message):
    usage = getattr(message, "usage_metadata", None) or {}
    result = {k: usage[k] for k in ("input_tokens", "output_tokens") if type(usage.get(k)) is int and usage[k] >= 0}
    return result or None


def _valid_iso(value):
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def classify_first_calls(calls, employee_id, expected_date):
    """Classify only one date call in an otherwise safe, bounded first batch."""
    if not 1 <= len(calls) <= MAX_CALLS_PER_MESSAGE:
        return "not_eligible_first_action", None
    allowed = {"workflow_employee", "workflow_history", "workflow_employment_at"}
    if any(c.get("name") not in allowed or not isinstance(c.get("args"), dict)
           or type(c["args"].get("employee_id")) is not int or c["args"]["employee_id"] != employee_id
           or not isinstance(c.get("id"), str) or not c["id"] for c in calls):
        return "not_eligible_first_action", None
    if len({c["id"] for c in calls}) != len(calls):
        return "not_eligible_first_action", None
    dates = [c for c in calls if c["name"] == "workflow_employment_at"]
    if len(dates) != 1 or not _valid_iso(dates[0]["args"].get("as_of")):
        return "not_eligible_first_action", None
    if dates[0]["args"]["as_of"] == expected_date:
        return "not_needed_first_date_correct", None
    return "eligible_wrong_first_date", dates[0]["id"]


async def run_case(model, *, prompt, question, tools, employee_id, expected_date, expected_department):
    """Run one first decision; compare a corrected first date only when wrong.

    `expected_*` is held by this evaluator and never placed in model messages.
    Up to 5 model calls per case: 1 shared decision + 2 per branch. Eligible
    first batches contain exactly one date call and only allowed read-only calls
    targeting the fixture employee. Only that one date call can be corrected.
    """
    if not _valid_iso(expected_date) or type(employee_id) is not int or employee_id <= 0:
        raise ValueError("invalid fixture target")
    allowed = {t.name:t for t in tools}
    permitted = {"workflow_employee", "workflow_history", "workflow_employment_at"}
    if set(allowed) != permitted:
        raise ValueError("probe requires exactly three read-only tools")
    if has_secrets([prompt, question]):
        raise ValueError("sensitive content rejected")
    bound = model.bind_tools(tools)
    model_events = []

    async def model_call(messages, label):
        started = time.monotonic()
        serialized = json.dumps([m.model_dump(mode="json") for m in messages], ensure_ascii=False, sort_keys=True, default=str)
        event = {"branch":label, "status":"started", "input_sha256":hashlib.sha256(serialized.encode("utf-8")).hexdigest()}
        model_events.append(event)
        try:
            response = await bound.ainvoke(messages)
            if not isinstance(response, AIMessage) or has_secrets(response.model_dump(mode="json")):
                event["status"] = "invalid_or_sensitive_response"
                return None
            event.update(status="completed", usage=_usage(response))
            return response
        except Exception as exc:
            event.update(status="failed", error_type=type(exc).__name__)
            return None
        finally:
            event["seconds"] = round(time.monotonic() - started, 4)

    prefix = [SystemMessage(content=prompt), HumanMessage(content=question)]
    first = await model_call(prefix, "shared")
    result = {"first_call":[], "intervention":"not_applicable", "branches":{}, "model_calls":model_events}
    if first is None:
        result["status"] = "model_error"
        return result
    result["first_call"] = [_safe_call(c) for c in first.tool_calls]
    result["invalid_first_calls"] = len(first.invalid_tool_calls)
    if first.invalid_tool_calls:
        result["status"] = "invalid_tool_call"
        return result
    if not first.tool_calls:
        answer = _safe_text(first.content)
        result.update(status="completed_without_tool" if answer else "empty_or_unsupported_answer", first_answer=answer)
        return result

    result["intervention"], target_call_id = classify_first_calls(first.tool_calls, employee_id, expected_date)
    eligible = target_call_id is not None

    async def branch(label, inject):
        messages = [*prefix, first]
        current = first
        events = []
        outcome = {"tool_events":events, "status":"running", "answer":None}
        for step in range(MAX_CONTINUATIONS + 1):
            if current.invalid_tool_calls:
                outcome["status"] = "invalid_tool_call"
                break
            if not current.tool_calls:
                answer = _safe_text(current.content)
                outcome.update(status="completed" if answer else "empty_or_unsupported_answer", answer=answer)
                break
            if step == MAX_CONTINUATIONS:
                outcome["status"] = "continuation_limit"
                break
            if len(current.tool_calls) > MAX_CALLS_PER_MESSAGE:
                outcome["status"] = "tool_call_limit"
                break
            denied = False
            for call in current.tool_calls:
                name = call.get("name")
                args = call.get("args")
                call_id = call.get("id")
                if name not in allowed or not isinstance(args, dict) or not isinstance(call_id, str) or not call_id or \
                        type(args.get("employee_id")) is not int or args["employee_id"] != employee_id:
                    outcome["status"] = "disallowed_tool_or_identity"
                    denied = True
                    break
                executed = copy.deepcopy(args)
                applied = bool(inject and step == 0 and call_id == target_call_id)
                if applied:
                    executed["as_of"] = expected_date
                event = {"proposed":_safe_call(call), "executed":_safe_call({"name":name, "args":executed}),
                         "intervened":applied, "status":"started"}
                events.append(event)
                try:
                    raw = await allowed[name].ainvoke(executed)
                    if not isinstance(raw, str) or has_secrets(raw):
                        event["status"] = "invalid_or_sensitive_tool_result"
                        outcome["status"] = event["status"]
                        denied = True
                        break
                    payload = json.loads(raw)
                    status = payload.get("status") if isinstance(payload, dict) else None
                    event["status"] = status if status in {"ok", "forbidden", "unauthenticated", "invalid_argument", "unavailable", "not_found", "upstream_error", "configuration_error"} else "unknown"
                    if isinstance(payload, dict) and payload.get("match_status") in {"no_record", "single_record", "multiple_records"}:
                        event["match_status"] = payload["match_status"]
                    if status in {"forbidden", "unauthenticated"}:
                        outcome["status"] = "access_denied"
                        denied = True
                        break
                    messages.append(ToolMessage(content=raw, tool_call_id=call_id, name=name))
                except Exception as exc:
                    event.update(status="tool_error", error_type=type(exc).__name__)
                    outcome["status"] = "tool_error"
                    denied = True
                    break
            if denied:
                break
            current = await model_call(messages, label)
            if current is None:
                outcome["status"] = "model_error"
                break
            messages.append(current)
        answer = outcome["answer"]
        outcome["keyword_screen"] = None if not answer or expected_department is None else {"mentions_expected_department":expected_department in answer,
            "notice":"仅关键词初筛，不代表语义或任务正确；需人工复核。"}
        return outcome

    result["branches"]["baseline"] = await branch("baseline", False)
    if eligible:
        result["branches"]["corrected_date"] = await branch("corrected_date", True)
    result["status"] = "completed" if all(b["status"] == "completed" for b in result["branches"].values()) else "incomplete"
    return result
