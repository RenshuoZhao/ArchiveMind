"""Deterministic role agents. No model, no writes, no shared session state.

Each role is a bounded capability with a declared card, not a persona. Three properties
are structural rather than conventional:

* `handle` is a template method: it verifies `/api/me` on **every** task before `_run`
  sees any data. A role cannot forget the authorization step because it never gets the
  reader without passing through it.
* Every read is recorded in `data["reads"]`, so a delegation trace can say how many
  business calls one role cost. That number is what makes a multi-agent topology
  comparable to a single agent at all.
* Refusal and failure are different states. `rejected` means the role declined (no
  identity, wrong business role, ambiguous id); `failed` means it tried and the backend
  was unavailable. A coordinator can retry the second and must not retry the first.

The roles are deliberately rule-based. That is not a placeholder for a model: it is what
lets the A2A layer be tested and compared without a provider call, which is the same
reasoning the intervention probe and agentic-RAG rule planner already use.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence

from a2a.card import AgentCard, Skill
from enterprise_agents.knowledge import corpus_path, load_corpus

EMPLOYEE_ID = re.compile(r"(?:员工编号|人员编号|员工|人员|employee)[^0-9\n]{0,8}(\d{1,18})")
MATERIAL_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
MAX_SUMMARY_ROWS = 20
MAX_REVIEW_SOURCES = 3
MAX_FINDINGS = 20

# Closed set. A finding is a code a caller can branch on, not a paragraph a human must parse.
# Severity is what turns a list of observations into a verdict, so it is fixed per code.
FINDING_SEVERITY = {
    "SOURCE_REFUSED": "MEDIUM",
    "SOURCE_UNAVAILABLE": "HIGH",
    "EVIDENCE_GAP_CORROBORATED": "MEDIUM",
    "POLICY_SUPERSEDED": "MEDIUM",
    "POLICY_VERSION_CONFLICT": "HIGH",
}
VERDICTS = ("REVIEWABLE", "NEEDS_ATTENTION", "INCOMPLETE")

READER_CODES = ("UNAUTHENTICATED", "FORBIDDEN", "NOT_FOUND", "UNAVAILABLE", "INVALID_RESPONSE")


class ReaderError(Exception):
    """A business read that did not produce usable data."""

    def __init__(self, code: str):
        if code not in READER_CODES:
            code = "UNAVAILABLE"
        self.code = code
        super().__init__(code)


class WriteError(Exception):
    """A business write the backend refused. Carries the backend's own code.

    Kept separate from `ReaderError` because the two need different treatment: a failed read
    is usually transient and retryable, while a refused write is a decision about the data
    (`STALE_ARCHIVE`, `PENDING_TRANSFER_EXISTS`, `VERIFY_REQUIRED`) and retrying it would
    only repeat the refusal.
    """

    def __init__(self, code: str, message: str, status: int = 0):
        self.code = code
        self.status = status
        super().__init__(message)


class Reader(Protocol):
    async def get(self, path: str) -> Any: ...
    async def post(self, path: str, payload: Mapping[str, Any]) -> Any: ...


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


@dataclass
class TaskContext:
    """What the runtime knows about this attempt, handed to the role.

    Everything here is either bookkeeping the role may consult or a hook the runtime owns.
    A role that needs none of it ignores the argument; the four read-only roles do.
    """
    task_id: str = ""
    attempt: int = 1
    confirmed: bool = False
    checkpoint: Mapping[str, Any] = field(default_factory=dict)
    # Structured input that is not prose. A review task carries the upstream artifacts here.
    payload: Mapping[str, Any] = field(default_factory=dict)
    begin_effect: Callable[[str, str], None] = _noop
    finish_effect: Callable[[str, Mapping[str, Any]], None] = _noop
    effect_of: Callable[[str], Mapping[str, Any] | None] = lambda _step: None
    after_write: Callable[[], None] = _noop

    def steps(self) -> list[str]:
        value = self.checkpoint.get("steps")
        return [str(s) for s in value] if isinstance(value, list) else []


@dataclass(frozen=True)
class Outcome:
    # `rejected` is a policy refusal, `failed` is an attempt that did not produce a result.
    # The server maps this straight onto the task state; it must not collapse the two.
    # `input-required` pauses the task: it is neither progress nor failure.
    state: Literal["completed", "rejected", "failed", "input-required"]
    text: str
    data: Mapping[str, Any] = field(default_factory=dict)
    error_code: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"state": self.state, "text": self.text, "data": dict(self.data),
                "error_code": self.error_code}


def reject(code: str, text: str, reads: Sequence[str] = ()) -> Outcome:
    """A refusal still reports the reads it already made; `/api/me` is not free."""
    return Outcome("rejected", text, {"reads": list(reads)}, code)


def _employee_id(text: str) -> tuple[int | None, str | None]:
    found = {int(m) for m in EMPLOYEE_ID.findall(text) if 0 < int(m) < 10**12}
    if not found:
        return None, "EMPLOYEE_ID_REQUIRED"
    if len(found) > 1:
        return None, "EMPLOYEE_ID_AMBIGUOUS"
    return found.pop(), None


def _as_list(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        raise ReaderError("INVALID_RESPONSE")
    return [item for item in value if isinstance(item, Mapping)]


def summarise_history(history: Sequence[Mapping[str, Any]],
                      evidence: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Report interval facts only. This is not the audit metric used by the analysis skill."""
    records = [h for h in history if isinstance(h.get("id"), int)]
    covered = {e.get("employmentId") for e in evidence}
    ordered = sorted(records, key=lambda r: (str(r.get("validFrom") or ""), r["id"]))
    overlaps: list[list[int]] = []
    for index, first in enumerate(ordered):
        end = str(first.get("validTo") or "9999-12-31")
        for second in ordered[index + 1:]:
            if str(second.get("validFrom") or "") < end:
                overlaps.append([first["id"], second["id"]])
    return {
        "records": len(ordered),
        "open_ended_ids": [r["id"] for r in ordered if not r.get("validTo")][:MAX_SUMMARY_ROWS],
        "overlapping_pairs": overlaps[:MAX_SUMMARY_ROWS],
        "records_without_evidence": [r["id"] for r in ordered if r["id"] not in covered][:MAX_SUMMARY_ROWS],
        "evidence_count": len(evidence),
        "current_department": next((r.get("departmentName") for r in ordered if r.get("current")), None),
        # The start of the current appointment, so a reviewer can tell whether a cited policy
        # was still in force when it began. Without a date the policy check is not possible.
        "current_valid_from": next((r.get("validFrom") for r in ordered if r.get("current")), None),
    }


class Role:
    """Shared authorization gate. Subclasses implement `_run` and declare their card."""

    name: str = ""
    description: str = ""
    skills: tuple[Skill, ...] = ()
    allowed_business_roles: frozenset[str] = frozenset({"ADMIN", "HR"})

    def card(self, url: str) -> AgentCard:
        return AgentCard(name=self.name, description=self.description, url=url, skills=self.skills)

    async def handle(self, text: str, reader: Reader, ctx: TaskContext | None = None) -> Outcome:
        ctx = ctx or TaskContext()
        reads: list[str] = ["/api/me"]
        try:
            me = await reader.get("/api/me")
            if not isinstance(me, Mapping):
                return reject("BUSINESS_INVALID_RESPONSE", "业务服务返回的身份信息不可用。", reads)
            if me.get("role") not in self.allowed_business_roles:
                return reject("ROLE_FORBIDDEN", "当前业务角色无权使用该能力，后端授权仍为准。", reads)
            return await self._run(text, reader, reads, me, ctx)
        except ReaderError as exc:
            if exc.code in ("UNAUTHENTICATED", "FORBIDDEN", "NOT_FOUND"):
                return reject(f"BUSINESS_{exc.code}", "业务服务拒绝了本次读取，无法确认数据是否存在。", reads)
            return Outcome("failed", "业务服务暂不可用，本次委托未完成。", {"reads": reads}, "BUSINESS_UNAVAILABLE")

    async def _run(self, text: str, reader: Reader, reads: list[str], me: Mapping[str, Any],
                   ctx: TaskContext) -> Outcome:
        raise NotImplementedError


class ArchiveRole(Role):
    name = "archive-query"
    description = "读取单个员工的任职历史与关联材料，报告区间事实，不判断真实性。"
    skills = (
        Skill("employment_history", "任职历史", "读取员工全部任职记录并报告区间与材料覆盖情况",
              ("employment", "read-only")),
    )
    allowed_business_roles = frozenset({"ADMIN", "HR", "REVIEWER"})

    async def _run(self, text: str, reader: Reader, reads: list[str], me: Mapping[str, Any],
                   ctx: TaskContext) -> Outcome:
        employee_id, problem = _employee_id(text)
        if problem == "EMPLOYEE_ID_REQUIRED":
            return reject("EMPLOYEE_ID_REQUIRED", "缺少明确的员工编号，无法查询；不按姓名猜测身份。", reads)
        if problem == "EMPLOYEE_ID_AMBIGUOUS":
            return reject("EMPLOYEE_ID_AMBIGUOUS", "委托中包含多个不同员工编号，请拆分为单员工委托。", reads)
        reads.append(f"/api/employees/{employee_id}/employment-history")
        history = _as_list(await reader.get(f"/api/employees/{employee_id}/employment-history"))
        reads.append(f"/api/employees/{employee_id}/employment-evidence")
        evidence = _as_list(await reader.get(f"/api/employees/{employee_id}/employment-evidence"))
        summary = summarise_history(history, evidence)
        text_out = (f"员工 {employee_id} 共 {summary['records']} 条任职记录；"
                    f"{len(summary['open_ended_ids'])} 条无结束日期，"
                    f"{len(summary['records_without_evidence'])} 条无关联材料，"
                    f"{len(summary['overlapping_pairs'])} 对区间重叠。"
                    "以上只报告读取到的事实；未查到记录不代表事实不存在。")
        return Outcome("completed", text_out, {"employee_id": employee_id, "summary": summary,
                                               "reads": reads})


class ChangeRole(Role):
    name = "change-verification"
    description = "读取单个员工待核查的变更申报与冲突信号，只提示、不下核查结论。"
    skills = (
        Skill("pending_change_conflicts", "待核查变更", "列出未核查申报及其确定性冲突信号",
              ("change-report", "read-only")),
    )
    allowed_business_roles = frozenset({"ADMIN", "HR", "REVIEWER"})

    async def _run(self, text: str, reader: Reader, reads: list[str], me: Mapping[str, Any],
                   ctx: TaskContext) -> Outcome:
        employee_id, problem = _employee_id(text)
        if problem == "EMPLOYEE_ID_REQUIRED":
            return reject("EMPLOYEE_ID_REQUIRED", "缺少明确的员工编号，无法查询；不按姓名猜测身份。", reads)
        if problem == "EMPLOYEE_ID_AMBIGUOUS":
            return reject("EMPLOYEE_ID_AMBIGUOUS", "委托中包含多个不同员工编号，请拆分为单员工委托。", reads)
        reads.append(f"/api/employees/{employee_id}/change-conflicts")
        reports = _as_list(await reader.get(f"/api/employees/{employee_id}/change-conflicts"))
        codes: dict[str, int] = {}
        severity: dict[str, int] = {}
        rows = []
        for report in reports[:MAX_SUMMARY_ROWS]:
            signals = [s for s in report.get("signals") or [] if isinstance(s, Mapping)]
            for signal in signals:
                codes[str(signal.get("code"))] = codes.get(str(signal.get("code")), 0) + 1
                severity[str(signal.get("severity"))] = severity.get(str(signal.get("severity")), 0) + 1
            rows.append({"report_id": report.get("reportId"),
                         "employment_id": report.get("employmentId"),
                         "field": report.get("fieldName"),
                         "reported_value": report.get("reportedValue"),
                         "current_value": report.get("currentValue"),
                         "evidence_count": report.get("evidenceCount"),
                         "signal_codes": [str(s.get("code")) for s in signals]})
        text_out = (f"员工 {employee_id} 有 {len(reports)} 条待核查申报；"
                    f"信号分布：{codes or '无'}。"
                    "信号只提示风险，不构成核查结论，也不代表申报内容虚假。")
        return Outcome("completed", text_out, {"employee_id": employee_id, "pending": len(reports),
                                               "signal_codes": codes, "severity": severity,
                                               "reports": rows, "reads": reads})


class PolicyRole(Role):
    """Retrieval over the existing policy corpus, with ACL and effective-date filtering first.

    This role reads no business records: its only backend call is `/api/me`, which it needs
    for the ACL filter. That asymmetry with the archive/change roles is the point — a
    coordinator trace can show that a policy question costs one identity read and no
    employee read.
    """
    name = "policy-retrieval"
    description = "在授权制度语料上按角色与日期过滤后检索，返回来源编号、版本与生效区间。"
    skills = (
        Skill("policy_lookup", "制度检索", "按角色与适用日期过滤后做 BM25 检索并返回可回指的来源",
              ("policy", "read-only")),
    )
    allowed_business_roles = frozenset({"ADMIN", "HR", "REVIEWER"})

    async def _run(self, text: str, reader: Reader, reads: list[str], me: Mapping[str, Any],
                   ctx: TaskContext) -> Outcome:
        from enterprise_agents.knowledge import bm25_rank, eligible_documents

        as_of = date.today().isoformat()
        try:
            corpus = _policy_corpus()
        except (OSError, ValueError):
            return Outcome("failed", "制度语料不可读，本次检索未完成。", {"reads": reads}, "POLICY_CORPUS_INVALID")
        # The same document may be visible in several business domains; it is one source.
        documents: list[Mapping[str, Any]] = []
        seen: set[str] = set()
        for business in BUSINESSES:
            try:
                eligible = eligible_documents(corpus, business=business, role=str(me.get("role")), as_of=as_of)
            except ValueError:
                return Outcome("failed", "制度语料元数据不合法，本次检索未完成。", {"reads": reads},
                               "POLICY_CORPUS_INVALID")
            for document in eligible:
                if document["id"] not in seen:
                    seen.add(document["id"])
                    documents.append(document)
        if not documents:
            return Outcome("completed", f"当前角色在 {as_of} 没有可用制度来源。",
                           {"as_of": as_of, "hits": [], "reads": reads})
        ranked = [d for d in bm25_rank(text, documents) if d["score"] > 0][:POLICY_LIMIT]
        if not ranked:
            return Outcome("completed", "未检索到与该问题相关的制度条款。",
                           {"as_of": as_of, "hits": [], "reads": reads})
        hits = [{"id": d["id"], "title": d["title"], "version": d["version"],
                 "valid_from": d["valid_from"], "valid_to": d["valid_to"], "score": d["score"]}
                for d in ranked]
        text_out = "；".join(f"{h['id']}《{h['title']}》v{h['version']}" for h in hits)
        return Outcome("completed", f"检索到 {len(hits)} 条制度来源：{text_out}。",
                       {"as_of": as_of, "hits": hits, "reads": reads})


class ReviewRole(Role):
    """Second layer: reviews what the other roles already read, and reads no employee data.

    The structural claim this role exists to make is the read count. Its only backend call is
    `/api/me`, which the template method makes anyway; everything else comes from
    `ctx.payload`. A review that could go back to the backend would be a second opinion
    rather than a review of the first layer, and the difference would be invisible in a trace.

    It does not decide whether a transfer is appropriate, whether a change report is truthful,
    or whether the archive is correct. It reports **cross-source consistency** in a closed set
    of finding codes, and says what a human still has to check. Two upstream roles agreeing is
    corroboration, not proof; one role failing means the picture is incomplete, not clean.
    """
    name = "review"
    description = "对上游角色产出做跨来源一致性核对，报告可复核的发现，不构成核查结论。"
    skills = (
        Skill("review_findings", "跨来源审查",
              "消费档案、变更、制度三个角色的产出，核对证据缺口互证、制度时效与版本冲突",
              ("review", "aggregation", "read-only")),
    )
    allowed_business_roles = frozenset({"ADMIN", "HR", "REVIEWER"})

    async def _run(self, text: str, reader: Reader, reads: list[str], me: Mapping[str, Any],
                   ctx: TaskContext) -> Outcome:
        sources = ctx.payload.get("sources") if isinstance(ctx.payload, Mapping) else None
        if not isinstance(sources, list) or not sources:
            # A review with nothing to review must refuse, not invent a clean verdict.
            return reject("REVIEW_SOURCES_REQUIRED",
                          "没有可审查的上游产出；审查不凭空生成结论。", reads)
        findings: list[dict[str, Any]] = []
        by_role: dict[str, dict[str, Any]] = {}
        complete = True
        for source in sources[:MAX_REVIEW_SOURCES]:
            if not isinstance(source, Mapping):
                continue
            role = str(source.get("role") or "unknown")
            state = str(source.get("state") or "failed")
            data = source.get("data") if isinstance(source.get("data"), Mapping) else {}
            by_role[role] = {"state": state, "data": data}
            if state == "completed":
                continue
            complete = False
            if state == "rejected":
                findings.append(_finding("SOURCE_REFUSED", f"{role} 拒绝了本次委托，该部分没有产出。",
                                         {"role": role, "error": source.get("error_code")}))
            else:
                findings.append(_finding("SOURCE_UNAVAILABLE", f"{role} 未完成，该部分没有产出。",
                                         {"role": role, "state": state}))

        findings.extend(_cross_source(by_role))
        verdict = ("INCOMPLETE" if not complete
                   else "NEEDS_ATTENTION" if any(f["severity"] == "HIGH" for f in findings)
                   else "REVIEWABLE")
        findings = findings[:MAX_FINDINGS]
        text_out = (f"跨来源审查结论：{verdict}；{len(findings)} 条发现"
                    + ("（" + "、".join(sorted({f['code'] for f in findings})) + "）" if findings else "")
                    + "。本报告只做跨来源一致性核对，不判断调岗是否适当、不判断申报是否真实，"
                      "也不构成核查结论。")
        return Outcome("completed", text_out,
                       {"verdict": verdict, "findings": findings,
                        "sources": [{"role": r, "state": v["state"]} for r, v in by_role.items()],
                        "reads": reads})


def _finding(code: str, message: str, detail: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {"code": code, "severity": FINDING_SEVERITY[code], "message": message,
            "detail": dict(detail or {})}


def _cross_source(by_role: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The checks that need two sources at once. Neither role could make them alone."""
    findings: list[dict[str, Any]] = []
    archive = (by_role.get("archive-query") or {}).get("data") or {}
    change = (by_role.get("change-verification") or {}).get("data") or {}
    policy = (by_role.get("policy-retrieval") or {}).get("data") or {}
    summary = archive.get("summary") if isinstance(archive.get("summary"), Mapping) else {}

    # 1. The same employment record is missing evidence according to two independent reads.
    without = summary.get("records_without_evidence")
    without = {i for i in without if isinstance(i, int)} if isinstance(without, list) else set()
    flagged = {r.get("employment_id") for r in (change.get("reports") or [])
               if isinstance(r, Mapping) and "NO_EVIDENCE" in (r.get("signal_codes") or [])}
    shared = sorted(i for i in without & flagged if isinstance(i, int))
    if shared:
        findings.append(_finding(
            "EVIDENCE_GAP_CORROBORATED",
            f"任职记录 {shared} 同时被档案侧列为无关联材料、被变更侧标为 NO_EVIDENCE。",
            {"employment_ids": shared}))

    # 2. A cited policy that had already expired when the current appointment began.
    since = summary.get("current_valid_from")
    hits = [h for h in (policy.get("hits") or []) if isinstance(h, Mapping)]
    if isinstance(since, str) and since:
        stale = [h for h in hits if isinstance(h.get("valid_to"), str) and h["valid_to"]
                 and h["valid_to"] < since]
        if stale:
            findings.append(_finding(
                "POLICY_SUPERSEDED",
                f"{len(stale)} 条被引用的制度在当前任职开始日 {since} 之前已失效。",
                {"policy_ids": [h.get("id") for h in stale], "since": since}))

    # 3. One policy id answered with more than one version: the citation is ambiguous.
    versions: dict[str, set[str]] = {}
    for hit in hits:
        if hit.get("id"):
            versions.setdefault(str(hit["id"]), set()).add(str(hit.get("version")))
    conflicts = sorted(pid for pid, seen in versions.items() if len(seen) > 1)
    if conflicts:
        findings.append(_finding(
            "POLICY_VERSION_CONFLICT",
            f"同一制度返回了多个版本：{conflicts}。",
            {"policy_ids": conflicts}))
    return findings


class TransferDraftRole(Role):
    """The one role that writes, and only after a human says so.

    The agent never drafts a transfer. It reads a material task a person already filled in
    and verified, asks for confirmation, and then submits *that exact version*. That order is
    the safety property: nothing a model produced can reach `transfer_request` without a human
    confirming a specific version of a specific material.

    Re-running the submit is safe for a reason outside this process — `MaterialTaskService`
    keys the write on `submit_key` + `submit_version` and returns the existing transfer when
    they match. The role additionally re-reads the material first, so a task that crashed
    after the write reconciles by observing `readiness == SUBMITTED` instead of guessing.
    """
    name = "transfer-draft"
    description = "读取已核验的调岗材料，暂停等待业务人员确认；确认后按业务层幂等键提交为待审批申请。"
    skills = (
        Skill("submit_verified_draft", "提交已核验草案",
              "人工确认后把已核验材料提交为调岗申请；重复确认不会生成第二张申请",
              ("material-task", "confirmation", "write")),
    )
    allowed_business_roles = frozenset({"ADMIN", "HR"})
    writes = True

    async def _run(self, text: str, reader: Reader, reads: list[str], me: Mapping[str, Any],
                   ctx: TaskContext) -> Outcome:
        found = MATERIAL_ID.findall(text)
        if not found:
            return reject("MATERIAL_ID_REQUIRED", "缺少材料编号（UUID），无法提交；不按标题猜测材料。", reads)
        if len({m.lower() for m in found}) > 1:
            return reject("MATERIAL_ID_AMBIGUOUS", "委托中包含多个材料编号，请拆分为单材料委托。", reads)
        material_id = found[0].lower()

        # The report is re-read on every attempt, including a resumed one. A checkpoint is
        # not a licence to trust yesterday's business state.
        report_path = f"/api/material-tasks/{material_id}/review-report"
        reads.append(report_path)
        report = await reader.get(report_path)
        if not isinstance(report, Mapping):
            return reject("BUSINESS_INVALID_RESPONSE", "业务服务返回的材料报告不可用。", reads)
        readiness = report.get("readiness")
        prior = ctx.effect_of("submit")

        if readiness == "SUBMITTED":
            # The write landed in an attempt that then died. The business layer is the
            # authority on that, not our ledger, so ask it and close the ledger entry.
            task_path = f"/api/material-tasks/{material_id}"
            reads.append(task_path)
            row = await reader.get(task_path)
            transfer_id = row.get("transfer_id") if isinstance(row, Mapping) else None
            if prior and prior.get("state") == "pending":
                ctx.finish_effect("submit", {"transfer_id": transfer_id, "reconciled": True})
            return Outcome("completed",
                           f"材料 {material_id} 此前已提交，关联申请 {transfer_id}；本次未重复提交。",
                           {"material_id": material_id, "transfer_id": transfer_id,
                            "reconciled": True, "reads": reads})

        if readiness != "REVIEWABLE":
            findings = [str(f) for f in (report.get("findings") or [])][:5]
            return reject("DRAFT_NOT_READY",
                          "材料当前不可提交：" + ("；".join(findings) or str(readiness)), reads)

        version = report.get("taskVersion")
        if not isinstance(version, int):
            return reject("BUSINESS_INVALID_RESPONSE", "材料报告缺少版本号，无法安全提交。", reads)

        if not ctx.confirmed:
            return Outcome("input-required",
                           f"材料 {material_id} 版本 {version} 已通过核验。请业务人员确认："
                           "确认后将提交为待审批调岗申请，该操作会产生正式业务记录。",
                           {"material_id": material_id, "task_version": version,
                            "readiness": readiness, "reads": reads})

        if prior and prior.get("state") == "done":
            saved = json.loads(prior.get("result_json") or "{}")
            return Outcome("completed",
                           f"本次确认此前已提交，关联申请 {saved.get('transfer_id')}；未重复写入。",
                           {"material_id": material_id, "transfer_id": saved.get("transfer_id"),
                            "reads": reads})

        # The key is derived from the task id, so a re-run sends the same key and the backend
        # answers with the transfer it already created instead of creating a second one.
        key = "a2a" + ctx.task_id[:24]
        ctx.begin_effect("submit", key)
        try:
            result = await reader.post(f"/api/material-tasks/{material_id}/submit",
                                       {"version": version, "requestKey": key, "confirmed": True})
        except WriteError as exc:
            if exc.status in (401, 403):
                return reject("BUSINESS_FORBIDDEN", "业务服务拒绝了本次提交。", reads)
            return Outcome("failed", f"提交被业务服务拒绝：{exc}（{exc.code}）。",
                           {"material_id": material_id, "reads": reads}, exc.code)
        ctx.after_write()
        transfer_id = result.get("transfer_id") if isinstance(result, Mapping) else None
        ctx.finish_effect("submit", {"transfer_id": transfer_id})
        return Outcome("completed",
                       f"材料 {material_id} 已按确认提交，关联申请 {transfer_id}。",
                       {"material_id": material_id, "transfer_id": transfer_id,
                        "task_version": version, "reads": reads})


class MonoRole(Role):
    """Single-agent, multi-tool baseline: every capability inside one process, one task.

    It exists only to be compared against the multi-agent topology. It routes with the same
    table and calls the same `_run` implementations, so the difference measured between the
    two topologies is the cost of splitting into services — not a difference in what each
    capability does.
    """
    name = "archive-mono"
    description = "单 Agent 多工具基线：一个进程内顺序执行全部能力，用于与多 Agent 拓扑对照。"
    skills = ArchiveRole.skills + ChangeRole.skills + PolicyRole.skills
    allowed_business_roles = frozenset({"ADMIN", "HR", "REVIEWER"})

    async def _run(self, text: str, reader: Reader, reads: list[str], me: Mapping[str, Any],
                   ctx: TaskContext) -> Outcome:
        skills = route_skills(text)
        if not skills:
            return Outcome("rejected", "问题未匹配到任何已声明能力。", {"reads": reads}, "NO_ROUTE")
        parts: list[dict[str, Any]] = []
        for skill in skills:
            outcome = await BY_SKILL[skill]._run(text, reader, reads, me, ctx)
            parts.append({"skill": skill, "state": outcome.state, "text": outcome.text,
                          "error": outcome.error_code})
        states = {p["state"] for p in parts}
        state = "completed" if "completed" in states else ("rejected" if "rejected" in states else "failed")
        error = next((p["error"] for p in parts if p["state"] != "completed"), None)
        return Outcome(state, "；".join(f"[{p['skill']}] {p['text']}" for p in parts),
                       {"skills": parts, "reads": reads}, error)


SKILL_ROUTES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("任职", "档案", "履历", "调岗记录", "材料覆盖"), "employment_history"),
    (("变更", "申报", "核查", "冲突", "补正", "更正"), "pending_change_conflicts"),
    (("制度", "规定", "流程", "依据", "标准", "审批", "权限移交", "规范"), "policy_lookup"),
)
BUSINESSES = ("material_review", "access_handover", "audit_analysis")
POLICY_LIMIT = 3
@lru_cache(maxsize=4)
def _cached_corpus(path: str, mtime_ns: int, size: int) -> list[Mapping[str, Any]]:
    return load_corpus(Path(path))


def _policy_corpus() -> list[Mapping[str, Any]]:
    """缓存键含路径、mtime 与大小。

    lru_cache 若只按调用参数（这里是空参数）缓存，切换 ENTERPRISE_POLICY_CORPUS
    或重建语料之后仍会返回旧列表，A2A 的 policy_lookup 就和普通 Agent 读到不同版本。
    """
    path = corpus_path()
    stat = path.stat()
    return _cached_corpus(str(path), stat.st_mtime_ns, stat.st_size)


def route_skills(text: str, limit: int = 3) -> tuple[str, ...]:
    """Deterministic routing on declared capability terms. A question may need several."""
    if not isinstance(text, str) or not text.strip():
        return ()
    return tuple(skill for terms, skill in SKILL_ROUTES if any(t in text for t in terms))[:limit]


ARCHIVE, CHANGE, POLICY = ArchiveRole(), ChangeRole(), PolicyRole()
REVIEW, TRANSFER = ReviewRole(), TransferDraftRole()
BY_SKILL: dict[str, Role] = {"employment_history": ARCHIVE, "pending_change_conflicts": CHANGE,
                             "policy_lookup": POLICY}
# Neither `review` nor `transfer-draft` is reachable by keyword routing: one is a second layer
# the coordinator calls explicitly, the other writes and must stop for a human.
ROLES: dict[str, Role] = {role.name: role for role in (ARCHIVE, CHANGE, POLICY, REVIEW,
                                                       TRANSFER, MonoRole())}