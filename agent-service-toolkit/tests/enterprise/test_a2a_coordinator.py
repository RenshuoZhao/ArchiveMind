"""Coordinator routing, the policy role, the mono baseline, and the cost report."""
import pytest

from a2a import client as a2a_client
from a2a import coordinator
from a2a.card import AgentCard, Skill
from a2a.coordinator import Target, coordinate
from a2a.roles import PolicyRole, ROLES, route_skills

SESSION = "abc123.session-token"
URL_A, URL_C, URL_P = "http://127.0.0.1:8101", "http://127.0.0.1:8102", "http://127.0.0.1:8103"


class FakeReader:
    """Serves `/api/me` plus whatever a test declares; anything else is a test failure."""

    def __init__(self, business_role="HR", paths=None):
        self.business_role = business_role
        self.paths = paths or {}
        self.calls = []

    async def get(self, path):
        self.calls.append(path)
        if path == "/api/me":
            return {"username": "u", "role": self.business_role}
        if path in self.paths:
            return self.paths[path]
        raise AssertionError(f"unexpected business read {path}")


def peer(url, name="role"):
    return a2a_client.Peer(base_url=url, card=AgentCard(
        name=name, description="d", url=url, skills=(Skill("s", "n", "d"),)))


def task(state="completed", reads=2, text="ok", error=None, task_id="t-1"):
    return {"kind": "task", "id": task_id, "contextId": "c",
            "status": {"state": state, "timestamp": "2026-11-06T00:00:00Z", **({"errorCode": error} if error else {})},
            "artifacts": [{"artifactId": task_id + "-0", "name": "result",
                           "parts": [{"kind": "text", "text": text}],
                           "metadata": {"reads": ["/api/me"] * reads}}] if state != "canceled" else []}


TARGETS = (Target("employment_history", URL_A), Target("pending_change_conflicts", URL_C),
           Target("policy_lookup", URL_P))


def wire(monkeypatch, *, discover=None, send=None):
    async def default_discover(url):
        return peer(url, {URL_A: "archive-query", URL_C: "change-verification",
                          URL_P: "policy-retrieval"}[url])
    monkeypatch.setattr(a2a_client, "discover", discover or default_discover)
    monkeypatch.setattr(a2a_client, "send", send or (lambda p, q, **k: _ok(q)))


async def _ok(question):
    return task()


# --- routing ------------------------------------------------------------------------------

def test_one_question_can_need_several_skills_in_a_fixed_order():
    assert route_skills("查询员工 1001 的任职，并核验变更申报，依据是什么制度") == (
        "employment_history", "pending_change_conflicts", "policy_lookup")


def test_a_single_capability_question_routes_to_one_skill():
    assert route_skills("查询员工 1001 的任职历史") == ("employment_history",)


def test_an_unroutable_question_returns_nothing_rather_than_a_default():
    assert route_skills("今天天气怎么样") == ()


def test_routing_is_capped_so_a_broad_question_cannot_fan_out_unbounded():
    broad = "任职 变更 制度"
    assert len(route_skills(broad, limit=2)) == 2


def test_blank_text_routes_nowhere():
    assert route_skills("   ") == ()


# --- policy role --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_policy_role_picks_the_version_effective_today():
    outcome = await PolicyRole().handle("调岗权限交接制度", FakeReader())
    assert outcome.state == "completed"
    ids = [h["id"] for h in outcome.data["hits"]]
    assert "POL-ACCESS-2" in ids
    # POL-ACCESS-1 ended 2025-01-01 (exclusive); the date filter must exclude it.
    assert "POL-ACCESS-1" not in ids
    assert all(h["version"] and h["valid_from"] for h in outcome.data["hits"])


@pytest.mark.asyncio
async def test_the_policy_role_respects_the_role_scope_of_each_document():
    # POL-AUDIT-1 is ADMIN-only, so HR must never see it even when the words match.
    hr = await PolicyRole().handle("档案审计分析制度", FakeReader("HR"))
    assert hr.state == "completed" and "POL-AUDIT-1" not in [h["id"] for h in hr.data["hits"]]
    admin = await PolicyRole().handle("档案审计分析制度", FakeReader("ADMIN"))
    assert "POL-AUDIT-1" in [h["id"] for h in admin.data["hits"]]


@pytest.mark.asyncio
async def test_the_policy_role_reads_only_the_identity_endpoint():
    reader = FakeReader()
    outcome = await PolicyRole().handle("调岗权限交接", reader)
    assert outcome.data["reads"] == ["/api/me"]
    assert reader.calls == ["/api/me"]


@pytest.mark.asyncio
async def test_an_irrelevant_policy_question_returns_no_hits_rather_than_the_whole_corpus(monkeypatch):
    # 受控语料：与问题没有任何词面重合。断言的是「没有正分命中就返回空」这条检索下限，
    # 不再依赖全局语料里恰好没有「食堂」这个词（法规里确实会有「食堂」这类设施用词）。
    import a2a.roles as roles
    monkeypatch.setattr(roles, "_policy_corpus", lambda: [
        {"id": "POL-ACCESS-2", "version": "1", "title": "调岗权限交接",
         "content": "调岗办理前，原部门须回收系统访问资格并完成交接确认。",
         "roles": ["HR"], "domains": ["access_handover"],
         "valid_from": "2025-01-01", "valid_to": None}])
    outcome = await PolicyRole().handle("食堂菜单", FakeReader())
    assert outcome.state == "completed" and outcome.data["hits"] == []


# --- mono baseline ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_mono_baseline_runs_every_routed_capability_in_one_task():
    from a2a.roles import MonoRole
    reader = FakeReader(paths={
        "/api/employees/1001/employment-history": [
            {"id": 11, "employeeId": 1001, "departmentName": "研发部", "validFrom": "2020-01-01",
             "validTo": None, "current": True}],
        "/api/employees/1001/employment-evidence": []})
    outcome = await MonoRole().handle("查询员工 1001 的任职历史，并说明调岗权限交接制度", reader)
    assert outcome.state == "completed"
    assert [p["skill"] for p in outcome.data["skills"]] == ["employment_history", "policy_lookup"]
    # One /api/me read for the whole task, not one per capability.
    assert outcome.data["reads"].count("/api/me") == 1


@pytest.mark.asyncio
async def test_the_mono_baseline_refuses_a_question_it_cannot_route():
    from a2a.roles import MonoRole
    outcome = await MonoRole().handle("今天天气怎么样", FakeReader())
    assert outcome.state == "rejected" and outcome.error_code == "NO_ROUTE"


def test_the_mono_role_declares_every_skill_it_can_execute():
    assert len(ROLES["archive-mono"].skills) == 3
    assert {s.id for s in ROLES["archive-mono"].skills} == {
        "employment_history", "pending_change_conflicts", "policy_lookup"}


# --- coordinator --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_unroutable_question_stops_before_discovery(monkeypatch):
    async def explode(url):
        raise AssertionError("discovery must not run")
    wire(monkeypatch, discover=explode)
    report = await coordinate("今天天气怎么样", targets=TARGETS, session=SESSION)
    assert report.stop_reason == "no_route" and report.delegations == ()


@pytest.mark.asyncio
async def test_a_skill_with_no_peer_is_reported_rather_than_silently_dropped(monkeypatch):
    wire(monkeypatch)
    report = await coordinate("查询员工 1001 的任职历史", targets=(Target("policy_lookup", URL_P),),
                              session=SESSION)
    assert report.stop_reason == "no_peer"


@pytest.mark.asyncio
async def test_unreachable_peers_are_a_discovery_failure(monkeypatch):
    async def down(url):
        raise a2a_client.A2AUnavailable("down")
    wire(monkeypatch, discover=down)
    report = await coordinate("查询员工 1001 的任职历史", targets=TARGETS, session=SESSION)
    assert report.stop_reason == "discovery_failed"


@pytest.mark.asyncio
async def test_a_multi_capability_question_is_delegated_to_each_peer(monkeypatch):
    wire(monkeypatch)
    report = await coordinate("查询员工 1001 的任职，并核验变更申报", targets=TARGETS, session=SESSION)
    assert report.stop_reason == "completed"
    assert {d.skill for d in report.delegations} == {"employment_history", "pending_change_conflicts"}
    assert report.answered == 2


@pytest.mark.asyncio
async def test_the_report_sums_business_reads_across_delegations(monkeypatch):
    async def send(peer_, question, **kwargs):
        return task(reads=3 if peer_.card.name == "archive-query" else 2)
    wire(monkeypatch, send=send)
    report = await coordinate("查询员工 1001 的任职，并核验变更申报", targets=TARGETS, session=SESSION)
    assert report.reads == 5


@pytest.mark.asyncio
async def test_one_failing_peer_makes_the_report_partial_not_successful(monkeypatch):
    async def send(peer_, question, **kwargs):
        if peer_.card.name == "change-verification":
            raise a2a_client.A2AUnavailable("down")
        return task()
    wire(monkeypatch, send=send)
    report = await coordinate("查询员工 1001 的任职，并核验变更申报", targets=TARGETS, session=SESSION)
    assert report.stop_reason == "partial"
    assert any(d.state == "unavailable" and d.error_code == "PEER_UNAVAILABLE" for d in report.delegations)


@pytest.mark.asyncio
async def test_every_peer_failing_is_all_failed(monkeypatch):
    async def send(peer_, question, **kwargs):
        raise a2a_client.A2AUnavailable("down")
    wire(monkeypatch, send=send)
    report = await coordinate("查询员工 1001 的任职，并核验变更申报", targets=TARGETS, session=SESSION)
    assert report.stop_reason == "all_failed" and report.answered == 0


@pytest.mark.asyncio
async def test_a_role_refusal_is_carried_through_with_its_code(monkeypatch):
    async def send(peer_, question, **kwargs):
        return task(state="rejected", error="EMPLOYEE_ID_REQUIRED", reads=1, text="缺少编号")
    wire(monkeypatch, send=send)
    report = await coordinate("查询员工 1001 的任职历史", targets=TARGETS, session=SESSION)
    assert report.stop_reason == "all_failed"
    assert report.delegations[0].error_code == "EMPLOYEE_ID_REQUIRED"


@pytest.mark.asyncio
async def test_a_protocol_refusal_is_distinguishable_from_a_transport_failure(monkeypatch):
    async def send(peer_, question, **kwargs):
        raise a2a_client.A2AProtocolError(-32001, "no such task")
    wire(monkeypatch, send=send)
    report = await coordinate("查询员工 1001 的任职历史", targets=TARGETS, session=SESSION)
    assert report.delegations[0].error_code == "PROTOCOL_-32001"


@pytest.mark.asyncio
async def test_discovery_is_cached_so_a_second_question_does_not_rediscover(monkeypatch):
    calls = []

    async def counting(url):
        calls.append(url)
        return peer(url)
    wire(monkeypatch, discover=counting)
    cache = {}
    await coordinate("查询员工 1001 的任职历史", targets=TARGETS, session=SESSION, cache=cache)
    await coordinate("核验员工 1001 的变更申报", targets=TARGETS, session=SESSION, cache=cache)
    assert len(calls) == 2 and len(cache) == 2


@pytest.mark.asyncio
async def test_the_report_is_json_serialisable_and_names_every_delegation(monkeypatch):
    wire(monkeypatch)
    report = await coordinate("查询员工 1001 的任职，并核验变更申报", targets=TARGETS, session=SESSION)
    payload = report.as_dict()
    assert payload["stop_reason"] == "completed" and len(payload["delegations"]) == 2
    assert all({"skill", "state", "latency_ms", "reads"} <= set(d) for d in payload["delegations"])


def test_artifact_metadata_carries_the_read_list_a_coordinator_needs():
    from a2a.protocol import task_view
    view = task_view({"id": "t", "context_id": "c", "state": "completed", "error_code": None,
                      "status_message": "ok", "result_json": '{"text": "done", "data": {"reads": ["/a", "/b"]}}'})
    assert a2a_client.reads_of(view) == 2
    assert a2a_client.text_of(view) == "done"


def test_a_task_without_metadata_reports_zero_reads_instead_of_guessing():
    assert a2a_client.reads_of({"artifacts": [{"parts": [{"kind": "text", "text": "x"}]}]}) == 0
    assert a2a_client.data_of({"artifacts": []}) == {}


def test_every_declared_skill_has_an_executor():
    from a2a.roles import BY_SKILL, SKILL_ROUTES
    declared = {s.id for role in ROLES.values() for s in role.skills}
    assert {skill for _, skill in SKILL_ROUTES} <= declared
    assert set(BY_SKILL) == {skill for _, skill in SKILL_ROUTES}
    assert set(coordinator.STOP_REASONS) == {"no_route", "no_peer", "discovery_failed",
                                            "completed", "partial", "all_failed"}


# --- verdict ------------------------------------------------------------------------------

def test_a_refusal_is_not_counted_as_a_failure():
    from a2a.coordinator import Delegation, Report, verdict
    refused = Report("q", (Delegation("s", "u", "r", "rejected", "EMPLOYEE_ID_REQUIRED", "t", 1, 1, ""),),
                     "all_failed")
    assert verdict(refused) == "refused"
    assert verdict(Report("q", (), "no_route")) == "refused"


def test_a_partial_answer_is_not_counted_as_success():
    from a2a.coordinator import Delegation, Report, verdict
    mixed = Report("q", (Delegation("a", "u", "r", "completed", None, "t1", 1, 2, ""),
                         Delegation("b", "u", "r", "failed", "BUSINESS_UNAVAILABLE", "t2", 1, 1, "")),
                   "partial")
    assert verdict(mixed) == "failed"
    assert verdict(Report("q", (Delegation("a", "u", "r", "completed", None, "t", 1, 2, ""),),
                          "completed")) == "completed"


def test_a_refusal_still_reports_the_identity_read_it_made():
    # Reporting zero reads for a rejected delegation would understate the cost of asking.
    from a2a.roles import ArchiveRole
    import asyncio

    class Reader:
        async def get(self, path):
            return {"role": "HR"}

    outcome = asyncio.run(ArchiveRole().handle("查一下张三", Reader()))
    assert outcome.state == "rejected" and outcome.data["reads"] == ["/api/me"]
