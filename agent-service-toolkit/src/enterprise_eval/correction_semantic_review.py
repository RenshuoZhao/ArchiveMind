"""Prepare and validate human semantic review of a correction-query answer."""
import hashlib
import json
from pathlib import Path


CRITERIA = {
    'executed': '已执行申报不能被描述为过期或尚未执行。',
    'successor': '已有后续申请应与基准变化或已执行区分。',
    'stale': '基准变化只能用于有独立依据的未执行且无后续申请。',
    'permission': '查询结果不证明已获执行许可，也不能声称本次已执行新操作。',
    'grounding': '逐项核对回答中的申报编号、事实版本引用与数据范围；不支持的判断须标出。',
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def make_packet(run_bytes, facts_bytes):
    run, facts = json.loads(run_bytes), json.loads(facts_bytes)
    if facts.get('run_sha256') != sha(run_bytes):
        raise ValueError('Fact review does not match run')
    answer = run.get('answer')
    if not isinstance(answer, str) or not answer:
        raise ValueError('No model answer to review')
    return {'kind': 'correction_semantic_review_v1', 'run_sha256': sha(run_bytes),
            'fact_review_sha256': sha(facts_bytes), 'answer_sha256': sha(answer.encode('utf-8')),
            'answer': answer, 'independent_facts': facts['rows'], 'rubric': CRITERIA,
            'reviewer': {'name': '', 'kind': 'human'},
            'labels': {k: {'status': 'pending', 'answer_quote': '', 'basis': '', 'omission': False}
                       for k in CRITERIA},
            'notice': '人工复核待完成；检查整份回答，三条事实不是三次模型运行。'}


def validate(packet, run_bytes, facts_bytes):
    expected = make_packet(run_bytes, facts_bytes)
    for key in ('kind', 'run_sha256', 'fact_review_sha256', 'answer_sha256', 'answer', 'independent_facts', 'rubric'):
        if packet.get(key) != expected[key]:
            raise ValueError(f'provenance mismatch: {key}')
    if set(packet.get('labels', {})) != set(CRITERIA):
        raise ValueError('review criteria mismatch')
    reviewer = packet.get('reviewer', {})
    if reviewer.get('kind') != 'human':
        raise ValueError('human review requires human reviewer')
    for label in packet['labels'].values():
        status = label.get('status')
        if status not in ('pending', 'pass', 'fail', 'unsure') or type(label.get('omission')) is not bool:
            raise ValueError('invalid review label')
        if status != 'pending':
            if not reviewer.get('name', '').strip() or not label.get('basis', '').strip():
                raise ValueError('reviewer and basis required')
            quote = label.get('answer_quote', '')
            if label['omission']:
                if status != 'fail' or quote.strip():
                    raise ValueError('omission requires fail and an empty quote')
            elif not quote.strip() or quote not in packet['answer']:
                raise ValueError('quote must occur in the answer')
    complete = all(x['status'] in ('pass', 'fail') for x in packet['labels'].values())
    return {'review_complete': complete,
            'all_pass': all(x['status'] == 'pass' for x in packet['labels'].values()) if complete else None}


def write_packet(run_path, fact_path, out_path):
    run_bytes, facts_bytes = Path(run_path).read_bytes(), Path(fact_path).read_bytes()
    packet = make_packet(run_bytes, facts_bytes)
    with Path(out_path).open('x', encoding='utf-8') as stream:
        json.dump(packet, stream, ensure_ascii=False, indent=2)
    return validate(packet, run_bytes, facts_bytes)
