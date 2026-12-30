"""身份证认只接受写下来的编号：「员工 9120」算，「员工 3 名」「员工」不算。

正式题集 79 道里有 78 道把员工写成「员工 N」，而旧规则只认
「员工编号 / 人员编号 / 员工ID / 人员ID / employee_id」这类标注式写法，
导致这些题在工具层全部被 identity_unverified 拦截。

放开的只是这一种写法，不是「从模糊表述推编号」：没有数字、数字带量词、
编号为 0、以及只有姓名时，仍然要求本轮 workflow_find_employee 唯一匹配。
"""
import json

import pytest

from agents.archive_assistant import _explicit_workflow_ids, _unverified_workflow_calls
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage


def call(employee_id, name='workflow_employee'):
    return AIMessage(content='', tool_calls=[{'name': name, 'args': {'employee_id': employee_id}, 'id': 'c1'}])


def blocked(question, employee_id):
    return _unverified_workflow_calls({'messages': [HumanMessage(content=question), call(employee_id)]})


@pytest.mark.parametrize('question, expected', [
    ('员工 9120 在 2021-06-30 属于哪个部门？', {9120}),
    ('员工9120的申报', {9120}),
    ('员工：9120 的申报', {9120}),
    ('员工#9120', {9120}),
    ('员工编号 9210 的纠错申请', {9210}),
    ('人员编号9210', {9210}),
    ('employee_id=9210', {9210}),
    ('员工 9120 和员工 9301 两条申报', {9120, 9301}),
    ('员工 9120 和 9301 两条申报', {9120}),  # 第二个数字没跟「员工」，不认
])
def test_explicit_ids_are_read(question, expected):
    assert _explicit_workflow_ids(question) == expected


@pytest.mark.parametrize('question', [
    '员工 3 名',            # 人数，不是编号
    '员工 4 人',            # 人数
    '员工 0',               # 0 不是合法编号
    '员工编号 0',
    '查一下员工的申报',      # 没有数字
    '员工本人的材料',
    '员工编号缺失的申报',
    '其中有 5 名员工',
    '员工 9120 名下的材料',  # 数字后紧跟量词，宁可要求澄清
])
def test_counts_and_ambiguous_text_are_not_ids(question):
    assert _explicit_workflow_ids(question) == set()


def test_bare_employee_id_unblocks_the_tool_call():
    assert not blocked('员工 9120 属于哪个部门？', 9120)


def test_bare_employee_id_does_not_authorise_a_guessed_id():
    assert blocked('员工 9120 属于哪个部门？', 9121)
    assert blocked('员工 3 名，查一下档案', 3)
    assert blocked('员工 0 的档案', 0)


def test_name_only_still_needs_a_unique_lookup():
    question = '查一下林舟的任职'
    assert blocked(question, 42)
    unique = {'status': 'ok', 'data': {'status': 'ok', 'data': [{'id': 42, 'name': '林舟'}]}}
    resolved = ToolMessage(content=json.dumps(unique, ensure_ascii=False),
                           name='workflow_find_employee', tool_call_id='find')
    assert not _unverified_workflow_calls(
        {'messages': [HumanMessage(content=question), resolved, call(42)]})
    ambiguous = {'status': 'ok', 'data': {'status': 'ok', 'data': [{'id': 42}, {'id': 43}]}}
    two = ToolMessage(content=json.dumps(ambiguous, ensure_ascii=False),
                      name='workflow_find_employee', tool_call_id='find')
    assert _unverified_workflow_calls(
        {'messages': [HumanMessage(content=question), two, call(42)]})
