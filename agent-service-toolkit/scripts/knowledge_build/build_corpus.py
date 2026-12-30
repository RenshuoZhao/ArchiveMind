#!/usr/bin/env python3
"""把知识库目录下的制度 md 与法规 pdf 编译成分层的检索语料。

数据与代码分离：
  代码  scripts/knowledge_build/（入库，可评审、可复现）
  数据  <knowledge>/（不入库：原始件 + 生成语料）
  <knowledge> 默认取 ENTERPRISE_KNOWLEDGE_DIR，否则取本仓库上一级的 knowledge/。

输入（三层，互不覆盖）：
  <knowledge>/*.md                          制度条款，front matter 提供治理元数据
  <knowledge>/*.pdf                         法规原文，按「第X条」拆分后入语料
  内置 policies.json（legacy）               原有 4 条，仍作为默认知识库
  <knowledge>/origin.json（可选）             逐份原始件的来源 URL / 发布方 / 许可

输出：
  <knowledge>/corpus/policies.generated.json  全部来源合并，检索器读取
  <knowledge>/corpus/policies.sources.json    id -> 源文件 / 哈希 / 规模 / 来源登记

分层规则（tier）：
  policy  业务制度，检索优先。本项目的可执行口径。
  law     法规依据，只作依据引用。条文用词泛（"应当""管理"），条文数多，
          不加权会挤掉业务答案（实测见 docs/238）。

粒度规则：
  法规按「第X条」，制度按 ## / ### 章节。两层的检索单位都是条款，
  所以制度不再被运行时的 320 字硬切——切碎后单节语义不完整，
  与整条法规对打时处于结构性劣势。
  仍超 320 字的节在句末再拆，保证每个单元一次切块完成。

本脚本不修改 src/ 下任何文件，也不覆盖 policies.json。产物可重复生成：
按 id 排序、缩进 2、LF 换行、不含时间戳，同输入必然同字节。

用法：
  python scripts/knowledge_build/build_corpus.py                # 生成（制度 + 法规 + legacy）
  python scripts/knowledge_build/build_corpus.py --source D:/AI/Agent/knowledge
  python scripts/knowledge_build/build_corpus.py --no-pdf       # 只看制度层
  python scripts/knowledge_build/build_corpus.py --no-legacy    # 不含旧库 4 条
  python scripts/knowledge_build/build_corpus.py --check        # 只校验不写盘
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ingest_pdf import build_pdf_documents  # noqa: E402
from textutil import CHUNK, split_by_sentence  # noqa: E402

REPO = SCRIPT_DIR.parents[1]
DEFAULT_SOURCE = REPO.parents[1] / "knowledge"
LEGACY_CORPUS = REPO / "src" / "enterprise_agents" / "knowledge" / "policies.json"
SCRIPT_FILES = ("build_corpus.py", "ingest_pdf.py", "textutil.py")

FRONT_MATTER = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.S)
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REQUIRED = ("id", "version", "title", "valid_from", "valid_to", "roles", "domains")
SECTION = re.compile(r"^(#{2,3})[ \t]+(.+?)[ \t]*$", re.M)
MIN_CONTENT = 50
MIN_CLAUSE = 20
OVERLAP = 48
MAX_TITLE = 128
ORIGIN_FIELDS = ("origin_url", "publisher", "license", "retrieved_at")


def die(message):
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def sha256_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def knowledge_dir(explicit):
    """数据目录：--source > ENTERPRISE_KNOWLEDGE_DIR > 仓库上一级的 knowledge/。"""
    raw = explicit or os.getenv("ENTERPRISE_KNOWLEDGE_DIR", "").strip()
    path = Path(raw).expanduser().resolve() if raw else DEFAULT_SOURCE
    if not path.is_dir():
        die(f"知识库目录不存在：{path}（用 --source 指定）")
    return path


def load_origins(source):
    """origin.json 是可选的人工登记表：文件名 -> 来源 URL / 发布方 / 许可。

    没有这张表时产物照样生成，但每份原始件的 license 记为 unverified，
    提醒「可复现」与「可再分发」是两件事。
    """
    path = source / "origin.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        die(f"origin.json 不是合法 JSON：{exc}")
    if isinstance(payload, dict) and isinstance(payload.get("files"), dict):
        payload = payload["files"]
    if not isinstance(payload, dict):
        die("origin.json 顶层必须是「文件名 -> 登记项」的对象")
    return payload


def origin_entry(origins, filename):
    raw = origins.get(filename) or {}
    if not isinstance(raw, dict):
        die(f"origin.json 中 {filename} 的登记项必须是对象")
    entry = {key: raw.get(key) for key in ORIGIN_FIELDS}
    entry["license"] = entry["license"] or "unverified"
    return entry


def parse_scalar(raw):
    raw = raw.strip()
    if raw in ("null", "~"):
        return None
    if raw in ("true", "false"):
        return raw == "true"
    if raw.startswith("[") or raw.startswith('"'):
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"bad value {raw!r}: {exc}") from exc
    return raw


def parse_front_matter(block):
    out = {}
    for number, line in enumerate(block.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, raw = line.partition(":")
        if not sep:
            raise ValueError(f"front matter line {number} has no ':'")
        out[key.strip()] = parse_scalar(raw)
    return out


def load_markdown(path):
    text = path.read_text(encoding="utf-8")
    match = FRONT_MATTER.match(text)
    if not match:
        die(f"{path.name}: 缺少 front matter（首行应为 ---）")
    try:
        meta = parse_front_matter(match.group(1))
    except ValueError as exc:
        die(f"{path.name}: {exc}")
    body = text[match.end():].strip()

    missing = [k for k in REQUIRED if k not in meta]
    if missing:
        die(f"{path.name}: front matter 缺少字段 {missing}")
    for key in ("id", "version", "title", "valid_from"):
        if not isinstance(meta[key], str) or not meta[key].strip():
            die(f"{path.name}: {key} 必须是非空字符串")
    if not DATE.match(meta["valid_from"]):
        die(f"{path.name}: valid_from 必须是 YYYY-MM-DD")
    if meta["valid_to"] is not None:
        if not isinstance(meta["valid_to"], str) or not DATE.match(meta["valid_to"]):
            die(f"{path.name}: valid_to 必须是 YYYY-MM-DD 或 null")
        if meta["valid_to"] <= meta["valid_from"]:
            die(f"{path.name}: valid_to 必须晚于 valid_from")
    for key in ("roles", "domains"):
        value = meta[key]
        if not isinstance(value, list) or not value:
            die(f"{path.name}: {key} 必须是非空数组")
        if not all(isinstance(v, str) and v.strip() for v in value):
            die(f"{path.name}: {key} 的元素必须是非空字符串")
    if len(body) < MIN_CONTENT:
        die(f"{path.name}: 正文仅 {len(body)} 字，低于下限 {MIN_CONTENT}")

    return {
        "id": meta["id"],
        "version": meta["version"],
        "title": meta["title"],
        "content": body,
        "roles": meta["roles"],
        "domains": meta["domains"],
        "valid_from": meta["valid_from"],
        "valid_to": meta["valid_to"],
        "source": f"md:{path.name}",
        "simulated": bool(meta.get("simulated", False)),
        "metadata_basis": {"origin": "authored", "author_source": meta.get("source", "")},
    }


def section_slices(body):
    """把正文切成 [(章节路径, 文本)]。

    有 ### 就细到 ###，否则到 ##；首个标题之前的前言单独成节。
    这样制度的最小检索单位与法规的「第X条」对齐。
    """
    marks = list(SECTION.finditer(body))
    if not marks:
        return [("", body.strip())]

    level = "###" if any(m.group(1) == "###" for m in marks) else "##"
    pieces, current_h2, heading, start = [], "", "", 0
    for mark in marks:
        text = body[start:mark.start()].strip()
        if text:
            pieces.append((heading, text))
        title = mark.group(2)
        if mark.group(1) == "##":
            current_h2, heading = title, title
            if level == "##":
                heading = title
        else:
            heading = f"{current_h2} > {title}" if current_h2 else title
        start = mark.end()
    tail = body[start:].strip()
    if tail:
        pieces.append((heading, tail))
    return [(path, text) for path, text in pieces if len(text) >= MIN_CLAUSE]


def explode_document(doc):
    """整篇 -> 条款级文档单元。单节且不超预算的保留原 id。"""
    parent_sha = hashlib.sha256(doc["content"].encode("utf-8")).hexdigest()
    pieces = []
    for seq, (path, text) in enumerate(section_slices(doc["content"]), 1):
        for part, chunk in enumerate(split_by_sentence(text), 1):
            pieces.append((seq, part, path, chunk))

    if len(pieces) <= 1:
        only = pieces[0][3] if pieces else doc["content"]
        return [{**doc, "content": only, "tier": "policy", "parent_id": doc["id"],
                 "parent_document_sha256": parent_sha,
                 "clause_path": pieces[0][2] if pieces else "", "clause_index": 1,
                 "clause_count": 1}]

    out = []
    for seq, part, path, text in pieces:
        suffix = f"#s{seq:02d}" + (f"-{part}" if part > 1 else "")
        title = doc["title"] if not path else f'{doc["title"]} · {path}'
        out.append({
            **doc,
            "id": doc["id"] + suffix,
            "title": title[:MAX_TITLE],
            "content": text,
            "tier": "policy",
            "parent_id": doc["id"],
            "parent_document_sha256": parent_sha,
            "clause_path": path,
            "clause_index": seq,
            "clause_count": len({p[0] for p in pieces}),
        })
    return out


def load_legacy(path):
    """旧库 4 条原样并入。不加这一步，生成语料就是旧库的替换品而非超集。"""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        die(f"{path} 不是 JSON 数组")
    out = []
    for doc in payload:
        out.append({**doc, "tier": "policy", "parent_id": doc["id"],
                    "parent_document_sha256": hashlib.sha256(doc["content"].encode("utf-8")).hexdigest(),
                    "clause_path": "", "clause_index": 1, "clause_count": 1,
                    "source": f"legacy:{path.name}"})
    return out


def count_chunks(length):
    return max(1, -(-length // (CHUNK - OVERLAP)))


def build(source, include_pdf=True, include_legacy=True):
    origins = load_origins(source)
    markdown = sorted(p for p in source.glob("*.md") if p.name.lower() != "readme.md")
    if not markdown:
        die(f"{source} 下没有 .md 源文档")

    docs, seen = [], {}
    for path in markdown:
        whole = load_markdown(path)
        for clause in explode_document(whole):
            if clause["id"] in seen:
                die(f"id 重复：{clause['id']} 出现在 {seen[clause['id']]} 和 {path.name}")
            seen[clause["id"]] = path.name
            docs.append(clause)

    md_manifest = []
    for path in markdown:
        whole = load_markdown(path)
        clauses = [d for d in docs if d["source"] == f"md:{path.name}"]
        md_manifest.append({
            "id": whole["id"],
            "file": path.name,
            "sha256": sha256_file(path),
            "body_chars": len(whole["content"]),
            "sections": len(re.findall(r"^## ", whole["content"], re.M)),
            "clauses": len(clauses),
            "max_clause_chars": max((len(c["content"]) for c in clauses), default=0),
            "domains": whole["domains"],
            "roles": whole["roles"],
            "valid_from": whole["valid_from"],
            "valid_to": whole["valid_to"],
            "origin": origin_entry(origins, path.name),
        })

    legacy_count = 0
    if include_legacy:
        if not LEGACY_CORPUS.is_file():
            die(f"找不到旧库 {LEGACY_CORPUS}，用 --no-legacy 跳过")
        for doc in load_legacy(LEGACY_CORPUS):
            if doc["id"] in seen:
                die(f"id 冲突：旧库 {doc['id']} 与生成的条款同号")
            seen[doc["id"]] = "legacy"
            docs.append(doc)
            legacy_count += 1

    pdf_docs, pdf_manifest, duplicates = [], [], []
    if include_pdf:
        pdf_docs, pdf_manifest, duplicates = build_pdf_documents(source)
        for row in pdf_manifest:
            row["origin"] = origin_entry(origins, row["file"])
        for doc in pdf_docs:
            if doc["id"] in seen:
                die(f"id 冲突：{doc['id']} 同时来自 md 与 pdf")
            seen[doc["id"]] = doc["source"]
        docs.extend(pdf_docs)

    docs.sort(key=lambda d: d["id"])
    md_manifest.sort(key=lambda s: s["id"])
    return docs, md_manifest, pdf_manifest, duplicates, legacy_count


def summarize(docs, md_manifest, pdf_manifest, duplicates, legacy_count, source):
    by_tier, by_source = {}, {}
    for doc in docs:
        by_tier[doc["tier"]] = by_tier.get(doc["tier"], 0) + 1
        kind = doc["source"].split(":", 1)[0]
        by_source[kind] = by_source.get(kind, 0) + 1
    print(f"知识库目录 {source}")
    print(f"语料 {len(docs)} 条  " + "  ".join(f"{k} {v} 条" for k, v in sorted(by_tier.items())))
    print("  按来源  " + "  ".join(f"{k} {v} 条" for k, v in sorted(by_source.items())))

    for row in duplicates:
        print(f"  去重：{row['file']} 与 {row['duplicate_of']} 内容一致，只保留后者")

    print(f"\n制度层条款化：{sum(r['clauses'] for r in md_manifest)} 条 "
          f"（{len(md_manifest)} 篇，最长单条 {max(r['max_clause_chars'] for r in md_manifest)} 字）"
          + (f"；旧库 {legacy_count} 条原样并入" if legacy_count else ""))

    businesses = {}
    for doc in docs:
        for business in doc["domains"]:
            businesses.setdefault(business, []).append(doc)
    print("\n按业务域（条数 / 切块）：")
    for business in sorted(businesses):
        items = businesses[business]
        chunks = sum(count_chunks(len(d["content"])) for d in items)
        tiers = {}
        for d in items:
            tiers[d["tier"]] = tiers.get(d["tier"], 0) + 1
        detail = " ".join(f"{k}={v}" for k, v in sorted(tiers.items()))
        print(f"  {business:<18} {len(items):>4} 条  {chunks:>4} 片   {detail}")

    roles = {}
    for doc in docs:
        for role in doc["roles"]:
            roles[role] = roles.get(role, 0) + 1
    print("\n按角色可见条数：")
    for role in sorted(roles):
        print(f"  {role:<18} {roles[role]:>4} 条")

    lengths = sorted(len(d["content"]) for d in docs)
    total_chunks = sum(count_chunks(n) for n in lengths)
    print(f"\n正文长度：最短 {lengths[0]}  中位 {lengths[len(lengths)//2]}  最长 {lengths[-1]}")
    print(f"全部切块合计 {total_chunks} 片")

    if pdf_manifest:
        print("\n法规逐份：")
        for row in pdf_manifest:
            print(f"  {row['law']:<16} {row['articles']:>4} 条  "
                  f"{row['pages']:>3} 页  valid_from={row['valid_from']} ({row['valid_from_basis']})")

    unverified = [row["file"] for row in md_manifest + pdf_manifest
                  if row["origin"]["license"] == "unverified"]
    print(f"\n来源许可已登记 {len(md_manifest) + len(pdf_manifest) - len(unverified)} 份，"
          f"未登记 {len(unverified)} 份"
          + ("（原始件不要入库，先核来源与再分发许可）" if unverified else ""))


def parse_args(argv):
    options = {"source": None, "check": False, "pdf": True, "legacy": True}
    pending = iter(argv)
    for item in pending:
        if item == "--check":
            options["check"] = True
        elif item == "--no-pdf":
            options["pdf"] = False
        elif item == "--no-legacy":
            options["legacy"] = False
        elif item == "--source":
            options["source"] = next(pending, None) or die("--source 需要一个目录")
        elif item.startswith("--source="):
            options["source"] = item.split("=", 1)[1]
        else:
            die(f"未知参数 {item}")
    return options


def main():
    options = parse_args(sys.argv[1:])
    source = knowledge_dir(options["source"])
    out_dir = source / "corpus"
    out_corpus = out_dir / "policies.generated.json"
    out_sources = out_dir / "policies.sources.json"

    docs, md_manifest, pdf_manifest, duplicates, legacy_count = build(
        source, options["pdf"], options["legacy"])
    summarize(docs, md_manifest, pdf_manifest, duplicates, legacy_count, source)
    if options["check"]:
        print("\n--check：只校验，未写盘")
        return

    payload = json.dumps(docs, ensure_ascii=False, indent=2) + "\n"
    manifest = json.dumps({
        "tiers": {"policy": "业务制度，检索优先", "law": "法规依据，降权引用"},
        "builder": {name: sha256_file(SCRIPT_DIR / name) for name in SCRIPT_FILES},
        "corpus": {"file": out_corpus.name, "documents": len(docs),
                   "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest()},
        "documents": md_manifest,
        "pdfs": pdf_manifest,
        "duplicates": duplicates,
        "legacy": {"file": LEGACY_CORPUS.name, "count": legacy_count},
    }, ensure_ascii=False, indent=2) + "\n"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_corpus.write_bytes(payload.encode("utf-8"))
    out_sources.write_bytes(manifest.encode("utf-8"))
    print(f"\n已写入 {out_corpus}（{len(payload.encode('utf-8'))} 字节）与 {out_sources.name}")


if __name__ == "__main__":
    main()
