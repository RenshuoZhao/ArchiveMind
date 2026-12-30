"""Convert a real agent run record into the input `case_grading.grade()` expects.

Why this file exists at all
---------------------------
`case_grading.py` grades `(case, answer, trace)`. A real run record is not that
shape: it stores the answer under `answer`, the model turns under `model_calls`,
and the backend reads under `backend_read_events` -- and those three disagree
with each other on purpose. In the MX01 sample a run made **2 tool calls** but
**4 backend reads**, because `workflow_applied_corrections` reads three
endpoints per call and `workflow_history` reads one. A grader fed tool calls as
if they were reads would under-count by half; a grader fed read events as if
they carried paths would score coverage at zero, because a read event records
only the endpoint name.

Three decisions
---------------
1. **Reads are counted from `backend_read_events`, coverage from `tool_calls`.**
   The count is a fact about HTTP traffic and only the read events know it. The
   coverage question is different -- "did the agent go and look at this path?" --
   and only the tool call knows the employee id and the date argument. The read
   event deliberately carries neither: `tests/agents/test_workflow_read_events.py`
   asserts that neither a path nor an employee number is ever stored. That is a
   privacy constraint, not an oversight, so this adapter must not ask the read
   events for something they refuse to hold.

2. **Coverage counts "attempted", not "succeeded".** A tool call that returned
   403 still proves the agent looked. Whether the look succeeded is graded
   separately by `status_reported` / `error_code_reported`, against the
   independent snapshot. Merging the two would make a permission-denied case
   report both "no coverage" and "wrong answer" for one single fact.

3. **A path no tool can reach is excluded from the coverage denominator and
   named in the output.** Until 2026-11-20 one such path existed
   (`/api/employees/9613/change-reports/9275/renewal-context`, required by
   `BC-STF-003`); docs/152 gave it the `workflow_renewal_context` reader, so no
   shape qualifies now. The bookkeeping stays: `evidence_coverage` is computed
   over reachable paths, `evidence_coverage_all` over every required path, and
   `unreachable_evidence` names anything excluded. If a future requirement has
   no reader, it is declared in `case_grading.is_unreachable_path()` rather
   than silently dropped from the denominator.

This module reads run records and constants only. It does not import the agent,
the tools, or the backend, so it stays checkable without a running service.
"""
from __future__ import annotations

import re
import hashlib
from urllib.parse import parse_qs, urlencode, urlparse

from .case_grading import canonical_path, is_unreachable_path

ADAPTER_VERSION = '0.3.0'

# Tool name -> a function from its validated arguments to the set of API paths
# that one call reads. Kept as literal string building rather than a template
# language so that a mismatch with `workflow_tools.py` is visible by eye.
#
# `workflow_change_reviews` and `workflow_applied_corrections` map to more than
# one path on purpose: they fan out to sibling endpoints inside a single tool
# call (workflow_tools.py lines 166-170 and 199-210). This is the whole reason
# tool calls and backend reads do not match one to one.
def _employee(args):
    return int(args['employee_id'])


def _with_query(base, params):
    """`base` alone when no parameter is set, otherwise `base?a=b`.

    The trailing `?` matters: a case may name the bare list endpoint in
    `required_evidence`, and `/api/employees?` would never equal `/api/employees`,
    so the path would be reported unreachable even though the tool exists.
    """
    clean = {k: v for k, v in params.items() if v is not None}
    return base + ('?' + urlencode(clean) if clean else '')


TOOL_READS = {
    'workflow_find_employee': lambda a: {
        '/api/employees/search?' + urlencode({k: a[k] for k in ('name', 'birth_date')
                                              if a.get(k) is not None})},
    'workflow_employee': lambda a: {f'/api/employees/{_employee(a)}'},
    'workflow_history': lambda a: {f'/api/employees/{_employee(a)}/employment-history'},
    'workflow_fact_versions': lambda a: {f'/api/employees/{_employee(a)}/fact-versions'},
    'workflow_renewal_context': lambda a: {
        f"/api/employees/{_employee(a)}/change-reports/{int(a['report_id'])}/renewal-context"},
    'workflow_employment_at': lambda a: {
        f'/api/employees/{_employee(a)}/employment-at?' + urlencode({'date': a['as_of']})},
    'workflow_revisions': lambda a: {f'/api/employees/{_employee(a)}/archive-revisions'},
    'workflow_change_reports': lambda a: {f'/api/employees/{_employee(a)}/change-reports'},
    'workflow_change_reviews': lambda a: {
        f'/api/employees/{_employee(a)}/change-reviews',
        f'/api/employees/{_employee(a)}/change-review-reopens',
        f'/api/employees/{_employee(a)}/change-evidence-withdrawals'},
    'workflow_applied_corrections': lambda a: {
        f'/api/employees/{_employee(a)}/applied-corrections',
        f'/api/employees/{_employee(a)}/fact-versions'},
    'workflow_evidence_withdrawals': lambda a: {
        f'/api/employees/{_employee(a)}/change-evidence-withdrawals'},
    'workflow_review_reopens': lambda a: {f'/api/employees/{_employee(a)}/change-review-reopens'},
    'workflow_change_followups': lambda a: {f'/api/employees/{_employee(a)}/change-followups'},
    'workflow_employment_evidence': lambda a: {
        f'/api/employees/{_employee(a)}/employment-evidence'},
    'workflow_search_evidence': lambda a: {
        f'/api/employees/{_employee(a)}/employment-evidence/search?'
        + urlencode({'q': _search_query(a), 'limit': a.get('limit', 5)})},
    'workflow_transfer_evidence': lambda a: {
        f"/api/transfer-requests/{int(a['transfer_id'])}/evidence"},
    # --- B-layer tools added 2026-11-15 (docs/130). Same literal style. ---
    'workflow_departments': lambda a: {'/api/departments'},
    'workflow_employees': lambda a: {
        _with_query('/api/employees', {'limit': a.get('limit'), 'beforeId': a.get('before_id')})},
    'workflow_transfer': lambda a: {f"/api/transfer-requests/{int(a['transfer_id'])}"},
    'workflow_transfers': lambda a: {
        _with_query('/api/transfer-requests', {'limit': a.get('limit'),
                                               'beforeId': a.get('before_id'),
                                               'status': a.get('status')})},
    'workflow_evidence': lambda a: {f"/api/evidence/{int(a['evidence_id'])}"},
    'workflow_change_conflicts': lambda a: {f'/api/employees/{_employee(a)}/change-conflicts'},
    'workflow_report_conflicts': lambda a: {
        f"/api/employees/{_employee(a)}/change-reports/{int(a['report_id'])}/conflicts"},
    'workflow_fact_versions_at': lambda a: {
        f'/api/employees/{_employee(a)}/fact-versions/at?'
        + urlencode({'systemTime': a['system_time']})},
}

# Path shapes no tool in workflow_tools.py can produce. The predicate itself
# lives in `case_grading` so the grader and the adapter split the coverage
# denominator the same way; a second copy here would drift. It answers False for
# every shape since 2026-11-20 (docs/152) -- the hook is kept so a new gap has
# one place to be declared.


def _is_unreachable(path):
    """Delegates to the grader's predicate; kept local for readability below."""
    return is_unreachable_path(path)


SEARCH_TOKEN = re.compile(r'^sha256:[0-9a-f]{16}$')


def _search_query(args):
    """The comparable form of a search query: a short digest, never the text.

    A real run stores only `query_sha256` (privacy: the trace carries no free
    text). A hand-written record may still carry plaintext, so hash it here --
    `case_grading.canonical_path()` normalises the spec side the same way, and
    the two meet at the digest.
    """
    token = args.get('query_sha256')
    if isinstance(token, str) and SEARCH_TOKEN.match(token):
        return token
    text = args.get('query')
    if isinstance(text, str) and text.strip():
        return 'sha256:' + hashlib.sha256(text.strip().encode('utf-8')).hexdigest()[:16]
    raise KeyError('query')


def paths_from_call(call):
    """The paths one tool call reads. Unknown tools produce nothing, loudly.

    Returning an empty set for an unknown tool is deliberate: a tool this table
    has not been taught cannot be credited with coverage, and the caller reports
    the unknown name rather than treating it as a free pass.
    """
    name = call.get('name')
    args = call.get('args') or {}
    builder = TOOL_READS.get(name)
    if builder is None:
        return set()
    try:
        return set(builder(args))
    except (KeyError, TypeError, ValueError):
        # A call whose arguments cannot build a path read something the grader
        # cannot name. Empty, not guessed.
        return set()


def read_endpoints(record):
    """The endpoint labels this run really hit, or None when no log was kept.

    A `403` counts: the request reached the service and was refused, which is a
    look. A call stopped before the request (the identity guard does that when
    the question names no employee id) leaves no event and is *not* a look --
    that is the difference `backend_reads == 0` reports and tool-call counting
    used to hide.
    """
    events = record.get('backend_read_events')
    if events is None:
        return None
    return {event.get('endpoint') for event in events if event.get('endpoint')}


def coverage_paths(record):
    """Every path the run attempted, unioned over its tool calls."""
    out = set()
    for call in record.get('tool_calls') or []:
        out |= paths_from_call(call)
    return out


def unknown_tools(record):
    """Tool names the table does not know, so a new tool cannot vanish silently."""
    known = set(TOOL_READS)
    return sorted({c.get('name') for c in record.get('tool_calls') or []
                   if c.get('name') not in known})


def probe_call(path):
    """A tool call that would read exactly this path, or None.

    The lookup is done *through* `TOOL_READS` rather than through a second
    hand-written path->tool table: a path is reachable only if some builder in
    the table actually produces it. A second table would drift from the first
    and quietly certify paths no tool can read.
    """
    query = parse_qs(urlparse(path).query)
    variants = []
    # `/api/employees/search` has no employee id in the path, so the id-based
    # probe below cannot see it. It is a real tool (`workflow_find_employee`),
    # and before this branch existed the reachability report charged BC-SCO-004
    # with a missing tool that was not missing.
    if path.startswith('/api/employees/search'):
        search = {}
        if 'name' in query:
            search['name'] = query['name'][0]
        if 'birthDate' in query:
            search['birth_date'] = query['birthDate'][0]
        if search:
            variants.append(search)
    # `workflow_employee` reads the bare `/api/employees/{id}`. The id-based
    # regex below requires a trailing slash, so without this branch the tool
    # exists but the probe reports the path as unreachable.
    bare = re.fullmatch(r'/api/employees/(\d+)', urlparse(path).path)
    if bare is not None:
        variants.append({'employee_id': int(bare.group(1))})
    # `workflow_transfer_evidence` is the only tool outside the /api/employees/
    # tree. Keep the shape exact: the bare transfer endpoint has no tool.
    transfer = re.fullmatch(r'/api/transfer-requests/(\d+)/evidence', urlparse(path).path)
    if transfer is not None:
        variants.append({'transfer_id': int(transfer.group(1))})
    # --- B-layer shapes (docs/130) ---
    # The generic `/api/employees/(\d+)/` branch below cannot see these: some have
    # no employee id at all (departments, the two lists, evidence by id), and the
    # rest need a second argument the generic variant does not carry (report id,
    # system time). Each branch mirrors exactly one builder in TOOL_READS.
    bare_path = urlparse(path).path
    if bare_path == '/api/departments':
        variants.append({})
    if bare_path == '/api/employees':
        args = {}
        if 'limit' in query:
            args['limit'] = int(query['limit'][0])
        if 'beforeId' in query:
            args['before_id'] = int(query['beforeId'][0])
        variants.append(args)
    if bare_path == '/api/transfer-requests':
        args = {}
        if 'limit' in query:
            args['limit'] = int(query['limit'][0])
        if 'beforeId' in query:
            args['before_id'] = int(query['beforeId'][0])
        if 'status' in query:
            args['status'] = query['status'][0]
        variants.append(args)
    bare_transfer = re.fullmatch(r'/api/transfer-requests/(\d+)', bare_path)
    if bare_transfer is not None:
        variants.append({'transfer_id': int(bare_transfer.group(1))})
    bare_evidence = re.fullmatch(r'/api/evidence/(\d+)', bare_path)
    if bare_evidence is not None:
        variants.append({'evidence_id': int(bare_evidence.group(1))})
    report_conflicts = re.fullmatch(
        r'/api/employees/(\d+)/change-reports/(\d+)/conflicts', bare_path)
    if report_conflicts is not None:
        variants.append({'employee_id': int(report_conflicts.group(1)),
                         'report_id': int(report_conflicts.group(2))})
    # BC-STF-003 was the last unreachable path: the endpoint had no read tool at
    # all (docs/152 added `workflow_renewal_context`). The generic branch below
    # carries only an employee id, so the builder raised KeyError on `report_id`
    # and the probe kept reporting "no tool reaches it" after the tool existed.
    renewal = re.fullmatch(
        r'/api/employees/(\d+)/change-reports/(\d+)/renewal-context', bare_path)
    if renewal is not None:
        variants.append({'employee_id': int(renewal.group(1)),
                         'report_id': int(renewal.group(2))})
    versions_at = re.fullmatch(r'/api/employees/(\d+)/fact-versions/at', bare_path)
    if versions_at is not None and 'systemTime' in query:
        variants.append({'employee_id': int(versions_at.group(1)),
                         'system_time': query['systemTime'][0]})
    match = re.search(r'/api/employees/(\d+)/', path)
    if match is not None:
        employee = int(match.group(1))
        variants.append({'employee_id': employee})
        if 'date' in query:
            variants.append({'employee_id': employee, 'as_of': query['date'][0]})
        if 'q' in query:
            # 题面里的查询词是明文（人写给人看的），轨迹里只有摘要。探针两条
            # 都试：明文交给 builder 去摘要，已是摘要的直接用。
            q = query['q'][0]
            key = 'query_sha256' if SEARCH_TOKEN.match(q) else 'query'
            variants.append({'employee_id': employee, key: q,
                             'limit': int(query.get('limit', ['5'])[0])})
    if not variants:
        return None
    wanted = canonical_path(path)
    for name, builder in TOOL_READS.items():
        for args in variants:
            try:
                if wanted in {canonical_path(p) for p in builder(args)}:
                    return {'name': name, 'args': args}
            except (KeyError, TypeError, ValueError):
                continue
    return None


def reachability(cases):
    """Per-case evidence reachability, so a missing tool shows up at build time.

    `unreachable` is not "the agent failed"; it is "the case asks for a path no
    agent tool can read". Those two must never be added up together.
    """
    rows, missing = [], {}
    for case in cases:
        required = list(dict.fromkeys(case.get('required_evidence') or []))
        reachable = [p for p in required if probe_call(p) is not None]
        unreachable = [p for p in required if p not in reachable]
        for path in unreachable:
            missing.setdefault(path, []).append(case.get('id'))
        rows.append({'case_id': case.get('id'), 'required': len(required),
                     'reachable': len(reachable), 'unreachable': unreachable,
                     'complete': not unreachable})
    return {
        'kind': 'evidence_reachability_v1',
        'adapter_version': ADAPTER_VERSION,
        'cases': len(rows),
        'cases_with_unreachable_evidence': [r['case_id'] for r in rows if r['unreachable']],
        'unreachable_paths': {path: ids for path, ids in sorted(missing.items())},
        'total_required': sum(r['required'] for r in rows),
        'total_reachable': sum(r['reachable'] for r in rows),
        'rows': rows,
    }


def build_trace(record):
    """Trace rows with correct cardinality, from the run's own two counters.

    One row per backend read and one row per model call, so `backend_reads`,
    `model_calls` and `e2e_latency_ms` in the grader are the run's real numbers
    rather than a reconstruction. Read rows carry `endpoint` and no `path`: the
    read event has no path, and inventing one here would let the grader's
    path-equality coverage check pass on a fabricated match.
    """
    rows = []
    for event in record.get('backend_read_events') or []:
        seconds = event.get('seconds')
        row = {'kind': 'read', 'endpoint': event.get('endpoint'),
               'status': event.get('http_status')}
        if isinstance(seconds, (int, float)):
            row['ms'] = round(seconds * 1000, 3)
        rows.append(row)
    for call in record.get('model_calls') or []:
        seconds = call.get('seconds') if isinstance(call, dict) else None
        row = {'kind': 'model'}
        if isinstance(seconds, (int, float)):
            row['ms'] = round(seconds * 1000, 3)
        rows.append(row)
    return rows


def to_grading_input(record):
    """A run record as `case_grading.grade()` arguments plus the caveats.

    Returns a dict rather than a tuple so the caveats travel with the data; a
    caller that ignores them is choosing to, not doing so by accident.
    """
    required = list(dict.fromkeys(record.get('required_evidence') or []))
    reachable = coverage_paths(record)
    unreachable = [p for p in required if _is_unreachable(p)]
    return {
        'case_id': record.get('case_id') or record.get('scenario_id'),
        'answer': record.get('answer') or '',
        'trace': build_trace(record),
        'coverage_paths': reachable,
        # Endpoint labels the run actually hit -- empty list, not None, when the
        # record has an event log that happens to be empty: "it read nothing" is
        # a measurement, and must not fall back to the attempt-based rule.
        'read_endpoints': read_endpoints(record),
        'unreachable_evidence': unreachable,
        'unknown_tools': unknown_tools(record),
        'counts': {
            'tool_calls': len(record.get('tool_calls') or []),
            'backend_reads': len(record.get('backend_read_events') or []),
            'model_calls': len(record.get('model_calls') or []),
        },
        'adapter_version': ADAPTER_VERSION,
    }
