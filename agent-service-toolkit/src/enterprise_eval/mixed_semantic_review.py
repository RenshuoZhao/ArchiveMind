"""Build evidence packets, never infer human labels from tool gates."""
import hashlib
import json
from pathlib import Path


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def prepare(run_bytes, rubric_bytes):
    run, rubric = json.loads(run_bytes), json.loads(rubric_bytes)
    case = run['scenario_id']
    read_count=run.get('backend_read_count')
    read_events=run.get('backend_read_events')
    if read_count is not None and (type(read_count) is not int or not isinstance(read_events,list)
                                   or read_count != len(read_events)):
        raise ValueError('Backend read count does not match measured events')
    if case not in rubric['cases']:
        raise ValueError('Unknown mixed case')
    before = run['fixture_before']
    target_id = run['independent_truth']['correction_id']
    reports = [x for x in before['change-reports'] if x['id'] == target_id]
    if len(reports) != 1:
        raise ValueError('Independent target report must be unique')
    target = reports[0]
    ids = set(target.get('evidenceIds', []))
    evidence = [x for x in before['employment-evidence'] if x['id'] in ids]
    if {x['id'] for x in evidence} != ids:
        raise ValueError('Independent evidence snapshot is incomplete')
    if any(x['employmentId'] != target['employmentId'] for x in evidence):
        raise ValueError('Evidence does not belong to target employment')
    links = before['applied-corrections']
    truth = {'target_report': target,
             'applied_versions': [v for v in before['fact-versions'] if v.get('sourceReportId') == target_id],
             'successor_links': [r for r in links if r['parentReportId'] == target_id],
             'incoming_links': [r for r in links if r['correctiveReportId'] == target_id],
             'employment_history': before['employment-history'],
             'target_reviews': [r for r in before['change-reviews'] if r['reportId'] == target_id],
             'target_evidence': evidence}
    gaps = [k for k in ('change-review-reopens', 'change-evidence-withdrawals') if k not in before]
    for k in ('change-review-reopens', 'change-evidence-withdrawals'):
        if k in before:
            truth[k] = [r for r in before[k] if r['reportId'] == target_id]
    return {'kind': 'mixed_semantic_packet_v1', 'case_id': case, 'question': run['question'],
            'answer': run.get('answer'), 'run_sha256': digest(run_bytes), 'rubric_sha256': digest(rubric_bytes),
            'independent_truth': truth, 'independent_snapshot_gaps': gaps,
            'actual_tool_observations': run['tool_observations'],
            'process_evidence': {'model_attempts': len(run['model_calls']),
                'tool_calls': run['tool_calls'], 'total_backend_reads': run.get('backend_read_count'),
                'scope':run.get('backend_read_scope'), 'measured_events':read_events,
                'note': 'Total backend reads unknown unless actually measured; tool-local read_context is not a total.'},
            'reviewer': {'kind': 'human', 'name': ''},
            'case_standard': rubric['cases'][case], 'criteria': rubric['criteria'],
            'labels': {k: {'status':'pending','answer_quote':'','basis':''} for k in rubric['criteria']},
            'human_semantic_accuracy': None}


def write_bundle(directory, rubric_path):
    directory=Path(directory)
    rubric_bytes=Path(rubric_path).read_bytes()
    files=sorted(directory.glob('correction-real-MX*.json'))
    if len(files)!=3:
        raise ValueError('Expected three recorded mixed tasks')
    packets=[prepare(p.read_bytes(),rubric_bytes) for p in files]
    with (directory/'mixed-human-review.json').open('x',encoding='utf-8') as stream:
        json.dump(packets,stream,ensure_ascii=False,indent=2)
    return packets
