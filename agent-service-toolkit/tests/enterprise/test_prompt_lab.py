import json

import pytest

from enterprise_agents.prompt_lab import compare, select_cases
from enterprise_agents.prompts import load_prompt
from test_enterprise import Model


@pytest.mark.asyncio
async def test_candidate_uses_same_context_and_never_publishes():
    baseline = load_prompt("material_review")
    candidate = baseline.model_copy(update={"version": "candidate-1", "task": baseline.task + " 先列信息缺口。"})
    rows = await compare(Model(), baseline, candidate, [{"id": "P1", "facts": {"rule_findings": []},
                         "sources": [{"id": "SOURCE", "content": "虚构原句"}]}], repeats=2)
    assert len(rows) == 4
    assert all(x["schema_and_citation_pass"] for x in rows)
    assert len({x["context_sha256"] for x in rows}) == 1
    assert load_prompt("material_review").digest == baseline.digest


def test_sealed_or_unknown_runs_cannot_feed_selection(tmp_path):
    path = tmp_path / "sealed.jsonl"
    path.write_text(json.dumps({"kind": "metadata", "warning": "sealed test"}), encoding="utf-8")
    with pytest.raises(ValueError, match="development"):
        select_cases(path, "material_review")
