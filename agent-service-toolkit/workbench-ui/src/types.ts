export type Role = 'ADMIN' | 'HR' | 'REVIEWER' | 'EMPLOYEE';

export type ViewKey =
  | 'operations'
  | 'materials'
  | 'transfers'
  | 'query'
  | 'people'
  | 'evidence'
  | 'prompts'
  | 'audit'
  | 'accounts';

export interface UserInfo {
  username: string;
  role: Role;
  employeeId?: number | null;
}

export interface CsrfToken {
  headerName: string;
  token: string;
}

export interface Department {
  id: number;
  name: string;
}

export interface MaterialDraft {
  employeeId?: number | null;
  sourceDepartmentId?: number | null;
  targetDepartmentId?: number | null;
  effectiveDate?: string | null;
  reason?: string | null;
  quotes?: Record<string, string>;
}

export type MaterialState = 'UPLOADED' | 'DRAFT' | 'BLOCKED' | 'READY' | 'SUBMITTED';

export interface MaterialTask {
  id: string;
  title: string;
  content: string;
  content_sha256: string;
  state: MaterialState;
  version: number;
  created_at: string;
  updated_at: string;
  transfer_id?: number | null;
  draft_json?: string | null;
  validation_json?: string | null;
}

export interface MaterialReviewReport {
  taskVersion: number;
  employee?: { id: number; name: string; departmentName: string } | null;
  findings: string[];
  references?: Array<{ field: string; hasOriginalQuote: boolean; quote: string }>;
  nextActions: string[];
  limitations?: string | null;
}

export type TransferStatus = 'PENDING' | 'APPROVED' | 'REJECTED';

export interface TransferRequest {
  id: number;
  employeeId: number;
  employeeName?: string;
  sourceDepartmentId: number;
  sourceDepartmentName?: string;
  targetDepartmentId: number;
  targetDepartmentName?: string;
  effectiveDate: string;
  reason: string;
  status: TransferStatus;
  reviewer?: string | null;
  reviewedAt?: string | null;
  createdAt: string;
}

export interface EvidenceItem {
  id: number;
  title: string;
  content: string;
  recordedAt: string;
}

export interface Employee {
  id: number;
  name: string;
  departmentId?: number;
  departmentName: string;
  birthDate?: string | null;
}

export interface EmploymentRecord {
  id: number;
  departmentId?: number;
  departmentName: string;
  validFrom: string;
  validTo?: string | null;
  current?: boolean;
  recordedAt: string;
}

export interface ArchiveRevision {
  transferRequestId: number;
  oldEmploymentId: number;
  newEmploymentId: number;
  reason: string;
  operatorName: string;
  recordedAt: string;
}

export interface FactVersion {
  versionNo: number;
  changeKind: string;
  departmentName: string;
  validFrom: string;
  validTo?: string | null;
  systemFrom: string;
  systemTo?: string | null;
  operatorName: string;
  sourceReportId?: number | null;
}

export interface ChangeConflictSignal {
  code: string;
  severity: 'BLOCKING' | 'WARNING' | string;
  message: string;
}

export interface ChangeConflictReport {
  reportId: number;
  fieldName: string;
  reportedValue: string;
  signals?: ChangeConflictSignal[];
}

export interface ChangeReport {
  id: number;
  employmentId: number;
  evidenceId?: number | null;
  evidenceIds?: number[];
  changeType: 'BACKFILL' | 'CORRECTION' | string;
  fieldName: 'valid_to' | 'valid_from' | 'department' | string;
  previousValue?: string | null;
  reportedValue: string;
  reason: string;
  submittedBy: string;
  recordedAt: string;
}

export interface ChangeReview {
  reportId: number;
  decision: 'SUPPORTED' | 'INSUFFICIENT' | 'CONFLICT' | string;
  rationale: string;
  reviewedBy: string;
  reviewedAt: string;
}

export interface ChangeFollowup {
  previousReportId: number;
  followupReportId: number;
}

export interface EvidenceWithdrawal {
  reportId: number;
  evidenceId: number;
  reason: string;
  withdrawnBy: string;
  withdrawnAt: string;
}

export interface ReviewReopen {
  reportId: number;
  reason: string;
  reopenedBy: string;
  reopenedAt: string;
}

export interface AppliedCorrection {
  parentReportId: number;
  correctiveReportId: number;
  baseVersionId: number;
  baseCurrent?: boolean;
}

export interface RenewalContext {
  currentBaseVersionId: number;
  currentValue: string;
  fieldName: string;
}

export interface AuditRecord {
  id: number;
  action: string;
  actor: string;
  targetId?: string | number;
  targetType?: string;
  targetEmployeeId?: number | null;
  decision?: 'ALLOW' | 'DENY' | string;
  recordedAt: string;
}

export interface AccountUser {
  username: string;
  role: Role;
  employeeId?: number | null;
  enabled: boolean;
}

export interface TraceEvent {
  type: 'tool_call' | 'tool_result' | string;
  tool: string;
  arguments?: Record<string, unknown>;
  status?: string;
}

export interface ChatMessage {
  type: 'human' | 'ai';
  content: string;
  pending?: boolean;
  ts?: string;
}

export interface QuerySession {
  thread: string;
  title: string;
  updatedAt: string;
  chat: ChatMessage[];
  trace: TraceEvent[];
}

export type OpsBusiness = 'material_review' | 'access_handover' | 'audit_analysis';

export interface OpsEventItem {
  seq?: number;
  name: string;
  at: number;
  detail: Record<string, unknown>;
}

export interface OpsAssessment {
  summary: string;
  observations: string[];
  uncertainties: string[];
  suggested_next_steps: string[];
  citations: Array<{ source_id: string; quote: string }>;
}

export interface OpsPlan {
  transfer_id: number;
  employee_id: number;
  source_department_id: number;
  target_department_id: number;
}

export interface OpsReceipt {
  postcondition_passed: boolean;
  handover_state: string;
}

export interface OpsResult {
  assessment?: OpsAssessment;
  findings: string[];
  warnings?: Array<{ code?: string; message: string }>;
  plan?: OpsPlan;
  receipt?: OpsReceipt;
  sources?: unknown;
  facts?: unknown;
  metrics?: {
    model_calls?: number;
    validation_repairs?: number;
    elapsed_seconds?: number;
    prompt_version?: string;
    context_chars?: number;
    memory_selection?: unknown[];
    context?: { omitted_history_records?: number };
  };
}

export interface OperationsTask {
  id: string;
  business: OpsBusiness;
  state: string;
  created: number;
  updated: number;
  version: number;
  attempts: number;
  error_code?: string | null;
  lease_until?: number | null;
  events: OpsEventItem[];
  result?: OpsResult | null;
}

export interface PromptSpec {
  id: string;
  version: string;
  role: string | string[];
  task: string | string[];
  constraints: string | string[];
  output_format: string | string[];
  sha256: string;
}

export interface MemoryRecipe {
  business: OpsBusiness;
  code: string;
  title: string;
  text: string;
}

export interface OperationsCatalog {
  prompts: PromptSpec[];
  memory_recipes: MemoryRecipe[];
  model_call_budget: number;
  attempt_budget: number;
}

export interface ProceduralMemory {
  business: string;
  code: string;
  title: string;
  text: string;
  expires: number;
  source_task: string;
}

export interface TraceSpan {
  name: string;
  start_ns: number;
  end_ns: number;
  status: string;
  attributes?: Record<string, unknown>;
}

export interface SystemSchemaStatus {
  materialReady: boolean;
  materialTableExists: boolean;
  repair: string;
}
