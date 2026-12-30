"""Bounded, lossless policy chunks; offsets address the original Unicode string."""
import hashlib
import os

DEFAULT_MAX_CHUNKS = 512


def max_chunks():
    """授权范围内的候选片上限。

    默认 512 是原行为；语料从 4 条扩到数百条条款后，按业务域过滤仍可能超出，
    用 ENTERPRISE_POLICY_MAX_CHUNKS 显式放开。宁可在配置里写清上限，
    也不要让候选池静默无界增长。
    """
    raw = os.getenv("ENTERPRISE_POLICY_MAX_CHUNKS", "").strip()
    if not raw:
        return DEFAULT_MAX_CHUNKS
    try:
        value = int(raw)
    except ValueError:
        raise ValueError("ENTERPRISE_POLICY_MAX_CHUNKS must be an integer") from None
    if not 1 <= value <= 100000:
        raise ValueError("ENTERPRISE_POLICY_MAX_CHUNKS out of range")
    return value


def chunk_documents(documents, *, max_chars=320, overlap=48):
    if type(max_chars) is not int or type(overlap) is not int or not 0 <= overlap < max_chars <= 320:
        raise ValueError('invalid policy chunk configuration')
    budget = max_chunks()
    result = []
    for document in documents:
        text = document['content']
        if len(text) > 50000 or len(document['title']) > 128:
            raise ValueError('policy document exceeds chunking budget')
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        spans, start = [], 0
        while start < len(text):
            end = min(start + max_chars, len(text))
            if end < len(text):
                # Prefer an intact sentence/paragraph, keeping punctuation and
                # whitespace exactly as stored. Hard split only if necessary.
                boundary = max(text.rfind(mark, start + max_chars // 2, end)
                               for mark in ('\n', '。', '；', '！', '？'))
                if boundary >= 0:
                    end = boundary + 1
            spans.append((start, end))
            if end == len(text):
                break
            start = max(start + 1, end - overlap)
        # 条款化语料里一个 parent 有多节；按 parent 归组，
        # 让既有的 parent_limit 仍能按「同一份制度只取 N 节」折叠。
        # 语料构建器写的是 parent_id，历史字段名是 parent_document_id，两个都认。
        parent_id = document.get('parent_id') or document.get('parent_document_id') or document['id']
        for index, (start, end) in enumerate(spans):
            provenance = {'source_id': parent_id, 'source_version': document['version'],
                'source_sha256': digest, 'char_start': start, 'char_end': end,
                'offset_unit': 'unicode_code_points', 'chunk_index': index,
                'chunk_count': len(spans), 'chunking': 'char-boundary-v1'}
            if parent_id != document['id']:
                provenance['clause_id'] = document['id']
            if document.get('parent_document_sha256'):
                # 同一 parent 的各节内容哈希不同，折叠要按 parent 全文哈希归组。
                provenance['parent_sha256'] = document['parent_document_sha256']
            identity = '\n'.join((document['id'], document['version'], digest, str(start), str(end)))
            chunk_id = ('POLCHUNK-' + hashlib.sha256(identity.encode()).hexdigest()[:32]
                        if len(spans) > 1 else document['id'])
            result.append({**document, 'id': chunk_id, 'content': text[start:end], 'provenance': provenance})
            if len(result) > budget:
                raise ValueError(
                    f'authorized policy chunks exceed candidate budget '
                    f'({len(result)} > {budget}); raise ENTERPRISE_POLICY_MAX_CHUNKS')
    if len({row['id'] for row in result}) != len(result):
        raise ValueError('duplicate chunk/source IDs')
    return result
