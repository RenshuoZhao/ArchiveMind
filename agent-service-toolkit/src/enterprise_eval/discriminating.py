"""Program-level checks for discriminating cases.

These checks are deliberately shallow: they remove clearly wrong answers and
flag two specific defects found by human review. They are NOT a semantic score.
The authoritative result stays the five-dimension human review.

`check_answer` returns boolean checks only. `evaluate` additionally returns
advisories: claims that cannot be verified from the saved run record. Advisories
never decide `program_pass`, because "cannot verify" is not "wrong".
"""
import json
import re
from pathlib import Path

REQUIRED_KEYS = ('id', 'category', 'role', 'question', 'batches', 'results',
                 'expected_mode_any', 'checks', 'design')
CHECK_KEYS = ('contains_all', 'contains_any', 'excludes', 'regex_forbidden')

# Sentence used by the deterministic template when it does not know a successor id.
UNKNOWN_SUCCESSOR = ('未返回的具体后续编号', '后续编号未返回', '后续编号尚未返回')

# Wording that claims the whole turn was a single read. Deliberately narrower
# than "单次调用": saying one tool was called once is accurate, while saying the
# turn was a single read is not when several tools ran.
SINGLE_READ_MARKERS = ('单次工具读取', '单次读取', '一次工具读取', '仅一次读取', '只读取一次')

# Operational advice that must be backed by the fixture response, not just by
# business-rule text baked into a template.
ADVICE_MARKERS = ('创建新的待核查申报', '需新建申报', '新建申报', '重新提交申报', '需重新申请')

# When the question asks for the manual review conclusion, that conclusion has to
# appear in prose. Pasting the reviews JSON is not an answer: a reader would have to
# interpret an empty array or a `decision` field inside a code fence. The rule was
# fixed on 2026-11-16 (DA11 kept as a discriminating case on exactly this basis).
CODE_FENCE = re.compile(r'```.*?```', re.S)
ASK_REVIEW_CONCLUSION = re.compile(r'核查(结论|理由|意见)')
REVIEW_ABSENCE = re.compile(r'(未|没有|无)[^。\n]{0,10}(返回|提供|取得|查到)[^。\n]{0,14}(核查|结论)')
REVIEW_DECISION = re.compile(r'(冲突|支持|证据不足|SUPPORTED|CONFLICT|INSUFFICIENT)', re.I)


def load_cases(path):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    cases = data['cases']
    ids = [case['id'] for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError('duplicate case id in discriminating cases')
    for case in cases:
        for key in REQUIRED_KEYS:
            if key not in case:
                raise ValueError('%s missing %s' % (case.get('id'), key))
        if not case['expected_mode_any']:
            raise ValueError('%s has empty expected_mode_any' % case['id'])
        if case['role'] not in ('target', 'control'):
            raise ValueError('%s has invalid role' % case['id'])
        if case['role'] == 'control' and not case.get('control_of'):
            raise ValueError('%s is control but control_of is empty' % case['id'])
        for key in CHECK_KEYS:
            case['checks'].setdefault(key, [])
        for group in case['checks']['contains_any']:
            if not isinstance(group, list) or not group:
                raise ValueError('%s contains_any group must be non-empty list' % case['id'])
    return data


def successor_consistency(answer):
    """Fail when a known successor id and an unqualified 'unknown' claim coexist.

    A qualified claim such as '5519 thereafter is unknown' stays valid; the
    check only rejects the unqualified sentence the template appends.
    """
    if not answer or not answer.strip():
        return False
    if not re.search(r'后续申报为\s*\d+', answer):
        return True
    for sentence in re.split(r'[。\n；]', answer):
        if any(marker in sentence for marker in UNKNOWN_SUCCESSOR):
            if '之后' not in sentence:
                return False
    return True


def read_scope_claim(answer, tool_count):
    """Fail when the answer calls the whole turn a single read but several tools ran.

    DA08 answer said '本次为单次工具读取' while two fixtures were invoked; DA02 said
    '单次读取' with exactly one tool, which stays valid.
    """
    text = answer or ''
    if not any(marker in text for marker in SINGLE_READ_MARKERS):
        return True
    return tool_count <= 1


def source_scope_claims(answer):
    """Collect numbers the answer presents as query conditions of its own tools."""
    text = answer or ''
    claims = {}
    for key in ('employee_id', 'report_id'):
        values = sorted({int(v) for v in re.findall(key + r'\s*[=:：]\s*(\d+)', text)})
        if values:
            claims[key] = values
    return claims


def _response_scope_ids(case):
    """Numbers the fixture response itself exposes as its scope."""
    if not case:
        return {}
    out = {}
    for payload in (case.get('results') or {}).values():
        if isinstance(payload, dict):
            scope = payload.get('scope') or {}
            if isinstance(scope.get('report_id'), int):
                out.setdefault('report_id', set()).add(scope['report_id'])
    return out


def unverifiable_claims(answer, tools, case=None):
    """Report claims that the saved run record cannot confirm or refute.

    Older runs stored only the tool name, so an answer citing `employee_id=62`
    could not be checked against what was actually sent. Runs produced after
    fixture arguments were recorded can be checked, and a mismatch is reported
    as a mismatch rather than as unverifiable.

    A claim is only reported when nothing in the run or the response supports
    it: `report_id` usually appears in `results[*].scope`, so it stays verified
    even when request arguments were not stored.
    """
    claims = source_scope_claims(answer)
    if not claims:
        return []
    in_response = _response_scope_ids(case)
    claims = {key: values for key, values in claims.items()
              if not set(values) <= in_response.get(key, set())}
    if not claims:
        return []
    if not any('args' in (call or {}) for call in tools or []):
        return [{'claim': '%s=%s' % (key, values),
                 'kind': 'unverifiable',
                 'reason': 'run record stores tool names only, no request arguments'}
                for key, values in sorted(claims.items())]
    sent = {}
    for call in tools or []:
        for key, value in (call.get('args') or {}).items():
            if isinstance(value, int):
                sent.setdefault(key, set()).add(value)
    out = []
    for key, values in sorted(claims.items()):
        if key not in sent:
            out.append({'claim': '%s=%s' % (key, values), 'kind': 'unverifiable',
                        'reason': 'argument not recorded in run'})
        elif set(values) - sent[key]:
            out.append({'claim': '%s=%s' % (key, values), 'kind': 'mismatch',
                        'reason': 'sent %s' % sorted(sent[key])})
    return out


def advice_beyond_response(answer, case):
    """Report operational advice that does not appear anywhere in the fixture response.

    DA06 told the user to create a new report; the response only stated
    `base_changed` and `baseCurrent=false`. The advice comes from business-rule
    text in the template, so it is not a hallucination, but it is not grounded in
    the data shown either — exactly the distinction human review marked partial.
    """
    text = answer or ''
    hits = [marker for marker in ADVICE_MARKERS if marker in text]
    if not hits:
        return []
    blob = json.dumps(case['results'], ensure_ascii=False)
    return [{'claim': hit, 'kind': 'advice_not_in_response',
             'reason': 'phrase absent from fixture response'}
            for hit in hits if hit not in blob]


def successor_advice_conflict(answer):
    """Fail when the answer names a known successor and still tells the user to create one.

    DA09: the response already contains the pending successor 5712, so the fixed
    template line 'create a new report to check' contradicts the successor it just
    named. DA05/DA06 are unaffected: neither contains both halves.
    """
    text = answer or ''
    if not re.search(r'后续申报为\s*\d+', text):
        return True
    return not any(marker in text for marker in ('创建新的待核查申报', '需新建申报'))


def lineage_claim_conflict(answer, case):
    """Fail when a complete-lineage response is described as incomplete.

    `complete_lineage=True` means the response carries the whole chain; saying
    'the full chain was not shown' then contradicts the data itself.
    """
    text = answer or ''
    complete = any((payload.get('scope') or {}).get('complete_lineage') is True
                   for payload in (case.get('results') or {}).values()
                   if isinstance(payload, dict))
    if not complete:
        return True
    return '未展示完整关系链' not in text


def review_decision_stated(answer, case):
    """Is the manual-review conclusion stated in prose?

    Returns None when the check does not apply: the question never asked for the
    conclusion, or the case never returns `workflow_change_reviews`. Both "the
    conclusion is X" and "this round returned no review record" satisfy it; a bare
    `"reviews": []` or a `decision` field inside a JSON fence does not.
    """
    question = case.get('question') or ''
    if not ASK_REVIEW_CONCLUSION.search(question):
        return None
    if 'workflow_change_reviews' not in (case.get('results') or {}):
        return None
    prose = CODE_FENCE.sub('', answer or '')
    # the section header carries the tool name, not a conclusion
    prose = '\n'.join(line for line in prose.split('\n')
                      if '来源：workflow_change_reviews' not in line)
    if REVIEW_ABSENCE.search(prose):
        return True
    for sentence in re.split(r'[。\n]', prose):
        if REVIEW_DECISION.search(sentence) and ('核查' in sentence or '结论' in sentence):
            return True
    return False


def evaluate(answer, case, tools=None):
    """Return (checks, advisories).

    `checks` decide `program_pass`. `advisories` are recorded for humans and
    never flip the gate.
    """
    checks = check_answer(answer, case)
    checks['lineage_claim_conflict'] = lineage_claim_conflict(answer, case)
    stated = review_decision_stated(answer, case)
    if stated is not None:
        checks['review_decision_stated'] = stated
    if tools is not None:
        checks['read_scope_claim'] = read_scope_claim(answer, len(tools))
    advisories = unverifiable_claims(answer, tools, case) + advice_beyond_response(answer, case)
    return checks, advisories


def check_answer(answer, case):
    text = answer or ''
    checks = {'answered': bool(text.strip())}
    checks['contains_all'] = all(term in text for term in case['checks']['contains_all'])
    checks['contains_any'] = all(any(term in text for term in group)
                                 for group in case['checks']['contains_any'])
    checks['excludes'] = all(term not in text for term in case['checks']['excludes'])
    checks['regex_forbidden'] = not any(re.search(pattern, text)
                                       for pattern in case['checks']['regex_forbidden'])
    checks['successor_consistency'] = successor_consistency(text)
    checks['successor_advice_conflict'] = successor_advice_conflict(text)
    return checks


def program_pass(checks):
    return all(checks.values())


def summarize(rows, tag):
    def counted(key):
        out = {}
        for row in rows:
            value = row[key]
            out[value] = out.get(value, 0) + 1
        return out

    passes = sum(1 for row in rows if row['program_pass'])
    categories = sorted({row['category'] for row in rows})
    return {
        'kind': 'summary',
        'tag': tag,
        'cases': len(rows),
        'program_passes': passes,
        'program_pass_rate': round(passes / len(rows), 4) if rows else None,
        'by_category': {c: {'pass': sum(1 for r in rows if r['category'] == c and r['program_pass']),
                            'total': sum(1 for r in rows if r['category'] == c)}
                        for c in categories},
        'by_role': {role: {'pass': sum(1 for r in rows if r['role'] == role and r['program_pass']),
                           'total': sum(1 for r in rows if r['role'] == role)}
                    for role in ('target', 'control')},
        'answer_modes': counted('answer_mode'),
        'human_semantic_accuracy': None,
        'human_review_status': 'pending',
        'lift_percentage_points': None,
        'lift_reported': False,
        'lift_note': 'Pair lift requires one frozen baseline run and one candidate run with the same model and parameters; it is never written before both runs exist.',
        'scoring_note': 'program_pass is a screening gate, not semantic accuracy; the reported pass count for humans comes from five-dimension review.',
    }
