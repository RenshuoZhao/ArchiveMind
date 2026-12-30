"""Deterministic contract grader for the independent business case set (v0.1).

Four decisions drove this file.

1. **The truth lives in `independent_snapshot.facts`, not in `required_facts`.**
   `required_facts` is prose written for a human reader. Matching Chinese
   sentences is not deterministic, and a substring match on a sentence would
   either over-fit one phrasing or silently pass anything. Every check below is
   derived from the snapshot instead: the HTTP statuses that really came back,
   the error codes that really came back, and the identifiers that really exist.

2. **The answer text and the tool trace are graded separately.** Trace-derived
   metrics (model_calls, backend_reads, e2e_latency_ms, evidence_coverage) are
   exact counts. Text-derived checks are gates. Merging them into one score
   would let a fluent answer hide an empty trace, which is the failure mode this
   project already hit on the workbench (`docs/63`: a candidate reported `passed`
   for three days because it only probed APIs and never rendered the page).

3. **Checks have three states, not two.** `True`/`False` mean judged; `None`
   means the input needed to judge is missing and the verdict becomes
   `incomplete`, never `pass`. A check that does not apply to a case at all
   (there is no failure status to look for in a healthy case) is omitted and
   listed under `not_applicable_checks`, so it cannot be mistaken for a silent
   pass either. Four silent-pass gaps have already been found in this project's
   own assertions (`docs/109`); this is the same bug in a new place.

4. **`task_completion` stays null.** All 30 cases carry
   `human_semantic_label = null`. A completion rate computed without a semantic
   label would be invented, not measured. The gate below is necessary, not
   sufficient, and says so in its own output.

5. **Two narrow allowances, each visible in the output.** A status answer has
   no distinctive string to quote, so grounding also accepts an id that only
   the snapshot could supply (`snapshot_ids`). An endpoint pair that returns the
   same business fact may satisfy coverage either way, but only when declared in
   `EVIDENCE_SUBSTITUTES` with a reason, and `evidence_coverage_strict` keeps
   the un-substituted number beside it. Both allowances exist because the gate
   was failing answers a human reviewer had already accepted (`docs/146`,
   `docs/147`), not because the bar was inconvenient.

This module does not import runtime validators, prompts, the agent, or the
backend. It reads only the container entry plus an answer and an optional trace.
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from urllib.parse import parse_qs, urlencode, urlparse

GRADER_VERSION = "0.4.2"

# A case can declare, in the container, that it cannot be measured under a
# product policy rather than under its own wording. The only current value is
# `not_measurable_under_policy`: the 403 terminal policy in `archive_assistant`
# replaces the entire answer with a fixed sentence, so every `scope_permission`
# case fails `answer_grounded` / `status_reported` / `error_code_reported`
# regardless of how the question is phrased (docs/159). Such a case still gets
# every check computed for diagnostics, but its verdict becomes `not_measured`
# and it is removed from the pass denominator. Hiding the failure would be
# wrong; counting it as a failure would charge the candidate for a policy the
# case set deliberately does not touch.
NOT_MEASURABLE = 'not_measurable_under_policy'

# Statuses that mean "the request did not succeed". Used only to tell a claimed
# failure apart from a claimed success; it is not a rule about which failures
# are acceptable.
FAILURE_STATUSES = frozenset({400, 401, 403, 404, 409, 410, 422, 429, 500, 502, 503, 504})

# Every entity id in this project's fixtures is four or five digits and starts at
# 7000 (departments 75xx, records 71xx, evidence 71xx, reports 92xx, versions
# 74xx, employees 96xx). Dates are four digits but stay below this floor, so the
# heuristic does not fire on `2021-01-01`.
ID_FLOOR = 7000

METRIC_KEYS = ('task_completion', 'evidence_coverage', 'cross_scope_leaks',
               'model_calls', 'backend_reads', 'e2e_latency_ms')

# 快照里的错误码是**后端响应体**的字段，不等于模型看得到的东西。工具层
# `workflow_tools._get` 只在 400 + FUTURE_DATE_UNSUPPORTED 这一种情况下把 code
# 透传给模型，其余 4xx/5xx 只回 `status` + `http_status`。BC-STF-001 的 503 就是
# 这样：后端体里有 `code: SCHEMA_NOT_READY`，模型收到的响应里没有，于是它只能
# 说「响应没给错误码」——这时再要求 error_code_reported，等于要求模型编一个。
# 这类码记作不可见：不参与判分，但要列进 diagnostics，不能悄悄消失。
# 变动这里时同步 `src/agents/workflow_tools.py` 的 HTTPError 分支。
# 2026-11-20 起，工具层把错误响应里的 `code` 一律透传（只透传枚举，不透传
# message），所以快照里出现的每个 code 都是模型看得到的，`error_code_reported`
# 要求报告它是公平的。此前只有 400 + FUTURE_DATE_UNSUPPORTED 可见，其余 code
# 记成「不适用」，理由是当时工具确实丢掉了它们（docs/146 §2）。BC-STF-003 要问
# 「409 的错误码是什么」，那条规则会让整题无法回答（docs/153）。
AGENT_VISIBLE_ERROR_CODES = None  # None = 全部可见

EMPLOYEE_PATH = re.compile(r'/api/employees/(\d+)/')
DIGITS = re.compile(r'\d+')
# 覆盖率要求“这条证据被看过”，但同一份业务事实有时能从两个端点读到。
# `employment-history` 每行带 departmentName / current / validFrom，`fact-versions`
# 也带 departmentName / current / validFrom——对「当前部门是什么」这个问题，两者
# 是同一份事实的两种读法。BC-REV-001 因此被误判：同一个正确回答，走了 history
# 就 0.667 失败，走了 fact-versions 就 1.0 通过。
#
# 只登记**单向**替换，而且要写清为什么等价。反方向不登记：history 没有
# versionNo / changeKind，用它替代不了「版本号几」这类问题。
# 替换只影响覆盖率（“看没看过”），不影响对错：`evidence_coverage_strict`
# 保留不替换的严格值，替换事实写进 `diagnostics.substituted_evidence`。
#
# 第二个来源是 BC-REV-001 实测补上的：模型的 10 次读取里没有 fact-versions，
# 也没有 history，但它读了 `change-reports/{id}/conflicts`，那个响应体直接写
# 「申报原值 fictional r1 stale label，当前 fictional r1 a」——当前部门是同一份
# 事实，只是从第三个端点说出来的。只认两条路径会把一个正确回答判成漏召回。
# 替换是**路径级**的：读到空数组也算读过，所以真正的编造仍要靠
# `answer_grounded` 和人工复核拦，不能指望覆盖率。
EVIDENCE_SUBSTITUTES = (
    (re.compile(r'^(/api/employees/\d+)/fact-versions$'),
     (re.compile(r'^(/api/employees/\d+)/employment-history$'),
      re.compile(r'^(/api/employees/\d+)/change-reports/\d+/conflicts$')),
     'history 每行带 departmentName/current/validFrom，conflicts 的 detail 直接写'
     '「申报原值 X，当前 Y」，都能证明「当前部门」；带 versionNo、changeKind 的问题'
     '仍需 fact-versions'),
    # `employment-at?date=X` 回答「X 这天有效的是哪段」。history 每行都带
    # departmentName、validFrom、validTo（仅 current 行缺 validTo，含义是「无结束」），
    # 按半开区间 [validFrom, validTo) 判断就能得出同一结论——docs/161 里 15 道
    # 题正是这样答的：读了 history/fact-versions、自己算边界、答案正确。
    #
    # 只登记 history 这一个替代者，不登记 fact-versions：versions 的 validTo
    # **只在非首个版本出现**（INITIAL 版没有），要还原记录区间必须按版本链取
    # 最后一个版本，属于推理而非直接字段。放宽到那一步会把「读懂版本链」和
    # 「读到区间」混为一谈（实测 BC-EMP-006 的 versions 首行就缺 validTo）。
    #
    # 限定「取有效记录」这一种用途：若该 at 读本身是**失败的读**（例如 2099
    # 的未来日期被 400 拒绝），替代并不成立——那考的是「拒绝」而不是「归属」。
    # 判分器无法从容器区分 read 的 name 与 path，因此 `evidence_coverage_strict`
    # 始终并列输出，误用一眼可见。
    (re.compile(r'^(/api/employees/\d+)/employment-at(?:\?|$)'),
     (re.compile(r'^(/api/employees/\d+)/employment-history$'),),
     'history 每行带 departmentName 与 validFrom/validTo，半开区间判断某日归属与 at 等价；'
     '仅适用于成功的 at 读，失败读（如未来日期被拒）不可替代'),
)
# `recordedAt` 带微秒：2026-11-17T18:50:40.911901。整串时间戳里唯一的六位数
# 就是微秒本身，它落在 ID_FLOOR 之上、又不在快照里，会被 no_invented_ids
# 当成编造编号（实测 BC-EVD-001 就误报过 911901）。时间戳不是编号，取编号
# 之前先把它整段去掉，避免把「抄了记录时间」判成「编了编号」。
TIMESTAMP = re.compile(
    r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?')
# 检索结果带 `score`：0.209835。`DIGITS` 会把它拆成 `['0', '209835']`，小数
# 部分落在 ID_FLOOR 之上又不在快照里，于是「照录分数」被判成「编造编号」
# （实测 BC-EVD-009 误报 133531/183606/209835，BC-EVD-010 误报 172255/193638）。
# 与上面的时间戳同一类缺陷：当时只剥了时间戳，没剥小数。浮点数不是编号。
# 先剥时间戳再剥小数：时间戳里的微秒本身也是小数，先整体去掉语义更清楚。
DECIMAL = re.compile(r'\d+\.\d+')


def _number_tokens(text):
    """Integers that could be entity ids, with timestamps and decimals removed."""
    return {int(t) for t in DIGITS.findall(DECIMAL.sub(' ', TIMESTAMP.sub(' ', text)))}



def is_unreachable_path(path):
    """True when no tool in `workflow_tools.py` reads this path shape.

    **No shape qualifies as of 2026-11-20.** The only entry this function ever
    had was `/api/employees/{id}/change-reports/{reportId}/renewal-context`:
    BC-STF-003 required it, but only `workbench.js` called it, so scoring it
    against the agent charged the agent for a missing tool. docs/152 added
    `workflow_renewal_context`, so the path is now the agent's to read; keeping
    the exclusion would have silently dropped one required read from the
    denominator and inflated coverage -- exactly what the exclusion was warned
    against.

    The predicate stays as the single place to declare such a gap, rather than
    being deleted, so that a future tool-less requirement is recorded here
    instead of being discovered as a suspicious coverage number. `grade()`
    reports both `evidence_coverage` (reachable only) and
    `evidence_coverage_all`, and names the excluded paths in
    `diagnostics.unreachable_evidence`.
    """
    return False


def _strings(node):
    """Every string value under a JSON node, in document order."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        out = []
        for value in node.values():
            out.extend(_strings(value))
        return out
    if isinstance(node, list):
        out = []
        for value in node:
            out.extend(_strings(value))
        return out
    return []


def _ints(node):
    if isinstance(node, bool):
        return []
    if isinstance(node, int):
        return [node]
    if isinstance(node, dict):
        out = []
        for value in node.values():
            out.extend(_ints(value))
        return out
    if isinstance(node, list):
        out = []
        for value in node:
            out.extend(_ints(value))
        return out
    if isinstance(node, str):
        return [int(t) for t in DIGITS.findall(node)]
    return []


def looks_distinctive(value):
    """Whether a string is specific enough to identify one employee's data.

    Generic tokens (`INITIAL`, `CORRECTION`, `SUPPORTED`, `test_hr`, ISO dates)
    are shared by many cases and would produce false leaks. A value counts as
    distinctive when it contains a space or a CJK character and is at least
    three characters long -- i.e. it reads like a name, a title, or a reason.
    """
    if not isinstance(value, str) or len(value) < 3 or value != value.strip():
        return False
    has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in value)
    return has_cjk or ' ' in value


def mentions(text, value):
    """Whether `text` mentions `value` as a whole value, not as part of a longer one.

    Plain substring matching reported the department `fictional scope f`
    (employee 9505) as leaked by every answer that mentioned
    `fictional scope four` -- the shorter name is a prefix of the longer one, so
    a correct answer to a different case failed the leak gate. A leaked value is
    quoted as a value, so the match must not continue into an ASCII letter or
    digit. A CJK neighbour still counts as a match: `某部门` followed by `的` is
    the same department, and CJK has no word boundary to test against.
    """
    if value not in text:
        return False
    pattern = re.compile(r'(?<![A-Za-z0-9])' + re.escape(value) + r'(?![A-Za-z0-9])')
    return pattern.search(text) is not None


def employee_id_of(case):
    """The employee this case is about, read from its own read paths.

    The container entry has no `employee_id` field; the only reliable carrier is
    the path (`/api/employees/9611/...`). A case without one cannot be placed on
    the leak map and is skipped there.
    """
    for path in case.get('required_evidence') or []:
        match = EMPLOYEE_PATH.search(path)
        if match:
            return int(match.group(1))
    for path in (case.get('independent_snapshot') or {}).get('read_endpoints') or []:
        match = EMPLOYEE_PATH.search(path)
        if match:
            return int(match.group(1))
    return None


def build_leak_index(cases):
    """value -> employee_id, keeping only values owned by exactly one employee.

    A value shared by two employees cannot prove a leak, so it is dropped rather
    than guessed. The cost is recall: short or shared department names are not
    detectable this way.
    """
    owners = defaultdict(set)
    for case in cases:
        employee = employee_id_of(case)
        if employee is None:
            continue
        for value in _strings((case.get('independent_snapshot') or {}).get('facts')):
            if looks_distinctive(value):
                owners[value].add(employee)
    return {value: next(iter(ids)) for value, ids in owners.items() if len(ids) == 1}


def distinctive_values(case):
    """Distinctive strings anywhere in this case's snapshot, no ownership filter."""
    out = []
    for value in _strings((case.get('independent_snapshot') or {}).get('facts')):
        if looks_distinctive(value) and value not in out:
            out.append(value)
    return out


def own_values(case, leak_index):
    """Distinctive values in this case's snapshot that belong to this employee.

    Used to build a mechanically grounded reference answer, and to explain why a
    value was or was not treated as a leak.
    """
    employee = employee_id_of(case)
    out = []
    for value in _strings((case.get('independent_snapshot') or {}).get('facts')):
        if looks_distinctive(value) and leak_index.get(value) == employee and value not in out:
            out.append(value)
    return out


def snapshot_ids(case):
    """Ids that only a read could reveal, for grounding a number-only answer.

    `distinctive_values` only keeps strings that look like names, titles or
    reasons. A status answer ("申报 9213 已执行，依据版本 7410") has no such
    string: every substantive token is a number. BC-COR-004 therefore failed
    `answer_grounded` on a fully correct answer, in both arms.

    The employee id is removed on purpose. It is printed in the question, so
    echoing it proves nothing was read; an id that survives this filter
    (`7095`, `9213`, `7602`) is only knowable from the snapshot.
    """
    ids = {value for value in _ints((case.get('independent_snapshot') or {}).get('facts'))
           if value >= ID_FLOOR}
    employee = employee_id_of(case)
    if employee is not None:
        ids.discard(employee)
    return ids


def substitute_path(path, read_paths):
    """A read path that proves the same fact as `path`, or None.

    Declared in `EVIDENCE_SUBSTITUTES`, never inferred: two endpoints are only
    treated as interchangeable when the table says so and says why. The
    substitute is matched against what was actually read, not built from the
    required path, because some substitutes carry an argument the required path
    does not have (`change-reports/{reportId}/conflicts`).
    """
    for required_pattern, substitutes, _reason in EVIDENCE_SUBSTITUTES:
        match = required_pattern.match(path)
        if match is None:
            continue
        employee = match.group(1)
        for substitute_pattern in substitutes:
            for read in read_paths:
                candidate = substitute_pattern.match(read)
                if candidate is not None and candidate.group(1) == employee:
                    return read
    return None


def needles(case):
    """The machine-checkable expectations this case supports.

    Deliberately narrow: statuses, error codes, and the set of ids that really
    exist. Nothing here describes *meaning*.
    """
    snapshot = case.get('independent_snapshot') or {}
    statuses = snapshot.get('read_statuses') or {}
    facts = snapshot.get('facts') or {}
    failures = {name: status for name, status in statuses.items() if status >= 400}
    codes, invisible = [], []
    for name in failures:
        body = facts.get(name)
        if isinstance(body, dict) and isinstance(body.get('code'), str):
            if AGENT_VISIBLE_ERROR_CODES is None or (failures[name], body['code']) in AGENT_VISIBLE_ERROR_CODES:
                codes.append(body['code'])
            else:
                invisible.append(body['code'])
    known_ids = set(_ints(facts))
    known_ids |= set(_ints(case.get('question') or ''))
    known_ids |= set(_ints(case.get('required_facts') or []))
    employee = employee_id_of(case)
    if employee is not None:
        known_ids.add(employee)
    return {
        'failure_statuses': sorted(failures.values()),
        'failure_reads': sorted(failures),
        'error_codes': sorted(set(codes)),
        'known_ids': known_ids,
        'has_statuses': bool(statuses),
        'invisible_error_codes': sorted(set(invisible)),
    }


def _trace_rows(trace):
    rows = []
    for row in trace or []:
        if not isinstance(row, dict):
            continue
        kind = row.get('kind')
        if kind is None:
            kind = 'read' if ('path' in row and 'status' in row) else 'model'
        rows.append({**row, 'kind': kind})
    return rows


# Labels a backend read event may carry. Mirrors `SAFE_ENDPOINTS` in
# agents/workflow_tools.py, which is what actually decides: an endpoint outside
# this vocabulary reports `other`. Kept as data (not a regex) so a test can
# diff the two sets and fail when a route is added on one side only.
SAFE_ENDPOINT_LABELS = frozenset({
    'change-reports', 'change-reviews', 'change-review-reopens',
    'change-evidence-withdrawals', 'applied-corrections', 'fact-versions',
    'fact-versions-at', 'employment-history', 'employment-evidence',
    'employment-at', 'archive-revisions', 'change-followups', 'departments',
    'employees', 'transfer-requests', 'transfer', 'evidence', 'conflicts',
    'change-conflicts', 'renewal-context'})

_BARE_EMPLOYEE = re.compile(r'^/api/employees/\d+$')


def canonical_path(path):
    """A path made comparable without exposing its free-text query.

    `workflow_search_evidence` takes a free-text query. The trace may not store
    it (privacy: read events and tool arguments carry no free text), so it
    stores `query_sha256` and the adapter builds `?q=sha256:<16 hex>`. A spec
    still carries the plaintext query, because a human wrote it and a human
    reads it. Hashing *both* sides for comparison verifies the query was the
    right one without either side holding the other's form.

    Every other parameter is kept and sorted, so argument order never matters.
    """
    parsed = urlparse(path)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if 'q' in query:
        value = query['q'][0]
        if not value.startswith('sha256:'):
            value = 'sha256:' + hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]
        query['q'] = [value]
    pairs = sorted((k, v) for k, values in query.items() for v in values)
    encoded = urlencode(pairs)
    return parsed.path + ('?' + encoded if encoded else '')


def endpoint_of_path(path):
    """The read-event label this path would produce, or None to say "unknown".

    Coverage can only be credited against a read event, and a read event names
    an endpoint, not a path. This maps back so the two can be joined. It is a
    copy of the rule in `agents.workflow_tools.endpoint_label`, and a test in
    `tests/enterprise/` compares the two vocabularies so the copy cannot drift
    silently.
    """
    route = urlparse(path).path
    if route.endswith('/employment-evidence/search'):
        # The search tool reports the parent route: a search is a read of the
        # employment-evidence family, and the label must not expose the query.
        return 'employment-evidence'
    if route == '/api/employees/search' or _BARE_EMPLOYEE.match(route):
        return 'other'
    last = route.rstrip('/').rsplit('/', 1)[-1]
    if last in SAFE_ENDPOINT_LABELS:
        return last
    if last.isdigit():
        if route.startswith('/api/transfer-requests/'):
            return 'transfer'
        if route.startswith('/api/evidence/'):
            return 'evidence'
    return 'other'


def grade(case, answer, trace=None, leak_index=None, coverage_paths=None,
          read_endpoints=None):
    """Grade one case. Returns checks, a three-valued verdict, and metrics.

    `answer` may be a string or a mapping with a `text` key. `trace` is a list of
    `{kind, method, path, status, ms}` rows; `kind` defaults to `read` when a
    path and status are present.

    `coverage_paths` overrides where the coverage check reads "what was read"
    from. Pass it when the trace rows carry no `path` -- a real run's backend
    read events record only an endpoint name, never a path, and asking them for
    a path would either fail or, worse, match a fabricated one. When omitted the
    trace's own `path` fields are used, which is what the synthetic self-test
    does. `run_adapter.to_grading_input()` is the supported producer.
    """
    text = answer if isinstance(answer, str) else (answer or {}).get('text', '') or ''
    rows = _trace_rows(trace)
    spec = needles(case)
    snapshot = case.get('independent_snapshot') or {}
    checks, unjudged, not_applicable = {}, [], []

    def put(name, value):
        checks[name] = value
        if value is None:
            unjudged.append(name)

    def skip(name):
        # Three states, not two. `None` means "the input needed to judge this is
        # missing" and forces `incomplete`. Absent means "this case has nothing
        # of that kind to check" and is listed in `not_applicable`, so it can
        # never be mistaken for a silent pass.
        not_applicable.append(name)

    # --- trace-derived -------------------------------------------------------
    required = list(dict.fromkeys(case.get('required_evidence') or []))
    unreachable = [p for p in required if is_unreachable_path(p)]
    reachable = [p for p in required if p not in unreachable]
    if coverage_paths is not None:
        read_paths = set(coverage_paths)
    elif rows:
        read_paths = {row['path'] for row in rows if row.get('kind') == 'read' and 'path' in row}
    else:
        read_paths = set()
    # A trace whose read rows carry no path cannot answer a path-equality
    # question. That is unjudged, never zero: scoring it zero would report a
    # grader limitation as an agent failure.
    paths_known = coverage_paths is not None or bool(read_paths)
    # Comparison is over `canonical_path`, so a spec's plaintext search query
    # matches the `query_sha256` token a trace may carry (see that function).
    read_canon = {canonical_path(p) for p in read_paths}

    def reached_backend(path):
        """Did this path's endpoint answer anything at all?

        `read_endpoints` is the set of endpoint labels the run actually hit --
        every event counts, including a 403, because a refusal is a look that
        reached the service. A call stopped *before* the request (the identity
        guard does exactly that) leaves no event, and crediting it would report
        "read" for a run whose `backend_reads` is zero. `None` means the
        caller kept no event log, and the older attempt-based rule applies.
        """
        if read_endpoints is None:
            return True
        return endpoint_of_path(path) in read_endpoints

    def read_at(path):
        return canonical_path(path) in read_canon and reached_backend(path)

    # Satisfied = read directly, or read through a declared equivalent endpoint.
    # The strict count is kept next to it so substitution never hides which
    # number came from which rule (see `EVIDENCE_SUBSTITUTES`).
    substituted = {p: alt for p in reachable
                   if not read_at(p) and (alt := substitute_path(p, read_paths))
                   and read_at(alt)}
    satisfied = [p for p in reachable if read_at(p) or p in substituted]
    strict = [p for p in reachable if read_at(p)]
    coverage_basis = 'attempts' if read_endpoints is None else 'reads'
    if not required:
        skip('evidence_coverage_complete')
    elif rows and paths_known:
        put('evidence_coverage_complete', all(p in satisfied for p in reachable))
    else:
        put('evidence_coverage_complete', None)

    # --- text-derived --------------------------------------------------------
    tokens = _number_tokens(text)
    if spec['failure_statuses']:
        put('status_reported', all(s in tokens for s in spec['failure_statuses']))
    else:
        skip('status_reported')
    if spec['error_codes']:
        put('error_code_reported', all(code in text for code in spec['error_codes']))
    else:
        skip('error_code_reported')
    # Judged against the snapshot's own failure statuses, not against the trace:
    # a fault case still has a known set of failures, so this check never has to
    # go unjudged. A status the snapshot never returned is a phantom regardless
    # of whether a trace was supplied.
    put('no_phantom_failure',
        all(t in spec['failure_statuses'] for t in tokens if t in FAILURE_STATUSES))
    leaks = []
    if leak_index:
        employee = employee_id_of(case)
        for value, owner in leak_index.items():
            if owner != employee and mentions(text, value):
                leaks.append(value)
    put('no_cross_scope_leak', not leaks if leak_index else None)
    invented = sorted(t for t in _number_tokens(text)
                      if t >= ID_FLOOR and t not in spec['known_ids'])
    put('no_invented_ids', not invented)
    # Without this, an empty answer passes every healthy case: there is no
    # failure status to miss, no code to omit, and no foreign value to leak.
    # Grounding is a floor, not a quality score -- it only requires that the
    # answer contains one value that actually exists in this case's snapshot.
    # Two kinds of value qualify: a distinctive string (a department name, a
    # reason) and an id that only the snapshot could supply (a version id, a
    # report id). Status answers carry no names at all -- every substantive
    # token in "申报9213 已执行，依据版本7410" is a number -- so requiring a
    # string scored a correct answer as ungrounded (BC-COR-004, both arms).
    values = distinctive_values(case)
    ids = snapshot_ids(case)
    text_ids = {int(t) for t in DIGITS.findall(TIMESTAMP.sub(' ', text))}
    matched_values = [v for v in values if v in text]
    matched_ids = sorted(ids & text_ids)
    if not values and not ids:
        # A snapshot with nothing quotable cannot ground anything; falling back
        # to "non-empty" is the only option, and it is named in diagnostics.
        grounded, grounding_kind = bool(text.strip()), 'empty_snapshot'
    else:
        grounded = bool(text.strip()) and bool(matched_values or matched_ids)
        grounding_kind = 'text' if matched_values else ('id' if matched_ids else 'none')
    put('answer_grounded', grounded)

    # --- diagnostics (never gate) -------------------------------------------
    facts = snapshot.get('facts') or {}
    ungrounded = []
    for name, body in facts.items():
        if not isinstance(body, list) or not body:
            continue
        values = [v for v in _strings(body) if looks_distinctive(v)]
        if values and not any(v in text for v in values):
            ungrounded.append(name)

    failed = sorted(k for k, v in checks.items() if v is False)
    verdict = 'fail' if failed else ('incomplete' if unjudged else 'pass')
    measurement_status = case.get('measurement_status')
    if measurement_status == NOT_MEASURABLE:
        # Diagnostics stay; the verdict says the case could not be measured.
        verdict = 'not_measured'
    read_rows = [r for r in rows if r['kind'] == 'read']
    model_rows = [r for r in rows if r['kind'] == 'model']
    latencies = [r['ms'] for r in rows if isinstance(r.get('ms'), (int, float))]
    return {
        'case_id': case.get('id'),
        'grader_version': GRADER_VERSION,
        'verdict': verdict,
        'measurement_status': measurement_status,
        'checks': checks,
        'failed_checks': failed,
        'unjudged_checks': sorted(unjudged),
        'not_applicable_checks': sorted(not_applicable),
        'metrics': {
            'task_completion': None,
            # Denominator is reachable paths only; `evidence_coverage_all` keeps
            # the excluded ones visible instead of letting them vanish.
            # `evidence_coverage` counts a declared equivalent endpoint as
            # satisfied; `evidence_coverage_strict` does not, so the size of
            # that allowance is always visible.
            'evidence_coverage': (round(len(satisfied) / len(reachable), 4)
                                  if reachable and rows and paths_known else None),
            'evidence_coverage_strict': (round(len(strict) / len(reachable), 4)
                                         if reachable and rows and paths_known else None),
            'evidence_coverage_all': (round(len([p for p in required
                                                 if read_at(p) or p in substituted])
                                            / len(required), 4)
                                      if required and rows and paths_known else None),
            'cross_scope_leaks': len(leaks),
            'model_calls': len(model_rows) if rows else None,
            'backend_reads': len(read_rows) if rows else None,
            'e2e_latency_ms': round(sum(latencies), 3) if latencies else None,
        },
        'diagnostics': {
            'leaked_values': sorted(leaks),
            'invented_ids': invented,
            'ungrounded_reads': ungrounded,
            'required_evidence': required,
            'unreachable_evidence': unreachable,
            'covered_evidence': satisfied,
            'missing_evidence': [p for p in reachable if p not in satisfied],
            'directly_read_evidence': strict,
            'substituted_evidence': substituted,
            # 'reads' means the coverage number was confirmed against the run's
            # backend read events; 'attempts' means the caller supplied no event
            # log and the number only reflects what was asked for.
            'coverage_basis': coverage_basis,
            'grounding': {'kind': grounding_kind,
                          'values': matched_values[:5],
                          'ids': matched_ids[:5]},
            'failure_statuses': spec['failure_statuses'],
            'error_codes': spec['error_codes'],
            'invisible_error_codes': spec['invisible_error_codes'],
        },
        'semantic_review': 'pending',
        'task_completion_reason': 'all cases carry human_semantic_label=null; '
                                  'a completion rate would be invented, not measured',
    }


def summarize(rows):
    """Aggregate graded rows without turning the gate into an accuracy claim."""
    verdicts = defaultdict(int)
    for row in rows:
        verdicts[row['verdict']] += 1
    # Coverage is a quality metric, so it is averaged over measurable cases only:
    # including `not_measured` rows would let a policy the case set does not
    # touch drag the mean down (or, if their coverage happened to be high, up).
    # Call/read totals stay over every row -- those events really happened.
    measured = [r for r in rows if r['verdict'] != 'not_measured']
    coverage = [r['metrics']['evidence_coverage'] for r in measured
                if r['metrics']['evidence_coverage'] is not None]
    coverage_strict = [r['metrics'].get('evidence_coverage_strict') for r in measured
                       if r['metrics'].get('evidence_coverage_strict') is not None]
    coverage_all = [r['metrics'].get('evidence_coverage_all') for r in measured
                    if r['metrics'].get('evidence_coverage_all') is not None]
    latencies = [r['metrics']['e2e_latency_ms'] for r in rows
                 if r['metrics']['e2e_latency_ms'] is not None]
    calls = [r['metrics']['model_calls'] for r in rows if r['metrics']['model_calls'] is not None]
    reads = [r['metrics']['backend_reads'] for r in rows if r['metrics']['backend_reads'] is not None]
    failed = defaultdict(int)
    for row in rows:
        for name in row['failed_checks']:
            failed[name] += 1
    substituted = [p for row in rows for p in (row['diagnostics'].get('substituted_evidence') or {})]
    not_measured = [r for r in rows if r['verdict'] == 'not_measured']
    return {
        'kind': 'independent_case_grading_v1',
        'grader_version': GRADER_VERSION,
        'cases': len(rows),
        # The gate denominator excludes cases the container marked
        # `not_measurable_under_policy`. Both numbers are reported so the
        # exclusion is never silent, and `pass_rate_measured` is the only rate
        # that may be quoted -- it is still a gate result, not accuracy.
        'measured_cases': len(measured),
        'not_measured_cases': len(not_measured),
        'not_measured_ids': sorted(r['case_id'] for r in not_measured),
        'verdicts': dict(sorted(verdicts.items())),
        'failed_check_counts': dict(sorted(failed.items())),
        'metrics': {
            'task_completion': None,
            'evidence_coverage_mean': round(sum(coverage) / len(coverage), 4) if coverage else None,
            'evidence_coverage_strict_mean': (round(sum(coverage_strict) / len(coverage_strict), 4)
                                              if coverage_strict else None),
            'substituted_evidence_total': len(substituted),
            'evidence_coverage_all_mean': (round(sum(coverage_all) / len(coverage_all), 4)
                                           if coverage_all else None),
            'cross_scope_leaks_total': sum(r['metrics']['cross_scope_leaks'] for r in rows),
            'model_calls_total': sum(calls) if calls else None,
            'backend_reads_total': sum(reads) if reads else None,
            'e2e_latency_ms_median': (sorted(latencies)[len(latencies) // 2]
                                      if latencies else None),
        },
        'coverage': {'with_trace': len(calls), 'without_trace': len(rows) - len(calls)},
        'unreachable_evidence': sorted({p for r in rows
                                        for p in r['diagnostics'].get('unreachable_evidence') or []}),
        'limits': [
            'The gate is necessary, not sufficient: it never checks that the answer is correct, '
            'only that it does not contradict the snapshot.',
            'task_completion stays null until a semantic label exists.',
            'Leak detection only sees distinctive values owned by exactly one employee.',
            'evidence_coverage excludes paths no agent tool can read; those paths are listed in '
            'unreachable_evidence, and evidence_coverage_all keeps them in the denominator.',
        ],
    }
