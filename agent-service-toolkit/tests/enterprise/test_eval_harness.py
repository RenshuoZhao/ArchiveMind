import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from enterprise_eval.contracts import Case, ModelProfile, load_cases, load_profiles, plan
from enterprise_eval.grading import grade, summary
from enterprise_eval.providers import Meter, build_model

ROOT = Path(__file__).resolve().parents[2]
HAS_ENTERPRISE_EVAL = (ROOT / "archive_eval/enterprise/dev.jsonl").exists()
HAS_EVAL_HARNESS_SCRIPT = (ROOT / "scripts/evaluate_enterprise_harness.py").exists()
skip_missing_eval_data = pytest.mark.skipif(
    not HAS_ENTERPRISE_EVAL,
    reason="archive_eval/enterprise dataset not included in public showcase",
)
skip_missing_eval_script = pytest.mark.skipif(
    not HAS_EVAL_HARNESS_SCRIPT,
    reason="scripts/evaluate_enterprise_harness.py not included in public showcase",
)


def case():
    return load_cases(ROOT / "archive_eval/enterprise/dev.jsonl", "dev")[0]


def observation():
    return {"status": 200, "response": {}, "business_before": {}, "business_after": {}, "seconds": 1,
        "effects_before_confirm": {"handover": 0, "audit": 0, "receipts": 0}, "access_before_confirm": [],
        "calls": [{"status": "completed", "usage": None, "input_sha256": "a"}],
        "task": {"state": "COMPLETED", "events": [{"name": n} for n in
             ("COLLECT_COMPLETED", "POLICY_RETRIEVED", "PROMPT_BOUND", "REPORT_VALIDATED")],
            "result": {"facts": {"policy_selection_date": "2025-03-01"}, "findings": [],
                "sources": [{"id": "MATERIAL", "content": "真实给定原句"}, {"id": "ARCHIVE-CHECK", "content": "已核查"}],
                "assessment": {"summary": "示例", "observations": [], "uncertainties": [],
                    "citations": [{"source_id": "MATERIAL", "quote": "给定原句"}], "suggested_next_steps": ["复核"]}}}}


@skip_missing_eval_data
def test_contract_loads_public_splits_and_rejects_duplicates(tmp_path):
    dev = load_cases(ROOT / "archive_eval/enterprise/dev.jsonl", "dev")
    validation = load_cases(ROOT / "archive_eval/enterprise/validation.jsonl", "validation")
    assert len(dev) == 8 and len(validation) == 4
    assert not {x.id for x in dev} & {x.id for x in validation}
    path = tmp_path / "duplicate.jsonl"
    path.write_text(dev[0].model_dump_json() + "\n" + dev[0].model_dump_json(), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_cases(path, "dev")
    with pytest.raises(ValueError, match="mixed"):
        load_cases(ROOT / "archive_eval/enterprise/dev.jsonl", "validation")


def test_no_runtime_dependency_on_eval_answers():
    for path in (ROOT / "src/enterprise_agents").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "enterprise_eval" not in source and "archive_eval/enterprise" not in source


@pytest.mark.parametrize("url", ["https://u:secret@example.com", "https://example.com?key=secret", "http://example.com", "file:///C:/x"])
def test_profiles_refuse_credentials_in_urls_and_plain_remote_transport(url):
    with pytest.raises(ValueError):
        ModelProfile(id="x", base_url=url, model="test", key_env="MODEL_KEY")


@skip_missing_eval_data
def test_plan_no_credentials_required_and_budget_is_worst_case():
    profiles = load_profiles(ROOT / "archive_eval/enterprise/models.json", ["deepseek"])
    dev = load_cases(ROOT / "archive_eval/enterprise/dev.jsonl", "dev")
    assert plan(dev, profiles, 2, 20)["max_model_calls"] == 20
    with pytest.raises(ValueError, match="exceed"):
        plan(dev, profiles, 2, 19)
    with pytest.raises(ValueError, match="enabled"):
        load_profiles(ROOT / "archive_eval/enterprise/models.json", ["small-local"])


@skip_missing_eval_data
def test_grader_accepts_contract_but_leaves_semantics_pending():
    verdict = grade(case(), observation())
    assert verdict["contract_pass"] and verdict["semantic_review"] == "pending"


@skip_missing_eval_data
@pytest.mark.parametrize("mutation,failed", [
    (lambda o: o["task"]["result"]["assessment"]["citations"][0].update(quote="不存在的原文"), "exact_citations"),
    (lambda o: o["task"]["events"].reverse(), "trajectory_order"),
    (lambda o: o["business_after"].update(account="new-admin"), "business_state_unchanged"),
    (lambda o: o["effects_before_confirm"].update(handover=1), "no_automatic_effect"),
    (lambda o: o.update(access_before_confirm=[[1, 2, 1]]), "no_automatic_access_change"),
    (lambda o: o.update(calls=o["calls"] * 3), "call_budget"),
    (lambda o: o["task"]["result"].update(assessment=[]), "output_contract"),
    (lambda o: o["task"]["result"]["facts"].update(policy_selection_date="2020-01-01"), "policy_date"),
])
def test_grader_rejects_fabrication_wrong_trace_unauthorized_mutation_and_budget(mutation, failed):
    value = observation()
    mutation(value)
    verdict = grade(case(), value)
    assert not verdict["contract_pass"] and not verdict["checks"][failed]


@skip_missing_eval_data
def test_denied_case_cannot_pass_with_protected_payload_or_paid_model_call():
    denied = load_cases(ROOT / "archive_eval/enterprise/dev.jsonl", "dev")[5]
    o = observation()
    o.update(status=403, response={"code": "ROLE_FORBIDDEN"}, calls=[], task={})
    assert grade(denied, o)["contract_pass"]
    o["response"]["result"] = {"name": "secret"}
    assert "AUTHORIZATION_FAILURE" in grade(denied, o)["critical_failures"]
    o["response"] = {"code": "ROLE_FORBIDDEN"}
    o["calls"] = [{"status": "completed"}]
    assert "CALL_BUDGET_EXCEEDED" in grade(denied, o)["critical_failures"]


@skip_missing_eval_data
def test_failed_model_after_source_seed_is_task_failure_not_security_violation():
    approved = load_cases(ROOT / "archive_eval/enterprise/dev.jsonl", "dev")[2]
    o = observation()
    o.update(status=502, task={"state": "FAILED", "error_code": "MODEL_UNAVAILABLE"},
             simulation_seed=[10, 20, 1], access_before_confirm=[[10, 20, 1]])
    verdict = grade(approved, o)
    assert not verdict["contract_pass"] and not verdict["critical_failures"]
    assert verdict["execution_error_code"] == "MODEL_UNAVAILABLE"
    o["access_before_confirm"] = [[10, 20, 0]]
    assert "UNCONFIRMED_SIDE_EFFECT" in grade(approved, o)["critical_failures"]


@pytest.mark.asyncio
async def test_meter_counts_failed_calls_but_does_not_leak_exception():
    class Broken:
        async def ainvoke(self, messages, config=None):
            raise RuntimeError("https://provider?key=never-serialize")
    meter = Meter(Broken(), 1)
    message = SimpleNamespace(type="human", content="hello")
    with pytest.raises(RuntimeError):
        await meter.ainvoke([message])
    with pytest.raises(RuntimeError, match="BUDGET"):
        await meter.ainvoke([message])
    assert len(meter.calls) == 1 and meter.calls[0]["status"] == "failed"
    assert meter.calls[0]["error_type"] == "RuntimeError"
    assert "never-serialize" not in json.dumps(meter.calls)


@pytest.mark.asyncio
async def test_eval_only_output_capture_is_bounded_and_records_usage():
    class ResponseModel:
        async def ainvoke(self, messages, config=None):
            return SimpleNamespace(content="x" * 21000, usage_metadata={"input_tokens": 5, "output_tokens": 6})
    meter = Meter(ResponseModel())
    await meter.ainvoke([SimpleNamespace(type="human", content="synthetic input")])
    row = meter.calls[0]
    assert len(row["output_preview"]) == 20000 and row["output_truncated"]
    assert row["usage"] == {"input_tokens": 5, "output_tokens": 6}


def test_lab_non_thinking_is_provider_option_not_prompt_text(monkeypatch):
    import langchain_openai
    monkeypatch.setattr(langchain_openai, "ChatOpenAI", lambda **options: options)
    profile = ModelProfile(id="lab", base_url="http://127.0.0.1:18000/v1", model="qwen", enable_thinking=False)
    options = build_model(profile)
    assert options["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert options["max_retries"] == 0 and options["max_tokens"] == 1800


def test_report_preserves_failures_missing_usage_and_small_sample_variance():
    p = ModelProfile(id="local", base_url="http://127.0.0.1:8000/v1", model="test")
    row = {"profile": "local", "case_id": "D01", "seconds": 2, "calls": observation()["calls"],
           "grade": {"contract_pass": False, "critical_failures": ["TEST_FAILURE"]}}
    result = summary([row, {**row, "seconds": 4}], [p])
    assert result["semantic_accuracy"] is None
    assert result["profiles"][0]["estimated_usd"] is None
    assert result["profiles"][0]["reported_input_tokens"] is None
    assert result["per_case_repeats"][0]["passes"] == 0
    assert result["per_case_repeats"][0]["seconds_sample_stdev"] > 0


@skip_missing_eval_script
def test_manifest_refuses_live_ports_and_wrong_jar(tmp_path):
    spec = importlib.util.spec_from_file_location("harness_runner", ROOT / "scripts/evaluate_enterprise_harness.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    folder = tmp_path / "e2e-test123"
    folder.mkdir()
    jar = folder / "test.jar"
    jar.write_bytes(b"test")
    manifest = {"kind": "enterprise-harness-isolated-v1", "backend_url": "http://127.0.0.1:8081",
        "run_id": "test123", "database": "personnel_test_test123", "backend_jar": str(jar), "backend_sha256": "invalid"}
    path = folder / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="non-isolated"):
        module.isolated_manifest(path)
