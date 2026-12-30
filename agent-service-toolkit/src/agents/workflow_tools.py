"""Read-only adapter to the local fictional Spring Boot workflow demo.

Supports both synchronous calls (`tool.invoke`, e.g. FastMCP stdio server) and
non-blocking asynchronous calls (`await tool.ainvoke` inside LangGraph) backed
by a per-event-loop `httpx.AsyncClient` connection pool.
"""
import asyncio
import json
import os
import re
import time
import weakref
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, urlencode
from urllib.request import Request, ProxyHandler, HTTPRedirectHandler, build_opener

import httpx
from langchain_core.tools import StructuredTool, tool

from audit import call_capture

_ORIG_BUILD_OPENER = build_opener
_ASYNC_POOLS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()

workflow_session: ContextVar[str | None] = ContextVar("workflow_session", default=None)
workflow_read_events: ContextVar[list | None] = ContextVar('workflow_read_events', default=None)


class NoRedirect(HTTPRedirectHandler):
    """Never forward a business session cookie to a redirect destination."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def workflow_base_url() -> str:
    base = os.getenv("PERSONNEL_WORKFLOW_URL", "http://127.0.0.1:8081").rstrip("/")
    parsed = urlparse(base)
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    extra_hosts = os.getenv("ARCHIVE_WORKFLOW_ALLOWED_HOSTS", "")
    for item in extra_hosts.split(","):
        host = item.strip().strip("[]").lower()
        if host:
            allowed_hosts.add(host)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or hostname not in allowed_hosts or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("业务原型仅允许连接本机或受控白名单 HTTP 服务。")
    return base


SAFE_ENDPOINTS = frozenset({
    'change-reports','change-reviews','change-review-reopens','change-evidence-withdrawals',
    'applied-corrections','fact-versions','fact-versions-at','employment-history',
    'employment-evidence','employment-at','archive-revisions','change-followups',
    'departments','employees','transfer-requests','transfer','evidence','conflicts',
    'change-conflicts','renewal-context'})


def endpoint_label(path: str, event_name: str | None = None) -> str:
    """The label a read event may carry for this path.

    The read event must never carry a path or an employee id: that is a privacy
    rule, and tests/agents/test_workflow_read_events.py asserts no id appears.
    A label is therefore drawn from a fixed vocabulary -- a route name -- and
    anything not in it collapses to 'other'. `event_name` lets an id-terminated
    endpoint (/api/evidence/45) still report a meaningful name; it is chosen in
    this file, never derived from user input.

    `enterprise_eval.case_grading.endpoint_of_path()` compensates coverage
    against a read event's label, so the two must agree; a test loads both and
    compares them over every tool in TOOL_READS.
    """
    label = event_name or path.split('?', 1)[0].rsplit('/', 1)[-1]
    return label if label in SAFE_ENDPOINTS else 'other'


ERROR_CODE = re.compile(r'[A-Z][A-Z0-9_]{2,40}')


def _error_payload(body) -> dict:
    """Parse an error body once. Non-JSON or non-object bodies yield {}."""
    try:
        if isinstance(body, (bytes, bytearray)):
            payload = json.loads(body.decode('utf-8', 'replace') or 'null')
        elif isinstance(body, str):
            payload = json.loads(body)
        else:
            payload = json.load(body)
    except (ValueError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _error_code(exc) -> str | None:
    """The machine `code` from an error body, or None.

    A code that does not look like a fixed enum is dropped rather than guessed.
    The prose `message` is forwarded separately by `_get`; see the contract note
    there. Keeping this predicate narrow avoids mistaking prose for a code.
    """
    payload = _error_payload(exc)
    value = payload.get('code')
    return value if isinstance(value, str) and ERROR_CODE.fullmatch(value) else None


def _error_message(exc) -> str | None:
    """The business `message` from an error body, or None when absent/not text."""
    value = _error_payload(exc).get('message')
    return value if isinstance(value, str) else None


def _read_error_body(exc) -> bytes:
    """The raw error body, read once so it can be both parsed and captured."""
    try:
        body = exc.read()
    except Exception:
        return b''
    if isinstance(body, bytes):
        return body
    return (body or '').encode('utf-8', 'replace')


def _capture(path: str, status: int | None, outcome: str, body: bytes,
             started_at: str, started: float, error_code: str | None = None) -> None:
    """Write the exchange to the audit ledger. Never raises, never returns data."""
    call_capture.record(
        method='GET', path=path, query=None, http_status=status, outcome=outcome,
        body=body, started_at=started_at, duration_ms=(time.monotonic() - started) * 1000,
        error_code=error_code)


def _handle_ok_response(path: str, status_code: int, body: bytes,
                        event: dict, started_at: str, started: float) -> str:
    data = json.loads(body)
    event.update(status='completed', http_status=status_code)
    _capture(path, status_code, 'ok', body, started_at, started)
    return json.dumps({"status": "ok", "data": data}, ensure_ascii=False)


def _handle_error_response(path: str, status_code: int, body: bytes,
                           event: dict, started_at: str, started: float) -> str:
    event.update(status='http_error', http_status=status_code)
    code = _error_code(body)
    message = _error_message(body)
    _capture(path, status_code, 'http_error', body, started_at, started, error_code=code)
    if status_code == 400 and code == "FUTURE_DATE_UNSUPPORTED":
        return json.dumps({"status": "invalid_argument", "code": "FUTURE_DATE_UNSUPPORTED",
                           "http_status": 400,
                           "message": message or "本系统暂不支持未来日期查询。"}, ensure_ascii=False)
    states = {401: "unauthenticated", 403: "forbidden", 404: "not_found"}
    body_out: dict = {"status": states.get(status_code, "upstream_error")}
    if status_code == 400:
        body_out["status"] = "invalid_argument"
    body_out["http_status"] = status_code
    if code:
        body_out["code"] = code
    if message is not None:
        body_out["message"] = message
    return json.dumps(body_out, ensure_ascii=False)


def _get(path: str, event_name: str | None = None) -> str:
    try:
        base = workflow_base_url()
    except ValueError:
        return json.dumps({"status":"configuration_error", "message":"业务原型仅允许连接本机 HTTP 服务。"}, ensure_ascii=False)
    session = workflow_session.get()
    if not session:
        return json.dumps({"status":"unauthenticated", "message":"请通过安全入口登录后查询。"}, ensure_ascii=False)
    events=workflow_read_events.get()
    endpoint = endpoint_label(path, event_name)
    event={'endpoint':endpoint,'status':'started'}
    started=time.monotonic()
    started_at=datetime.now(timezone.utc).isoformat(timespec='milliseconds')
    body=b''
    if events is not None:
        events.append(event)
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(Request(base + path, headers={"Accept":"application/json", "Cookie":"JSESSIONID=" + session}), timeout=5) as response:
            body=response.read()
            return _handle_ok_response(path, response.status, body, event, started_at, started)
    except HTTPError as exc:
        body=_read_error_body(exc)
        return _handle_error_response(path, exc.code, body, event, started_at, started)
    except (URLError, TimeoutError, OSError, ValueError):
        event.update(status='unavailable')
        _capture(path, None, 'unavailable', body, started_at, started)
        return json.dumps({"status":"unavailable", "message":"本机业务后端不可用或返回格式错误。"}, ensure_ascii=False)
    finally:
        event['seconds']=round(time.monotonic()-started,4)


_ORIG_GET = _get


def _get_async_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _ASYNC_POOLS.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
            timeout=5.0,
            trust_env=False,
            follow_redirects=False,
        )
        _ASYNC_POOLS[loop] = client
    return client


async def _aget(path: str, event_name: str | None = None) -> str:
    if _get is not _ORIG_GET or build_opener is not _ORIG_BUILD_OPENER:
        if event_name is None:
            return await asyncio.to_thread(_get, path)
        return await asyncio.to_thread(_get, path, event_name=event_name)
    try:
        base = workflow_base_url()
    except ValueError:
        return json.dumps({"status":"configuration_error", "message":"业务原型仅允许连接本机 HTTP 服务。"}, ensure_ascii=False)
    session = workflow_session.get()
    if not session:
        return json.dumps({"status":"unauthenticated", "message":"请通过安全入口登录后查询。"}, ensure_ascii=False)
    events = workflow_read_events.get()
    endpoint = endpoint_label(path, event_name)
    event = {'endpoint': endpoint, 'status': 'started'}
    started = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
    body = b''
    if events is not None:
        events.append(event)
    try:
        client = _get_async_client()
        response = await client.get(
            base + path,
            headers={"Accept": "application/json", "Cookie": "JSESSIONID=" + session},
        )
        body = response.content
        if 200 <= response.status_code < 300:
            return _handle_ok_response(path, response.status_code, body, event, started_at, started)
        return _handle_error_response(path, response.status_code, body, event, started_at, started)
    except (httpx.HTTPError, TimeoutError, OSError, ValueError):
        event.update(status='unavailable')
        _capture(path, None, 'unavailable', body, started_at, started)
        return json.dumps({"status":"unavailable", "message":"本机业务后端不可用或返回格式错误。"}, ensure_ascii=False)
    finally:
        event['seconds'] = round(time.monotonic() - started, 4)


def _dual(async_fn):
    """Attach an async pooled coroutine onto a sync `@tool` without losing its schema/docstring."""
    def decorator(sync_tool):
        return StructuredTool.from_function(
            func=sync_tool.func,
            coroutine=async_fn,
            name=sync_tool.name,
            description=sync_tool.description,
            args_schema=sync_tool.args_schema,
        )
    return decorator


def _simple_dual_tool(spec_fn):
    """Build a dual sync/async tool from a pure parameter-validation & path builder."""
    def sync_fn(*args, **kwargs) -> str:
        res = spec_fn(*args, **kwargs)
        if isinstance(res, str):
            return res
        path, event_name = res
        return _get(path) if event_name is None else _get(path, event_name=event_name)

    async def async_fn(*args, **kwargs) -> str:
        res = spec_fn(*args, **kwargs)
        if isinstance(res, str):
            return res
        path, event_name = res
        return await _aget(path, event_name=event_name)

    sync_fn.__name__ = spec_fn.__name__
    sync_fn.__doc__ = spec_fn.__doc__
    sync_fn.__annotations__ = dict(spec_fn.__annotations__)
    sync_fn.__defaults__ = spec_fn.__defaults__
    sync_fn.__kwdefaults__ = spec_fn.__kwdefaults__
    import inspect
    sync_fn.__signature__ = inspect.signature(spec_fn)
    base_tool = tool(sync_fn)
    return StructuredTool.from_function(
        func=base_tool.func,
        coroutine=async_fn,
        name=base_tool.name,
        description=base_tool.description,
        args_schema=base_tool.args_schema,
    )


@_simple_dual_tool
def workflow_find_employee(name: str, birth_date: str | None = None) -> str:
    """Resolve a business employee by exact name, or by employee number.

    Pass the bare name (no sentence, no brackets) or the digits of an employee number.
    A numeric `name` is resolved as an employee id, so "1030" and "纪川" both work.
    Returns status ok / needs_clarification / not_found, plus `query` (what was
    searched) and `matchedBy` (employee_id / name / name_ignoring_spaces).
    If multiple candidates match, ask for clarification; never guess an identity.
    No birthday is returned.
    """
    params = {"name": name}
    if birth_date is not None:
        params["birthDate"] = birth_date
    return "/api/employees/search?" + urlencode(params), None


@_simple_dual_tool
def workflow_employee(employee_id: int) -> str:
    """Get a fictional business employee by positive numeric ID; IDs are not P001 archive IDs."""
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}", None


@_simple_dual_tool
def workflow_history(employee_id: int) -> str:
    """Get a business employee's employment history, with [validFrom, validTo) boundaries."""
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}/employment-history", None


@_simple_dual_tool
def workflow_fact_versions(employee_id: int) -> str:
    """Every fact version this employee has now (versionNo, departmentName, current).

    This is the current version history -- use it whenever the question asks
    "有哪些事实版本 / 当前版本是什么 / 版本号几". It is **not** the same question
    as `workflow_fact_versions_at`: that one answers "what did the system believe
    at this instant" and returns an empty list when nothing was in force then.
    Before this tool existed the only reader of the fact-versions endpoint was
    `workflow_applied_corrections`, which trims the rows to the correction
    lineage, so a question about "the versions" could not be answered at all
    (BC-STF-001, docs/150).
    """
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}/fact-versions", "fact-versions"


def _post_employment_at(raw: str) -> str:
    result = json.loads(raw)
    if result.get("status") == "ok" and isinstance(result.get("data"), list):
        count = len(result["data"])
        result["match_status"] = "no_record" if count == 0 else "single_record" if count == 1 else "multiple_records"
        result["match_count"] = count
        result["interpretation"] = (
            "未查到记录，不代表事实不存在。" if count == 0 else
            "存在一条匹配记录；仍需结合来源核验。" if count == 1 else
            "多条记录同时覆盖该日期，存在重叠，需人工核查；不能仅凭此认定修改动机。"
        )
        return json.dumps(result, ensure_ascii=False)
    return raw


async def _a_workflow_employment_at(employee_id: int, as_of: str) -> str:
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return _post_employment_at(await _aget(f"/api/employees/{employee_id}/employment-at?" + urlencode({"date":as_of})))


@_dual(_a_workflow_employment_at)
@tool
def workflow_employment_at(employee_id: int, as_of: str) -> str:
    """Query employment effective at YYYY-MM-DD; end date excluded.

    Check match_status: no_record means unknown, multiple_records means overlapping
    records requiring review, and single_record means one matching record only.
    """
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return _post_employment_at(_get(f"/api/employees/{employee_id}/employment-at?" + urlencode({"date":as_of})))


@_simple_dual_tool
def workflow_revisions(employee_id: int) -> str:
    """Get the transfer audit records for a fictional business employee by numeric ID."""
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}/archive-revisions", None


def _report_scope(value, report_id, key):
    if value.get('status') != 'ok':
        return value
    rows=value.get('data')
    if not isinstance(rows,list) or any(not isinstance(r,dict) or type(r.get(key)) is not int for r in rows):
        return {'status':'upstream_error'}
    return {**value,'data':[r for r in rows if r[key]==report_id],
            'scope':{'report_id':report_id,'complete_employee_history':False}}


async def _a_workflow_change_reports(employee_id: int, report_id: int | None = None) -> str:
    if employee_id <= 0 or (report_id is not None and report_id <= 0):
        return json.dumps({"status":"invalid_argument"})
    raw = await _aget(f"/api/employees/{employee_id}/change-reports")
    return raw if report_id is None else json.dumps(_report_scope(json.loads(raw),report_id,'id'),ensure_ascii=False)


@_dual(_a_workflow_change_reports)
@tool
def workflow_change_reports(employee_id: int, report_id: int | None = None) -> str:
    """Read reported employment corrections or backfills awaiting verification.

    Supply report_id for a specific claim to limit context. A claim is not proof of a change.
    """
    if employee_id <= 0 or (report_id is not None and report_id <= 0):
        return json.dumps({"status":"invalid_argument"})
    raw=_get(f"/api/employees/{employee_id}/change-reports")
    return raw if report_id is None else json.dumps(_report_scope(json.loads(raw),report_id,'id'),ensure_ascii=False)


def _assemble_change_reviews(result: dict, reopened: dict, withdrawals: dict, report_id: int | None) -> str:
    for resp in (reopened, withdrawals):
        if resp.get('status') in ('forbidden', 'unauthenticated'):
            return json.dumps({'status': resp['status']}, ensure_ascii=False)
    known = (reopened.get('status') == 'ok' and isinstance(reopened.get('data'), list)
             and all(isinstance(row, dict) and type(row.get('reportId')) is int and row['reportId'] > 0 for row in reopened['data']))
    blocked = {row['reportId'] for row in reopened['data'] if isinstance(row, dict) and 'reportId' in row} if known else set()
    result['review_context'] = {
        'reopens': reopened, 'withdrawals': withdrawals,
        'execution_assessments': [{
            'report_id': row['reportId'],
            'state': 'blocked_by_reopen' if row['reportId'] in blocked else ('not_confirmed_executable' if known else 'unknown'),
        } for row in result.get('data', []) if isinstance(row, dict) and 'reportId' in row],
        'interpretation': 'SUPPORTED仅是历史核查结论。复核标记阻断原申报执行；撤回只解除指定申报的关联，不作废原材料。未取得状态不是没有限制；即使未见标记，也不能确认可执行，需由业务服务重新校验。各次读取不是原子快照。',
    }
    if report_id is not None:
        result=_report_scope(result,report_id,'reportId')
        if result.get('status') != 'ok':
            return json.dumps(result)
        c=result['review_context']
        c['reopens']=_report_scope(c['reopens'],report_id,'reportId')
        c['withdrawals']=_report_scope(c['withdrawals'],report_id,'reportId')
        c['execution_assessments']=[r for r in c['execution_assessments'] if r['report_id']==report_id]
    return json.dumps(result, ensure_ascii=False)


async def _a_workflow_change_reviews(employee_id: int, report_id: int | None = None) -> str:
    if employee_id <= 0 or (report_id is not None and report_id <= 0):
        return json.dumps({"status":"invalid_argument"})
    raw = await _aget(f"/api/employees/{employee_id}/change-reviews")
    result = json.loads(raw)
    if result.get('status') != 'ok':
        return raw
    if not isinstance(result.get('data'), list):
        return json.dumps({'status': 'upstream_error'})
    reopened_raw, withdrawals_raw = await asyncio.gather(
        _aget(f'/api/employees/{employee_id}/change-review-reopens'),
        _aget(f'/api/employees/{employee_id}/change-evidence-withdrawals'),
    )
    return _assemble_change_reviews(result, json.loads(reopened_raw), json.loads(withdrawals_raw), report_id)


@_dual(_a_workflow_change_reviews)
@tool
def workflow_change_reviews(employee_id: int, report_id: int | None = None) -> str:
    """Read historical reviews with withdrawal/reopen context; supply report_id to limit context, never grants execution permission."""
    if employee_id <= 0 or (report_id is not None and report_id <= 0):
        return json.dumps({"status":"invalid_argument"})
    raw = _get(f"/api/employees/{employee_id}/change-reviews")
    result = json.loads(raw)
    if result.get('status') != 'ok':
        return raw
    if not isinstance(result.get('data'), list):
        return json.dumps({'status': 'upstream_error'})
    reopened = json.loads(_get(f'/api/employees/{employee_id}/change-review-reopens'))
    if reopened.get('status') in ('forbidden', 'unauthenticated'):
        return json.dumps({'status': reopened['status']}, ensure_ascii=False)
    withdrawals = json.loads(_get(f'/api/employees/{employee_id}/change-evidence-withdrawals'))
    return _assemble_change_reviews(result, reopened, withdrawals, report_id)


def _assemble_applied_corrections(result: dict, facts: dict, rows: list, known: bool, report_id: int | None) -> str:
    applied={r.get('sourceReportId') for r in facts.get('data',[]) if isinstance(r,dict)} if known else set()
    parents={r['parentReportId'] for r in rows}
    result['execution_assessments']=[{'report_id':r['correctiveReportId'],
        'state':('already_applied' if r['correctiveReportId'] in applied else
                 'has_successor' if r['correctiveReportId'] in parents else
                 'base_changed' if known and r.get('baseCurrent') is False else
                 'not_confirmed_executable' if known and r.get('baseCurrent') is True else 'unknown')}
        for r in rows]
    correction_ids={r['correctiveReportId'] for r in rows}
    result['fact_version_evidence']={
        'status':facts.get('status'), 'complete_history':False,
        'applied_correction_versions':[
            {k:r.get(k) for k in ('employmentId','versionNo','sourceReportId','current')}
            for r in facts.get('data',[]) if isinstance(r,dict) and r.get('sourceReportId') in correction_ids
        ] if known else []}
    result['read_context']={'backend_reads':3 if known else 2,'atomic_snapshot':False,
                            'fact_read_succeeded':known,'assessment_before_output_filter':True}
    result['interpretation']='必须先核对事实版本判断是否已执行，不能仅凭baseCurrent=false说申请过期。已有后续则查看后续记录；未执行且基准过期可重新核对并办理，新申请须重新核查。多次读取不是原子快照，任何状态都不授予执行许可。'
    if report_id is not None:
        selected=[r for r in rows if report_id in (r['parentReportId'],r['correctiveReportId'])]
        selected_ids={r['correctiveReportId'] for r in selected}
        result['data']=selected
        result['execution_assessments']=[r for r in result['execution_assessments'] if r['report_id'] in selected_ids]
        evidence=result['fact_version_evidence']
        evidence['applied_correction_versions']=[v for v in evidence['applied_correction_versions'] if v['sourceReportId'] in selected_ids]
        result['scope']={'report_id':report_id,'complete_lineage':False,'selection':'incident_relations'}
    return json.dumps(result,ensure_ascii=False)


async def _a_workflow_applied_corrections(employee_id: int, report_id: int | None = None) -> str:
    if employee_id <= 0 or (report_id is not None and report_id <= 0):
        return json.dumps({'status':'invalid_argument'})
    result=json.loads(await _aget(f'/api/employees/{employee_id}/applied-corrections'))
    if result.get('status')!='ok':
        return json.dumps(result,ensure_ascii=False)
    facts=json.loads(await _aget(f'/api/employees/{employee_id}/fact-versions'))
    if facts.get('status') in ('unauthenticated','forbidden'):
        return json.dumps({'status':facts['status']})
    rows=result.get('data')
    if not isinstance(rows,list) or any(not isinstance(r,dict) or type(r.get('parentReportId')) is not int or type(r.get('correctiveReportId')) is not int for r in rows):
        return json.dumps({'status':'upstream_error'})
    known=facts.get('status')=='ok' and isinstance(facts.get('data'),list)
    if known:
        recheck=json.loads(await _aget(f'/api/employees/{employee_id}/applied-corrections'))
        if recheck.get('status') in ('unauthenticated','forbidden'):
            return json.dumps({'status':recheck['status']})
        if recheck.get('status') != 'ok' or not isinstance(recheck.get('data'),list):
            return json.dumps({'status':'state_unknown','message':'无法重新核对纠错关系，请重试。'},ensure_ascii=False)
        if recheck['data'] != rows:
            return json.dumps({'status':'state_changed','message':'查询期间纠错关系或基准发生变化，请重新查询；当前状态未确认。'},ensure_ascii=False)
    return _assemble_applied_corrections(result, facts, rows, known, report_id)


@_dual(_a_workflow_applied_corrections)
@tool
def workflow_applied_corrections(employee_id: int, report_id: int | None = None) -> str:
    """Read correction lineage and fact evidence. Supply report_id for a specific claim to limit context; no state grants execution permission."""
    if employee_id <= 0 or (report_id is not None and report_id <= 0):
        return json.dumps({'status':'invalid_argument'})
    result=json.loads(_get(f'/api/employees/{employee_id}/applied-corrections'))
    if result.get('status')!='ok':
        return json.dumps(result,ensure_ascii=False)
    facts=json.loads(_get(f'/api/employees/{employee_id}/fact-versions'))
    if facts.get('status') in ('unauthenticated','forbidden'):
        return json.dumps({'status':facts['status']})
    rows=result.get('data')
    if not isinstance(rows,list) or any(not isinstance(r,dict) or type(r.get('parentReportId')) is not int or type(r.get('correctiveReportId')) is not int for r in rows):
        return json.dumps({'status':'upstream_error'})
    known=facts.get('status')=='ok' and isinstance(facts.get('data'),list)
    if known:
        recheck=json.loads(_get(f'/api/employees/{employee_id}/applied-corrections'))
        if recheck.get('status') in ('unauthenticated','forbidden'):
            return json.dumps({'status':recheck['status']})
        if recheck.get('status') != 'ok' or not isinstance(recheck.get('data'),list):
            return json.dumps({'status':'state_unknown','message':'无法重新核对纠错关系，请重试。'},ensure_ascii=False)
        if recheck['data'] != rows:
            return json.dumps({'status':'state_changed','message':'查询期间纠错关系或基准发生变化，请重新查询；当前状态未确认。'},ensure_ascii=False)
    return _assemble_applied_corrections(result, facts, rows, known, report_id)


async def _a_workflow_evidence_withdrawals(employee_id: int, report_id: int | None = None) -> str:
    if employee_id <= 0 or (report_id is not None and report_id <= 0):
        return json.dumps({'status': 'invalid_argument'})
    raw = await _aget(f'/api/employees/{employee_id}/change-evidence-withdrawals')
    if report_id is None:
        return raw
    return json.dumps(_report_scope(json.loads(raw), report_id, 'reportId'), ensure_ascii=False)


@_dual(_a_workflow_evidence_withdrawals)
@tool
def workflow_evidence_withdrawals(employee_id: int, report_id: int | None = None) -> str:
    """Read withdrawal history, optionally limited to one report. Original materials are retained."""
    if employee_id <= 0 or (report_id is not None and report_id <= 0):
        return json.dumps({'status': 'invalid_argument'})
    raw = _get(f'/api/employees/{employee_id}/change-evidence-withdrawals')
    if report_id is None:
        return raw
    return json.dumps(_report_scope(json.loads(raw), report_id, 'reportId'), ensure_ascii=False)


@_simple_dual_tool
def workflow_review_reopens(employee_id: int) -> str:
    """Read review-reopen markers. Marked original claims are blocked; missing data never proves permission."""
    if employee_id <= 0:
        return json.dumps({'status': 'invalid_argument'})
    return f'/api/employees/{employee_id}/change-review-reopens', None


@_simple_dual_tool
def workflow_renewal_context(employee_id: int, report_id: int) -> str:
    """Get the renewal context of an applied correction report (read-only).

    Returns currentBaseVersionId / previousBaseVersionId / currentValue when the
    report can be renewed. A 409 means a precondition failed and the body names
    the reason (`code`); read the code, do not derive a status from it.
    """
    if employee_id <= 0 or report_id <= 0:
        return json.dumps({"status": "invalid_argument"})
    return f'/api/employees/{employee_id}/change-reports/{report_id}/renewal-context', "renewal-context"


@_simple_dual_tool
def workflow_change_followups(employee_id: int) -> str:
    """Read links between an employee's original and follow-up review claims.

    Follow-up claims and human reviews are not changes to employment facts.
    """
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}/change-followups", None


def _post_employment_evidence(raw: str, evidence_ids: list[int] | None) -> str:
    if evidence_ids is None:
        return raw
    value = json.loads(raw)
    if value.get('status') != 'ok':
        return raw
    rows = value.get('data')
    if not isinstance(rows, list) or any(not isinstance(row, dict) or type(row.get('id')) is not int for row in rows):
        return json.dumps({'status': 'upstream_error'})
    wanted = set(evidence_ids)
    return json.dumps({**value, 'data': [row for row in rows if row['id'] in wanted]}, ensure_ascii=False)


async def _a_workflow_employment_evidence(employee_id: int, evidence_ids: list[int] | None = None) -> str:
    if employee_id <= 0 or (evidence_ids is not None and (not evidence_ids or any(i <= 0 for i in evidence_ids))):
        return json.dumps({"status":"invalid_argument"})
    raw = await _aget(f"/api/employees/{employee_id}/employment-evidence")
    return _post_employment_evidence(raw, evidence_ids)


@_dual(_a_workflow_employment_evidence)
@tool
def workflow_employment_evidence(employee_id: int, evidence_ids: list[int] | None = None) -> str:
    """Read authorised employment materials, optionally limited to the supplied material IDs."""
    if employee_id <= 0 or (evidence_ids is not None and (not evidence_ids or any(i <= 0 for i in evidence_ids))):
        return json.dumps({"status":"invalid_argument"})
    return _post_employment_evidence(_get(f"/api/employees/{employee_id}/employment-evidence"), evidence_ids)


@_simple_dual_tool
def workflow_search_evidence(employee_id: int, query: str, limit: int = 5) -> str:
    """Search inside one employee's source materials; returns ranked snippets with offsets.

    Scope is the employee the caller is authorised for. An empty query returns nothing,
    so this cannot be used to dump the whole corpus.
    """
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    if not isinstance(query, str) or not query.strip() or len(query) > 300:
        return json.dumps({"status":"invalid_argument"})
    if type(limit) is not int or not 1 <= limit <= 20:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}/employment-evidence/search?" + urlencode({"q": query.strip(), "limit": limit}), "employment-evidence"


@_simple_dual_tool
def workflow_transfer_evidence(transfer_id: int) -> str:
    """Read fictional evidence attached to a transfer; linkage alone does not establish truth."""
    if transfer_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/transfer-requests/{transfer_id}/evidence", None


@_simple_dual_tool
def workflow_departments() -> str:
    """List departments (id, name) ordered by id.

    This is a reference list, not a scope grant: seeing a department says
    nothing about being allowed to read the employees in it.
    """
    return "/api/departments", "departments"


@_simple_dual_tool
def workflow_employees(limit: int = 20, before_id: int | None = None) -> str:
    """List employees by descending id, starting strictly below `before_id`.

    The cursor is exclusive: the employee whose id equals `before_id` is not
    returned, so paging forward cannot repeat the row already shown. `limit`
    outside 1..200 is refused by the service with 400 INVALID_PAGE; that refusal
    is forwarded so the boundary stays observable.
    """
    params = {"limit": limit}
    if before_id is not None:
        params["beforeId"] = before_id
    return "/api/employees?" + urlencode(params), "employees"


@_simple_dual_tool
def workflow_transfer(transfer_id: int) -> str:
    """Read one transfer request by numeric id.

    A 403 here does not prove the request is missing: authorisation resolves the
    owning employee before the controller runs, so an unknown id and an
    out-of-scope id both come back forbidden.
    """
    if transfer_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/transfer-requests/{transfer_id}", "transfer"


@_simple_dual_tool
def workflow_transfers(limit: int = 20, before_id: int | None = None,
                       status: str | None = None) -> str:
    """List the transfer requests this caller may see, newest id first.

    Visibility comes from the live account and reviewer assignments, never from
    the request: HR/admin see everything, an employee only their own, a reviewer
    only assigned employees. Same exclusive `before_id` cursor as employees. An
    unknown `status` is refused with 400 INVALID_STATUS.
    """
    params = {"limit": limit}
    if before_id is not None:
        params["beforeId"] = before_id
    if status is not None:
        params["status"] = status
    return "/api/transfer-requests?" + urlencode(params), "transfer-requests"


@_simple_dual_tool
def workflow_evidence(evidence_id: int) -> str:
    """Read one transfer attachment by numeric id.

    As with the transfer detail, 403 does not prove absence: the owning employee
    is resolved before the controller runs.
    """
    if evidence_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/evidence/{evidence_id}", "evidence"


@_simple_dual_tool
def workflow_change_conflicts(employee_id: int) -> str:
    """Deterministic conflict signals for every claim still waiting for review.

    Ordered by report id. A claim that already has a review is not listed here
    even if it still conflicts; use the per-claim tool for those.
    """
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}/change-conflicts", "change-conflicts"


@_simple_dual_tool
def workflow_report_conflicts(employee_id: int, report_id: int) -> str:
    """Conflict signals for one specific claim.

    Returns a single object, not a list. The claim must belong to that employee;
    a claim id under the wrong employee is refused, which is the point.
    """
    if employee_id <= 0 or report_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}/change-reports/{report_id}/conflicts", "conflicts"


@_simple_dual_tool
def workflow_fact_versions_at(employee_id: int, system_time: str) -> str:
    """Fact versions valid at a system time (ISO date-time, e.g. 2026-03-01T09:00:00).

    The window is half-open at both ends: systemFrom <= t and (systemTo is null
    or systemTo > t). This is the system-time axis, not the business
    validFrom/validTo axis -- a version can be the business truth for a date yet
    not be what the system believed at that moment.
    """
    if employee_id <= 0:
        return json.dumps({"status":"invalid_argument"})
    if not isinstance(system_time, str) or not system_time.strip():
        return json.dumps({"status":"invalid_argument"})
    return f"/api/employees/{employee_id}/fact-versions/at?" + urlencode({"systemTime": system_time.strip()}), "fact-versions-at"
