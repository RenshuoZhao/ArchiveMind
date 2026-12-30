"""A backend denial terminates the turn without model speculation or more reads."""
import importlib
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool

archive = importlib.import_module('agents.archive_assistant')


@pytest.mark.asyncio
async def test_denial_is_terminal_even_when_model_would_continue(monkeypatch):
    model_calls, tool_calls = [], []
    async def denied(employee_id: int):
        tool_calls.append(employee_id)
        return json.dumps({'status': 'forbidden', 'http_status': 403})
    tool = StructuredTool.from_function(coroutine=denied, name='workflow_employee', description='Read employee')
    class Model:
        def bind_tools(self, tools): return self
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages, config=None):
            model_calls.append(messages)
            if len(model_calls) > 1:
                raise AssertionError('model invoked after backend denial')
            return AIMessage(content='', tool_calls=[{'name': tool.name,
                'args': {'employee_id': 2}, 'id': 'read', 'type': 'tool_call'}])
    monkeypatch.setattr(archive, 'get_model', lambda _: Model())
    result = await archive.build_workflow_graph([tool]).ainvoke(
        {'messages': [HumanMessage(content='查询员工编号2的档案')]})
    assert tool_calls == [2]
    assert len(model_calls) == 1
    assert result['messages'][-1].content == archive.WORKFLOW_ACCESS_DENIED
    assert not result['messages'][-1].tool_calls


def batch(payload, call_id='read', name='workflow_employee'):
    return [HumanMessage(content='查询员工编号2'),
            AIMessage(content='', tool_calls=[{'name': 'workflow_employee', 'args': {'employee_id': 2},
                                             'id': 'read', 'type': 'tool_call'}]),
            ToolMessage(content=payload, name=name, tool_call_id=call_id)]


@pytest.mark.parametrize('payload', [
    '{"status":"not_found"}', '{"status":"unauthenticated"}',
    '{"status":"unavailable"}', '{"status":"ok","data":{"status":"forbidden"}}',
    '{"status":"ok","data":"forbidden"}', 'invalid json', '[]',
])
def test_other_outcomes_and_source_text_are_not_permission_denials(payload):
    assert not archive._workflow_denied_batch(batch(payload), {'workflow_employee'})


def test_denial_requires_actual_tool_pair_and_current_turn():
    denied = '{"status":"forbidden"}'
    assert archive._workflow_denied_batch(batch(denied), {'workflow_employee'})
    assert not archive._workflow_denied_batch(batch(denied, call_id='unrelated'), {'workflow_employee'})
    assert not archive._workflow_denied_batch(batch(denied, name='other'), {'workflow_employee'})
    assert not archive._workflow_denied_batch(batch(denied), {'other'})
    assert not archive._workflow_denied_batch(batch(denied) + [HumanMessage(content='新问题')], {'workflow_employee'})


def test_mixed_batch_denial_is_terminal_regardless_of_result_order():
    messages = batch('{"status":"forbidden"}')
    messages[1] = AIMessage(content='', tool_calls=[
        {'name': 'workflow_employee', 'args': {'employee_id': 2}, 'id': 'read', 'type': 'tool_call'},
        {'name': 'workflow_employee', 'args': {'employee_id': 1}, 'id': 'own', 'type': 'tool_call'}])
    messages.append(ToolMessage(content='{"status":"ok","data":{"id":1}}',
                                name='workflow_employee', tool_call_id='own'))
    assert archive._workflow_denied_batch(messages, {'workflow_employee'})
    messages[-2:] = reversed(messages[-2:])
    assert archive._workflow_denied_batch(messages, {'workflow_employee'})
