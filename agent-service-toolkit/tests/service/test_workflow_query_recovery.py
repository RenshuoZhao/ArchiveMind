"""Secure query deadlines and clarification recovery, without model/API calls."""
import asyncio
import importlib
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import anyio
import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage, ToolMessage

import service.service as service
from service.workflow_conversations import ConversationStore


@pytest.mark.asyncio
async def test_real_mcp_startup_deadline_reaps_child_process(monkeypatch):
    stdio = importlib.import_module('mcp.client.stdio')
    original = stdio._create_platform_compatible_process
    children = []

    async def capture_child(*args, **kwargs):
        child = await original(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(stdio, '_create_platform_compatible_process', capture_child)
    monkeypatch.setattr(service.settings, 'WORKFLOW_QUERY_TIMEOUT_SECONDS', 1)
    monkeypatch.setenv('ARCHIVE_WORKFLOW_TRANSPORT', 'mcp')
    monkeypatch.setenv('PERSONNEL_WORKFLOW_URL', 'http://127.0.0.1:1')
    # The real server imports the agent runtime on cold startup. No model or
    # backend tool is called before cancellation; the SDK owns child cleanup.
    previous = service.workflow_session.get()
    with pytest.raises(HTTPException) as caught:
        await service._execute_workflow('startup deadline check', 'test-session')
    assert caught.value.status_code == 504
    assert len(children) == 1 and children[0].returncode is not None
    assert service.workflow_session.get() == previous


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['direct', 'mcp_startup', 'mcp_query'])
async def test_deadline_cancels_work_and_unwinds_scope(monkeypatch, phase):
    monkeypatch.setattr(service.settings, 'WORKFLOW_QUERY_TIMEOUT_SECONDS', .03)
    monkeypatch.setenv('ARCHIVE_WORKFLOW_TRANSPORT', 'direct' if phase == 'direct' else 'mcp')
    cleaned = []

    async def hanging_query(*args, **kwargs):
        assert service.workflow_session.get() == 'request-session'
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append('query')

    graph = AsyncMock()
    graph.ainvoke.side_effect = hanging_query
    monkeypatch.setattr(service, 'secure_workflow_graph', graph)
    monkeypatch.setattr(service, 'build_workflow_graph', lambda tools: graph)

    @asynccontextmanager
    async def scope(session):
        # Like the real MCP client, use a task group in the calling task.
        try:
            async with anyio.create_task_group():
                if phase == 'mcp_startup':
                    await asyncio.Event().wait()
                yield []
        finally:
            cleaned.append('scope')

    monkeypatch.setattr('agents.archive_mcp_client.request_mcp_tools', scope)
    previous = service.workflow_session.get()
    with pytest.raises(HTTPException) as caught:
        await service._execute_workflow('private question', 'request-session')
    assert caught.value.status_code == 504
    assert 'private' not in caught.value.detail
    assert service.workflow_session.get() == previous
    assert cleaned == (['query'] if phase == 'direct' else
                       ['scope'] if phase == 'mcp_startup' else ['query', 'scope'])
    # A fresh query recovers, rather than inheriting a cancelled task/context.
    graph.ainvoke.side_effect = None
    graph.ainvoke.return_value = {'messages': [AIMessage(content='recovered')]}
    monkeypatch.setenv('ARCHIVE_WORKFLOW_TRANSPORT', 'direct')
    assert (await service._execute_workflow('retry', 'new-session'))['messages'][-1].content == 'recovered'
    assert service.workflow_session.get() == previous


@pytest.mark.asyncio
@pytest.mark.parametrize('error,status', [(RuntimeError('secret error'), 500), (TimeoutError('provider'), 500)])
async def test_provider_failure_is_not_misreported_as_overall_deadline(monkeypatch, error, status):
    graph = AsyncMock()
    graph.ainvoke.side_effect = error
    monkeypatch.setattr(service, 'secure_workflow_graph', graph)
    monkeypatch.setenv('ARCHIVE_WORKFLOW_TRANSPORT', 'direct')
    previous = service.workflow_session.get()
    with pytest.raises(HTTPException) as caught:
        await service._execute_workflow('question', 'session')
    assert caught.value.status_code == status
    assert str(error) not in caught.value.detail
    assert service.workflow_session.get() == previous


@pytest.mark.asyncio
async def test_caller_cancellation_propagates_and_restores_context(monkeypatch):
    graph = AsyncMock()
    graph.ainvoke.side_effect = asyncio.CancelledError()
    monkeypatch.setattr(service, 'secure_workflow_graph', graph)
    monkeypatch.setenv('ARCHIVE_WORKFLOW_TRANSPORT', 'direct')
    previous = service.workflow_session.get()
    with pytest.raises(asyncio.CancelledError):
        await service._execute_workflow('question', 'session')
    assert service.workflow_session.get() == previous


@pytest.fixture
def pending_conversation(monkeypatch):
    store = ConversationStore()
    monkeypatch.setattr(service, 'workflow_conversations', store)
    monkeypatch.setattr(service, '_verify_workflow_session', AsyncMock(return_value=('session', 'hr', 'HR', None)))
    thread_id, _ = store.begin('hr', 'session', None)
    store.finish(thread_id, 'hr', 'session', '查询员工编号：123的任职', '查询员工编号：123的任职', success=True)
    return store, thread_id


def result_for(employee_id):
    return {'messages': [
        AIMessage(content='', tool_calls=[{'name': 'workflow_employee', 'args': {'employee_id': employee_id}, 'id': 'read'}]),
        ToolMessage(content='{"status":"ok"}', tool_call_id='read'),
        AIMessage(content='已根据本轮查询结果回答'),
    ]}


@pytest.mark.asyncio
@pytest.mark.parametrize('message,queried_id,pending', [
    ('确认', 123, False),
    ('确认', 999, True),
    ('改为员工编号：456', 456, False),
    ('改为员工编号：456', 123, True),
])
async def test_pending_user_identifier_and_explicit_correction(monkeypatch, pending_conversation, message, queried_id, pending):
    store, thread_id = pending_conversation
    run = AsyncMock(return_value=result_for(queried_id))
    monkeypatch.setattr(service, '_execute_workflow', run)
    output = await service.workflow_conversation(service.WorkflowConversationInput(message=message, thread_id=thread_id), None)
    assert output.clarification_pending is pending
    assert store.history('hr', 'session', thread_id)[1] is pending
    assert '员工编号：123' in run.call_args.args[0]
    assert message in run.call_args.args[0]
    if not pending:
        assert output.answer.content == '已根据本轮查询结果回答'


@pytest.mark.asyncio
async def test_model_text_does_not_supply_identity(monkeypatch, pending_conversation):
    _, thread_id = pending_conversation
    monkeypatch.setattr(service, '_execute_workflow', AsyncMock(return_value={
        'messages': [AIMessage(content='员工编号：123，已确认身份')]}))
    output = await service.workflow_conversation(service.WorkflowConversationInput(message='确认', thread_id=thread_id), None)
    assert output.clarification_pending
    assert '尚未核对' in output.answer.content


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [HTTPException(504, 'timeout'), asyncio.CancelledError()])
async def test_failed_followup_preserves_pending_and_releases_busy_lock(monkeypatch, pending_conversation, failure):
    store, thread_id = pending_conversation
    monkeypatch.setattr(service, '_execute_workflow', AsyncMock(side_effect=failure))
    with pytest.raises(type(failure)):
        await service.workflow_conversation(service.WorkflowConversationInput(message='确认', thread_id=thread_id), None)
    questions, pending = store.history('hr', 'session', thread_id)
    assert questions == ['查询员工编号：123的任职'] and pending
    monkeypatch.setattr(service, '_execute_workflow', AsyncMock(return_value=result_for(123)))
    output = await service.workflow_conversation(service.WorkflowConversationInput(message='确认', thread_id=thread_id), None)
    assert not output.clarification_pending


@pytest.mark.asyncio
async def test_new_topic_is_not_merged_into_an_old_clarification(monkeypatch, pending_conversation):
    """同一会话里换问另一个人时，不能把旧问题拼进新问题。

    2026-11-25 排查：工作台在待澄清状态下直接提问，服务端会把上一轮问题
    拼成「用户原始问题：林舟 / 用户补充：纪川」，答案于是答的是上一个人。
    客户端改成新问题时会显式传 answering_clarification=False。
    """
    store, thread_id = pending_conversation
    run = AsyncMock(return_value=result_for(888))
    monkeypatch.setattr(service, '_execute_workflow', run)
    output = await service.workflow_conversation(
        service.WorkflowConversationInput(message='纪川的任职历史', thread_id=thread_id,
                                          answering_clarification=False), None)
    assert run.call_args.args[0] == '纪川的任职历史'
    assert '员工编号：123' not in run.call_args.args[0]
    assert output.clarification_pending is False
    assert store.history('hr', 'session', thread_id)[1] is False
