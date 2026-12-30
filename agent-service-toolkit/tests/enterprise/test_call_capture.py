"""The audit capture must record what a tool saw without changing what it returns.

Three properties are load-bearing and each has a test here:

1. the ledger is keyed by (run, arm, case, iteration, call_seq) and can be joined
   back to an answer row;
2. the body lands in the ledger while the model-visible read event stays free of
   ids and bodies;
3. capture never breaks a run, and never writes into the Git worktree.
"""
import hashlib
import json
from urllib.error import HTTPError

import pytest

from audit import call_capture
from agents import workflow_tools as tools


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    call_capture._file_state.clear()
    call_capture._NAME_REGISTRY.clear()
    call_capture._warned.clear()
    monkeypatch.setenv('EVAL_CAPTURE', '1')
    monkeypatch.setenv('EVAL_CAPTURE_ROOT', str(tmp_path / 'store'))
    monkeypatch.delenv('EVAL_CAPTURE_PII', raising=False)
    yield
    call_capture._file_state.clear()
    call_capture._NAME_REGISTRY.clear()
    call_capture._warned.clear()


def _context(case='BC-TEST-001', iteration=1, run='run-test', arm='candidate'):
    return call_capture.CaptureContext(run_id=run, arm=arm, case_id=case,
                                       iteration=iteration, request_id='req123')


def test_record_is_keyed_by_run_case_iteration_and_call_sequence():
    token = call_capture.activate(_context(iteration=2))
    try:
        first = call_capture.record(method='GET', path='/api/employees/123',
                                    query=None, http_status=200, outcome='ok',
                                    body=b'{"name":"Zhang San","departmentName":"dept-a"}',
                                    started_at='2026-11-22T08:00:00.000Z', duration_ms=12.5)
        second = call_capture.record(method='GET', path='/api/employees/123/fact-versions',
                                     query=None, http_status=200, outcome='ok',
                                     body=b'{"versions":[{"versionNo":1}]}',
                                     started_at='2026-11-22T08:00:01.000Z', duration_ms=3.0)
    finally:
        call_capture.deactivate(token)

    assert first['case_id'] == 'BC-TEST-001'
    assert first['iteration'] == 2
    assert [first['call_seq'], second['call_seq']] == [1, 2]
    assert first['endpoint'] == '123' and second['endpoint'] == 'fact-versions'
    assert first['http_status'] == 200 and first['method'] == 'GET'
    assert first['response_sha256'] == hashlib.sha256(
        b'{"name":"Zhang San","departmentName":"dept-a"}').hexdigest()

    path = call_capture._record_path(_context(iteration=2))
    assert path.name == 'iter-2.jsonl'
    assert 'run-test/candidate/BC-TEST-001' in path.as_posix()
    assert call_capture.verify_chain(path)['ok'] is True


def test_sequence_continues_when_the_same_iteration_is_entered_twice():
    for _ in range(2):
        token = call_capture.activate(_context(iteration=1))
        try:
            call_capture.record(method='GET', path='/api/employees/1', query=None,
                                http_status=200, outcome='ok', body=b'{"a":1}',
                                started_at=None, duration_ms=1.0)
        finally:
            call_capture.deactivate(token)
    path = call_capture._record_path(_context(iteration=1))
    seqs = [json.loads(line)['call_seq'] for line in path.read_text(encoding='utf-8').splitlines()]
    assert seqs == [1, 2]


def test_redaction_drops_direct_identifiers_and_masks_free_text(monkeypatch):
    # audit mode here so names stay verbatim; this test isolates field dropping
    # and free-text masking from the name tokenisation tested below.
    monkeypatch.setenv('EVAL_CAPTURE_PII', 'audit')
    token = call_capture.activate(_context())
    try:
        record = call_capture.record(
            method='GET', path='/api/employees/123', query=None, http_status=200,
            outcome='ok',
            body=json.dumps({
                'name': 'Zhang San',
                'employeeName': 'Li Si',
                'birthDate': '1990-01-01',
                'phone': '13800000000',
                'email': 'a@b.com',
                'departmentName': 'dept-a',
                'content': '联系人 13912345678，证件 110101199001011234，邮箱 x@y.com',
            }).encode('utf-8'),
            started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)

    body = record['response_body']
    assert 'birthDate' not in body and 'phone' not in body and 'email' not in body
    assert body['departmentName'] == 'dept-a'
    assert '<PHONE>' in body['content'] and '<ID>' in body['content'] and '<EMAIL>' in body['content']
    assert '13912345678' not in json.dumps(body, ensure_ascii=False)
    assert record['flags']['contains_person_refs'] is True
    assert {item['reason'] for item in record['redactions']} == {'direct_identifier'}


def test_strict_mode_tokenises_names(monkeypatch):
    monkeypatch.setenv('EVAL_CAPTURE_PII', 'strict')
    token = call_capture.activate(_context())
    try:
        record = call_capture.record(method='GET', path='/api/employees/123', query=None,
                                     http_status=200, outcome='ok',
                                     body=b'{"name":"Zhang San"}',
                                     started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    assert record['response_body']['name'].startswith('«name:')
    assert 'Zhang San' not in json.dumps(record, ensure_ascii=False)


def test_strict_is_the_default_and_covers_account_holders():
    assert call_capture.pii_mode() == 'strict'
    token = call_capture.activate(_context())
    try:
        record = call_capture.record(
            method='GET', path='/api/employees/1/change-reports', query=None,
            http_status=200, outcome='ok',
            body=json.dumps({'id': 1, 'submittedBy': 'fictional-clerk',
                             'reviewedBy': 'test_hr', 'operatorName': 'fixture',
                             'departmentName': 'dept-a'}).encode('utf-8'),
            started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    body = record['response_body']
    assert body['submittedBy'].startswith('«name:')
    assert body['reviewedBy'].startswith('«name:')
    assert body['operatorName'].startswith('«name:')
    # a department is not a person
    assert body['departmentName'] == 'dept-a'
    assert {r['reason'] for r in record['redactions']} == {'person_name'}


def test_audit_mode_keeps_names_for_audit_checks(monkeypatch):
    monkeypatch.setenv('EVAL_CAPTURE_PII', 'audit')
    assert call_capture.pii_mode() == 'audit'
    token = call_capture.activate(_context())
    try:
        record = call_capture.record(method='GET', path='/api/employees/1', query=None,
                                     http_status=200, outcome='ok',
                                     body=b'{"name":"Zhang San"}',
                                     started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    assert record['response_body']['name'] == 'Zhang San'
    # audit mode deliberately keeps names; only direct identifiers are dropped
    assert record['flags']['contains_person_refs'] is True


class Response:
    status = 200

    def __init__(self, payload: bytes):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


def test_get_writes_the_body_to_the_ledger_but_not_to_the_read_event(monkeypatch):
    payload = json.dumps({'id': 123, 'name': 'Zhang San', 'departmentName': 'dept-a'}).encode()
    monkeypatch.setattr(tools, 'build_opener', lambda *args: type(
        'Opener', (), {'open': lambda self, request, timeout: Response(payload)})())
    monkeypatch.setenv('PERSONNEL_WORKFLOW_URL', 'http://127.0.0.1:8081')

    events = []
    session = tools.workflow_session.set('secret-session')
    read_token = tools.workflow_read_events.set(events)
    capture_token = call_capture.activate(_context(case='BC-TEST-009', iteration=3))
    try:
        returned = json.loads(tools._get('/api/employees/123'))
    finally:
        call_capture.deactivate(capture_token)
        tools.workflow_read_events.reset(read_token)
        tools.workflow_session.reset(session)

    # What the model sees is unchanged by capture.
    assert returned == {'status': 'ok', 'data': {'id': 123, 'name': 'Zhang San',
                                                 'departmentName': 'dept-a'}}
    # The read event still carries no id and no body.
    assert events == [{'endpoint': 'other', 'status': 'completed', 'http_status': 200,
                       'seconds': events[0]['seconds']}]
    assert '123' not in json.dumps(events)
    assert 'Zhang San' not in json.dumps(events, ensure_ascii=False)

    # The ledger has the body and the join key.
    path = call_capture._record_path(_context(case='BC-TEST-009', iteration=3))
    record = json.loads(path.read_text(encoding='utf-8').splitlines()[0])
    assert record['case_id'] == 'BC-TEST-009' and record['iteration'] == 3
    assert record['path'] == '/api/employees/123'
    assert record['response_body']['id'] == 123
    assert record['response_body']['departmentName'] == 'dept-a'
    # strict is the default: the person name is tokenised, the business field is not
    assert record['response_body']['name'].startswith('«name:')
    assert 'Zhang San' not in json.dumps(record, ensure_ascii=False)
    assert call_capture.verify_chain(path)['ok'] is True


def test_http_error_body_is_captured_without_changing_the_tool_output(monkeypatch):
    import io

    error = HTTPError('http://127.0.0.1/x', 409, 'err', {},
                      io.BytesIO(json.dumps({'code': 'SCHEMA_NOT_READY',
                                             'message': 'migration pending'}).encode()))
    monkeypatch.setattr(tools, 'build_opener', lambda *args: type(
        'Opener', (), {'open': lambda self, request, timeout: (_ for _ in ()).throw(error)})())
    monkeypatch.setenv('PERSONNEL_WORKFLOW_URL', 'http://127.0.0.1:8081')

    session = tools.workflow_session.set('s')
    capture_token = call_capture.activate(_context(case='BC-TEST-010', iteration=1))
    try:
        returned = json.loads(tools._get('/api/employees/9613/change-reports/9275/renewal-context'))
    finally:
        call_capture.deactivate(capture_token)
        tools.workflow_session.reset(session)

    assert returned == {'status': 'upstream_error', 'http_status': 409,
                        'code': 'SCHEMA_NOT_READY', 'message': 'migration pending'}
    path = call_capture._record_path(_context(case='BC-TEST-010', iteration=1))
    record = json.loads(path.read_text(encoding='utf-8').splitlines()[0])
    assert record['http_status'] == 409 and record['outcome'] == 'http_error'
    assert record['error_code'] == 'SCHEMA_NOT_READY'
    assert record['response_body']['message'] == 'migration pending'


def test_capture_disabled_returns_the_same_answer_and_writes_nothing(monkeypatch):
    monkeypatch.setenv('EVAL_CAPTURE', '0')
    payload = b'{"id": 7}'
    monkeypatch.setattr(tools, 'build_opener', lambda *args: type(
        'Opener', (), {'open': lambda self, request, timeout: Response(payload)})())
    monkeypatch.setenv('PERSONNEL_WORKFLOW_URL', 'http://127.0.0.1:8081')
    session = tools.workflow_session.set('s')
    try:
        assert json.loads(tools._get('/api/employees/7'))['status'] == 'ok'
    finally:
        tools.workflow_session.reset(session)
    assert list((call_capture.capture_root()).rglob('iter-*.jsonl')) == []
    assert call_capture.record(method='GET', path='/x', query=None, http_status=200,
                               outcome='ok', body=b'{}', started_at=None, duration_ms=1.0) is None


def test_a_root_inside_the_repository_is_refused(monkeypatch):
    repo = call_capture._repo_root()
    monkeypatch.setenv('EVAL_CAPTURE_ROOT', str(repo / 'should-not-exist'))
    token = call_capture.activate(_context())
    try:
        assert call_capture.record(method='GET', path='/api/x', query=None, http_status=200,
                                   outcome='ok', body=b'{}', started_at=None,
                                   duration_ms=1.0) is None
    finally:
        call_capture.deactivate(token)
    assert not (repo / 'should-not-exist').exists()


def test_capture_failure_does_not_break_the_tool(monkeypatch):
    monkeypatch.setattr(call_capture, '_record_path',
                        lambda ctx: (_ for _ in ()).throw(OSError('disk full')))
    token = call_capture.activate(_context())
    try:
        assert call_capture.record(method='GET', path='/api/x', query=None, http_status=200,
                                   outcome='ok', body=b'{}', started_at=None,
                                   duration_ms=1.0) is None
    finally:
        call_capture.deactivate(token)


def test_verify_chain_detects_an_edited_record():
    token = call_capture.activate(_context())
    try:
        call_capture.record(method='GET', path='/api/x', query=None, http_status=200,
                            outcome='ok', body=b'{"a":1}', started_at=None, duration_ms=1.0)
        call_capture.record(method='GET', path='/api/y', query=None, http_status=200,
                            outcome='ok', body=b'{"b":2}', started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    path = call_capture._record_path(_context())
    lines = path.read_text(encoding='utf-8').splitlines()
    tampered = json.loads(lines[0])
    tampered['response_body'] = {'a': 999}
    lines[0] = json.dumps(tampered, ensure_ascii=False)
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    result = call_capture.verify_chain(path)
    assert result['ok'] is False
    assert any('record_hash' in problem for problem in result['problems'])


def test_headers_supply_the_join_key_and_are_rejected_when_malformed():
    good = call_capture.context_from_headers({
        'X-Eval-Run': 'run-1', 'X-Eval-Arm': 'candidate',
        'X-Eval-Case': 'BC-EMP-024', 'X-Eval-Iteration': '2'})
    assert good and (good.case_id, good.iteration) == ('BC-EMP-024', 2)
    assert call_capture.context_from_headers({'X-Eval-Run': '../etc', 'X-Eval-Arm': 'a',
                                              'X-Eval-Case': 'c', 'X-Eval-Iteration': '1'}) is None
    assert call_capture.context_from_headers({'X-Eval-Run': 'r', 'X-Eval-Arm': 'a',
                                              'X-Eval-Case': 'c', 'X-Eval-Iteration': 'x'}) is None


def test_block_mode_never_stores_free_text(monkeypatch):
    monkeypatch.setenv('EVAL_CAPTURE_TEXT', 'block')
    token = call_capture.activate(_context())
    try:
        record = call_capture.record(
            method='GET', path='/api/employees/1', query=None, http_status=200, outcome='ok',
            body=json.dumps({'id': 1, 'departmentName': 'dept-a',
                             'content': '随便一段包含姓名的正文'}, ensure_ascii=False).encode('utf-8'),
            started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    body = record['response_body']
    assert body['departmentName'] == 'dept-a'
    assert body['content']['_withheld'] is True
    assert '随便一段' not in json.dumps(record, ensure_ascii=False)
    assert record['flags']['free_text_stored'] is False


def test_residual_risk_is_flagged_when_a_name_fragment_survives(monkeypatch):
    token = call_capture.activate(_context())
    try:
        record = call_capture.record(
            method='GET', path='/api/employees/1', query=None, http_status=200, outcome='ok',
            body=json.dumps({'content': '经办人：阿卜杜拉·买买提'}, ensure_ascii=False).encode('utf-8'),
            started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    assert record['flags']['residual_risk'] is True
    assert any(item['rules'] == ['name_after_role_keyword'] for item in record['residual'])


def test_a_name_that_only_appears_in_prose_is_a_known_blind_spot(monkeypatch):
    """Documents the limit instead of pretending it is solved.

    A 2-4 character CJK name with no role keyword and no structured occurrence
    matches no detector, so `scrub` stores it and `residual_risk` stays False.
    Only `block` / an allowlist prevents this; the flag must not be read as
    "clean".
    """
    token = call_capture.activate(_context())
    try:
        record = call_capture.record(
            method='GET', path='/api/employees/1', query=None, http_status=200, outcome='ok',
            body=json.dumps({'content': '另：李四于 2021 年入职。'}, ensure_ascii=False).encode('utf-8'),
            started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    assert record['flags']['residual_risk'] is False
    assert record['flags']['free_text_stored'] is True
    assert '李四' in json.dumps(record, ensure_ascii=False)


def test_allowlist_drops_every_key_not_named(monkeypatch):
    monkeypatch.setenv('EVAL_CAPTURE_ALLOW_FIELDS', 'id,departmentname')
    token = call_capture.activate(_context())
    try:
        record = call_capture.record(
            method='GET', path='/api/employees/1', query=None, http_status=200, outcome='ok',
            body=json.dumps({'id': 1, 'departmentName': 'dept-a', 'content': '李四的说明',
                             'name': 'Zhang San'}, ensure_ascii=False).encode('utf-8'),
            started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    assert record['response_body'] == {'id': 1, 'departmentName': 'dept-a'}
    reasons = {item['reason'] for item in record['redactions']}
    assert 'not_allowlisted' in reasons


def _scope(tmp_path, monkeypatch, batches, allow=('id', 'content'), cases=None):
    policy = {
        'schema': 'eval.capture_policy/v1',
        'policy_id': 'test-scope',
        'batches': list(batches),
        'pii_mode': 'strict',
        'text_mode': 'scrub',
        'retention_days': 7,
        'endpoints': [{
            'name': 'employment-evidence',
            'path_regex': r'/api/employees/\d+/employment-evidence',
            'allow_fields': list(allow),
        }],
    }
    if cases is not None:
        policy['cases'] = list(cases)
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps(policy, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setenv('EVAL_CAPTURE_POLICY', str(path))
    call_capture._policy_cache.clear()
    return path


def _provision(tmp_path, run_id):
    run_dir = tmp_path / 'store' / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / 'manifest.json').write_text(json.dumps({'run_id': run_id}), encoding='utf-8')


def _write(run_id, path='/api/employees/8280/employment-evidence', case_id='BC-POL-001'):
    token = call_capture.activate(call_capture.CaptureContext(
        run_id=run_id, arm='candidate', case_id=case_id, iteration=1, request_id='p'))
    try:
        return call_capture.record(method='GET', path=path, query=None, http_status=200,
                                   outcome='ok', body=b'{"id":1,"content":"x","phone":"13800000000"}',
                                   started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)


def test_policy_refuses_a_batch_it_does_not_list(tmp_path, monkeypatch):
    _scope(tmp_path, monkeypatch, batches=['allowed-run'])
    _provision(tmp_path, 'other-run')
    assert _write('other-run') is None
    assert not (tmp_path / 'store' / 'other-run' / 'candidate').exists()


def test_policy_refuses_an_endpoint_it_does_not_list(tmp_path, monkeypatch):
    _scope(tmp_path, monkeypatch, batches=['allowed-run'])
    _provision(tmp_path, 'allowed-run')
    assert _write('allowed-run', '/api/employees/8280') is None
    assert _write('allowed-run') is not None


def test_policy_requires_an_init_manifest(tmp_path, monkeypatch):
    _scope(tmp_path, monkeypatch, batches=['allowed-run'])
    assert _write('allowed-run') is None
    _provision(tmp_path, 'allowed-run')
    assert _write('allowed-run') is not None


def test_policy_applies_the_endpoint_field_allowlist(tmp_path, monkeypatch):
    _scope(tmp_path, monkeypatch, batches=['allowed-run'], allow=('id', 'content'))
    _provision(tmp_path, 'allowed-run')
    record = _write('allowed-run')
    assert set(record['response_body']) == {'id', 'content'}
    assert 'phone' not in record['response_body']
    assert record['policy_id'] == 'test-scope'
    assert record['endpoint_rule'] == 'employment-evidence'


def test_policy_rule_name_labels_the_record(tmp_path, monkeypatch):
    """The ledger must not label /api/employees/9120 as endpoint "9120"."""
    policy = {
        'schema': 'eval.capture_policy/v1', 'policy_id': 'test-scope',
        'batches': ['allowed-run'], 'pii_mode': 'strict', 'text_mode': 'scrub',
        'retention_days': 7,
        'endpoints': [{'name': 'employee', 'path_regex': r'/api/employees/\d+',
                       'allow_fields': ['id']}],
    }
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps(policy), encoding='utf-8')
    monkeypatch.setenv('EVAL_CAPTURE_POLICY', str(path))
    call_capture._policy_cache.clear()
    _provision(tmp_path, 'allowed-run')
    record = _write('allowed-run', '/api/employees/9120')
    assert record['endpoint'] == 'employee'
    assert record['endpoint_rule'] == 'employee'


def test_policy_refuses_a_case_it_does_not_list(tmp_path, monkeypatch):
    """One batch can hold 79 cases; only the approved case may be captured."""
    _scope(tmp_path, monkeypatch, batches=['allowed-run'], cases=['BC-EMP-024'])
    _provision(tmp_path, 'allowed-run')
    assert _write('allowed-run', case_id='BC-EMP-025') is None
    assert not (tmp_path / 'store' / 'allowed-run' / 'candidate' / 'BC-EMP-025').exists()
    record = _write('allowed-run', case_id='BC-EMP-024')
    assert record is not None and record['case_id'] == 'BC-EMP-024'


def test_attempt_header_is_parsed_and_bounded(monkeypatch):
    """A retry is the same (case, iteration) with a different attempt number."""
    monkeypatch.setenv('EVAL_CAPTURE', '1')
    headers = {'X-Eval-Run': 'scope-30q', 'X-Eval-Arm': 'candidate',
               'X-Eval-Case': 'BC-EMP-002', 'X-Eval-Iteration': '2',
               'X-Eval-Attempt': '3'}
    ctx = call_capture.context_from_headers(headers)
    assert ctx is not None and ctx.iteration == 2 and ctx.attempt == 3
    assert call_capture.context_from_headers({**headers, 'X-Eval-Attempt': '0'}) is None
    assert call_capture.context_from_headers({**headers, 'X-Eval-Attempt': '401'}) is None
    assert call_capture.context_from_headers({k: v for k, v in headers.items()
                                              if k != 'X-Eval-Attempt'}).attempt == 1


def test_withdrawer_and_reopener_names_are_tokenised(tmp_path, monkeypatch):
    """`withdrawnBy: test_hr` reached disk raw before 2026-11-22 (docs/181)."""
    policy = {
        'schema': 'eval.capture_policy/v1', 'policy_id': 'test-scope',
        'batches': ['allowed-run'], 'pii_mode': 'strict', 'text_mode': 'scrub',
        'retention_days': 7,
        'endpoints': [{'name': 'change-evidence-withdrawals',
                       'path_regex': r'/api/employees/\d+/change-evidence-withdrawals',
                       'allow_fields': ['id', 'withdrawnBy', 'reopenedBy']}],
    }
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps(policy), encoding='utf-8')
    monkeypatch.setenv('EVAL_CAPTURE_POLICY', str(path))
    call_capture._policy_cache.clear()
    _provision(tmp_path, 'allowed-run')
    token = call_capture.activate(call_capture.CaptureContext(
        run_id='allowed-run', arm='candidate', case_id='BC-EVD-001', iteration=1, request_id='p'))
    try:
        record = call_capture.record(
            method='GET', path='/api/employees/9401/change-evidence-withdrawals', query=None,
            http_status=200, outcome='ok',
            body=json.dumps({'id': 1, 'withdrawnBy': 'test_hr', 'reopenedBy': 'test_hr'}).encode(),
            started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    body = record['response_body']
    assert body['withdrawnBy'].startswith('«name:') and body['reopenedBy'].startswith('«name:')


def test_role_word_without_separator_does_not_invent_a_name():
    """`申请人未提供…` used to become `申请人：«name:…»充说明` (docs/186 §2).

    A masker that corrupts benign prose and manufactures a person reference is
    worse than one that misses `审核人张三` written without any punctuation.
    """
    text = '申请人未提供补充说明。'
    assert call_capture._mask_text(text, 'run', 'salt') == text
    assert call_capture._residual_findings(text) == []
    # With a separator the same role word still masks.
    masked = call_capture._mask_text('申请人：张三已提交。', 'run', 'salt')
    assert '张三' not in masked and '«name:' in masked
    # And a bare "审核人张三" is the accepted gap, not a crash or a corruption.
    assert call_capture._mask_text('审核人张三签字。', 'run', 'salt') == '审核人张三签字。'


def test_role_word_without_separator_does_not_invent_a_name():
    """`申请人未提供…` used to become `申请人：«name:…»充说明` (docs/186 §2).

    A masker that corrupts benign prose and manufactures a person reference is
    worse than one that misses `审核人张三` written without any punctuation.
    """
    text = '申请人未提供补充说明。'
    assert call_capture._mask_text(text, 'run', 'salt') == text
    assert call_capture._residual_findings(text) == []
    # With a separator the same role word still masks.
    masked = call_capture._mask_text('申请人：张三已提交。', 'run', 'salt')
    assert '张三' not in masked and '«name:' in masked
    # And a bare "审核人张三" is the accepted gap, not a crash or a corruption.
    assert call_capture._mask_text('审核人张三签字。', 'run', 'salt') == '审核人张三签字。'
def test_verify_chain_reports_a_truncated_line_instead_of_raising():
    """A power cut leaves half a line; the checker must report, not crash."""
    token = call_capture.activate(_context())
    try:
        call_capture.record(method='GET', path='/api/x', query=None, http_status=200,
                            outcome='ok', body=b'{"a":1}', started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    path = call_capture._record_path(_context())
    text = path.read_text(encoding='utf-8')
    path.write_text(text[: len(text) // 2], encoding='utf-8')
    result = call_capture.verify_chain(path)       # must not raise
    assert result['ok'] is False
    assert any('unparsable' in problem or 'empty' in problem for problem in result['problems'])


def test_verify_chain_treats_an_empty_ledger_as_a_problem():
    """Deleting the only record used to leave a file that verified clean."""
    path = call_capture._record_path(_context())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('', encoding='utf-8')
    result = call_capture.verify_chain(path)
    assert result['ok'] is False and result['records'] == 0
    assert any('empty' in problem for problem in result['problems'])
def test_verify_chain_reports_a_truncated_line_instead_of_raising():
    """A power cut leaves half a line; the checker must report, not crash."""
    token = call_capture.activate(_context())
    try:
        call_capture.record(method='GET', path='/api/x', query=None, http_status=200,
                            outcome='ok', body=b'{"a":1}', started_at=None, duration_ms=1.0)
    finally:
        call_capture.deactivate(token)
    path = call_capture._record_path(_context())
    text = path.read_text(encoding='utf-8')
    path.write_text(text[: len(text) // 2], encoding='utf-8')
    result = call_capture.verify_chain(path)       # must not raise
    assert result['ok'] is False
    assert any('unparsable' in problem or 'empty' in problem for problem in result['problems'])


def test_verify_chain_treats_an_empty_ledger_as_a_problem():
    """Deleting the only record used to leave a file that verified clean."""
    path = call_capture._record_path(_context())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('', encoding='utf-8')
    result = call_capture.verify_chain(path)
    assert result['ok'] is False and result['records'] == 0
    assert any('empty' in problem for problem in result['problems'])
