#!/usr/bin/env python3
"""把知识库目录下的 *.pdf 抽取、去噪、按条拆分，转成可检索的文档单元。

设计取舍（都可审计）：
  1. 抽取后做 NFKC 归一化。PDF 里大量康熙部首字符（⼈ U+2F08、⺠ U+2EA0）不在
     BM25 分词正则 [\\u3400-\\u9fff] 范围内，不归一化会直接丢词。
  2. 去网页页眉噪声。这几份是打印自政府网站的，正文前有导航块和打印日期。
  3. 按「第X条」拆分。法规的最小检索单位是条，不是整份文件。
  4. 元数据不是法规原文属性，是人工映射。每条带 metadata_basis 说明依据：
       roles_all     公开法规，四个角色均可见（不是编的，公开文件人人可读）
       domains       按法规主题映射到业务域
       valid_from    能从正文抽到的用真实施行日，抽不到的用 2000-01-01 并标
                     retrieval_floor（意为“检索下限”，不是真实生效日）
  5. 内容完全重复的副本只保留一份，另一份登记在案。
"""
import hashlib
import re
import unicodedata
from pathlib import Path

from pypdf import PdfReader

from textutil import split_by_sentence

ARTICLE_MARK = re.compile(r"第[一二三四五六七八九十百零〇]{1,6}条")
CHAPTER_MARK = re.compile(r"(第[一二三四五六七八九十]{1,3}章)\s*([^\n第]{0,16})")
GUIDE_MARK = re.compile(r"第\s*(\d{1,2})\s*号\s*[—\-]{1,2}\s*([^\n]{2,18})")
NOISE_HINTS = ("网站无障碍", "当前位置", "你的位置", "内部邮箱", "首页", "打印",
               "字号", "字体", "分享到", "扫一扫", "责任编辑", "来源：", "作者：")
PRINT_DATE = re.compile(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s*星期[一二三四五六日]")
URL_LIKE = re.compile(r"https?://|www\.", re.I)
MIN_ARTICLE = 30
MIN_DOCUMENT = 50

LAW_PROFILES = {
    "干部人事档案工作条例": {
        "code": "CADRE",
        "domains": ["material_review", "audit_analysis"],
        "valid_from": "2000-01-01",
        "valid_from_basis": "retrieval_floor",
        "note": "中共中央办公厅 2018 年印发；正文未载施行日，故取检索下限",
    },
    "劳动合同法": {
        "code": "LABOR",
        "domains": ["material_review", "access_handover"],
        "valid_from": "2000-01-01",
        "valid_from_basis": "retrieval_floor",
        "note": "2008-01-01 施行、2012 年修正；PDF 为公开转载，未载完整施行日",
    },
    "流动人员人事档案管理服务规定": {
        "code": "MOBILE",
        "domains": ["material_review", "access_handover"],
        "valid_from": "2000-01-01",
        "valid_from_basis": "retrieval_floor",
        "note": "五部门联合印发；PDF 转载未载施行日",
    },
    "企业内部控制应用指引": {
        "code": "IC",
        "domains": ["material_review", "access_handover", "audit_analysis"],
        "valid_from": "2000-01-01",
        "valid_from_basis": "retrieval_floor",
        "note": "财会〔2010〕11 号；PDF 未载施行日。配套指引与其内容完全一致，已去重",
    },
    "企业档案管理规定": {
        "code": "EAF",
        "domains": ["material_review", "access_handover", "audit_analysis"],
        "valid_from": "2023-10-01",
        "valid_from_basis": "pdf_text",
        "note": "国家档案局令第 21 号，2023-10-01 施行（正文载明）",
    },
    "电子档案管理办法": {
        "code": "EAR",
        "domains": ["material_review", "audit_analysis"],
        "valid_from": "2024-11-01",
        "valid_from_basis": "pdf_text",
        "note": "国家档案局令第 22 号，2024-11-01 施行（正文载明）",
    },
}

DUPLICATE_OF = {"企业内部控制配套指引": "企业内部控制应用指引"}
ALL_ROLES = ["HR", "ADMIN", "EMPLOYEE", "REVIEWER"]


def profile_for(filename):
    for alias, canonical in DUPLICATE_OF.items():
        if alias in filename:
            return canonical, LAW_PROFILES[canonical]
    for key, profile in LAW_PROFILES.items():
        if key in filename:
            return key, profile
    raise ValueError(f"没有为该法规配置映射: {filename}")


def extract_text(path):
    reader = PdfReader(str(path))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def normalize(text):
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\u3000", " ")
    text = re.sub(r"[ \t]+", "", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


PAGE_FOOTER = re.compile(r"^[A-Za-z0-9.]{0,12}\d+\s*/\s*\d+$")
WATERMARK = re.compile(r"[a-z]{2,}\.com", re.I)


def drop_page_footers(text):
    """删页脚页码与网页水印。

    这些是每页末尾的排版残留（如「m14/14」「atgpt.com8/8」），
    在条文中部会被并进上一条的正文，污染 BM25 词频。
    """
    kept = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and (PAGE_FOOTER.match(stripped)
                         or (WATERMARK.search(stripped) and len(stripped) <= 24)):
            continue
        kept.append(line)
    return "\n".join(kept)


def strip_web_noise(text):
    """去掉打印自网页的导航块。只检查前 25 行，不碰正文。"""
    lines = text.splitlines()
    kept, head = [], True
    for index, line in enumerate(lines):
        if head and index < 25:
            if (any(hint in line for hint in NOISE_HINTS)
                    or PRINT_DATE.search(line)
                    or URL_LIKE.search(line)):
                continue
            if len(line) < 6 and not ARTICLE_MARK.match(line):
                continue
            if len(line) > 20:
                head = False
        kept.append(line)
    return "\n".join(kept)


def find_valid_from(text, default):
    """能从正文抽到施行日就用真实值。"""
    match = re.search(r"自\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日起施行", text)
    if match:
        year, month, day = match.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}", "pdf_text"
    return default, None


def fingerprint(text):
    """只比汉字序列，忽略标点、数字与空白。

    两份「企业内部控制」PDF 抽取后差 2 个 ASCII 字符，按字节哈希检不出重复；
    汉字序列完全一致才算同一份文件。
    """
    han = re.sub(r"[^\u4e00-\u9fff]", "", text)
    return hashlib.sha256(han.encode("utf-8")).hexdigest()


def split_articles(text):
    """按「第X条」切分，返回 [(条款标记, 指引名, 章节名, 正文)]。"""
    marks = list(ARTICLE_MARK.finditer(text))
    if not marks:
        return []
    chapters = [(m.start(), m.group(1), m.group(2).strip()) for m in CHAPTER_MARK.finditer(text)]
    guides = [(m.start(), f"第{m.group(1)}号 {m.group(2).strip()}") for m in GUIDE_MARK.finditer(text)]
    out = []
    for index, mark in enumerate(marks):
        start = mark.start()
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        body = text[start:end].strip()
        if len(body) < MIN_ARTICLE:
            continue
        chapter, guide = "", ""
        for pos, name, title in chapters:
            if pos < start:
                chapter = f"{name} {title}".strip()
            else:
                break
        for pos, label in guides:
            if pos < start:
                guide = label
            else:
                break
        out.append((mark.group(), guide, chapter, body))
    return out


def build_pdf_documents(pdf_dir):
    documents, manifest, skipped = [], [], []
    seen_text = {}

    for path in sorted(pdf_dir.glob("*.pdf")):
        law_key, profile = profile_for(path.name)
        raw = extract_text(path)
        text = drop_page_footers(strip_web_noise(normalize(raw)))
        digest = fingerprint(text)

        if digest in seen_text:
            skipped.append({"file": path.name, "duplicate_of": seen_text[digest],
                            "bytes": len(path.read_bytes())})
            continue
        seen_text[digest] = path.name

        valid_from, basis = find_valid_from(text, profile["valid_from"])
        articles = split_articles(text)
        if not articles:
            raise ValueError(f"{path.name} 未拆出任何条款")

        law_title = re.sub(r"\.pdf$", "", path.name)
        for seq, (marker, guide, chapter, body) in enumerate(articles, 1):
            parent = " · ".join(part for part in (guide, chapter) if part) or law_key
            base_id = f"LAW-{profile['code']}-{seq:04d}"
            parent_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
            serial = split_by_sentence(body)
            for part, text in enumerate(serial, 1):
                documents.append({
                    "id": base_id if part == 1 else f"{base_id}#p{part}",
                    "version": "1",
                    "title": f"{law_key} · {parent} · {marker}",
                    "content": text,
                    "roles": list(ALL_ROLES),
                    "domains": list(profile["domains"]),
                    "valid_from": valid_from,
                    "valid_to": None,
                    "source": f"pdf:{path.name}",
                    "simulated": False,
                    "tier": "law",
                    "parent_id": base_id,
                    "parent_document_sha256": parent_sha,
                    "clause_path": parent,
                    "clause_index": seq,
                    "clause_count": len(articles),
                    "metadata_basis": {
                        "roles": "roles_all",
                        "domains": "topic_mapping",
                        "valid_from": basis or profile["valid_from_basis"],
                        "note": profile["note"],
                        "article": marker,
                        "guide": guide,
                        "chapter": chapter,
                        "serial": len(serial),
                    },
                })

        manifest.append({
            "file": path.name,
            "law": law_key,
            "code": profile["code"],
            "pages": len(PdfReader(str(path)).pages),
            "raw_chars": len(raw),
            "clean_chars": len(text),
            "articles": len(articles),
            "valid_from": valid_from,
            "valid_from_basis": basis or profile["valid_from_basis"],
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "domains": profile["domains"],
            "title_from_file": law_title,
        })

    return documents, manifest, skipped
