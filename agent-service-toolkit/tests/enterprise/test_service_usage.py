"""Token accounting must be counters only — no message text, no tool arguments."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))


class _Message:
    def __init__(self, usage_metadata=None, response_metadata=None, content=''):
        self.usage_metadata = usage_metadata
        self.response_metadata = response_metadata or {}
        self.content = content


def test_sums_langchain_usage_metadata():
    from service.service import _model_usage

    messages = [
        _Message(content='question'),
        _Message(usage_metadata={'input_tokens': 1200, 'output_tokens': 80,
                                 'total_tokens': 1280,
                                 'input_token_details': {'cache_read': 900}}),
        _Message(usage_metadata={'input_tokens': 1500, 'output_tokens': 120,
                                 'input_token_details': {'cache_read': 0}}),
    ]
    usage = _model_usage(messages)
    assert usage == {'input_tokens': 2700, 'output_tokens': 200,
                     'cache_hit_tokens': 900, 'model_calls': 2}


def test_sums_openai_style_token_usage():
    from service.service import _model_usage

    message = _Message(response_metadata={'token_usage': {
        'prompt_tokens': 800, 'completion_tokens': 60,
        'prompt_tokens_details': {'cached_tokens': 500}}})
    assert _model_usage([message]) == {'input_tokens': 800, 'output_tokens': 60,
                                       'cache_hit_tokens': 500, 'model_calls': 1}


def test_returns_none_when_provider_reports_nothing():
    from service.service import _model_usage

    assert _model_usage([_Message(content='x')]) is None
    assert _model_usage([]) is None


def test_usage_is_counters_only():
    from service.service import _model_usage

    usage = _model_usage([_Message(usage_metadata={'input_tokens': 10, 'output_tokens': 2},
                                   content='张三 13800000000')])
    assert set(usage) == {'input_tokens', 'output_tokens', 'cache_hit_tokens', 'model_calls'}
    assert '张三' not in str(usage) and '13800000000' not in str(usage)
