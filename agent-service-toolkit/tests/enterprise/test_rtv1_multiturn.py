import json
import sys
from pathlib import Path

import pytest

RTV1_SNAPSHOT = Path(__file__).resolve().parents[2] / "archive_eval" / "real_task_validation_v1" / "snapshot.json"
pytestmark = pytest.mark.skipif(
    not RTV1_SNAPSHOT.exists(),
    reason="archive_eval/real_task_validation_v1 snapshot not included in public showcase",
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rtv1_service_harness import (
    asgi_client, final, headers, install_graph, post_conversation, post_query, run,
    tool_call, trace_tools)


async def confirm_1030(client, monkeypatch):
    install_graph(monkeypatch, [
        tool_call("workflow_find_employee",
                  {"name": "林舟", "birth_date": "1998-04-12"}, "b1"),
        tool_call("workflow_employee", {"employee_id": 1030}, "b2"),
        final("林舟当前在研发二部。")])
    response = await post_conversation(client, "林舟（1998-04-12）当前在哪个部门？")
    assert response.status_code == 200
    return response.json()["thread_id"], response.json()


def test_mt01_mt02_same_name_clarification_and_followup(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "林舟"}, "c1"),
                final("找到两位林舟，请提供出生日期。")])
            first = await post_conversation(client, "查林舟")
            assert first.status_code == 200
            data = first.json()
            assert data["clarification_pending"] is True
            thread_id = data["thread_id"]
            assert any(tool == "workflow_find_employee" for tool, _ in trace_tools(data))

            install_graph(monkeypatch, [
                tool_call("workflow_find_employee",
                          {"name": "林舟", "birth_date": "1998-04-12"}, "c2"),
                tool_call("workflow_employee", {"employee_id": 1030}, "c3"),
                final("林舟（工号 1030）当前在研发二部。")])
            second = await post_conversation(client, "1998-04-12", thread_id=thread_id,
                                             answering=True)
            assert second.status_code == 200
            second_data = second.json()
            assert second_data["clarification_pending"] is False
            assert "研发二部" in second_data["answer"]["content"]
            assert ("workflow_employee", {"employee_id": 1030}) in trace_tools(second_data)

            fake = install_graph(monkeypatch, [
                tool_call("workflow_employee", {"employee_id": 1030}, "c4"),
                final("他当前在研发二部。")])
            before = rtv1_service.backend.business_calls.count("/api/employees/1030")
            third = await post_conversation(client, "他的门禁部门？", thread_id=thread_id)
            assert third.status_code == 200
            assert "研发二部" in third.json()["answer"]["content"]
            assert "员工编号 1030" in fake.calls[0][1].content
            assert ("workflow_employee", {"employee_id": 1030}) in trace_tools(third.json())
            assert any(item.get("type") == "tool_result"
                       and item.get("tool") == "workflow_employee"
                       and item.get("status") == "ok"
                       for item in third.json()["trace"])
            assert rtv1_service.backend.business_calls.count("/api/employees/1030") == before + 1
    run(scenario())


def test_mt03_continuous_history_followups(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "周晴"}, "c1"),
                tool_call("workflow_employee", {"employee_id": 1040}, "c2"),
                final("周晴当前在产品部。")])
            first = await post_conversation(client, "周晴现在在哪个部门？")
            thread_id = first.json()["thread_id"]
            assert "产品部" in first.json()["answer"]["content"]

            fake_at = install_graph(monkeypatch, [
                tool_call("workflow_employment_at",
                          {"employee_id": 1040, "as_of": "2023-06-01"}, "c3"),
                final("2023-06-01 在研发二部。")])
            second = await post_conversation(client, "2023-06-01 呢？", thread_id=thread_id)
            assert "研发二部" in second.json()["answer"]["content"]
            assert "1040" in fake_at.calls[0][1].content
            assert ("workflow_employment_at",
                    {"employee_id": 1040, "as_of": "2023-06-01"}) in trace_tools(second.json())

            fake_history = install_graph(monkeypatch, [
                tool_call("workflow_history", {"employee_id": 1040}, "c4"),
                final("共 2 次调岗。")])
            third = await post_conversation(client, "几次调岗？", thread_id=thread_id)
            assert "2 次" in third.json()["answer"]["content"]
            assert "1040" in fake_history.calls[0][1].content
            assert ("workflow_history", {"employee_id": 1040}) in trace_tools(third.json())
    run(scenario())


def test_mt04_new_person_does_not_inherit_old_id(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            thread_id, _ = await confirm_1030(client, monkeypatch)
            fake = install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "周晴"}, "d1"),
                tool_call("workflow_employee", {"employee_id": 1040}, "d2"),
                final("周晴当前在产品部。")])
            response = await post_conversation(client, "周晴现在在哪个部门？",
                                               thread_id=thread_id)
            assert "产品部" in response.json()["answer"]["content"]
            assert "1030" not in fake.calls[0][1].content
            tools = trace_tools(response.json())
            assert ("workflow_find_employee", {}) in tools or any(
                tool == "workflow_find_employee" for tool, _ in tools)
            assert ("workflow_employee", {"employee_id": 1040}) in tools
            assert all(args.get("employee_id") != 1030 for tool, args in tools
                       if tool == "workflow_employee")
            assert rtv1_service.store.confirmed_employee_id(
                "rtv1-reviewer", "good", thread_id) == 1040
    run(scenario())


def test_mt05_cross_session_isolation(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            thread_id, _ = await confirm_1030(client, monkeypatch)
            history = await client.get(f"/secure-workflow/conversation/{thread_id}",
                                       headers=headers("good2"),
                                       cookies={"JSESSIONID": "good2"})
            assert history.status_code == 404
            other = await post_conversation(client, "他的门禁部门？", thread_id=thread_id,
                                            session="good2")
            assert other.status_code == 404
            deleted = await client.delete(f"/secure-workflow/conversation/{thread_id}",
                                          headers=headers("good2"),
                                          cookies={"JSESSIONID": "good2"})
            assert deleted.status_code == 404
            own = await client.get(f"/secure-workflow/conversation/{thread_id}",
                                   headers=headers(), cookies={"JSESSIONID": "good"})
            assert own.status_code == 200
            assert own.json()["questions"]
    run(scenario())


def test_mt06_new_question_is_not_merged_with_pending(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "林舟"}, "e1"),
                final("找到两位林舟，请提供出生日期。")])
            first = await post_conversation(client, "查林舟")
            thread_id = first.json()["thread_id"]
            assert first.json()["clarification_pending"] is True

            fake = install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "周晴"}, "e2"),
                tool_call("workflow_employee", {"employee_id": 1040}, "e3"),
                final("周晴当前在产品部。")])
            second = await post_conversation(client, "周晴现在在哪个部门？",
                                             thread_id=thread_id, answering=False)
            assert second.status_code == 200
            assert "产品部" in second.json()["answer"]["content"]
            assert second.json()["clarification_pending"] is False
            assert fake.calls[0][1].content == "周晴现在在哪个部门？"
            assert "林舟" not in fake.calls[0][1].content
            assert ("workflow_employee", {"employee_id": 1040}) in trace_tools(second.json())
    run(scenario())


def test_mt09_missing_new_employee_does_not_fall_back(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            thread_id, _ = await confirm_1030(client, monkeypatch)
            before = rtv1_service.backend.business_calls.count("/api/employees/1030")
            fake = install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "9999"}, "f1"),
                final("未找到员工 9999。")])
            response = await post_conversation(client, "查员工 9999", thread_id=thread_id)
            assert response.status_code == 200
            assert "未找到" in response.json()["answer"]["content"]
            assert rtv1_service.backend.business_calls.count("/api/employees/1030") == before
            tools = trace_tools(response.json())
            assert ("workflow_find_employee", {}) in tools or any(
                tool == "workflow_find_employee" for tool, _ in tools)
            assert all(args.get("employee_id") != 1030 for tool, args in tools
                       if tool == "workflow_employee")
            assert rtv1_service.store.confirmed_employee_id(
                "rtv1-reviewer", "good", thread_id) is None

            fallback = install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "9999"}, "f2"),
                final("无法确认该员工。")])
            third = await post_conversation(client, "他的部门？", thread_id=thread_id)
            assert third.status_code == 200
            assert "1030" not in fallback.calls[0][1].content
            assert all(args.get("employee_id") != 1030 for tool, args in trace_tools(third.json())
                       if tool == "workflow_employee")
            assert rtv1_service.backend.business_calls.count("/api/employees/1030") == before
    run(scenario())


def test_mt09_model_cannot_fall_back_to_old_employee_after_missing_new_id(
        rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            thread_id, _ = await confirm_1030(client, monkeypatch)
            before = rtv1_service.backend.business_calls.count("/api/employees/1030")
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "9999"}, "h1"),
                tool_call("workflow_employee", {"employee_id": 1030}, "h2"),
                final("未找到员工 9999；无法确认该员工。")])
            response = await post_conversation(client, "查员工 9999", thread_id=thread_id)
            assert response.status_code == 200
            assert "未找到" in response.json()["answer"]["content"]
            assert "研发二部" not in response.json()["answer"]["content"]
            assert rtv1_service.backend.business_calls.count("/api/employees/1030") == before
            tools = trace_tools(response.json())
            assert ("workflow_employee", {"employee_id": 1030}) in tools
            assert rtv1_service.store.confirmed_employee_id(
                "rtv1-reviewer", "good", thread_id) is None
    run(scenario())


def test_mt08_summary_trace_service_smoke(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            monkeypatch.setenv("ENTERPRISE_CONTEXT_STRATEGY", "summary_trace")
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee",
                          {"name": "林舟", "birth_date": "1998-04-12"}, "g1"),
                tool_call("workflow_employee", {"employee_id": 1030}, "g2"),
                final("林舟当前在研发二部。")])
            response = await post_query(client, "林舟（1998-04-12）当前在哪个部门？")
            assert response.status_code == 200
            assert "研发二部" in response.json()["answer"]["content"]
            assert ("workflow_employee", {"employee_id": 1030}) in trace_tools(response.json())
    run(scenario())


def test_unique_find_without_employee_read_confirms_and_inherits(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee",
                          {"name": "林舟", "birth_date": "1998-04-12"}, "u1"),
                final("林舟当前在研发二部。")])
            first = await post_conversation(client, "林舟（1998-04-12）在哪个部门？")
            assert first.status_code == 200
            assert "研发二部" in first.json()["answer"]["content"]
            thread_id = first.json()["thread_id"]
            tools = trace_tools(first.json())
            assert any(tool == "workflow_find_employee" for tool, _ in tools)
            assert all(tool != "workflow_employee" for tool, _ in tools)
            assert rtv1_service.store.confirmed_employee_id(
                "rtv1-reviewer", "good", thread_id) == 1030

            fake = install_graph(monkeypatch, [
                tool_call("workflow_employee", {"employee_id": 1030}, "u2"),
                final("他当前在研发二部。")])
            second = await post_conversation(client, "他的部门？", thread_id=thread_id)
            assert second.status_code == 200
            assert "研发二部" in second.json()["answer"]["content"]
            assert "员工编号 1030" in fake.calls[0][1].content
            assert any(item.get("type") == "tool_result"
                       and item.get("tool") == "workflow_employee"
                       and item.get("status") == "ok"
                       for item in second.json()["trace"])
    run(scenario())


def test_explicit_id_is_not_replaced_by_a_different_unique_find(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "周晴"}, "v1"),
                tool_call("workflow_employee", {"employee_id": 1040}, "v2"),
                final("周晴当前在产品部。")])
            response = await post_conversation(client, "查员工 1030")
            assert response.status_code == 200
            assert "产品部" in response.json()["answer"]["content"]
            assert rtv1_service.store.confirmed_employee_id(
                "rtv1-reviewer", "good", response.json()["thread_id"]) is None
    run(scenario())


def test_material_followup_inherits_confirmed_employee(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "陈默"}, "w1"),
                tool_call("workflow_change_reports", {"employee_id": 1050}, "w2"),
                tool_call("workflow_employment_evidence",
                          {"employee_id": 1050, "evidence_ids": [7001, 7002]}, "w3"),
                tool_call("workflow_employee", {"employee_id": 1050}, "w4"),
                final("已补录，依据材料 7001、7002。")])
            first = await post_conversation(client, "陈默的初始任职材料补录了吗？依据是什么？")
            assert first.status_code == 200
            assert "7001" in first.json()["answer"]["content"]
            thread_id = first.json()["thread_id"]
            assert rtv1_service.store.confirmed_employee_id(
                "rtv1-reviewer", "good", thread_id) == 1050

            fake = install_graph(monkeypatch, [
                tool_call("workflow_employment_evidence",
                          {"employee_id": 1050, "evidence_ids": [7001, 7002]}, "w5"),
                final("补录依据的材料编号是 7001、7002。")])
            second = await post_conversation(client, "补录依据的材料编号是哪几个？",
                                             thread_id=thread_id)
            assert second.status_code == 200
            assert "7001" in second.json()["answer"]["content"]
            assert "员工编号 1050" in fake.calls[0][1].content
            assert rtv1_service.store.confirmed_employee_id(
                "rtv1-reviewer", "good", thread_id) == 1050
            assert any(item.get("type") == "tool_result"
                       and item.get("tool") == "workflow_employment_evidence"
                       and item.get("status") == "ok"
                       for item in second.json()["trace"])
    run(scenario())
