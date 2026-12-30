from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from agents.correction_answer import render, answer_for_batch
from agents.correction_answer import status_only_question
from agents.correction_answer import correction_task_tools
from agents.correction_answer import needs_other_information
import pytest
import json


def data():
    return {'status':'ok','data':[{'parentReportId':1,'correctiveReportId':2}],
            'execution_assessments':[{'report_id':2,'state':'base_changed'}],
            'read_context':{'backend_reads':3}, 'scope':{'complete_lineage':False}}


def test_known_state_stays_known_with_incomplete_history():
    text=render(data())
    assert '本轮确认未执行且基准已关闭' in text
    assert '3次后端读取' in text
    assert '是否执行' not in text and '单次读取' not in text


def test_successor_is_confirmed_not_possible():
    value=data();value['execution_assessments'][0]['state']='has_successor'
    text=render(value)
    assert '已确认存在后续申请' in text and '可能存在后续' not in text


def test_uses_only_matching_current_tool_batch():
    call=AIMessage(content='',tool_calls=[{'name':'workflow_applied_corrections','args':{'employee_id':1},'id':'c'}])
    reply=ToolMessage(content=json.dumps(data()),name='workflow_applied_corrections',tool_call_id='c')
    messages=[HumanMessage(content='员工编号1的申报2能否执行'),call,reply]
    assert answer_for_batch(messages) is not None
    assert answer_for_batch(messages+[HumanMessage(content='材料内容是什么')]) is None
    reply.tool_call_id='other'
    assert answer_for_batch(messages) is None


def test_revocation_or_change_never_replays_prior_data():
    assert '已失效' in render({'status':'unauthenticated','data':data()['data']})
    assert '本次未确认' in render({'status':'state_changed','data':data()['data']})
    value=data();value['execution_assessments'][0]['report_id']=999
    assert '响应不完整' in render(value)


def test_status_scope_excludes_mixed_requests():
    assert status_only_question('员工编号1的申报18现在能否直接执行？')
    assert not status_only_question('员工编号1的申报18状态和材料是什么')
    assert not status_only_question('姓名张某的申报18状态是什么')
    assert correction_task_tools('员工编号1的申报2状态和任职历史是什么')=={'workflow_applied_corrections','workflow_history'}
    assert correction_task_tools('员工编号1的申报2状态和适用制度是什么') is None
    assert status_only_question('员工编号1的纠错和重新办理状态是什么？')
    assert correction_task_tools('员工编号1的纠错和重新办理状态是什么？')=={'workflow_applied_corrections'}


@pytest.mark.parametrize('extra',['材料依据','申报正文','核查结论','任职历史','记录日期','当前部门','适用制度'])
def test_mixed_request_neither_restricts_tools_nor_finishes_early(extra):
    question='员工编号1的申报2状态和'+extra+'是什么？'
    assert not status_only_question(question)
    call=AIMessage(content='',tool_calls=[{'name':'workflow_applied_corrections','args':{'employee_id':1},'id':'c'}])
    reply=ToolMessage(content=json.dumps(data()),name='workflow_applied_corrections',tool_call_id='c')
    assert answer_for_batch([HumanMessage(content=question),call,reply]) is None


@pytest.mark.asyncio
async def test_mixed_request_can_continue_to_history_after_status(monkeypatch):
    from agents import archive_assistant as agent
    from langchain_core.tools import tool
    executions=[]
    @tool
    def workflow_applied_corrections(employee_id: int):
        """Test-only correction tool."""
        executions.append('status')
        return json.dumps(data())
    @tool
    def workflow_history(employee_id: int):
        """Test-only history tool."""
        executions.append('history')
        return json.dumps({'status':'ok','data':[]})
    class Model:
        def __init__(self): self.turn=0
        def bind_tools(self,tools):
            assert {t.name for t in tools}=={'workflow_applied_corrections','workflow_history'}
            return self
        def bind(self,**kwargs): return self
        async def ainvoke(self,messages,config=None):
            self.turn+=1
            if self.turn==3:
                return AIMessage(content='状态与历史已分别读取，历史无返回记录。')
            return AIMessage(content='',tool_calls=[{'name':'workflow_applied_corrections' if self.turn==1 else 'workflow_history',
                'args':{'employee_id':1},'id':f'c{self.turn}'}])
    model=Model()
    monkeypatch.setattr(agent,'get_model',lambda _:model)
    graph=agent.build_archive_graph('测试提示',tools=[workflow_applied_corrections,workflow_history],verify_workflow=True)
    result=await graph.ainvoke({'messages':[HumanMessage(content='员工编号1的申报2状态和任职历史是什么？')]})
    assert executions==['status','history'] and model.turn==2
    assert '任职历史' in result['messages'][-1].content
    assert result['context_report']['answer_mode']=='deterministic_mixed_evidence'


@pytest.mark.asyncio
async def test_guard_reports_code_and_size_without_echoing_input(monkeypatch):
    from agents import archive_assistant as agent
    monkeypatch.setattr(agent,'get_model',lambda _:object())
    graph=agent.build_archive_graph('test',tools=[],verify_workflow=True)
    private_text='仅用于验证不回显的内容' * 4000
    result=await graph.ainvoke({'messages':[HumanMessage(content=private_text)]})
    report=result['context_report']
    assert report['guard_code']=='CONTEXT_BUDGET_EXCEEDED'
    assert report['estimated_units'] > report['input_limit']
    assert private_text not in json.dumps(report,ensure_ascii=False)


@pytest.mark.asyncio
async def test_duplicate_batch_is_rejected_before_tools_execute(monkeypatch):
    from agents import archive_assistant as agent
    from langchain_core.tools import tool
    executions=[]
    @tool
    def workflow_applied_corrections(employee_id: int, report_id: int):
        """Test-only correction tool."""
        executions.append((employee_id,report_id))
        return json.dumps(data())
    class Model:
        def __init__(self): self.turn=0
        def bind_tools(self, tools):
            assert [t.name for t in tools]==['workflow_applied_corrections']
            return self
        def bind(self, **kwargs): return self
        async def ainvoke(self, messages, config=None):
            self.turn+=1
            if self.turn==2:
                assert not executions
                assert json.loads(messages[-1].content)['status']=='tool_batch_rejected'
            return AIMessage(content='',tool_calls=[{'name':'workflow_applied_corrections',
                'args':{'employee_id':1,'report_id':2},'id':f'c{self.turn}-{i}'}
                for i in range(2 if self.turn==1 else 1)])
    model=Model()
    monkeypatch.setattr(agent,'get_model',lambda _:model)
    graph=agent.build_archive_graph('测试提示',tools=[workflow_applied_corrections],verify_workflow=True)
    result=await graph.ainvoke({'messages':[HumanMessage(content='员工编号1的申报2能否执行')]})
    assert executions==[(1,2)] and model.turn==2
    assert '本轮确认未执行且基准已关闭' in result['messages'][-1].content


def test_base_changed_followup_does_not_advise_creating_another():
    # BC-COR-004：回答已经列出「申报1 → 申报2」，再说「创建新的待核查申报」自相矛盾。
    text = render(data())
    assert '本申报本身即为原申报1的后续申报' in text
    assert '创建新的待核查申报' not in text
    assert '不必再新建一条待核查申报' in text


def test_base_changed_with_successor_names_the_successor_not_a_new_report():
    value = data()
    value['data'] = [{'parentReportId': 1, 'correctiveReportId': 2},
                     {'parentReportId': 2, 'correctiveReportId': 3}]
    value['execution_assessments'] = [{'report_id': 2, 'state': 'base_changed'},
                                      {'report_id': 3, 'state': 'not_confirmed_executable'}]
    text = render(value, 2)
    assert '已存在的后续申报3' in text
    assert '创建新的待核查申报' not in text


def test_relation_lines_carry_base_version_and_current():
    """BC-COR-005/006/007 问 baseVersionId 与 baseCurrent，模板此前只写状态。

    两个字段本来就在被调用的响应里，答案却没写出来，于是「baseCurrent 是否
    都一样」「哪条仍基于当前有效版本」只能答成「未提供」（docs/156 G 类）。
    """
    value = data()
    value['data'] = [
        {'parentReportId': 1, 'correctiveReportId': 2, 'baseVersionId': 7416, 'baseCurrent': False},
        {'parentReportId': 2, 'correctiveReportId': 3, 'baseVersionId': 7417, 'baseCurrent': True}]
    value['execution_assessments'] = [{'report_id': 2, 'state': 'already_applied'},
                                      {'report_id': 3, 'state': 'not_confirmed_executable'}]
    text = render(value)
    assert '基准版本 7416' in text and 'baseCurrent=false' in text
    assert '基准版本 7417' in text and 'baseCurrent=true' in text
    # 聚合行：题目问「哪条仍有效」，答案要能直接指出来，而不是让读者自己比。
    assert 'baseCurrent=true 的基准版本：7417' in text
    assert 'baseCurrent=false 的基准版本：7416' in text


def test_field_inventory_points_to_change_reports():
    """BC-COR-012 问「一共返回几个字段」「该读哪个端点」，这两句要能答。"""
    text = render(data())
    assert 'parentReportId、correctiveReportId、baseVersionId、baseCurrent' in text
    assert 'workflow_change_reports' in text


def test_parent_type_question_is_not_answered_by_the_status_template():
    """BC-COR-011 问父申报是不是补录，状态模板答不了，就不能由它收尾。"""
    question = '员工 9719 的纠错关系挂在一补录申报上，这算合法纠错关系吗'
    assert needs_other_information(question) is True
    call = AIMessage(content='', tool_calls=[
        {'name': 'workflow_applied_corrections', 'args': {'employee_id': 9719}, 'id': 'c'}])
    reply = ToolMessage(content=json.dumps(data()), name='workflow_applied_corrections',
                        tool_call_id='c')
    messages = [HumanMessage(content=question), call, reply]
    assert answer_for_batch(messages) is None
