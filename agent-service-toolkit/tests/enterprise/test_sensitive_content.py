import json
from types import SimpleNamespace

import pytest

from enterprise_agents.engine import Engine, validate_assessment
from enterprise_agents.sensitive import has_secrets, reject_secrets, secret_findings
from enterprise_agents.store import Ledger, LedgerError
from enterprise_eval.providers import Meter
from test_enterprise import Business, Model, create


def token():
    return "sk-" + "SyntheticCredentialForTestsOnly123456"


def test_detector_never_echoes_secret_in_findings_or_errors():
    raw = "api_key=" + token()
    found = secret_findings(raw)
    assert found and token() not in json.dumps(found)
    with pytest.raises(LedgerError, match="SENSITIVE_CONTENT_REJECTED") as error:
        reject_secrets({"sources": [{"content": raw}]})
    assert token() not in str(error.value)
    assert secret_findings("不要把密钥写进日志；COMPATIBLE_API_KEY是变量名。") == []
    assert has_secrets(json.dumps({"summary": 'api_key="' + 'GenericSyntheticCredential123456' + '"'}))


@pytest.mark.asyncio
async def test_model_meter_withholds_sensitive_response_preview():
    class SecretModel:
        async def ainvoke(self, messages, config):
            return SimpleNamespace(content=token(), usage_metadata={"input_token_details": {"cache_read": 12,
                "cache_creation": 0, "provider_secret": token()}})
    meter = Meter(SecretModel())
    await meter.ainvoke([SimpleNamespace(type="human", content="synthetic")])
    assert meter.calls[0]["output_preview"] is None and meter.calls[0]["output_withheld_sensitive"]
    assert token() not in json.dumps(meter.calls)
    assert meter.calls[0]["cache_token_usage"] == {"cache_read": 12, "cache_creation": 0}


@pytest.mark.asyncio
async def test_context_secret_is_not_persisted_or_sent_to_model(tmp_path):
    store, model, backend = Ledger(tmp_path / "ledger.sqlite3"), Model(), Business()
    task = create(store)
    backend.transfer["reason"] = token()
    with pytest.raises(LedgerError, match="SENSITIVE_CONTENT_REJECTED"):
        await Engine(store, model).run(task["id"], "hr", "HR", 0, backend.get)
    assert model.calls == 0 and store.contexts(task["id"], "hr") == []
    assert token() not in json.dumps(store.events(task["id"]))


def test_output_validation_rejects_sensitive_report_even_if_json_is_valid():
    raw = json.dumps({"summary": token(), "observations": [], "uncertainties": [],
        "citations": [{"source_id": "P", "quote": "原句"}], "suggested_next_steps": ["核对"]})
    with pytest.raises(ValueError, match="Sensitive"):
        validate_assessment(raw, [{"id": "P", "content": "原句"}])
