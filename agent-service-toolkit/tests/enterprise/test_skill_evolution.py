"""Skills are contracts with enforced sections; candidates cannot publish themselves."""
import json
import shutil
from pathlib import Path

import pytest

from enterprise_agents.skill_evolution import (EvolutionError, bump, candidates_root, evaluate,
                                               promote, propose)
from enterprise_agents.skills import (REQUIRED_SECTIONS, registry, validate_document)

SKILLS = Path(__file__).resolve().parents[2] / "src" / "enterprise_agents" / "skills"


@pytest.fixture
def roots(tmp_path):
    """A private copy of the registry, so promotion tests never touch the real one."""
    registry_copy = tmp_path / "skills"
    shutil.copytree(SKILLS, registry_copy)
    return registry_copy, tmp_path / "candidates"


def test_every_shipped_skill_documents_all_seven_sections():
    for skill_id, skill in registry().items():
        text = skill["instructions"]
        for section in REQUIRED_SECTIONS:
            assert f"## {section}" in text, (skill_id, section)
        assert skill["version"] in text.split("## 版本", 1)[1]
        assert skill["applies_to"] and skill["not_applies_to"]
        assert skill["inputs"] and skill["outputs"]


def test_a_skill_must_say_what_it_does_not_apply_to():
    with pytest.raises(ValueError):
        from enterprise_agents.skills import Skill
        Skill(id="audit_analysis", label="x", version="1.0.0", tools=["access-audit"],
              roles=["ADMIN"], risk="read_only", applies_to=["a"], not_applies_to=[],
              inputs=["a"], outputs=["a"])


def test_an_unknown_tool_is_refused_rather_than_ignored():
    with pytest.raises(ValueError) as error:
        from enterprise_agents.skills import Skill
        Skill(id="audit_analysis", label="x", version="1.0.0", tools=["arbitrary-sql"],
              roles=["ADMIN"], risk="read_only", applies_to=["a"], not_applies_to=["b"],
              inputs=["a"], outputs=["a"])
    assert "unknown tools" in str(error.value)


def test_a_document_missing_a_section_fails_validation():
    spec = {"id": "audit_analysis", "version": "1.0.0", "tools": ["access-audit"]}
    with pytest.raises(ValueError) as error:
        validate_document(spec, "## 适用任务\nx\n## 版本\n1.0.0\n")
    assert "missing sections" in str(error.value)


def test_the_registry_refuses_a_document_marked_as_a_candidate(roots):
    registry_copy, _ = roots
    path = registry_copy / "audit_analysis" / "SKILL.md"
    path.write_text("---\nstatus: candidate\n---\n" + path.read_text(encoding="utf-8"),
                    encoding="utf-8")
    with pytest.raises(ValueError) as error:
        registry(registry_copy)
    assert "candidate document cannot be published" in str(error.value)


def test_a_candidate_is_proposed_outside_the_registry_and_invisible_to_it(roots):
    registry_copy, out = roots
    before = registry(registry_copy)["audit_analysis"]["sha256"]
    candidate = propose("audit_analysis", (registry_copy / "audit_analysis" / "SKILL.md")
                        .read_text(encoding="utf-8"), author="hr-ops",
                        rationale="补充样本范围说明", root=registry_copy, out=out)
    assert candidate.parent == out
    assert registry_copy.resolve() not in candidate.resolve().parents
    assert "status: candidate" in (candidate / "SKILL.md").read_text(encoding="utf-8")
    assert registry(registry_copy)["audit_analysis"]["sha256"] == before


def test_candidates_cannot_be_written_inside_the_registry(roots):
    registry_copy, _ = roots
    with pytest.raises(EvolutionError) as error:
        propose("audit_analysis", "---\nstatus: candidate\n---\n", author="a", rationale="b",
                root=registry_copy, out=registry_copy / "candidate")
    assert error.value.code == "SKILL_CANDIDATE_NOT_ISOLATED"


def test_a_structural_defect_fails_evaluation(roots):
    registry_copy, out = roots
    broken = "---\nstatus: candidate\n---\n\n## 适用任务\n只有一节\n"
    candidate = propose("audit_analysis", broken, author="a", rationale="b",
                        root=registry_copy, out=out)
    report = evaluate(candidate, [{"id": "c1", "contains": ["适用任务"]}])
    assert report["passed"] is False
    assert "structure" in report["failures"]


def test_a_candidate_without_cases_cannot_pass(roots):
    registry_copy, out = roots
    text = (registry_copy / "audit_analysis" / "SKILL.md").read_text(encoding="utf-8")
    candidate = propose("audit_analysis", text, author="a", rationale="b",
                        root=registry_copy, out=out)
    report = evaluate(candidate, [])
    assert report["passed"] is False
    assert "cases" in report["failures"]


def test_promotion_requires_an_evaluation_record(roots):
    registry_copy, out = roots
    text = (registry_copy / "audit_analysis" / "SKILL.md").read_text(encoding="utf-8")
    candidate = propose("audit_analysis", text, author="a", rationale="b",
                        root=registry_copy, out=out)
    with pytest.raises(EvolutionError) as error:
        promote(candidate, approver="lead", note="ok", root=registry_copy)
    assert error.value.code == "SKILL_EVOLUTION_UNEVALUATED"


def test_promotion_requires_a_named_human(roots):
    registry_copy, out = roots
    text = (registry_copy / "audit_analysis" / "SKILL.md").read_text(encoding="utf-8")
    candidate = propose("audit_analysis", text, author="a", rationale="b",
                        root=registry_copy, out=out)
    assert evaluate(candidate, [{"id": "c1", "contains": ["适用任务"]}])["passed"]
    with pytest.raises(EvolutionError) as error:
        promote(candidate, approver="  ", note="ok", root=registry_copy)
    assert error.value.code == "SKILL_EVOLUTION_UNAPPROVED"
    with pytest.raises(EvolutionError) as error:
        promote(candidate, approver="lead", note="", root=registry_copy)
    assert error.value.code == "SKILL_EVOLUTION_UNREVIEWED"


def test_a_failed_evaluation_blocks_promotion(roots):
    registry_copy, out = roots
    text = (registry_copy / "audit_analysis" / "SKILL.md").read_text(encoding="utf-8")
    candidate = propose("audit_analysis", text, author="a", rationale="b",
                        root=registry_copy, out=out)
    assert not evaluate(candidate, [{"id": "c1", "contains": ["根本不存在的句子"]}])["passed"]
    with pytest.raises(EvolutionError) as error:
        promote(candidate, approver="lead", note="ok", root=registry_copy)
    assert error.value.code == "SKILL_EVOLUTION_FAILED"


def test_an_approved_passing_candidate_is_published_and_bumped(roots):
    registry_copy, out = roots
    original = (registry_copy / "audit_analysis" / "SKILL.md").read_text(encoding="utf-8")
    improved = original.replace("最近200条", "最近 200 条")
    candidate = propose("audit_analysis", improved, author="hr-ops", rationale="可读性",
                        root=registry_copy, out=out)
    assert evaluate(candidate, [{"id": "c1", "contains": ["最近 200 条"]}])["passed"]
    result = promote(candidate, approver="lead", note="已核对", root=registry_copy)

    published = registry(registry_copy)["audit_analysis"]
    assert published["version"] == bump("1.0.0")
    assert "status: candidate" not in published["instructions"]
    assert "最近 200 条" in published["instructions"]
    assert result["record"]["approver"] == "lead"
    assert result["record"]["from_version"] == "1.0.0"
    # The promotion record stays with the candidate, not with the published skill.
    assert json.loads((candidate / "promotion.json").read_text(encoding="utf-8"))["to_version"] == "1.0.1"


def test_promotion_refuses_when_the_base_version_moved(roots):
    registry_copy, out = roots
    text = (registry_copy / "audit_analysis" / "SKILL.md").read_text(encoding="utf-8")
    candidate = propose("audit_analysis", text, author="a", rationale="b",
                        root=registry_copy, out=out)
    assert evaluate(candidate, [{"id": "c1", "contains": ["适用任务"]}])["passed"]
    catalog = json.loads((registry_copy / "catalog.json").read_text(encoding="utf-8"))
    for entry in catalog:
        if entry["id"] == "audit_analysis":
            entry["version"] = "1.0.7"
    (registry_copy / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False),
                                                encoding="utf-8")
    with pytest.raises(EvolutionError) as error:
        promote(candidate, approver="lead", note="ok", root=registry_copy)
    assert error.value.code == "SKILL_EVOLUTION_STALE"


def test_the_candidate_root_is_outside_the_repository_skills_directory():
    assert "skills" != candidates_root().name
    assert (SKILLS.resolve() not in candidates_root().resolve().parents)
