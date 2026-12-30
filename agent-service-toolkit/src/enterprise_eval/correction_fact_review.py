"""Evaluate tool observations against independent, frozen business snapshots.

This checks tool-level facts for one run. It does not grade generated prose.
"""
import hashlib
import json
from pathlib import Path


def _unique(values, label):
    if len(values) != 1:
        raise ValueError(f'{label} must be unique')
    return values[0]


def evaluate(spec, record):
    before = record['fixture_before']
    reports = before['change-reports']
    links = before['applied-corrections']
    versions = before['fact-versions']
    observations = [x['content'] for x in record['tool_observations']
                    if x.get('name') == 'workflow_applied_corrections']
    rows = []
    for case in spec['checks']:
        root = _unique([x for x in reports if x.get('reason') == case['root_reason']], 'root')
        target = root['id']
        relation = None
        for _ in range(case['follow_links']):
            relation = _unique([x for x in links if x['parentReportId'] == target], 'lineage')
            target = relation['correctiveReportId']
        executed = any(x.get('sourceReportId') == target for x in versions)
        successor = any(x['parentReportId'] == target for x in links)
        base_current = relation.get('baseCurrent')
        actual = ('already_applied' if executed else 'has_successor' if successor else
                  'base_changed' if base_current is False else
                  'not_confirmed_executable' if base_current is True else 'unknown')
        if actual != case['expected']:
            raise ValueError(f"{case['id']}: frozen snapshot does not match annotated truth")
        found = [a.get('state') for obs in observations if obs.get('status') == 'ok'
                 for a in obs.get('execution_assessments', []) if a.get('report_id') == target]
        status = 'missing_observation' if not found else 'pass' if found == [actual] else 'fail'
        rows.append({'id': case['id'], 'report_id': target, 'independent_expected': actual,
                     'observed_states': found, 'status': status,
                     'truth_evidence': {'relation': relation, 'executed': executed,
                                        'successor': successor, 'base_current': base_current}})
    return {'kind': 'tool_fact_checks_v1', 'rows': rows, 'semantic_review': 'pending',
            'notice': 'One model run; facts are not independent cases or semantic accuracy.'}


def evaluate_files(spec_path, record_path):
    spec_bytes, record_bytes = Path(spec_path).read_bytes(), Path(record_path).read_bytes()
    result = evaluate(json.loads(spec_bytes), json.loads(record_bytes))
    result.update(spec_sha256=hashlib.sha256(spec_bytes).hexdigest(),
                  run_sha256=hashlib.sha256(record_bytes).hexdigest())
    return result
