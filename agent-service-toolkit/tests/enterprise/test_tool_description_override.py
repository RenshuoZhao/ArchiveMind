"""Tests for non-mutating external `tool_description` overrides in archive_assistant."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("USE_FAKE_MODEL", "true")

from agents import archive_assistant as aa  # noqa: E402
from enterprise_eval.llm_advisor import anti_overfit_patch_guard  # noqa: E402


def test_apply_tool_descriptions_clones_without_mutating_globals(monkeypatch: pytest.MonkeyPatch):
    orig_desc = aa.TOOLS[0].description
    monkeypatch.setattr(aa.domain, "find_person", lambda name, birth_date=None: {"status": "ok", "name": name})
    updated = aa.apply_tool_descriptions(aa.TOOLS, {"find_person": "Custom routing rule for names only."})

    assert updated[0].description == "Custom routing rule for names only."
    assert aa.TOOLS[0].description == orig_desc
    assert updated[0] is not aa.TOOLS[0]
    assert updated[1] is aa.TOOLS[1]
    res = json.loads(updated[0].invoke({"name": "林舟"}))
    assert res == {"status": "ok", "name": "林舟"}


def test_apply_tool_descriptions_rejects_unknown_empty_oversized_and_secrets():
    with pytest.raises(ValueError, match="unknown tool"):
        aa.apply_tool_descriptions(aa.TOOLS, {"nonexistent_tool": "hello"})

    with pytest.raises(ValueError, match="non-empty"):
        aa.apply_tool_descriptions(aa.TOOLS, {"find_person": "   "})

    with pytest.raises(ValueError, match="exceeds"):
        aa.apply_tool_descriptions(aa.TOOLS, {"find_person": "x" * (aa.MAX_TOOL_DESCRIPTION_CHARS + 1)})

    with pytest.raises(ValueError, match="sensitive"):
        aa.apply_tool_descriptions(aa.TOOLS, {"find_person": "Authorization: Bearer secret-token-1234567890"})


def test_load_tool_descriptions_and_env_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = tmp_path / "tools.json"
    cfg.write_text(
        json.dumps({"find_person": "Only pass personal names.", "get_evidence": "Call directly with source_ids."}),
        encoding="utf-8",
    )
    loaded = aa.load_tool_descriptions(cfg)
    assert loaded == {"find_person": "Only pass personal names.", "get_evidence": "Call directly with source_ids."}

    monkeypatch.setenv("ARCHIVE_TOOL_DESCRIPTIONS_PATH", str(cfg))
    graph = aa.build_archive_graph(aa.BASELINE_PROMPT, verify_identity=True)
    assert graph is not None
    # Global TOOLS remain untouched
    assert aa.TOOLS[0].description != "Only pass personal names."


def test_tool_description_override_passes_anti_overfit_guard():
    cand_env = os.environ.get("ARCHIVE_TOOL_DESCRIPTIONS_CANDIDATE", "").strip()
    if not cand_env:
        pytest.skip("Set ARCHIVE_TOOL_DESCRIPTIONS_CANDIDATE to verify an evolution tool-description candidate")
    cand_path = Path(cand_env)
    if not cand_path.is_file():
        pytest.skip(f"Candidate file not found: {cand_path}")
    loaded = aa.load_tool_descriptions(cand_path)
    default_by_name = {t.name: t.description for t in aa.TOOLS}
    forbidden_entities = (
        "林舟", "沈砚", "周宁", "许言", "陆明", "余清", "唐予", "黎安", "顾川",
        "青石研究所", "松林技术中心", "映川事务所", "北辰文献中心", "雨桐文献馆",
        "晨汐档案室", "星渡资料馆", "听澜档案所", "南栀学院",
    )
    for name, after in loaded.items():
        assert name in default_by_name
        errors = anti_overfit_patch_guard(default_by_name[name], after, forbidden_literals=forbidden_entities)
        assert errors == [], f"{name} failed anti_overfit_patch_guard: {errors}"
