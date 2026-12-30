"""Stratified RAG ablation breaking down real public laws (`tier=law`) vs simulated policies (`tier=policy`).

Evaluates BM25, Dense, Hybrid (RRF), and Hybrid + Cross-Encoder
separately across:
  - Public Statutory Cohort (`law`, 621 units from 6 official Chinese PDF laws/regulations)
  - Internal Policy Cohort (`policy`, 157 units from simulated enterprise norms)
  - Mixed Full Corpus (`all`, 778 total units)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv

os.environ.setdefault("ENTERPRISE_POLICY_MAX_CHUNKS", "4096")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from enterprise_agents.embeddings import LocalBGE  # noqa: E402
from enterprise_agents.embeddings_remote import from_env as bailian_from_env  # noqa: E402
from enterprise_agents.knowledge import load_corpus, retrieve  # noqa: E402
from enterprise_agents.reranking import LocalCrossEncoder  # noqa: E402

# 18 queries targeting real public statutory articles (`tier='law'`) + 12 targeting simulated policies (`tier='policy'`).
# Queries are phrased semantically/colloquially rather than verbatim statutory copies.
PUBLIC_LAW_QUERIES = [
    ("LAW-CADRE-0025", "material_review", "干部纸质人事档案跨单位寄送转出时必须走什么安全通道，能自己拿着吗？"),
    ("LAW-CADRE-0029", "material_review", "归档前怎么鉴别干部档案材料真伪和手续完备性？"),
    ("LAW-CADRE-0001", "material_review", "制定干部人事档案工作条例在组织路线和从严管理干部上的总体定位是什么？"),
    ("LAW-EAF-0006", "material_review", "企业档案管理总体实行什么领导和分级原则？"),
    ("LAW-EAF-0035", "material_review", "工程或研发项目进行验收评审时文件归档有什么额外要求？"),
    ("LAW-EAF-0047", "audit_analysis", "借阅或使用企业内部不同密级档案材料需要建立什么权限审批规程？"),
    ("LAW-EAF-0065", "material_review", "数字化后系统里的电子档怎么定期查验真实性、完整性、可用性与安全性？"),
    ("LAW-EAR-0003", "material_review", "电子档案来源可靠指的是合法形成者在什么活动中生成？"),
    ("LAW-EAR-0017", "material_review", "电子文件打包归档时要不要带元数据，归档格式要满足什么开放标准？"),
    ("LAW-EAR-0037", "audit_analysis", "政府档案主管部门如何推进跨地域、跨层级的电子档案数字资源共享利用？"),
    ("LAW-IC-0009", "material_review", "按内部控制组织架构指引，企业怎么梳理治理结构和内部机构职责？"),
    ("LAW-IC-0033", "material_review", "内控人力资源指引对薪酬激励与员工贡献、业绩考核挂钩有什么规定？"),
    ("LAW-IC-0039", "audit_analysis", "企业履行社会责任时重点关注哪些安全生产风险？"),
    ("LAW-IC-0100", "material_review", "企业采购环节专门验收人员对采购物需要抽检哪些具体指标？"),
    ("LAW-IC-0234", "audit_analysis", "企业推行全面预算管理体制时要设立哪些组织领导与预算管理机构？"),
    ("LAW-LABOR-0012", "material_review", "劳动合同法定分为固定期限、无固定期限以及哪第三种期限类型？"),
    ("LAW-LABOR-0075", "material_review", "劳务派遣作为用工补充形式只能用在临时性、辅助性还是哪类岗位？"),
    ("LAW-IC-0268", "audit_analysis", "内部信息传递指引要求怎么设计不同级次内部报告的指标体系和经营快报？"),
]

INTERNAL_POLICY_QUERIES = [
    ("POL-ACCESS-1", "access_handover", "员工部门调动后原来部门的权限应当核查交接，那新部门权限呢？", "2024-06-01"),
    ("POL-ACCESS-PRIVACY-1#s06", "access_handover", "工作中因公调阅员工档案前需要填写哪些审批事项，有没有同行规定？", "2025-06-01"),
    ("POL-AUDIT-QA-1#s07", "audit_analysis", "档案审计时批量伪造材料或者系统审批权限普遍绕过属于哪一级缺陷？", "2025-06-01"),
    ("POL-CADRE-MOBILE-1#s02", "material_review", "企业日常招聘政审与离职转档主要会碰到哪两大类人员档案？", "2025-06-01"),
    ("POL-CADRE-MOBILE-1#s08-2", "material_review", "内部人员能不能借阅自己本人、配偶或直系血亲的人事档案？", "2025-06-01"),
    ("POL-EARCHIVE-TRUST-1#s09", "audit_analysis", "软件老化或介质淘汰需要做电子档案格式迁移前要做什么风险评估？", "2025-06-01"),
    ("POL-HR-ARCHIVE-DYNAMIC-1#s03-2", "material_review", "人事结论找不到原始查询批次或来源记录时能直接当正式答复吗？", "2025-06-01"),
    ("POL-HR-ARCHIVE-DYNAMIC-1#s11", "material_review", "公司里哪个部门统筹员工入职建档、调岗变更和离职归档归口管理？", "2025-06-01"),
    ("POL-HR-ARCHIVE-DYNAMIC-1#s19", "material_review", "新员工入职录用后多少天内必须完成建档和首份任职记录录入？", "2025-06-01"),
    ("POL-HR-ARCHIVE-DYNAMIC-1#s27", "audit_analysis", "同一个员工出现两条时间重叠的任职记录，核实前能不能直接算他同时兼任两个部门？", "2025-06-01"),
    ("POL-HR-ARCHIVE-DYNAMIC-1#s35", "material_review", "档案材料和任职记录有关联是不是就等于审批完成或者调动已经生效了？", "2025-06-01"),
    ("POL-HR-ARCHIVE-DYNAMIC-1#s43", "audit_analysis", "业务系统向档案库开放数据时，按只读优先还要遵循哪两个最小化原则？", "2025-06-01"),
]


def _matches(gold_prefix: str, candidate_id: str) -> bool:
    return candidate_id == gold_prefix or candidate_id.startswith(gold_prefix + "#")


def _score_arm(corpus, cases, *, method, rerank, embedder, reranker, cache_path, tiers, limit=5):
    r1 = r3 = 0
    mrr_sum = 0.0
    total_ms = 0.0
    for item in cases:
        if len(item) == 3:
            gold, biz, q = item
            as_of = "2025-06-01"
        else:
            gold, biz, q, as_of = item
        started = time.perf_counter()
        rows = retrieve(
            q,
            business=biz,
            role="HR",
            as_of=as_of,
            limit=limit,
            corpus=corpus,
            method=method,
            embedder=embedder,
            cache_path=cache_path,
            rerank=rerank,
            reranker=reranker,
            tiers=tiers,
            parent_limit=1,
        )
        total_ms += (time.perf_counter() - started) * 1000.0
        ids = [r["id"] for r in rows]
        rank = next((i + 1 for i, cid in enumerate(ids) if _matches(gold, cid)), None)
        if rank == 1:
            r1 += 1
        if rank is not None and rank <= 3:
            r3 += 1
        if rank is not None:
            mrr_sum += 1.0 / rank
    n = len(cases)
    return {
        "queries": n,
        "r_at_1": round(r1 / n, 4),
        "r_at_3": round(r3 / n, 4),
        "mrr": round(mrr_sum / n, 4),
        "avg_ms": round(total_ms / n, 1),
    }


def run_tier_breakdown(provider: str = "bailian", cache_path: Path | None = None) -> dict:
    load_dotenv(ROOT / ".env", override=False)
    corpus_file = ROOT.parents[1] / "knowledge" / "corpus" / "policies.generated.json"
    corpus = load_corpus(corpus_file)
    if provider == "bailian":
        embedder = bailian_from_env()
    elif provider == "local":
        embedder = LocalBGE(ROOT / ".local/models/bge-small-zh-v1.5")
    else:
        raise ValueError(f"unsupported embedder provider: {provider}")
    reranker_dir = os.getenv("ENTERPRISE_RERANKER_DIR") or str(ROOT / ".local/models/bge-reranker-base-onnx")
    reranker = LocalCrossEncoder(reranker_dir)

    arms = (
        ("bm25", "bm25", "none"),
        (f"dense_{provider}", "vector", "none"),
        ("hybrid_rrf", "hybrid", "none"),
        ("hybrid_rrf_cross_encoder", "hybrid", "cross_encoder"),
    )

    report = {
        "corpus_file": str(corpus_file),
        "embedder_provider": provider,
        "embedder_identity": embedder.identity,
        "total_units": len(corpus),
        "law_units": sum(1 for r in corpus if r.get("tier") == "law"),
        "policy_units": sum(1 for r in corpus if r.get("tier", "policy") != "law"),
        "cohorts": {"public_law": {}, "internal_policy": {}, "mixed_all": {}, "mixed_all_k5": {}},
    }

    default_cache = ROOT / ".local" / "enterprise-ledger.policy-vectors.sqlite3"
    use_cache = cache_path or (default_cache if default_cache.exists() else None)
    with tempfile.TemporaryDirectory() as tmp:
        active_cache = use_cache or (Path(tmp) / "tier-eval-vectors.sqlite3")
        all_cases = list(PUBLIC_LAW_QUERIES) + list(INTERNAL_POLICY_QUERIES)
        for name, method, rerank in arms:
            print(f"[running provider={provider} arm={name}]", file=sys.stderr, flush=True)
            report["cohorts"]["public_law"][name] = _score_arm(
                corpus, PUBLIC_LAW_QUERIES, method=method, rerank=rerank,
                embedder=embedder, reranker=reranker, cache_path=active_cache, tiers={"law"},
            )
            report["cohorts"]["internal_policy"][name] = _score_arm(
                corpus, INTERNAL_POLICY_QUERIES, method=method, rerank=rerank,
                embedder=embedder, reranker=reranker, cache_path=active_cache, tiers={"policy"},
            )
            report["cohorts"]["mixed_all"][name] = _score_arm(
                corpus, all_cases, method=method, rerank=rerank,
                embedder=embedder, reranker=reranker, cache_path=active_cache, tiers=None, limit=8,
            )
            report["cohorts"]["mixed_all_k5"][name] = _score_arm(
                corpus, all_cases, method=method, rerank=rerank,
                embedder=embedder, reranker=reranker, cache_path=active_cache, tiers=None, limit=5,
            )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--embedder", choices=("bailian", "local"), default="bailian")
    parser.add_argument("--cache-path", type=Path, default=None)
    args = parser.parse_args()
    print(json.dumps(run_tier_breakdown(provider=args.embedder, cache_path=args.cache_path), ensure_ascii=False, indent=2))
