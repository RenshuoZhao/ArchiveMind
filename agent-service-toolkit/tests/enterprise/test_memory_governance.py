"""Three memory kinds, and a hard rule that memory never answers for current access."""
import pytest

from enterprise_agents.memory_policy import (Memory, MemoryError_, boundaries, consolidate,
                                             describe, resolve)


def memory(kind="procedural", key="recipe", text="先核身份再核引用", source="review-2026-10",
           scope="business:material_review", valid_from="2026-10-01", valid_to=None,
           revoked=False, facts=None):
    return Memory(kind=kind, key=key, text=text, source=source, user_scope=scope,
                  valid_from=valid_from, valid_to=valid_to, revoked=revoked, facts=facts or {})


def test_a_recipe_may_not_carry_business_facts():
    with pytest.raises(MemoryError_) as error:
        memory(facts={"department": "2"})
    assert error.value.code == "MEMORY_KIND_VIOLATION"


def test_task_state_may_carry_business_facts():
    entry = memory(kind="task_state", facts={"department": "2"})
    assert entry.facts["department"] == "2"


def test_an_unknown_kind_is_refused():
    with pytest.raises(MemoryError_) as error:
        memory(kind="episodic")
    assert error.value.code == "MEMORY_KIND_UNKNOWN"


def test_provenance_is_mandatory():
    with pytest.raises(MemoryError_) as error:
        memory(source="")
    assert error.value.code == "MEMORY_PROVENANCE_MISSING"
    with pytest.raises(MemoryError_) as error:
        memory(scope="")
    assert error.value.code == "MEMORY_PROVENANCE_MISSING"


def test_validity_must_be_ordered():
    with pytest.raises(MemoryError_) as error:
        memory(valid_from="2026-10-01", valid_to="2026-09-01")
    assert error.value.code == "MEMORY_VALIDITY_INVALID"


def test_a_live_read_always_wins_and_says_it_overrode_memory():
    result = resolve("department", "3", [memory(kind="task_state", key="department", text="2")],
                     today="2026-11-06")
    assert result["value"] == "3" and result["from"] == "live"
    assert result["memory_overridden"] is True


def test_a_missing_live_read_is_never_filled_from_memory_for_access_fields():
    """The whole point: "we remember it was 2" must not open a door."""
    for field in ("department", "permission", "role", "status"):
        result = resolve(field, None,
                         [memory(kind="task_state", key=field, text="2")], today="2026-11-06")
        assert result["value"] is None, field
        assert result["from"] == "missing"
        assert result["reason"] == "LIVE_READ_REQUIRED"


def test_a_non_access_field_may_come_from_memory_with_its_source():
    result = resolve("contact_preference", None,
                     [memory(kind="semantic", key="contact_preference", text="邮件优先",
                             source="hr-policy-3")], today="2026-11-06")
    assert result["value"] == "邮件优先" and result["from"] == "memory"
    assert result["source"] == "hr-policy-3"
    assert result["valid_from"] == "2026-10-01"


def test_expired_and_revoked_memories_are_ignored_and_reported():
    entries = [memory(key="contact_preference", kind="semantic", text="旧值",
                      valid_from="2025-01-01", valid_to="2026-01-01"),
               memory(key="contact_preference", kind="semantic", text="撤销值", revoked=True)]
    result = resolve("contact_preference", None, entries, today="2026-11-06")
    assert result["value"] is None and result["from"] == "missing"
    assert {item["reason"] for item in result["ignored"]} == {"expired", "revoked"}


def test_consolidation_deduplicates_identical_entries():
    same = memory(text="先核身份再核引用")
    kept, report = consolidate([same, same], "2026-11-06")
    assert len(kept) == 1
    assert report["deduped"] == 1 and report["kept"] == 1


def test_consolidation_merges_sources_instead_of_picking_one():
    first = memory(text="先核身份再核引用", source="review-a", valid_from="2026-10-01")
    second = memory(text="先核身份再核引用", source="review-b", valid_from="2026-10-02")
    kept, report = consolidate([first, second], "2026-11-06")
    assert len(kept) == 1
    assert kept[0].source == "review-a+review-b"
    assert report["merged"] == 1


def test_consolidation_records_a_conflict_instead_of_deleting_the_loser():
    older = memory(text="提交前只读一次", source="review-a", valid_from="2026-10-01")
    newer = memory(text="提交前重读业务状态", source="review-b", valid_from="2026-10-20")
    kept, report = consolidate([older, newer], "2026-11-06")
    assert len(kept) == 1 and kept[0].text == "提交前重读业务状态"
    assert report["conflicts"] == [{
        "kind": "procedural", "key": "recipe", "user_scope": "business:material_review",
        "kept": {"text": "提交前重读业务状态", "source": "review-b", "valid_from": "2026-10-20"},
        "superseded": {"text": "提交前只读一次", "source": "review-a",
                       "valid_from": "2026-10-01"}}]


def test_consolidation_drops_expired_and_revoked_entries_with_counts():
    entries = [memory(text="有效"),
               memory(text="过期", valid_from="2025-01-01", valid_to="2026-01-01"),
               memory(text="撤销", revoked=True)]
    kept, report = consolidate(entries, "2026-11-06")
    assert [m.text for m in kept] == ["有效"]
    assert report["expired"] == 1 and report["revoked"] == 1
    assert report["input"] == 3 and report["kept"] == 1


def test_different_scopes_do_not_merge():
    a = memory(text="同一句话", scope="business:material_review")
    b = memory(text="同一句话", scope="business:audit_analysis")
    kept, _ = consolidate([a, b], "2026-11-06")
    assert len(kept) == 2


def test_consolidation_is_deterministic():
    entries = [memory(text="甲", source="s1", valid_from="2026-10-01"),
               memory(text="乙", source="s2", valid_from="2026-10-05"),
               memory(text="甲", source="s3", valid_from="2026-10-02")]
    first = consolidate(list(entries), "2026-11-06")
    second = consolidate(list(reversed(entries)), "2026-11-06")
    assert first == second


def test_the_contract_is_stated_in_one_place():
    contract = boundaries()
    assert contract["fact_bearing"] == ["task_state"]
    assert "department" in contract["live_only_fields"]
    assert "permission" in contract["live_only_fields"]
    assert "只信实时读取" in contract["rule"]


def test_describe_exposes_provenance_without_the_payload():
    entry = memory(kind="task_state", facts={"department": "2"})
    described = describe(entry)
    assert described["has_facts"] is True
    assert "department" not in described
    assert described["source"] == "review-2026-10"


def test_the_real_procedural_catalog_can_be_consolidated_as_memory():
    from enterprise_agents.procedures import CATALOG, as_memory

    entries = [as_memory(code) for code in CATALOG]
    assert len(entries) == 7
    assert all(entry.kind == "procedural" and not entry.facts for entry in entries)
    kept, report = consolidate(entries, "2026-11-06")
    # Distinct codes, so nothing merges and nothing conflicts.
    assert len(kept) == 7
    assert report["conflicts"] == [] and report["merged"] == 0
    assert all(entry.source.startswith("procedures:") for entry in kept)
