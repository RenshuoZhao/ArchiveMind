"""Variance accounting must separate the model from the network. No provider is called here."""
import asyncio

import pytest
from langchain_core.messages import AIMessage

from enterprise_eval.providers import load_env_file
from enterprise_eval.variance import CASES, INFRA_ERRORS, judge, run, summarise

GOOD = ('{"summary": "材料与档案一致。", "observations": [], "uncertainties": [], '
        '"citations": [{"source_id": "MATERIAL", "quote": "原部门编号1"}], '
        '"suggested_next_steps": ["人工核查。"]}')
BAD_QUOTE = GOOD.replace("原部门编号1", "原文里没有这句话")
NOT_JSON = "结论：材料基本一致，建议人工复核。"


class FakeMeter:
    """Returns a scripted sequence and records usage, so no network is involved."""

    def __init__(self, script):
        self.script, self.calls = list(script), []

    async def ainvoke(self, messages):
        step = self.script.pop(0)
        self.calls.append({"usage": {"input_tokens": 100, "output_tokens": step.get("output", 200)}})
        if step.get("error"):
            raise _Infra(step["error"])
        return AIMessage(content=step["content"])


class _Infra(Exception):
    def __init__(self, name):
        super().__init__(name)
        self.__class__.__name__ = name


def test_a_grounded_citation_passes_both_levels():
    sources = CASES[0]["sources"]
    assert judge(GOOD, sources) == (True, True, None)


def test_a_quote_that_is_not_verbatim_fails_only_the_second_level():
    schema, full, reason = judge(BAD_QUOTE, CASES[0]["sources"])
    assert schema is True and full is False
    assert "Citation is not grounded" in reason


def test_prose_instead_of_json_fails_the_schema_level():
    schema, full, reason = judge(NOT_JSON, CASES[0]["sources"])
    assert schema is False and full is False and reason


def test_infrastructure_failures_are_not_counted_as_model_variance():
    cases = CASES[:1]
    meter = FakeMeter([{"content": GOOD}, {"error": "APITimeoutError"}])
    rows = asyncio.run(run(cases, meter, 2))
    summary = summarise(cases, rows)
    assert summary["infra_failures"] == 1
    assert summary["model_failures"] == 0
    # The case is still "unstable" (1 pass, 1 fail), but the report says why.
    assert summary["unstable_cases"] == ["V01"]
    assert summary["per_case"]["V01"]["infra_failures"] == 1


def test_a_model_failure_is_counted_separately_from_a_timeout():
    cases = CASES[:1]
    meter = FakeMeter([{"content": BAD_QUOTE}, {"content": GOOD}])
    rows = asyncio.run(run(cases, meter, 2))
    summary = summarise(cases, rows)
    assert summary["model_failures"] == 1
    assert summary["infra_failures"] == 0
    assert summary["per_case"]["V01"]["model_failures"] == 1


def test_a_case_that_fails_every_time_is_reported_as_stable():
    """Stability is about repetition, not about being right."""
    cases = CASES[:1]
    meter = FakeMeter([{"content": BAD_QUOTE}] * 3)
    summary = summarise(cases, asyncio.run(run(cases, meter, 3)))
    assert summary["per_case"]["V01"]["stable"] is True
    assert summary["per_case"]["V01"]["pass_rate"] == 0.0
    assert summary["unstable_cases"] == []


def test_the_output_token_spread_is_reported_per_case():
    cases = CASES[:1]
    meter = FakeMeter([{"content": GOOD, "output": 200}, {"content": GOOD, "output": 500}])
    summary = summarise(cases, asyncio.run(run(cases, meter, 2)))
    assert summary["per_case"]["V01"]["output_tokens"] == [200, 500]
    assert summary["per_case"]["V01"]["output_tokens_ratio"] == 2.5


def test_the_infra_error_list_covers_the_provider_timeout_name():
    assert "APITimeoutError" in INFRA_ERRORS and "APIConnectionError" in INFRA_ERRORS


def test_env_loading_does_not_override_existing_variables(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("# comment\n\nDEEPSEEK_API_KEY=from-file\nEMPTY=\n", encoding="utf-8")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "from-environment")
    loaded = load_env_file(path)
    assert loaded == {"DEEPSEEK_API_KEY": "from-file"}
    import os
    assert os.environ["DEEPSEEK_API_KEY"] == "from-environment"


def test_env_loading_skips_comments_and_empty_values(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# only a comment\nA=\nB=value\n", encoding="utf-8")
    assert load_env_file(path) == {"B": "value"}
