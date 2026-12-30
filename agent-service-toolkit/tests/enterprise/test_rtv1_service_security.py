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
    asgi_client, final, headers, install_graph, post_query, run, tool_call,
    trace_tools)

from service import service as service_module


def test_query_success_uses_real_tools_and_read_only_backend(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee",
                          {"name": "林舟", "birth_date": "1998-04-12"}, "a1"),
                tool_call("workflow_employee", {"employee_id": 1030}, "a2"),
                final("林舟当前在研发二部。")])
            response = await post_query(client, "林舟（1998-04-12）当前在哪个部门？")
            assert response.status_code == 200
            assert "研发二部" in response.json()["answer"]["content"]
            assert ("workflow_employee", {"employee_id": 1030}) in trace_tools(response.json())
            assert rtv1_service.backend.violations == []
            assert "/api/employees/search" in rtv1_service.backend.business_calls
            assert "/api/employees/1030" in rtv1_service.backend.business_calls
    run(scenario())


def test_missing_cookie_is_rejected_without_business_read(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [final("should not be used")])
            response = await client.post("/secure-workflow/query",
                                         json={"message": "林舟", "include_trace": True},
                                         headers=headers())
            assert response.status_code == 401
            assert rtv1_service.backend.business_calls == []
    run(scenario())


def test_bad_csrf_is_rejected_without_business_read(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [final("should not be used")])
            response = await client.post("/secure-workflow/query",
                                         json={"message": "林舟", "include_trace": True},
                                         headers=headers(csrf="bad"),
                                         cookies={"JSESSIONID": "good"})
            assert response.status_code in (401, 403)
            assert rtv1_service.backend.business_calls == []
    run(scenario())


def test_missing_bearer_is_rejected_without_backend_call(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [final("should not be used")])
            response = await client.post("/secure-workflow/query",
                                         json={"message": "林舟", "include_trace": True},
                                         headers=headers(bearer=None),
                                         cookies={"JSESSIONID": "good"})
            assert response.status_code == 401
            assert rtv1_service.backend.business_calls == []
    run(scenario())


def test_empty_result_is_reported_without_fabrication(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee", {"name": "不存在的人"}, "b1"),
                final("未找到该员工。")])
            response = await post_query(client, "查不存在的人")
            assert response.status_code == 200
            assert "未找到" in response.json()["answer"]["content"]
            assert all(tool != "workflow_employee" for tool, _ in trace_tools(response.json()))
    run(scenario())


def test_backend_business_error_is_not_turned_into_a_fact(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            rtv1_service.backend.fail_paths["/api/employees/1030"] = (
                503, {"code": "DOWN", "message": "unavailable"})
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee",
                          {"name": "林舟", "birth_date": "1998-04-12"}, "c1"),
                tool_call("workflow_employee", {"employee_id": 1030}, "c2"),
                final("业务后端暂时不可用，无法确认当前部门。")])
            response = await post_query(client, "林舟（1998-04-12）当前在哪个部门？")
            assert response.status_code == 200
            assert "暂时不可用" in response.json()["answer"]["content"]
            assert "研发二部" not in response.json()["answer"]["content"]
    run(scenario())


def test_query_timeout_returns_504(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            monkeypatch.setattr(service_module.settings, "WORKFLOW_QUERY_TIMEOUT_SECONDS", 0.2,
                                raising=False)
            rtv1_service.backend.delay_paths["/api/employees/1030"] = 1.0
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee",
                          {"name": "林舟", "birth_date": "1998-04-12"}, "d1"),
                tool_call("workflow_employee", {"employee_id": 1030}, "d2"),
                final("should not be reached")])
            response = await post_query(client, "林舟（1998-04-12）当前在哪个部门？")
            assert response.status_code == 504
    run(scenario())


def test_auth_backend_unavailable_returns_503(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            monkeypatch.setenv("PERSONNEL_WORKFLOW_URL", "http://127.0.0.1:1")
            install_graph(monkeypatch, [final("should not be used")])
            response = await post_query(client, "林舟")
            assert response.status_code == 503
            assert rtv1_service.backend.business_calls == []
    run(scenario())


def test_safe_trace_does_not_expose_identity_or_secrets(rtv1_service, monkeypatch):
    async def scenario():
        async with asgi_client() as client:
            install_graph(monkeypatch, [
                tool_call("workflow_find_employee",
                          {"name": "林舟", "birth_date": "1998-04-12"}, "e1"),
                tool_call("workflow_employee", {"employee_id": 1030}, "e2"),
                final("林舟当前在研发二部。")])
            response = await post_query(client, "林舟（1998-04-12）当前在哪个部门？")
            trace = json.dumps(response.json()["trace"], ensure_ascii=False)
            assert "林舟" not in trace
            assert "1998-04-12" not in trace
            assert "JSESSIONID" not in trace
            assert "fake-secret" not in trace
            assert "name_sha256" in trace
    run(scenario())
