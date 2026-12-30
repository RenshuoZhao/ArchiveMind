#!/usr/bin/env python3
"""语料构建共用的文本切分规则，制度 md 与法规 pdf 走同一份实现。

为什么要预先切到 320 字以内：chunks.py 的 max_chars=320 是运行时硬约束，
超长文档会在检索时被机械切开，单节语义不完整。在构建阶段切好，
每个文档单元一次切块完成，检索单位才稳定是「条款」而不是「半句话」。

切分优先级：段落空行 > 换行（不切行内，保住表格行与列表项）> 句末 > 硬断。
"""
import re

SENTENCE_END = "。；！？"
CHUNK = 320
# 页脚页码、水印域名、纯编号行：抽取 PDF 时的残留，不是正文。
NOISE = re.compile(r"^[A-Za-z0-9./\-_ ]{1,20}$")


def is_noise(text):
    return bool(NOISE.fullmatch(text.strip()))


def _cut_point(window, budget):
    for separator in ("\n\n", "\n"):
        position = window.rfind(separator)
        if position > budget // 2:
            return position + len(separator)
    position = max(window.rfind(mark, budget // 2) for mark in SENTENCE_END)
    return position + 1 if position > 0 else budget


def split_by_sentence(text, budget=CHUNK):
    """切成每段 ≤ budget 的完整片段。"""
    rest = text.strip()
    out = []
    while len(rest) > budget:
        cut = _cut_point(rest[:budget], budget)
        out.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        out.append(rest)
    return [piece for piece in out if piece and not is_noise(piece)]
