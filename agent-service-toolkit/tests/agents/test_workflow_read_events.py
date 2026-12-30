import json
import contextvars
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from agents import workflow_tools as tools


class Response:
    status=200
    def __enter__(self): return self
    def __exit__(self,*args): return False
    def read(self): return b'[]'


def test_http_events_are_request_scoped_and_do_not_store_credentials(monkeypatch):
    class Opener:
        def open(self,request,timeout): return Response()
    monkeypatch.setattr(tools,'build_opener',lambda *args:Opener())
    monkeypatch.setenv('PERSONNEL_WORKFLOW_URL','http://127.0.0.1:8081')
    def request(label):
        events=[]
        session=tools.workflow_session.set(label)
        trace=tools.workflow_read_events.set(events)
        try:
            assert json.loads(tools._get('/api/employees/123/change-reviews'))['status']=='ok'
            return events
        finally:
            tools.workflow_read_events.reset(trace)
            tools.workflow_session.reset(session)
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows=list(pool.map(lambda value:contextvars.Context().run(request,value),('secret-one','secret-two')))
    assert all(len(events)==1 and events[0]['http_status']==200 for events in rows)
    assert rows[0] is not rows[1]
    saved=json.dumps(rows)
    assert 'secret' not in saved and '123' not in saved


def test_denied_http_attempt_counted_but_no_session_is_not_a_read(monkeypatch):
    class Opener:
        def open(self,request,timeout): raise HTTPError(request.full_url,403,'denied',{},None)
    monkeypatch.setattr(tools,'build_opener',lambda *args:Opener())
    monkeypatch.setenv('PERSONNEL_WORKFLOW_URL','http://127.0.0.1:8081')
    events=[]
    trace=tools.workflow_read_events.set(events)
    session=tools.workflow_session.set(None)
    try:
        assert json.loads(tools._get('/api/employees/1/fact-versions'))['status']=='unauthenticated'
        assert events==[]
        tools.workflow_session.set('session-value')
        assert json.loads(tools._get('/api/employees/1/fact-versions'))['status']=='forbidden'
        assert len(events)==1 and events[0]['http_status']==403
    finally:
        tools.workflow_session.reset(session)
        tools.workflow_read_events.reset(trace)
