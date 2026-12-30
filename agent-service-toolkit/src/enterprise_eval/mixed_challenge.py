"""Versioned expectations and scoped synthetic tools for mixed challenges."""
import hashlib
import json
import re

from langchain_core.tools import StructuredTool
from agents.archive_assistant import WORKFLOW_TOOLS


def load_challenge_cases(dataset: bytes, expectations: bytes):
    policy = json.loads(expectations)
    if policy['dataset_sha256'] != hashlib.sha256(dataset).hexdigest():
        raise ValueError('Challenge expectations do not match the dataset')
    cases = json.loads(dataset)['cases']
    overrides = policy['overrides']
    if overrides.keys() - {case['id'] for case in cases}:
        raise ValueError('Challenge expectations refer to an unknown case')
    return [{**case, **overrides.get(case['id'], {})} for case in cases]


def fixture_tools(case, executions):
    question = case['question']
    employee_id = int(re.search(r'员工编号(\d+)', question)[1])
    report_id = int(re.search(r'申报(\d+)', question)[1])
    originals = {tool.name: tool for tool in WORKFLOW_TOOLS}

    def wrap(name):
        original = originals[name]

        async def invoke(**arguments):
            matches = arguments.get('employee_id') == employee_id
            if name in ('workflow_applied_corrections', 'workflow_change_reports', 'workflow_change_reviews'):
                matches = matches and arguments.get('report_id') == report_id
            executions.append({'name': name, 'scope_matches': matches,
                               'args': {k: v for k, v in arguments.items()}})
            payload = case['results'][name] if matches else {
                'status': 'invalid_argument', 'message': '请使用本轮问题中的员工和申报编号。'}
            return json.dumps(payload, ensure_ascii=False)

        return StructuredTool.from_function(coroutine=invoke, name=name,
            description=original.description, args_schema=original.args_schema)

    return [wrap(name) for name in case['results']]
