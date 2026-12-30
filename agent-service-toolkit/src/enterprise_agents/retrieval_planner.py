"""Bounded, deterministic supplementary policy retrieval for known findings."""

FINDING_TERMS = {
    'MISSING_EMPLOYMENT_SOURCES': ('材料', '证明'),
    'OVERLAPPING_EMPLOYMENT_INTERVALS': ('任职', '日期'),
}


def supplementary_query(findings, policies):
    """Return a fixed query only when a known finding lacks matching source terms."""
    content = ' '.join(item['content'] for item in policies)
    missing = [code for code in findings if code in FINDING_TERMS
               and not any(term in content for term in FINDING_TERMS[code])]
    if not missing:
        return None
    return ' '.join(term for code in missing for term in FINDING_TERMS[code])


def merge_policies(first, second, *, terms, limit=3, parent_limit=None):
    """Reserve a slot only for a new source matching the fixed follow-up terms."""
    if type(limit) is not int or limit < 1:
        raise ValueError('limit must be a positive integer')
    if parent_limit is not None and (type(parent_limit) is not int or not 1 <= parent_limit <= 3):
        raise ValueError('invalid parent document limit')
    first_ids = {item['id'] for item in first}
    second = [item for item in second if item['id'] not in first_ids
              and any(term in item['content'] for term in terms)]
    result, seen, counts = [], set(), {}
    def add(item):
        identity = item['id']
        provenance = item.get('provenance', {})
        parent = (provenance.get('source_id', identity), provenance.get('source_version'),
                  provenance.get('parent_sha256') or provenance.get('source_sha256'))
        if identity in seen or (parent_limit is not None and counts.get(parent, 0) >= parent_limit):
            return False
        seen.add(identity)
        counts[parent] = counts.get(parent, 0) + 1
        result.append(item)
        return True
    for item in first[:limit - 1]:
        add(item)
    for item in second:
        if len(result) < limit and add(item):
            break
    for item in first[limit - 1:]:
        if len(result) >= limit:
            break
        add(item)
    return result
