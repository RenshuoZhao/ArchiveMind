"""no_invented_ids 只看编号，不看记录时间里的微秒。

`recordedAt` 形如 `2026-11-17T18:50:40.911901`。整串时间戳里唯一可能
超过 ID_FLOOR 的就是微秒部分，而它没出现在独立快照里，于是被当成
「编造的编号」。2026-11-17 的 BC-EVD-001 就是这样误报 911901 的：
模型抄的是材料记录时间，不是编号。

这里锁定两件事：时间戳不再产生编号；真正的编造编号照样报出来。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from enterprise_eval.case_grading import grade  # noqa: E402


def case(facts=None):
    return {
        'id': 'T-001',
        'question': '员工 9401 的材料',
        'required_evidence': [],
        'independent_snapshot': {'facts': facts if facts is not None else {'reports': [{'id': 9251}]},
                                 'read_statuses': {'reports': 200}},
    }


def test_timestamp_fraction_is_not_an_invented_id():
    answer = '材料记录日期：2026-11-17T18:50:40.911901，申报 9251。'
    result = grade(case(), answer)
    assert result['diagnostics']['invented_ids'] == []
    assert result['checks']['no_invented_ids'] is True


def test_a_real_fabricated_id_is_still_reported():
    answer = '材料记录日期：2026-11-17T18:50:40.911901，申报 9251，参照申报 930303。'
    result = grade(case(), answer)
    assert result['diagnostics']['invented_ids'] == [930303]


def test_timestamp_without_seconds_is_still_stripped():
    answer = '记录时间 2026-11-17T18:50（含 123456），申报 9251。'
    assert grade(case(), answer)['diagnostics']['invented_ids'] == [123456]


def test_score_decimals_are_not_invented_ids():
    """检索结果里的 `score` 是浮点，不是编号。

    实测 BC-EVD-009：回答照录 `0.209835` / `0.183606` / `0.133531`，
    被判编造 209835 / 183606 / 133531；BC-EVD-010 同类（172255 / 193638）。
    与上面的时间戳微秒是同一类缺陷——当时只剥了时间戳，没剥小数。
    """
    answer = ('检索命中三条：8501 score 0.209835，8502 score 0.183606，'
              '8503 score 0.133531，申报 9251。')
    result = grade(case({'reports': [{'id': 9251}],
                         'evidence': [{'id': 8501}, {'id': 8502}, {'id': 8503}]}), answer)
    assert result['diagnostics']['invented_ids'] == []
    assert result['checks']['no_invented_ids'] is True


def test_a_fabricated_id_next_to_a_score_is_still_reported():
    answer = 'score 0.209835，申报 9251，参照申报 930303。'
    assert grade(case(), answer)['diagnostics']['invented_ids'] == [930303]


def test_a_decimal_does_not_satisfy_a_status_code_check():
    """`0.400` 是分数不是状态码：不能让 status_reported 因小数而通过。"""
    from enterprise_eval.case_grading import _number_tokens
    assert 400 not in _number_tokens('score 0.400 与 0.503')
    assert 400 in _number_tokens('返回 400，score 0.400')
