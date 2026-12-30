import React, { useMemo, useState } from 'react';
import { api } from '../api/client';
import {
  CorrectionStateBlock,
  type CorrectionActionTarget,
} from '../components/CorrectionStateBlock';
import { Icon } from '../components/Icons';
import {
  DataTable,
  EmptyState,
  ErrorNotice,
  GuardStrip,
  PageHead,
  SearchToolbar,
} from '../components/UiPrimitives';
import type {
  AppliedCorrection,
  ArchiveRevision,
  ChangeConflictReport,
  ChangeFollowup,
  ChangeReport,
  ChangeReview,
  Department,
  Employee,
  EmploymentRecord,
  EvidenceItem,
  EvidenceWithdrawal,
  FactVersion,
  RenewalContext,
  ReviewReopen,
  UserInfo,
} from '../types';
import {
  changeKinds,
  conflictCodes,
  day,
  fmt,
  parsePositiveIdList,
} from '../utils/format';
import type { DialogSetter } from './MaterialsView';

export function PeopleListView({
  rows,
  departments,
  search,
  onSearchChange,
  onOpenEmployee,
  onReloadPeople,
  openDialog,
  closeDialog,
  notify,
}: {
  rows: Employee[];
  departments: Department[];
  search: string;
  onSearchChange: (q: string) => void;
  onOpenEmployee: (id: number) => void;
  onReloadPeople: () => Promise<void>;
  openDialog: DialogSetter;
  closeDialog: () => void;
  notify: (msg: string) => void;
}) {
  const filteredRows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter((r) => !q || JSON.stringify(r).toLowerCase().includes(q));
  }, [rows, search]);

  function openNewEmployee() {
    openDialog({
      title: '新建员工',
      render: () => (
        <NewEmployeeForm
          departments={departments}
          onClose={closeDialog}
          onCreated={async (id) => {
            closeDialog();
            onOpenEmployee(id);
            notify('员工已创建。');
          }}
        />
      ),
    });
  }

  function openFindPerson() {
    openDialog({
      title: '精确查找人员',
      render: () => (
        <FindPersonForm
          onFound={async (id) => {
            closeDialog();
            onOpenEmployee(id);
          }}
        />
      ),
    });
  }

  function openDepartments() {
    openDialog({
      title: '部门管理',
      render: () => (
        <DepartmentsDialogContent
          departments={departments}
          onCreated={async () => {
            closeDialog();
            await onReloadPeople();
            notify('部门已创建。');
          }}
        />
      ),
    });
  }

  return (
    <>
      <PageHead
        kicker="FOLIO 05 · 人员与部门名册"
        title="人员与部门"
        subtitle="查找人员并核对当前部门与任职区间。"
        actions={
          <>
            <button
              type="button"
              className="text"
              data-action="departments"
              onClick={openDepartments}
            >
              管理部门
            </button>
            <button
              type="button"
              className="primary"
              data-action="new-employee"
              onClick={openNewEmployee}
            >
              <Icon name="plus" />
              新建员工
            </button>
          </>
        }
      />
      <GuardStrip
        items={['姓名可能重名', '出生日期辅助消歧', { text: '历史以任职区间为准', tone: 'warn' }]}
      />
      <SearchToolbar
        placeholder="搜索姓名、员工编号或部门"
        value={search}
        onChange={onSearchChange}
        countText={`${filteredRows.length} 名员工`}
      />
      <div id="list">
        {filteredRows.length ? (
          <DataTable
            rowKey={(r) => r.id}
            rows={filteredRows}
            columns={[
              {
                label: '员工姓名',
                render: (r) => (
                  <>
                    <button
                      type="button"
                      className="row-link"
                      data-employee={r.id}
                      onClick={() => onOpenEmployee(r.id)}
                    >
                      {r.name}
                    </button>
                    <small className="mono">{r.id}</small>
                  </>
                ),
              },
              { label: '当前部门', render: (r) => r.departmentName },
              {
                label: '出生日期',
                render: (r) => <span className="mono">{day(r.birthDate)}</span>,
              },
              {
                label: '',
                render: (r) => (
                  <button
                    type="button"
                    className="text table-action"
                    data-action="employee-detail"
                    data-id={r.id}
                    onClick={() => onOpenEmployee(r.id)}
                  >
                    查看档案
                  </button>
                ),
              },
            ]}
          />
        ) : (
          <EmptyState
            title="没有符合条件的员工"
            sub="可用精确查找，或核对姓名与编号。"
          />
        )}
      </div>
      <div className="list-footer">
        <span>
          最近 100 名员工 · {departments.length} 个部门。精确查找需姓名与出生日期。
        </span>
        <button
          type="button"
          className="text"
          data-action="find-person"
          onClick={openFindPerson}
        >
          精确查找
        </button>
      </div>
    </>
  );
}

function NewEmployeeForm({
  departments,
  onClose,
  onCreated,
}: {
  departments: Department[];
  onClose: () => void;
  onCreated: (id: number) => Promise<void>;
}) {
  const [name, setName] = useState('');
  const [departmentId, setDepartmentId] = useState('');
  const [startDate, setStartDate] = useState('');
  const [birthDate, setBirthDate] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const emp = await api<Employee>('employees', {
        method: 'POST',
        body: {
          name: name.trim(),
          departmentId: departmentId ? Number(departmentId) : null,
          startDate,
          birthDate: birthDate || null,
        },
      });
      await onCreated(emp.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="employee" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="name">员工姓名</label>
        <input
          id="name"
          name="name"
          type="text"
          required
          maxLength={100}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="departmentId">初始任职部门</label>
        <select
          id="departmentId"
          name="departmentId"
          required
          value={departmentId}
          onChange={(e) => setDepartmentId(e.target.value)}
        >
          <option value="">选择部门</option>
          {departments.map((d) => (
            <option key={d.id} value={d.id}>
              {d.name}（{d.id}）
            </option>
          ))}
        </select>
      </div>
      <div className="form-grid">
        <div className="field">
          <label htmlFor="startDate">入职日期</label>
          <input
            id="startDate"
            name="startDate"
            type="date"
            required
            value={startDate}
            onChange={(e) => setStartDate(e.target.value)}
          />
        </div>
        <div className="field">
          <label htmlFor="birthDate">出生日期（可留空）</label>
          <input
            id="birthDate"
            name="birthDate"
            type="date"
            value={birthDate}
            onChange={(e) => setBirthDate(e.target.value)}
          />
        </div>
      </div>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="button" data-action="close-dialog" onClick={onClose}>
          取消
        </button>
        <button type="submit" className="primary" disabled={busy}>
          {busy ? '正在处理…' : '创建员工'}
        </button>
      </div>
    </form>
  );
}

function FindPersonForm({ onFound }: { onFound: (id: number) => Promise<void> }) {
  const [name, setName] = useState('');
  const [birthDate, setBirthDate] = useState('');
  const [warning, setWarning] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    setWarning('');
    try {
      const qs = new URLSearchParams({
        name: name.trim(),
        ...(birthDate ? { birthDate } : {}),
      });
      const data = await api<{ status: string; message?: string; data?: Employee[] }>(
        `employees/search?${qs}`,
      );
      if (data.status === 'ok' && data.data?.[0]) {
        await onFound(data.data[0].id);
      } else {
        setWarning(data.message || '未找到匹配人员。');
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="find-person" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="name">姓名</label>
        <input
          id="name"
          name="name"
          type="text"
          required
          maxLength={100}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="birthDate">出生日期（同名时补充）</label>
        <input
          id="birthDate"
          name="birthDate"
          type="date"
          value={birthDate}
          onChange={(e) => setBirthDate(e.target.value)}
        />
      </div>
      <div id="find-results">
        {warning ? <div className="notice warning">{warning}</div> : null}
      </div>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="submit" className="primary" disabled={busy}>
          {busy ? '正在处理…' : '查找人员'}
        </button>
      </div>
    </form>
  );
}

function DepartmentsDialogContent({
  departments,
  onCreated,
}: {
  departments: Department[];
  onCreated: () => Promise<void>;
}) {
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await api('departments', { method: 'POST', body: { name: name.trim() } });
      await onCreated();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <DataTable
        mobile={false}
        rowKey={(r) => r.id}
        rows={departments}
        columns={[
          { label: '部门名称', render: (r) => r.name },
          { label: '部门编号', num: true, render: (r) => r.id },
        ]}
      />
      <form data-form="department" onSubmit={handleSubmit}>
        <div className="field">
          <label htmlFor="name">新部门名称</label>
          <input
            id="name"
            name="name"
            type="text"
            required
            maxLength={100}
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </div>
        <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
        <div className="form-footer">
          <button type="submit" className="primary" disabled={busy}>
            {busy ? '正在处理…' : '创建部门'}
          </button>
        </div>
      </form>
    </>
  );
}

function VersionTimeline({
  rows,
  showCurrentBadge = true,
}: {
  rows: FactVersion[] | null;
  showCurrentBadge?: boolean;
}) {
  if (!rows || !rows.length) {
    return <p className="small">暂无可用的版本记录。</p>;
  }
  return (
    <ol className="timeline">
      {rows.map((v, idx) => (
        <li key={`${v.versionNo}-${idx}`}>
          <strong>
            v{v.versionNo} · {changeKinds[v.changeKind] || v.changeKind}
          </strong>{' '}
          {showCurrentBadge && !v.systemTo ? (
            <span className="status allow">当前认知</span>
          ) : null}
          <p>
            {v.departmentName} · 业务 {day(v.validFrom)} — {v.validTo ? day(v.validTo) : '至今'}
          </p>
          <p>
            系统 {fmt(v.systemFrom)} — {v.systemTo ? fmt(v.systemTo) : '至今'}
          </p>
          <p>
            操作人 {v.operatorName}
            {v.sourceReportId ? ` · 来源申报 #${v.sourceReportId}` : ''}
          </p>
        </li>
      ))}
    </ol>
  );
}

export interface PersonBundle {
  employee: Employee;
  history: EmploymentRecord[];
  revisions: ArchiveRevision[];
  versions: FactVersion[] | null;
  conflicts: ChangeConflictReport[] | null;
  changeBundle?: {
    reports: ChangeReport[];
    reviews: ChangeReview[];
    evidence: EvidenceItem[];
    followups: ChangeFollowup[] | null;
    withdrawals: EvidenceWithdrawal[] | null;
    reopens: ReviewReopen[] | null;
    corrections: AppliedCorrection[] | null;
    factVersions: FactVersion[] | null;
  } | null;
  changeError?: unknown;
}

export function PersonDetailView({
  bundle,
  user,
  onBack,
  onReloadEmployee,
  openDialog,
  closeDialog,
  notify,
}: {
  bundle: PersonBundle;
  user: UserInfo;
  onBack: () => void;
  onReloadEmployee: (id: number) => Promise<void>;
  openDialog: DialogSetter;
  closeDialog: () => void;
  notify: (msg: string) => void;
}) {
  const { employee, history, revisions, versions, conflicts, changeBundle, changeError } = bundle;
  const [asOfInput, setAsOfInput] = useState('');
  const [asOfHit, setAsOfHit] = useState<{
    checked: boolean;
    raw: string;
    matched?: EmploymentRecord;
  }>({ checked: false, raw: '' });
  const [tenureError, setTenureError] = useState('');

  const [systemTimeInput, setSystemTimeInput] = useState('');
  const [versionAtResult, setVersionAtResult] = useState<{
    at: string;
    rows: FactVersion[];
  } | null>(null);
  const [versionAtBusy, setVersionAtBusy] = useState(false);
  const [versionAtError, setVersionAtError] = useState('');

  function handleTenureLocate(e: React.FormEvent) {
    e.preventDefault();
    setTenureError('');
    if (!asOfInput) {
      setTenureError('请选择 asOf 日期。');
      return;
    }
    const hit = history.find((h) => {
      const from = h.validFrom ? String(h.validFrom).slice(0, 10) : '';
      const to = h.validTo ? String(h.validTo).slice(0, 10) : '';
      return from && asOfInput >= from && (!to || asOfInput < to);
    });
    setAsOfHit({ checked: true, raw: asOfInput, matched: hit });
    if (hit) {
      setTimeout(() => {
        document
          .querySelector('.tenure-item.is-asof')
          ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }, 20);
    }
  }

  async function handleVersionAt(e: React.FormEvent) {
    e.preventDefault();
    if (versionAtBusy) return;
    setVersionAtError('');
    if (!systemTimeInput) {
      setVersionAtError('请选择要回看的系统时间。');
      return;
    }
    const at = systemTimeInput.length === 16 ? `${systemTimeInput}:00` : systemTimeInput;
    setVersionAtBusy(true);
    try {
      const rows = await api<FactVersion[]>(
        `employees/${employee.id}/fact-versions/at?systemTime=${encodeURIComponent(at)}`,
      );
      setVersionAtResult({ at, rows });
    } catch (err) {
      setVersionAtError(err instanceof Error ? err.message : String(err));
    } finally {
      setVersionAtBusy(false);
    }
  }

  function focusReport(reportId: number) {
    const item = document.getElementById(`change-report-${reportId}`);
    if (item) {
      item.scrollIntoView({ behavior: 'smooth', block: 'center' });
      item.focus({ preventScroll: true });
    } else {
      notify('关联申报尚未加载，请刷新档案。');
    }
  }

  function openNewChangeReport() {
    openDialog({
      title: '提交变更申报',
      render: () => (
        <ChangeReportForm
          employeeId={employee.id}
          onDone={async () => {
            closeDialog();
            await onReloadEmployee(employee.id);
            notify('变更申报已保存，等待人工核查。');
          }}
        />
      ),
    });
  }

  function openReviewChangeReport(reportId: number) {
    openDialog({
      title: '记录人工核查结论',
      render: () => (
        <ChangeReviewForm
          employeeId={employee.id}
          reportId={reportId}
          onDone={async () => {
            closeDialog();
            await onReloadEmployee(employee.id);
            notify('人工核查结论已保存。');
          }}
        />
      ),
    });
  }

  function openAddEvidence(reportId: number) {
    openDialog({
      title: '补充申报材料',
      render: () => (
        <SimpleReportForm
          formName="add-change-evidence"
          buttonLabel="补充材料"
          fields={[
            {
              id: 'evidenceIds',
              label: '新增任职材料编号（多个用逗号分隔）',
              maxLength: 400,
              required: true,
            },
          ]}
          hint="仅可添加同一任职记录的材料，提交核查结论后不能再补充。"
          onSubmitValues={async (vals) => {
            const evidenceIds = parsePositiveIdList(vals.evidenceIds, true);
            await api(`employees/${employee.id}/change-reports/${reportId}/evidence`, {
              method: 'POST',
              body: { evidenceIds },
            });
            closeDialog();
            await onReloadEmployee(employee.id);
            notify('材料已关联，等待人工核查。');
          }}
        />
      ),
    });
  }

  function openWithdrawEvidence(reportId: number) {
    openDialog({
      title: '撤回错误材料关联',
      render: () => (
        <SimpleReportForm
          formName="withdraw-change-evidence"
          buttonLabel="确认撤回关联"
          fields={[
            {
              id: 'evidenceId',
              label: '要撤回的材料编号',
              type: 'number',
              min: 1,
              required: true,
            },
            {
              id: 'reason',
              label: '撤回原因',
              textarea: true,
              maxLength: 500,
              required: true,
            },
          ]}
          hint="只撤回本申报的关联，材料原文和撤回历史保留。已核查申报不可撤回。"
          onSubmitValues={async (vals) => {
            const evidenceId = Number(vals.evidenceId);
            if (!Number.isSafeInteger(evidenceId) || evidenceId < 1) {
              throw new Error('材料编号须为正整数。');
            }
            await api(
              `employees/${employee.id}/change-reports/${reportId}/evidence/${evidenceId}/withdraw`,
              { method: 'POST', body: { reason: vals.reason.trim() } },
            );
            closeDialog();
            await onReloadEmployee(employee.id);
            notify('材料关联已撤回，历史已保留。');
          }}
        />
      ),
    });
  }

  function openReopenReview(reportId: number) {
    openDialog({
      title: '标记重新核查',
      render: () => (
        <SimpleReportForm
          formName="reopen-change-review"
          buttonLabel="确认标记重新核查"
          fields={[
            {
              id: 'reason',
              label: '发现的问题与复核原因',
              textarea: true,
              maxLength: 500,
              required: true,
            },
          ]}
          hint="标记后原申报停止执行，原结论保留。请补充新材料并通过后续申报重新核查；已执行事实不可通过本操作撤销。"
          onSubmitValues={async (vals) => {
            await api(`employees/${employee.id}/change-reports/${reportId}/reopen`, {
              method: 'POST',
              body: { reason: vals.reason.trim() },
            });
            closeDialog();
            await onReloadEmployee(employee.id);
            notify('已暂停原申报执行，请提交后续申报重新核查。');
          }}
        />
      ),
    });
  }

  function openFollowup(reportId: number) {
    openDialog({
      title: '提交补充核查',
      render: () => (
        <SimpleReportForm
          formName="change-followup"
          buttonLabel="提交补充核查"
          fields={[
            {
              id: 'evidenceIds',
              label: '新增任职材料编号（多个用逗号分隔）',
              maxLength: 400,
              required: true,
            },
            {
              id: 'reason',
              label: '补充说明',
              textarea: true,
              maxLength: 500,
              required: true,
            },
          ]}
          hint="新申报保留原材料与原核查结论，仍需人工核查。"
          onSubmitValues={async (vals) => {
            const evidenceIds = parsePositiveIdList(vals.evidenceIds, true);
            await api(`employees/${employee.id}/change-reports/${reportId}/followup`, {
              method: 'POST',
              body: { evidenceIds, reason: vals.reason.trim() },
            });
            closeDialog();
            await onReloadEmployee(employee.id);
            notify('补充核查已提交，等待人工核查。');
          }}
        />
      ),
    });
  }

  async function openRenewCorrection(target: CorrectionActionTarget) {
    try {
      const ctx = await api<RenewalContext>(
        `employees/${target.employeeId}/change-reports/${target.reportId}/renewal-context`,
      );
      openDialog({
        title: '过期纠错重新办理',
        render: () => (
          <RenewCorrectionForm
            target={target}
            ctx={ctx}
            onDone={async () => {
              closeDialog();
              await onReloadEmployee(target.employeeId);
              notify('已创建新的待核查申请；旧记录保留，不再执行。');
            }}
          />
        ),
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    }
  }

  function openNewAppliedCorrection(target: CorrectionActionTarget) {
    openDialog({
      title: '提出执行后纠错',
      render: () => (
        <AppliedCorrectionForm
          target={target}
          onDone={async () => {
            closeDialog();
            await onReloadEmployee(target.employeeId);
            notify('纠错申请已保存，尚未修改事实，等待人工核查。');
          }}
        />
      ),
    });
  }

  function openApplyChangeReport(target: CorrectionActionTarget) {
    openDialog({
      title: '核对并执行更正',
      render: () => (
        <ApplyChangeReportForm
          target={target}
          onDone={async () => {
            closeDialog();
            await onReloadEmployee(target.employeeId);
            notify('更正已执行，新事实版本已保存。');
          }}
        />
      ),
    });
  }

  const decisionLabel: Record<string, string> = {
    SUPPORTED: '证据支持',
    INSUFFICIENT: '证据不足',
    CONFLICT: '证据冲突',
  };

  return (
    <>
      <div className="breadcrumb">
        <button type="button" className="text" data-action="back" onClick={onBack}>
          返回工作区
        </button>
        <Icon name="chevron" />
        <span>人员档案</span>
      </div>
      <PageHead
        kicker={`PERSONNEL DOSSIER · EMP-${employee.id}`}
        title={employee.name}
        subtitle={`员工编号 ${employee.id} · 当前部门 ${employee.departmentName}`}
      />
      <GuardStrip
        items={[
          `员工 ${employee.id}`,
          '任职区间 [valid_from, valid_to)',
          `${history.length} 段记录`,
        ]}
      />

      <div className="split wide">
        <section className="stack">
          <div className="panel">
            <div className="section-head">
              <h2>任职时间线</h2>
              <span className="small">按生效日期</span>
            </div>
            <form
              className="tenure-locate"
              data-form="tenure-locate"
              onSubmit={handleTenureLocate}
            >
              <div className="field">
                <label htmlFor="tenure-asof">asOf 截止日期</label>
                <input
                  id="tenure-asof"
                  name="asOf"
                  type="date"
                  required
                  value={asOfInput}
                  onChange={(e) => setAsOfInput(e.target.value)}
                />
              </div>
              <button type="submit">定位区间</button>
              <p className="small">高亮包含该日期的区间，不改变权限判断。</p>
              <div className="form-error">
                {tenureError ? <ErrorNotice error={tenureError} /> : null}
              </div>
            </form>

            <div id="tenure-locate-result" className="tenure-result">
              {asOfHit.checked ? (
                asOfHit.matched ? (
                  <div className="notice success">
                    {asOfHit.raw} 落在{' '}
                    <span className="mono">
                      [
                      {asOfHit.matched.validFrom
                        ? String(asOfHit.matched.validFrom).slice(0, 10)
                        : ''}
                      ,{' '}
                      {asOfHit.matched.validTo
                        ? String(asOfHit.matched.validTo).slice(0, 10)
                        : '至今'}
                      )
                    </span>
                    ，当时部门为 <b>{asOfHit.matched.departmentName}</b>
                    。区间定位基于业务后端返回的任职记录，不改变权限判断。
                  </div>
                ) : (
                  <div className="notice warning">
                    {asOfHit.raw} 没有落在任何已返回的任职区间。可能该日期无任职记录，或记录超出当前账户可见范围。
                  </div>
                )
              ) : null}
            </div>

            <ol className="tenure-list">
              {history.map((h) => {
                const from = h.validFrom ? String(h.validFrom).slice(0, 10) : '';
                const to = h.validTo ? String(h.validTo).slice(0, 10) : '';
                const isAsOf = asOfHit.matched?.id === h.id;
                return (
                  <li
                    key={h.id}
                    className={`tenure-item${h.current ? ' is-current' : ''}${isAsOf ? ' is-asof' : ''}`}
                    data-from={from}
                    data-to={to}
                    data-dept={h.departmentName}
                  >
                    <span className="tenure-marker" aria-hidden="true" />
                    <div className="tenure-body">
                      <div className="tenure-top">
                        <strong>{h.departmentName}</strong>
                        {h.current ? <span className="status ready">当前任职</span> : null}
                      </div>
                      <p className="tenure-range">
                        [{day(h.validFrom)}, {h.validTo ? day(h.validTo) : '至今'})
                      </p>
                      <p className="small">
                        记录 #{h.id} · 写入于 {fmt(h.recordedAt)}
                      </p>
                    </div>
                  </li>
                );
              })}
            </ol>

            <div className="notice">
              区间含开始日、不含结束日；历史归属以任职区间为准，不用当前部门替代。
            </div>
          </div>

          <div className="panel">
            <div className="section-head">
              <h2>事实版本</h2>
              <span className="small">系统记录时间</span>
            </div>
            <VersionTimeline rows={versions} />
            <div className="notice">
              业务区间表示何时属于哪个部门；系统区间表示系统从何时起这样记录。版本只追加不覆盖。
            </div>
            <form data-form="version-at" onSubmit={handleVersionAt}>
              <div className="form-grid">
                <div className="field">
                  <label htmlFor="systemTime">按系统时间回看</label>
                  <input
                    id="systemTime"
                    name="systemTime"
                    type="datetime-local"
                    step={1}
                    value={systemTimeInput}
                    onChange={(e) => setSystemTimeInput(e.target.value)}
                  />
                </div>
              </div>
              <div className="form-error">
                {versionAtError ? <ErrorNotice error={versionAtError} /> : null}
              </div>
              <div className="form-footer">
                <button type="submit" disabled={versionAtBusy}>
                  {versionAtBusy ? '正在处理…' : '查看该时刻'}
                </button>
              </div>
            </form>
            <div id="version-at">
              {versionAtResult ? (
                <>
                  <div className="section-head">
                    <h3>{fmt(versionAtResult.at)} 的系统认知</h3>
                    <span className="small">{versionAtResult.rows.length} 条</span>
                  </div>
                  {versionAtResult.rows.length ? (
                    <VersionTimeline rows={versionAtResult.rows} showCurrentBadge={false} />
                  ) : (
                    <p className="small">该时刻没有开放的版本。</p>
                  )}
                </>
              ) : null}
            </div>
          </div>
        </section>

        <aside className="stack">
          <div className="panel">
            <div className="section-head">
              <h2>调岗修订</h2>
              <span className="small">{revisions.length} 次</span>
            </div>
            {revisions.length ? (
              revisions.map((r) => {
                const old = history.find((h) => h.id === r.oldEmploymentId);
                const next = history.find((h) => h.id === r.newEmploymentId);
                return (
                  <div className="quote" key={r.transferRequestId}>
                    <b>申请 #{r.transferRequestId}</b>
                    <div className="diff-list">
                      <div>字段</div>
                      <div>变更前</div>
                      <div>变更后</div>
                      <div className="diff-key">部门</div>
                      <div className="diff-before">
                        {old?.departmentName || `任职 #${r.oldEmploymentId}`}
                      </div>
                      <div className="diff-after">
                        {next?.departmentName || `任职 #${r.newEmploymentId}`}
                      </div>
                      <div className="diff-key">业务区间</div>
                      <div className="diff-before mono">
                        {old
                          ? `[${day(old.validFrom)}, ${old.validTo ? day(old.validTo) : '至今'})`
                          : '—'}
                      </div>
                      <div className="diff-after mono">
                        {next
                          ? `[${day(next.validFrom)}, ${next.validTo ? day(next.validTo) : '至今'})`
                          : '—'}
                      </div>
                    </div>
                    <p className="small">
                      {r.reason} · 操作人 {r.operatorName} · {fmt(r.recordedAt)}
                    </p>
                  </div>
                );
              })
            ) : (
              <EmptyState title="暂无调岗修订" sub="初始任职不属于调岗修订。" />
            )}
          </div>

          <div className="panel">
            <div className="section-head">
              <h2>待核查冲突提示</h2>
              <span className="small">只提示，不改结论</span>
            </div>
            {conflicts === null ? (
              <p className="small">当前账户无权查看核查材料，或业务服务尚未完成版本升级。</p>
            ) : !conflicts.length ? (
              <p className="small">没有待核查的申报。</p>
            ) : (
              (() => {
                const withSignals = conflicts.filter((r) => (r.signals || []).length);
                if (!withSignals.length) {
                  return (
                    <p className="small">
                      待核查申报暂未发现确定性矛盾；这不代表材料内容已经核实。
                    </p>
                  );
                }
                return withSignals.map((r) => (
                  <div className="quote" key={r.reportId}>
                    <b>
                      申报 #{r.reportId} · {r.fieldName} → {r.reportedValue}
                    </b>
                    <ul className="help-list">
                      {(r.signals || []).map((s, idx) => (
                        <li key={idx}>
                          <strong>
                            {s.severity === 'BLOCKING' ? '按当前内容必然被拒' : '需人工判断'}
                          </strong>{' '}
                          {conflictCodes[s.code] || s.code}：{s.message}
                        </li>
                      ))}
                    </ul>
                  </div>
                ));
              })()
            )}
            <div className="notice">规则只用于分诊，结论仍由人工填写。</div>
          </div>
        </aside>
      </div>

      {['ADMIN', 'HR', 'REVIEWER'].includes(user.role) ? (
        <section className="panel">
          {changeError ? (
            <>
              <h2>档案变更核查</h2>
              <ErrorNotice error={changeError} />
            </>
          ) : !changeBundle ? (
            <>
              <h2>档案变更核查</h2>
              <p>正在加载…</p>
            </>
          ) : (
            <>
              <div className="section-head">
                <h2>档案变更核查</h2>
                {user.role === 'ADMIN' || user.role === 'HR' ? (
                  <button
                    type="button"
                    className="text"
                    data-action="new-change-report"
                    data-employee-id={employee.id}
                    onClick={openNewChangeReport}
                  >
                    提交变更申报
                  </button>
                ) : null}
              </div>
              <p className="small">申报与核查结论不直接修改任职记录，也不判断动机。</p>
              {changeBundle.followups === null ? (
                <p className="small">补充核查功能暂不可用，请联系管理员完成升级。</p>
              ) : null}
              {changeBundle.withdrawals === null ? (
                <p className="small">撤回材料关联暂不可用，请联系管理员检查权限或完成升级。</p>
              ) : null}

              {changeBundle.reports.length ? (
                changeBundle.reports.map((r) => {
                  const review = changeBundle.reviews.find((x) => x.reportId === r.id);
                  const superseded = changeBundle.corrections?.some(
                    (x) => x.parentReportId === r.id,
                  );
                  const reopened = changeBundle.reopens?.find((x) => x.reportId === r.id);
                  const ids = r.evidenceIds ?? (r.evidenceId ? [r.evidenceId] : []);
                  const previous = changeBundle.followups?.find(
                    (x) => x.followupReportId === r.id,
                  );
                  const next = changeBundle.followups?.find((x) => x.previousReportId === r.id);
                  const sources = ids.map((x) => {
                    const src = changeBundle.evidence.find((e) => e.id === x);
                    return src
                      ? `#${src.id} ${src.title} — ${src.content}`
                      : `#${x} 关联材料不可用`;
                  });
                  const canEdit = user.role === 'ADMIN' || user.role === 'HR';
                  return (
                    <article
                      className="quote"
                      id={`change-report-${r.id}`}
                      tabIndex={-1}
                      key={r.id}
                    >
                      <b>
                        申报 #{r.id} · {r.changeType} · {r.fieldName}
                      </b>
                      {previous ? <p>补充自申报 #{previous.previousReportId}</p> : null}
                      {next ? <p>后续申报 #{next.followupReportId}</p> : null}
                      <p>
                        任职 #{r.employmentId}：{r.previousValue ?? '未提供'} → {r.reportedValue}
                      </p>
                      <p>
                        原因：{r.reason}；提交人 {r.submittedBy} · {fmt(r.recordedAt)}
                      </p>

                      <CorrectionStateBlock
                        report={r}
                        review={review}
                        versions={changeBundle.factVersions}
                        relations={changeBundle.corrections}
                        reopened={reopened}
                        role={user.role}
                        employeeId={employee.id}
                        onFocusReport={focusReport}
                        onRenewCorrection={openRenewCorrection}
                        onNewAppliedCorrection={openNewAppliedCorrection}
                        onApplyChangeReport={openApplyChangeReport}
                      />

                      <p>
                        证据：
                        {sources.length
                          ? sources.map((s, idx) => (
                              <React.Fragment key={idx}>
                                {idx > 0 ? <br /> : null}
                                {s}
                              </React.Fragment>
                            ))
                          : '未关联材料'}
                      </p>

                      {(changeBundle.withdrawals || [])
                        .filter((w) => w.reportId === r.id)
                        .map((w, idx) => (
                          <p className="small" key={idx}>
                            已撤回关联 #{w.evidenceId}：{w.reason}；{w.withdrawnBy} ·{' '}
                            {fmt(w.withdrawnAt)}
                          </p>
                        ))}

                      {!review &&
                      !superseded &&
                      changeBundle.withdrawals !== null &&
                      ids.length &&
                      canEdit ? (
                        <button
                          type="button"
                          className="text"
                          data-action="withdraw-change-evidence"
                          data-employee-id={employee.id}
                          data-report-id={r.id}
                          onClick={() => openWithdrawEvidence(r.id)}
                        >
                          撤回错误关联
                        </button>
                      ) : null}

                      {reopened ? (
                        <div className="notice warning">
                          需重新核查：{reopened.reason}；{reopened.reopenedBy} ·{' '}
                          {fmt(reopened.reopenedAt)}。原结论保留，该申报不可执行。
                        </div>
                      ) : null}

                      {review &&
                      !superseded &&
                      changeBundle.factVersions !== null &&
                      !changeBundle.factVersions.some((v) => v.sourceReportId === r.id) &&
                      changeBundle.reopens !== null &&
                      !reopened &&
                      !next &&
                      canEdit ? (
                        <button
                          type="button"
                          className="text"
                          data-action="reopen-change-review"
                          data-employee-id={employee.id}
                          data-report-id={r.id}
                          onClick={() => openReopenReview(r.id)}
                        >
                          标记重新核查
                        </button>
                      ) : null}

                      {superseded && !review ? (
                        <p>旧申请已转后续，停止本轮核查。</p>
                      ) : review ? (
                        <>
                          <p>
                            核查：{decisionLabel[review.decision] || review.decision}；
                            {review.rationale}
                            <br />
                            {review.reviewedBy} · {fmt(review.reviewedAt)}
                          </p>
                          {changeBundle.followups !== null &&
                          !superseded &&
                          !next &&
                          (['INSUFFICIENT', 'CONFLICT'].includes(review.decision) || reopened) &&
                          canEdit ? (
                            <button
                              type="button"
                              className="text"
                              data-action="change-followup"
                              data-employee-id={employee.id}
                              data-report-id={r.id}
                              onClick={() => openFollowup(r.id)}
                            >
                              提交补充核查
                            </button>
                          ) : null}
                        </>
                      ) : (
                        <>
                          <p>待核查</p>
                          {canEdit ? (
                            <button
                              type="button"
                              className="text"
                              data-action="add-change-evidence"
                              data-employee-id={employee.id}
                              data-report-id={r.id}
                              onClick={() => openAddEvidence(r.id)}
                            >
                              补充材料
                            </button>
                          ) : null}
                          <button
                            type="button"
                            className="text"
                            data-action="review-change-report"
                            data-employee-id={employee.id}
                            data-report-id={r.id}
                            onClick={() => openReviewChangeReport(r.id)}
                          >
                            记录核查结论
                          </button>
                        </>
                      )}
                    </article>
                  );
                })
              ) : (
                <EmptyState title="暂无变更申报" sub="申报是待核查信息，不代表已修改档案。" />
              )}
            </>
          )}
        </section>
      ) : null}
    </>
  );
}

function ChangeReportForm({
  employeeId,
  onDone,
}: {
  employeeId: number;
  onDone: () => Promise<void>;
}) {
  const [employmentId, setEmploymentId] = useState('');
  const [evidenceIds, setEvidenceIds] = useState('');
  const [changeType, setChangeType] = useState('BACKFILL');
  const [fieldName, setFieldName] = useState('valid_to');
  const [previousValue, setPreviousValue] = useState('');
  const [reportedValue, setReportedValue] = useState('');
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const parsedIds = parsePositiveIdList(evidenceIds, false);
      const capability = await api<{ multiEvidenceReady?: boolean }>(
        'system/change-report-capability',
      );
      if (capability.multiEvidenceReady !== true) {
        throw new Error('当前业务服务尚未完成多材料功能升级，无法提交。');
      }
      await api(`employees/${employeeId}/change-reports`, {
        method: 'POST',
        body: {
          employmentId: Number(employmentId),
          evidenceIds: parsedIds,
          changeType,
          fieldName,
          previousValue: previousValue.trim() || null,
          reportedValue: reportedValue.trim(),
          reason: reason.trim(),
        },
      });
      await onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="change-report" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="employmentId">任职记录编号</label>
        <input
          id="employmentId"
          name="employmentId"
          type="number"
          required
          min={1}
          step={1}
          value={employmentId}
          onChange={(e) => setEmploymentId(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="evidenceIds">关联任职材料编号（可选，多个用逗号分隔）</label>
        <input
          id="evidenceIds"
          name="evidenceIds"
          type="text"
          maxLength={400}
          value={evidenceIds}
          onChange={(e) => setEvidenceIds(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="changeType">申报类型</label>
        <select
          id="changeType"
          name="changeType"
          value={changeType}
          onChange={(e) => setChangeType(e.target.value)}
        >
          <option value="BACKFILL">补录</option>
          <option value="CORRECTION">更正</option>
        </select>
      </div>
      <div className="field">
        <label htmlFor="fieldName">申报字段</label>
        <select
          id="fieldName"
          name="fieldName"
          value={fieldName}
          onChange={(e) => setFieldName(e.target.value)}
        >
          <option value="valid_to">任职结束日期</option>
          <option value="valid_from">任职开始日期</option>
          <option value="department">部门</option>
        </select>
      </div>
      <div className="field">
        <label htmlFor="previousValue">原值（未知可留空）</label>
        <input
          id="previousValue"
          name="previousValue"
          type="text"
          value={previousValue}
          onChange={(e) => setPreviousValue(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="reportedValue">申报值</label>
        <input
          id="reportedValue"
          name="reportedValue"
          type="text"
          required
          maxLength={500}
          value={reportedValue}
          onChange={(e) => setReportedValue(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="reason">申报原因</label>
        <textarea
          id="reason"
          name="reason"
          required
          maxLength={500}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
        />
      </div>
      <p className="small">仅保存待核查申报，不会修改任职事实。</p>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button className="primary" type="submit" disabled={busy}>
          {busy ? '正在处理…' : '提交申报'}
        </button>
      </div>
    </form>
  );
}

function ChangeReviewForm({
  employeeId,
  reportId,
  onDone,
}: {
  employeeId: number;
  reportId: number;
  onDone: () => Promise<void>;
}) {
  const [decision, setDecision] = useState('SUPPORTED');
  const [rationale, setRationale] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await api(`employees/${employeeId}/change-reports/${reportId}/review`, {
        method: 'POST',
        body: { decision, rationale: rationale.trim() },
      });
      await onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="change-review" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="decision">核查结论</label>
        <select
          id="decision"
          name="decision"
          value={decision}
          onChange={(e) => setDecision(e.target.value)}
        >
          <option value="SUPPORTED">现有证据支持</option>
          <option value="INSUFFICIENT">证据不足</option>
          <option value="CONFLICT">证据冲突</option>
        </select>
      </div>
      <div className="field">
        <label htmlFor="rationale">核查依据</label>
        <textarea
          id="rationale"
          name="rationale"
          required
          maxLength={1000}
          value={rationale}
          onChange={(e) => setRationale(e.target.value)}
        />
      </div>
      <p className="small">结论一经提交不能覆盖；不执行档案更改，也不判断修改动机。</p>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button className="primary" type="submit" disabled={busy}>
          {busy ? '正在处理…' : '提交核查'}
        </button>
      </div>
    </form>
  );
}

function SimpleReportForm({
  formName,
  buttonLabel,
  fields,
  hint,
  onSubmitValues,
}: {
  formName: string;
  buttonLabel: string;
  fields: Array<{
    id: string;
    label: string;
    type?: string;
    min?: number;
    maxLength?: number;
    required?: boolean;
    textarea?: boolean;
  }>;
  hint: string;
  onSubmitValues: (values: Record<string, string>) => Promise<void>;
}) {
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(fields.map((f) => [f.id, ''])),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await onSubmitValues(values);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form={formName} onSubmit={handleSubmit}>
      {fields.map((f) => (
        <div className="field" key={f.id}>
          <label htmlFor={f.id}>{f.label}</label>
          {f.textarea ? (
            <textarea
              id={f.id}
              name={f.id}
              required={f.required}
              maxLength={f.maxLength}
              value={values[f.id]}
              onChange={(e) => setValues((v) => ({ ...v, [f.id]: e.target.value }))}
            />
          ) : (
            <input
              id={f.id}
              name={f.id}
              type={f.type || 'text'}
              min={f.min}
              required={f.required}
              maxLength={f.maxLength}
              value={values[f.id]}
              onChange={(e) => setValues((v) => ({ ...v, [f.id]: e.target.value }))}
            />
          )}
        </div>
      ))}
      <p className="small">{hint}</p>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button className="primary" type="submit" disabled={busy}>
          {busy ? '正在处理…' : buttonLabel}
        </button>
      </div>
    </form>
  );
}

function RenewCorrectionForm({
  target,
  ctx,
  onDone,
}: {
  target: CorrectionActionTarget;
  ctx: RenewalContext;
  onDone: () => Promise<void>;
}) {
  const [reportedValue, setReportedValue] = useState(target.oldValue);
  const [evidenceIds, setEvidenceIds] = useState('');
  const [reason, setReason] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      if (!confirmed) throw new Error('请先重新核对并确认。');
      const ids = parsePositiveIdList(evidenceIds, true);
      await api(`employees/${target.employeeId}/change-reports/${target.reportId}/renew`, {
        method: 'POST',
        body: {
          expectedBaseVersionId: Number(ctx.currentBaseVersionId),
          reportedValue: reportedValue.trim(),
          reason: reason.trim(),
          evidenceIds: ids,
        },
      });
      await onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="renew-correction" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="currentValue">当前事实值</label>
        <input id="currentValue" name="currentValue" type="text" readOnly value={ctx.currentValue} />
      </div>
      <div className="field">
        <label htmlFor="reportedValue">重新确认的纠正值</label>
        <input
          id="reportedValue"
          name="reportedValue"
          type={ctx.fieldName === 'department' ? 'text' : 'date'}
          required
          maxLength={500}
          value={reportedValue}
          onChange={(e) => setReportedValue(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="evidenceIds">重新核对的证据编号</label>
        <input
          id="evidenceIds"
          name="evidenceIds"
          type="text"
          required
          maxLength={400}
          value={evidenceIds}
          onChange={(e) => setEvidenceIds(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="reason">重新办理原因</label>
        <textarea
          id="reason"
          name="reason"
          required
          maxLength={500}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
        />
      </div>
      <label className="check">
        <input
          type="checkbox"
          name="confirmed"
          value="yes"
          required
          checked={confirmed}
          onChange={(e) => setConfirmed(e.target.checked)}
        />
        <span>我已重新核对当前事实和证据，确认创建新申请。</span>
      </label>
      <p className="small">
        当前基准版本编号 {Number(ctx.currentBaseVersionId)}。旧申请及结论保留；新申请不继承核查结论，必须重新人工核查。
      </p>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button className="primary" type="submit" disabled={busy}>
          {busy ? '正在处理…' : '确认重新办理'}
        </button>
      </div>
    </form>
  );
}

function AppliedCorrectionForm({
  target,
  onDone,
}: {
  target: CorrectionActionTarget;
  onDone: () => Promise<void>;
}) {
  const [reportedValue, setReportedValue] = useState('');
  const [evidenceIds, setEvidenceIds] = useState('');
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const ids = parsePositiveIdList(evidenceIds, true);
      await api(
        `employees/${target.employeeId}/change-reports/${target.reportId}/correction`,
        {
          method: 'POST',
          body: {
            reportedValue: reportedValue.trim(),
            reason: reason.trim(),
            evidenceIds: ids,
          },
        },
      );
      await onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="applied-correction" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="sourceValue">原申报执行值</label>
        <input id="sourceValue" name="sourceValue" type="text" readOnly value={target.oldValue} />
      </div>
      <div className="field">
        <label htmlFor="reportedValue">纠正后的值</label>
        <input
          id="reportedValue"
          name="reportedValue"
          type={target.fieldName === 'department' ? 'text' : 'date'}
          required
          maxLength={500}
          value={reportedValue}
          onChange={(e) => setReportedValue(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="evidenceIds">同一任职的证据编号（逗号分隔）</label>
        <input
          id="evidenceIds"
          name="evidenceIds"
          type="text"
          required
          maxLength={400}
          value={evidenceIds}
          onChange={(e) => setEvidenceIds(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="reason">纠错原因</label>
        <textarea
          id="reason"
          name="reason"
          required
          maxLength={500}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
        />
      </div>
      <div className="notice">
        提交只创建待核查申请，不撤销旧记录。人工核查支持后仍需确认执行，事实版本变化时会被拒绝。
      </div>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="submit" className="primary" disabled={busy}>
          {busy ? '正在处理…' : '提交纠错申请'}
        </button>
      </div>
    </form>
  );
}

function ApplyChangeReportForm({
  target,
  onDone,
}: {
  target: CorrectionActionTarget;
  onDone: () => Promise<void>;
}) {
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      if (!confirmed) throw new Error('请先核对并勾选执行确认。');
      await api(`employees/${target.employeeId}/change-reports/${target.reportId}/apply`, {
        method: 'POST',
      });
      await onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="apply-change-report" onSubmit={handleSubmit}>
      <p>
        申报 #{target.reportId}：{target.fieldName} → {target.oldValue}
      </p>
      <div className="notice warning">
        本操作将追加事实版本。请核对证据和人工结论；后端会重新校验权限、当前值和纠错基准版本。
      </div>
      <label className="check">
        <input
          type="checkbox"
          name="confirmed"
          value="yes"
          required
          checked={confirmed}
          onChange={(e) => setConfirmed(e.target.checked)}
        />
        <span>我已核对本次更正，确认执行。</span>
      </label>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="submit" className="primary" disabled={busy}>
          {busy ? '正在处理…' : '确认执行更正'}
        </button>
      </div>
    </form>
  );
}
