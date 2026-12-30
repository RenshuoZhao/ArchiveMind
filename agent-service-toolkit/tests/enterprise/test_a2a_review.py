"""The review role: a second layer that consumes artifacts instead of re-reading the backend.

The properties worth pinning are not the wording of the findings but three structural ones:
the review costs exactly one identity read, a missing source can never produce a clean
verdict, and no cross-source check exists that a single role could have made alone.
"""
import json

import pytest

from a2a import client as a2a_client
from a2a import coordinator
from a2a import protocol as p
from a2a.card import AgentCard, Skill
from a2a.coordinator import Target, coordinate
from a2a.roles import FINDING_SEVERITY, ROLES, ReviewRole, TaskContext, VERDICTS
from a2a.store import TaskStore

SESSION = "abc123.session-token"
URL_A, URL_C, URL_P, URL_R = ("http://127.0.0.1:8101", "http://127.0.0.1:8102",
                              "http://127.0.0.1:8103", "http://127.0.0.1:8104")


class FakeReader:
    def __init__(self, business_role="HR"):
        self.business_role = business_role
        self.calls: list[str] = []

    async def get(self, path):
        self.calls.append(path)
        if path == "/api/me":
            return {"username": "u", "role": self.business_role}
        raise AssertionError(f"the review role must not read {path}")


def archive_source(records_without_evidence=None, current_valid_from="2023-01-01", state="completed"):
    return {"role": "archive-query", "state": state,
            "data": {"employee_id": 1001,
                     "summary": {"records": 2, "open_ended_ids": [12], "overlapping_pairs": [],
                                 "records_without_evidence": records_without_evidence or [],
                                 "evidence_count": 1, "current_department": "产品部",
                                 "current_valid_from": current_valid_from},
                     "reads": ["/api/me", "/api/employees/1001/employment-history"]}}


def change_source(reports=None, state="completed"):
    return {"role": "change-verification", "state": state,
            "data": {"employee_id": 1001, "pending": len(reports or []),
                     "signal_codes": {"NO_EVIDENCE": 1}, "reports": reports or [],
                     "reads": ["/api/me"]}}


def policy_source(hits=None, state="completed"):
    return {"role": "policy-retrieval", "state": state,
            "data": {"as_of": "2026-11-06", "hits": hits or [], "reads": ["/api/me"]}}


def change_row(employment_id=12, codes=("NO_EVIDENCE",)):
    return {"report_id": 5, "employment_id": employment_id, "field": "departmentId",
            "reported_value": "3", "current_value": "2", "evidence_count": 0,
            "signal_codes": list(codes)}


def policy_hit(policy_id="POL-AUDIT-1", version=1, valid_from="2020-01-01", valid_to=None):
    return {"id": policy_id, "title": "档案审计分析制度", "version": version,
            "valid_from": valid_from, "valid_to": valid_to, "score": 3.5}


async def run_review(sources, business_role="HR"):
    reader = FakeReader(business_role)
    ctx = TaskContext(payload={"question": "审查员工 1001", "sources": sources})
    return await ReviewRole().handle("审查员工 1001", reader, ctx), reader


def codes(outcome):
    return [f["code"] for f in outcome.data["findings"]]


# --- the structural claims ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_review_costs_one_identity_read_and_no_employee_read():
    outcome, reader = await run_review([archive_source(), change_source(), policy_source()])
    assert outcome.state == "completed"
    assert outcome.data["reads"] == ["/api/me"]
    assert reader.calls == ["/api/me"], "a review that reads the backend is a second opinion"


@pytest.mark.asyncio
async def test_a_review_with_no_sources_is_refused_rather_than_passing():
    reader = FakeReader()
    outcome = await ReviewRole().handle("审查", reader, TaskContext(payload={}))
    assert outcome.state == "rejected"
    assert outcome.error_code == "REVIEW_SOURCES_REQUIRED"
    assert "findings" not in outcome.data


@pytest.mark.asyncio
async def test_a_review_needs_a_role_that_may_see_the_material():
    outcome, reader = await run_review([archive_source()], business_role="EMPLOYEE")
    assert outcome.state == "rejected" and outcome.error_code == "ROLE_FORBIDDEN"
    assert reader.calls == ["/api/me"]


# --- verdicts -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_clean_sources_produce_a_reviewable_verdict():
    outcome, _ = await run_review([archive_source(), change_source(), policy_source()])
    assert outcome.data["verdict"] == "REVIEWABLE"
    assert outcome.data["findings"] == []


@pytest.mark.asyncio
async def test_an_unavailable_source_makes_the_review_incomplete():
    outcome, _ = await run_review([archive_source(state="failed"), change_source()])
    assert outcome.data["verdict"] == "INCOMPLETE"
    assert "SOURCE_UNAVAILABLE" in codes(outcome)
    assert FINDING_SEVERITY["SOURCE_UNAVAILABLE"] == "HIGH"


@pytest.mark.asyncio
async def test_a_refused_source_is_incomplete_but_not_a_failure():
    outcome, _ = await run_review([archive_source(), change_source(state="rejected")])
    assert outcome.state == "completed", "the review itself succeeded; one input did not"
    assert outcome.data["verdict"] == "INCOMPLETE"
    assert codes(outcome) == ["SOURCE_REFUSED"]
    assert FINDING_SEVERITY["SOURCE_REFUSED"] == "MEDIUM"


@pytest.mark.asyncio
async def test_every_verdict_comes_from_a_closed_set():
    for sources in ([archive_source()],
                    [archive_source(state="failed")],
                    [policy_source(hits=[policy_hit(version=1), policy_hit(version=2)])]):
        outcome, _ = await run_review(sources)
        assert outcome.data["verdict"] in VERDICTS


# --- the cross-source checks --------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_evidence_gap_seen_by_two_roles_is_corroborated():
    outcome, _ = await run_review([archive_source(records_without_evidence=[12]),
                                   change_source([change_row(employment_id=12)])])
    assert "EVIDENCE_GAP_CORROBORATED" in codes(outcome)
    finding = next(f for f in outcome.data["findings"] if f["code"] == "EVIDENCE_GAP_CORROBORATED")
    assert finding["detail"]["employment_ids"] == [12]


@pytest.mark.asyncio
async def test_an_evidence_gap_seen_by_one_role_only_is_not_a_finding():
    outcome, _ = await run_review([archive_source(records_without_evidence=[11]),
                                   change_source([change_row(employment_id=12)])])
    assert "EVIDENCE_GAP_CORROBORATED" not in codes(outcome)


@pytest.mark.asyncio
async def test_a_policy_that_expired_before_the_current_appointment_is_flagged():
    outcome, _ = await run_review([
        archive_source(current_valid_from="2023-01-01"),
        policy_source(hits=[policy_hit(valid_to="2021-12-31")])])
    assert "POLICY_SUPERSEDED" in codes(outcome)
    assert outcome.data["verdict"] == "REVIEWABLE", "a MEDIUM finding alone is not attention"


@pytest.mark.asyncio
async def test_a_policy_still_in_force_is_not_flagged():
    outcome, _ = await run_review([archive_source(current_valid_from="2023-01-01"),
                                   policy_source(hits=[policy_hit(valid_to=None)])])
    assert "POLICY_SUPERSEDED" not in codes(outcome)


@pytest.mark.asyncio
async def test_two_versions_of_one_policy_raise_attention():
    outcome, _ = await run_review([
        policy_source(hits=[policy_hit(version=1), policy_hit(version=2)])])
    assert "POLICY_VERSION_CONFLICT" in codes(outcome)
    assert outcome.data["verdict"] == "NEEDS_ATTENTION"


@pytest.mark.asyncio
async def test_two_policies_with_different_ids_are_not_a_version_conflict():
    outcome, _ = await run_review([
        policy_source(hits=[policy_hit("POL-A", 1), policy_hit("POL-B", 2)])])
    assert "POLICY_VERSION_CONFLICT" not in codes(outcome)


@pytest.mark.asyncio
async def test_a_malformed_source_is_skipped_rather_than_trusted():
    outcome, _ = await run_review([{"role": "archive-query", "state": "completed",
                                    "data": "not-an-object"}, change_source()])
    assert outcome.state == "completed"
    assert "EVIDENCE_GAP_CORROBORATED" not in codes(outcome)


@pytest.mark.asyncio
async def test_findings_are_capped_so_one_review_cannot_grow_without_bound():
    from a2a.roles import MAX_FINDINGS
    sources = [archive_source(state="failed"), change_source(state="failed"),
               policy_source(state="failed")]
    outcome, _ = await run_review(sources)
    assert len(outcome.data["findings"]) <= MAX_FINDINGS


# --- what the review must never say -------------------------------------------------------

@pytest.mark.asyncio
async def test_the_review_states_its_own_limits():
    outcome, _ = await run_review([archive_source(), change_source(), policy_source()])
    assert "不构成核查结论" in outcome.text
    assert "不判断" in outcome.text
    assert "approved" not in outcome.data and "conclusion" not in outcome.data


# --- payload validation -------------------------------------------------------------------

def review_params(sources, question="审查"):
    message = {"role": "user", "messageId": "msg-00000001",
               "parts": [{"kind": "text", "text": question}]}
    return {"message": message, "metadata": {"review": {"question": question, "sources": sources}}}


def test_a_review_payload_is_parsed_and_bounded():
    request = p.parse_review(review_params([archive_source()]))
    assert request is not None and len(request.sources) == 1
    assert request.sources[0]["role"] == "archive-query"


def test_a_review_payload_with_too_many_sources_is_refused():
    with pytest.raises(p.ProtocolError):
        p.parse_review(review_params([archive_source()] * (p.MAX_SOURCES + 1)))


def test_a_review_payload_with_no_sources_is_refused():
    with pytest.raises(p.ProtocolError):
        p.parse_review(review_params([]))


def test_an_unknown_source_state_is_refused():
    bad = {"role": "archive-query", "state": "thinking", "data": {}}
    with pytest.raises(p.ProtocolError):
        p.parse_review(review_params([bad]))


def test_an_oversized_source_is_refused():
    fat = {"role": "archive-query", "state": "completed",
           "data": {"blob": "x" * (p.MAX_SOURCE_CHARS + 1)}}
    with pytest.raises(p.ProtocolError):
        p.parse_review(review_params([fat]))


def test_an_absent_review_payload_is_not_an_error():
    assert p.parse_review({"message": {"role": "user", "messageId": "m-00000001",
                                       "parts": [{"kind": "text", "text": "hi"}]}}) is None


# --- the payload survives the task row ----------------------------------------------------

@pytest.mark.asyncio
async def test_the_review_payload_is_stored_with_the_task_so_a_resume_still_has_it(tmp_path):
    from a2a.runtime import Runtime, Settings
    store = TaskStore(tmp_path / "tasks.sqlite3")
    reader = FakeReader()
    runtime = Runtime(ReviewRole(), store, lambda _s: reader,
                      settings=Settings(max_attempts=1, lease_seconds=30.0, task_timeout=5.0,
                                        backoff_base=0.0, backoff_cap=0.0))
    request = p.parse_review(review_params([archive_source(records_without_evidence=[12]),
                                            change_source([change_row(12)])]))
    view, _ = await runtime.submit(message_id="msg-00000001", context_id="ctx-00000001",
                                   text="审查员工 1001", session=SESSION, blocking=True,
                                   payload=request.as_dict())
    assert view["status"]["state"] == "completed"
    row = store.get(view["id"])
    assert json.loads(row["payload_json"])["sources"][0]["role"] == "archive-query"
    assert view["artifacts"][0]["metadata"]["verdict"] == "REVIEWABLE" or \
        view["artifacts"][0]["metadata"]["verdict"] in VERDICTS


# --- coordinator second layer -------------------------------------------------------------

def peer(url, name="role"):
    return a2a_client.Peer(base_url=url, card=AgentCard(
        name=name, description="d", url=url, skills=(Skill("s", "n", "d"),)))


def task(state="completed", reads=2, text="ok", error=None, task_id="t-1", data=None):
    return {"kind": "task", "id": task_id, "contextId": "c",
            "status": {"state": state, "timestamp": "2026-11-06T00:00:00Z",
                       **({"errorCode": error} if error else {})},
            "artifacts": [{"artifactId": task_id + "-0", "name": "result",
                           "parts": [{"kind": "text", "text": text}],
                           "metadata": data if data is not None else {"reads": ["/api/me"] * reads}}]}


TARGETS = (Target("employment_history", URL_A), Target("pending_change_conflicts", URL_C),
           Target("policy_lookup", URL_P))
REVIEW = Target("review_findings", URL_R)


def wire(monkeypatch, *, review_result=None, send_data=None):
    names = {URL_A: "archive-query", URL_C: "change-verification",
             URL_P: "policy-retrieval", URL_R: "review"}

    async def discover(url):
        return peer(url, names[url])

    async def send(peer_obj, question, **kwargs):
        return task(data=send_data or {"reads": ["/api/me"], "employee_id": 1001})

    async def review(peer_obj, sources, **kwargs):
        if isinstance(review_result, Exception):
            raise review_result
        return review_result or task(data={"verdict": "REVIEWABLE", "findings": [],
                                           "reads": ["/api/me"]})

    monkeypatch.setattr(a2a_client, "discover", discover)
    monkeypatch.setattr(a2a_client, "send", send)
    monkeypatch.setattr(a2a_client, "review", review)


@pytest.mark.asyncio
async def test_the_review_runs_as_a_second_layer_after_the_first(monkeypatch):
    wire(monkeypatch)
    report = await coordinate("查询员工 1001 的任职，并核验变更，依据什么制度",
                              targets=TARGETS, session=SESSION, review=REVIEW)
    assert len(report.delegations) == 3
    assert report.review is not None and report.review.state == "completed"
    assert report.review_reads == 1
    assert report.total_reads == report.reads + 1
    assert coordinator.review_verdict(report) == "REVIEWABLE"
    assert report.stop_reason == "completed"


@pytest.mark.asyncio
async def test_the_review_receives_structured_artifacts_not_just_prose(monkeypatch):
    seen = {}
    names = {URL_A: "archive-query", URL_C: "change-verification",
             URL_P: "policy-retrieval", URL_R: "review"}

    async def discover(url):
        return peer(url, names[url])

    async def send(peer_obj, question, **kwargs):
        return task(data={"reads": ["/api/me"], "employee_id": 1001})

    async def review(peer_obj, sources, **kwargs):
        seen["sources"] = sources
        seen["question"] = kwargs.get("question")
        return task(data={"verdict": "REVIEWABLE", "reads": ["/api/me"]})

    monkeypatch.setattr(a2a_client, "discover", discover)
    monkeypatch.setattr(a2a_client, "send", send)
    monkeypatch.setattr(a2a_client, "review", review)
    await coordinate("查询员工 1001 的任职，并核验变更，依据什么制度",
                     targets=TARGETS, session=SESSION, review=REVIEW)
    assert [s["role"] for s in seen["sources"]] == ["archive-query", "change-verification",
                                                    "policy-retrieval"]
    # Structured data, not a paragraph: a review role given only prose would have to go back
    # to the backend to recover what the first layer already knew.
    assert all(isinstance(s["data"], dict) and "reads" in s["data"] for s in seen["sources"])
    assert seen["question"] == "查询员工 1001 的任职，并核验变更，依据什么制度"


@pytest.mark.asyncio
async def test_a_failed_review_turns_a_complete_answer_into_partial(monkeypatch):
    wire(monkeypatch, review_result=task(state="failed", error="BUSINESS_UNAVAILABLE"))
    report = await coordinate("查询员工 1001 的任职，并核验变更，依据什么制度",
                              targets=TARGETS, session=SESSION, review=REVIEW)
    assert report.stop_reason == "partial", "a review that did not happen is not a clean answer"
    assert coordinator.verdict(report) == "failed"
    assert coordinator.review_verdict(report) is None


@pytest.mark.asyncio
async def test_an_unreachable_review_peer_is_reported_not_ignored(monkeypatch):
    names = {URL_A: "archive-query", URL_C: "change-verification", URL_P: "policy-retrieval"}

    async def discover(url):
        if url == URL_R:
            raise a2a_client.A2AUnavailable("down")
        return peer(url, names[url])

    async def send(peer_obj, question, **kwargs):
        return task(data={"reads": ["/api/me"]})

    monkeypatch.setattr(a2a_client, "discover", discover)
    monkeypatch.setattr(a2a_client, "send", send)
    report = await coordinate("查询员工 1001 的任职，并核验变更，依据什么制度",
                              targets=TARGETS, session=SESSION, review=REVIEW)
    assert report.review is not None and report.review.state == "unavailable"
    assert report.stop_reason == "partial"


def test_the_review_role_is_not_reachable_by_keyword_routing():
    from a2a.roles import BY_SKILL, SKILL_ROUTES, route_skills
    declared = {s.id for role in ROLES.values() for s in role.skills}
    assert "review_findings" in declared
    assert "review_findings" not in BY_SKILL
    assert "review_findings" not in {skill for _, skill in SKILL_ROUTES}
    assert route_skills("请审查这些发现") == ()
