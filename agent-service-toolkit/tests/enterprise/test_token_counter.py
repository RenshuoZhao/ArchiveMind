import json

import pytest
from langchain_core.messages import AIMessage

from enterprise_agents.context_engine import units
from enterprise_agents.store import encode
from enterprise_agents.token_counter import (
    TokenizerUnavailable, count, counter_name, reset)


@pytest.fixture(autouse=True)
def _fresh_counter():
    reset()
    yield
    reset()


def test_default_backend_is_a_real_tokenizer():
    assert counter_name() == "tiktoken:cl100k_base"
    text = "你好，员工 503 的部门是什么？"
    assert count(text) > 0
    # A real BPE tokenizer does not spend one token per UTF-8 byte on Chinese.
    assert count(text) < len(text.encode("utf-8"))


def test_byte_proxy_is_only_used_when_explicitly_selected(monkeypatch):
    monkeypatch.setenv("ENTERPRISE_TOKENIZER", "byte_proxy")
    reset()
    assert counter_name() == "utf8_byte_proxy"
    assert count("abc") == 3
    assert count("员工") == 6


def test_counts_chinese_english_and_mixed_text():
    for text in ("员工档案查询", "employee archive lookup", "员工 503 的 department 是 HR"):
        assert count(text) > 0
    # The real tokenizer is not a byte counter.
    assert count("员工") != len("员工".encode("utf-8"))


def test_counts_json_with_escapes_and_unicode():
    payload = {"note": "引号\" 反斜杠\\ 换行\n 制表\t", "emoji": "🙂",
               "path": "C:\\tmp\\a.json"}
    text = json.dumps(payload, ensure_ascii=False)
    assert count(text) > 0
    assert count(text) >= count("note")


def test_tool_call_fields_are_counted():
    base = AIMessage(content="查员工")
    with_call = AIMessage(content="查员工", tool_calls=[{
        "name": "workflow_find_employee", "args": {"name": "503"}, "id": "call-1"}])
    assert units(encode(with_call.model_dump(mode="json"))) > units(
        encode(base.model_dump(mode="json")))


def test_missing_local_cache_fails_instead_of_downloading(monkeypatch, tmp_path):
    monkeypatch.setenv("ENTERPRISE_TOKENIZER", "tiktoken")
    monkeypatch.setenv("ENTERPRISE_TOKENIZER_CACHE_DIR", str(tmp_path / "empty"))
    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    reset()
    with pytest.raises(TokenizerUnavailable):
        counter_name()


def test_unknown_backend_fails(monkeypatch):
    monkeypatch.setenv("ENTERPRISE_TOKENIZER", "unknown")
    reset()
    with pytest.raises(TokenizerUnavailable):
        counter_name()
