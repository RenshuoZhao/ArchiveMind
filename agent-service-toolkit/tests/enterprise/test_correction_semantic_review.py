import json
import pytest
from enterprise_eval.correction_semantic_review import make_packet, sha, validate


def fixture():
    run = json.dumps({'answer': '这是已执行的事实。'}, ensure_ascii=False).encode()
    facts = json.dumps({'run_sha256': sha(run), 'rows': []}).encode()
    return run, facts, make_packet(run, facts)


def test_pending_is_not_a_pass():
    run, facts, packet = fixture()
    assert validate(packet, run, facts) == {'review_complete': False, 'all_pass': None}


def test_requires_real_quote_or_explicit_omission_and_basis():
    run, facts, packet = fixture()
    packet['reviewer']['name'] = 'reviewer'
    label = packet['labels']['executed']
    label.update(status='pass', answer_quote='不存在', basis='依据')
    with pytest.raises(ValueError, match='quote'):
        validate(packet, run, facts)
    label.update(status='fail', answer_quote='', omission=True)
    assert not validate(packet, run, facts)['review_complete']


def test_detects_changed_answer_or_evidence():
    run, facts, packet = fixture()
    packet['answer'] = '替换过的回答'
    with pytest.raises(ValueError, match='provenance'):
        validate(packet, run, facts)
