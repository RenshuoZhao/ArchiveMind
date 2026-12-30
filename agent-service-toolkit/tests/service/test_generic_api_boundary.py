"""Default policy blocks all checkpoint entry points before resolving an agent."""
from unittest.mock import patch

import pytest

from service.service import settings


@pytest.mark.parametrize('path,method,payload', [
    ('/threads?user_id=victim', 'GET', None),
    ('/research-assistant/threads?user_id=victim', 'GET', None),
    ('/history', 'POST', {'thread_id':'victim-thread'}),
    ('/research-assistant/history', 'POST', {'thread_id':'victim-thread'}),
    ('/invoke', 'POST', {'message':'continue', 'thread_id':'victim-thread', 'user_id':'victim'}),
    ('/research-assistant/invoke', 'POST', {'message':'continue', 'thread_id':'victim-thread'}),
    ('/stream', 'POST', {'message':'continue', 'thread_id':'victim-thread'}),
    ('/research-assistant/stream', 'POST', {'message':'continue', 'thread_id':'victim-thread'}),
    ('/agui/run', 'POST', {}),
    ('/agui/research-assistant/run', 'POST', {}),
    ('/feedback', 'POST', {}),
    # Do not mistake an agent ID or route suffix for the business-session allowlist.
    ('/secure-workflow/invoke', 'POST', {'message':'continue'}),
    ('/secure-workflow/history', 'POST', {'thread_id':'victim-thread'}),
])
def test_shared_bearer_cannot_access_generic_state_by_default(monkeypatch, test_client, path, method, payload):
    monkeypatch.setattr(settings, 'ENABLE_TRUSTED_GENERIC_API', False)
    with patch('service.service.get_agent') as resolve:
        response=test_client.request(method, path, json=payload)
    assert response.status_code==403
    assert 'victim' not in response.text
    resolve.assert_not_called()


def test_disabled_generic_mode_still_checks_missing_bearer(monkeypatch, test_client):
    monkeypatch.setattr(settings, 'ENABLE_TRUSTED_GENERIC_API', False)
    test_client.headers.pop('Authorization',None)
    assert test_client.post('/history',json={'thread_id':'victim'}).status_code==401


def test_business_query_reaches_business_auth_instead_of_generic_gate(monkeypatch, test_client):
    monkeypatch.setattr(settings, 'ENABLE_TRUSTED_GENERIC_API', False)
    # The real business identity verifier must still reject missing login/CSRF.
    response=test_client.post('/secure-workflow/query',json={'message':'查询员工编号1'})
    assert response.status_code==401
    assert 'business' in response.text.lower()


def test_metadata_remains_available_to_authenticated_tooling(monkeypatch,test_client):
    monkeypatch.setattr(settings,'ENABLE_TRUSTED_GENERIC_API',False)
    assert test_client.get('/info').status_code==200


def test_business_session_entry_never_becomes_a_shared_bearer_identity(monkeypatch,test_client):
    monkeypatch.setattr(settings,'ENABLE_TRUSTED_GENERIC_API',False)
    monkeypatch.setattr(settings,'AUTH_SECRET',None)
    response=test_client.post('/secure-workflow/query',json={'message':'查询员工编号1'})
    assert response.status_code==401
    assert test_client.post('/invoke',json={'message':'continue'}).status_code==503
