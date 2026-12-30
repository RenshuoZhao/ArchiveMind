import type { OpsBusiness, Role } from '../types';

export const stateNames: Record<string, string> = {
  UPLOADED: '待提取',
  DRAFT: '草案待核验',
  BLOCKED: '需补充核查',
  READY: '待确认提交',
  SUBMITTED: '已提交申请',
  PENDING: '待审批',
  APPROVED: '已通过',
  REJECTED: '已驳回',
  ALLOW: '允许',
  DENY: '拒绝',
};

export const roles: Record<Role, string> = {
  ADMIN: '系统管理员',
  HR: '人事专员',
  REVIEWER: '审批人',
  EMPLOYEE: '员工',
};

export const actionNames: Record<string, string> = {
  RENEW_APPLIED_CORRECTION: '重新办理过期纠错',
  REQUEST_APPLIED_CORRECTION: '提交执行后纠错',
  APPLY_CHANGE_REPORT: '执行事实更正',
  REOPEN_CHANGE_REVIEW: '标记重新核查',
  WITHDRAW_CHANGE_EVIDENCE: '撤回材料关联',
  CREATE_TRANSFER: '创建调岗申请',
  APPROVE_TRANSFER: '审批通过',
  REJECT_TRANSFER: '驳回申请',
  ADD_TRANSFER_EVIDENCE: '添加调岗材料',
  CREATE_ACCOUNT: '创建账户',
  GRANT_REVIEW_SCOPE: '分配审批范围',
  REVOKE_REVIEW_SCOPE: '撤销审批范围',
  READ_ARCHIVE: '查阅人员档案',
  READ_EVIDENCE: '查阅来源材料',
  SEARCH_EMPLOYEES: '查找人员',
  LIST_TRANSFERS: '查看审批列表',
  CREATE_MATERIAL_TASK: '创建材料任务',
  SAVE_MATERIAL_DRAFT: '保存材料草案',
  VERIFY_MATERIAL_TASK: '核验材料草案',
  SUBMIT_MATERIAL_TASK: '提交材料申请',
  CREATE_EMPLOYEE: '创建员工',
  CREATE_DEPARTMENT: '创建部门',
  UPDATE_ACCOUNT_STATUS: '变更账户状态',
  RESET_PASSWORD: '重置密码',
  RESET_ACCOUNT_PASSWORD: '重置密码',
  SET_ACCOUNT_STATUS: '变更账户状态',
};

export const changeKinds: Record<string, string> = {
  INITIAL: '初始登记',
  TRANSFER: '调岗生效',
  CORRECTION: '更正',
  BACKFILL: '补录',
};

export const conflictCodes: Record<string, string> = {
  NO_EVIDENCE: '未关联材料',
  EVIDENCE_TOO_THIN: '材料内容过短',
  EVIDENCE_DATE_MISMATCH: '材料日期与申报不符',
  EVIDENCE_DATES_AMBIGUOUS: '材料出现多个日期',
  CONFLICTING_SUPPORTED_CLAIMS: '另有取值不同的已支持申报',
  STALE_PREVIOUS_VALUE: '申报原值已过期',
  CLAIM_VALUE_INVALID: '申报值不可用',
  REQUIRES_TRANSFER_PATH: '需走调岗流程',
  OVERLAPPING_EMPLOYMENT: '与其他任职区间重叠',
  ALREADY_APPLIED: '该申报已执行',
};

export const traceToolNames: Record<string, string> = {
  workflow_employee: '人员身份',
  workflow_history: '任职历史',
  workflow_find_employee: '姓名查找',
  workflow_employment_at: '指定日期任职',
  workflow_revisions: '调岗修订',
  workflow_transfer_evidence: '调岗材料',
  workflow_employment_evidence: '任职材料',
  workflow_search_evidence: '材料检索',
  workflow_fact_versions: '事实版本',
  workflow_fact_versions_at: '时点版本',
  workflow_renewal_context: '续办上下文',
  workflow_change_reports: '变更申报',
  workflow_change_reviews: '核查结论',
  workflow_change_followups: '补充核查',
  workflow_evidence_withdrawals: '撤回关联',
  workflow_review_reopens: '重新核查',
  workflow_applied_corrections: '执行后纠错',
  workflow_change_conflicts: '变更冲突',
  workflow_report_conflicts: '申报冲突',
  workflow_departments: '部门列表',
  workflow_employees: '人员列表',
  workflow_transfer: '调岗申请',
  workflow_transfers: '调岗列表',
  workflow_evidence: '来源材料',
};

export const traceStatusNames: Record<string, string> = {
  ok: '完成',
  needs_clarification: '待澄清',
  not_found: '未找到',
  unauthenticated: '未登录',
  forbidden: '越权拒绝',
  unavailable: '暂不可用',
  upstream_error: '上游错误',
  configuration_error: '配置错误',
  invalid_argument: '参数无效',
  identity_unverified: '身份未核实',
  unknown: '—',
};

export const traceArgNames: Record<string, string> = {
  employee_id: '员工',
  as_of: '截止日期',
  transfer_id: '申请',
  report_id: '申报',
  evidence_id: '材料',
  limit: '条数',
  before_id: '起始记录',
  system_time: '系统时点',
  query_sha256: '检索摘要',
  name_len: '姓名长度',
  name_sha256: '姓名摘要',
};

export const opsBusinessLabels: Record<OpsBusiness, string> = {
  material_review: '材料与制度审查',
  access_handover: '调岗权限与交接',
  audit_analysis: '档案审计分析',
};

export const promptNames: Record<string, string> = {
  material_extract: '材料字段提取',
  material_review: '材料与制度审查',
  access_handover: '调岗权限与交接',
  archive_query: '动态档案查询',
  audit_analysis: '档案审计分析',
};

export const promptOrder = [
  'material_extract',
  'material_review',
  'access_handover',
  'archive_query',
  'audit_analysis',
];

export const opsStates: Record<string, string> = {
  CREATED: '待执行',
  RUNNING: '执行中',
  WAITING_CONFIRMATION: '待人工确认',
  COMPLETED: '已完成',
  BLOCKED: '需补充核查',
  FAILED: '执行失败',
  INTERRUPTED: '已中断，可恢复',
  CANCELLED: '已取消',
};

export const opsEventNames: Record<string, string> = {
  CONTEXT_SAVED: '保存本次输入范围',
  MEMORY_RETRIEVED: '检索适用流程经验',
  TRACE_STARTED: '建立执行追踪',
  PROCEDURAL_MEMORY_REVOKED: '撤销流程经验',
  CREATED: '创建任务',
  RUN_STARTED: '恢复并开始执行',
  COLLECT_STARTED: '读取授权业务数据',
  COLLECT_COMPLETED: '完成档案核对',
  POLICY_RETRIEVAL_FOLLOWUP: '补充检索制度',
  POLICY_RETRIEVED: '检索生效制度',
  PROMPT_BOUND: '绑定提示词与上下文',
  OUTPUT_REJECTED: '校验失败，有限修正',
  REPORT_VALIDATED: '报告结构与来源校验通过',
  WAITING_CONFIRMATION: '等待人工确认',
  SIMULATION_COMMITTED: '模拟执行及结果核对完成',
  SIMULATION_ALREADY_APPLIED: '复用原业务执行回执',
  COMPLETED: '任务完成',
  BLOCKED: '规则阻断',
  FAILED: '执行失败',
  INTERRUPTED: '本次执行已中断',
  CANCELLED: '人工取消',
  PROCEDURAL_MEMORY_APPROVED: '批准保存流程经验',
  HANDOVER_ACKNOWLEDGED: '人工确认交接完成',
};

export const opsStopReasons: Record<string, string> = {
  EXECUTION_INTERRUPTED: '请求已中断',
  EXECUTION_TIMEOUT: '分析超过等待时限',
  TASK_STORAGE_UNAVAILABLE: '任务记录暂时无法读写',
};

export function fmt(v: unknown): string {
  if (!v) return '—';
  const raw = String(v);
  if (/(Z|[+-]\d{2}:\d{2})$/.test(raw)) {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hourCycle: 'h23',
    }).formatToParts(new Date(raw));
    const p = Object.fromEntries(parts.map((x) => [x.type, x.value]));
    return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`;
  }
  return raw.replace('T', ' ').replace(/\.\d+.*$/, '').slice(0, 19);
}

export function fmtUnix(ts: number): string {
  return new Date(ts * 1000).toLocaleString('zh-CN', {
    hour12: false,
    timeZone: 'Asia/Shanghai',
  });
}

export function day(v: unknown): string {
  return v ? String(v).slice(0, 10) : '—';
}

export function parseJSON<T>(raw: string | null | undefined, fallback: T): T {
  try {
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}

export function parsePositiveIdList(raw: string, required = true): number[] {
  const trimmed = raw.trim();
  if (!trimmed) {
    if (required) throw new Error('证据编号须为正整数，最多20份。');
    return [];
  }
  const parts = trimmed.split(/[,，]/).map((x) => x.trim());
  if (
    parts.length > 20 ||
    parts.some((x) => !/^\d+$/.test(x) || !Number.isSafeInteger(Number(x)) || Number(x) < 1)
  ) {
    throw new Error('材料编号须为正整数，最多填写20个。');
  }
  return parts.map(Number);
}
