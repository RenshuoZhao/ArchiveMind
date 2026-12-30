import React, { useMemo, useState } from 'react';
import { api } from '../api/client';
import { Icon } from '../components/Icons';
import {
  DataTable,
  EmptyState,
  ErrorNotice,
  GuardStrip,
  PageHead,
  SearchToolbar,
  StatusBadge,
  StepsBar,
  TabsBar,
} from '../components/UiPrimitives';
import type {
  Department,
  Employee,
  EvidenceItem,
  TransferRequest,
  UserInfo,
} from '../types';
import { day, fmt, stateNames } from '../utils/format';
import type { DialogSetter } from './MaterialsView';

export function TransfersListView({
  rows,
  filter,
  search,
  user,
  departments,
  onFilterChange,
  onSearchChange,
  onOpenTransfer,
  onAppendRows,
  openDialog,
  closeDialog,
  notify,
}: {
  rows: TransferRequest[];
  filter: string;
  search: string;
  user: UserInfo;
  departments: Department[];
  onFilterChange: (status: string) => void;
  onSearchChange: (q: string) => void;
  onOpenTransfer: (id: number) => void;
  onAppendRows: (older: TransferRequest[]) => void;
  openDialog: DialogSetter;
  closeDialog: () => void;
  notify: (msg: string) => void;
}) {
  const [loadingMore, setLoadingMore] = useState(false);

  const filteredRows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter(
      (r) =>
        (filter === 'ALL' || r.status === filter) &&
        (!q || `${JSON.stringify(r)} ${stateNames[r.status] || ''}`.toLowerCase().includes(q)),
    );
  }, [rows, filter, search]);

  async function openNewTransfer() {
    let depts = departments;
    if (!depts.length && (user.role === 'ADMIN' || user.role === 'HR')) {
      depts = await api<Department[]>('departments');
    }
    openDialog({
      title: '新建调岗申请',
      render: () => (
        <NewTransferForm
          departments={depts}
          onClose={closeDialog}
          onCreated={async (id) => {
            closeDialog();
            onOpenTransfer(id);
            notify('待审批申请已创建。');
          }}
        />
      ),
    });
  }

  async function loadMore() {
    if (!rows.length || loadingMore) return;
    setLoadingMore(true);
    try {
      const older = await api<TransferRequest[]>(
        `transfer-requests?limit=100&beforeId=${rows[rows.length - 1].id}`,
      );
      onAppendRows(older);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingMore(false);
    }
  }

  return (
    <>
      <PageHead
        kicker="FOLIO 03 · 调岗审批队列"
        title="调岗审批"
        subtitle="当前权限范围内的调岗申请。"
        actions={
          user.role === 'ADMIN' || user.role === 'HR' ? (
            <button
              type="button"
              className="primary"
              data-action="new-transfer"
              onClick={openNewTransfer}
            >
              <Icon name="plus" />
              新建申请
            </button>
          ) : null
        }
      />
      <GuardStrip
        items={['仅显示审批范围', { text: '同员工仅一条待审批', tone: 'warn' }, '驳回不改变任职']}
      />
      <TabsBar
        items={[
          { key: 'ALL', label: '全部申请', count: rows.length },
          {
            key: 'PENDING',
            label: '待审批',
            count: rows.filter((x) => x.status === 'PENDING').length,
          },
          { key: 'APPROVED', label: '已通过' },
          { key: 'REJECTED', label: '已驳回' },
        ]}
        selected={filter}
        onSelect={onFilterChange}
      />
      <SearchToolbar
        placeholder="搜索员工、部门或申请编号"
        value={search}
        onChange={onSearchChange}
        countText={`${filteredRows.length} 条申请`}
      />
      <div id="list">
        {filteredRows.length ? (
          <DataTable
            rowKey={(r) => r.id}
            rows={filteredRows}
            columns={[
              {
                label: '员工与申请',
                render: (r) => (
                  <>
                    <button
                      type="button"
                      className="row-link"
                      data-transfer={r.id}
                      onClick={() => onOpenTransfer(r.id)}
                    >
                      {r.employeeName || `员工 ${r.employeeId}`}
                    </button>
                    <small>
                      员工 {r.employeeId}　申请 #{r.id}
                    </small>
                  </>
                ),
              },
              {
                label: '部门异动',
                render: (r) => (
                  <>
                    {r.sourceDepartmentName || `部门 ${r.sourceDepartmentId}`}{' '}
                    <span className="muted">至</span>{' '}
                    {r.targetDepartmentName || `部门 ${r.targetDepartmentId}`}
                  </>
                ),
              },
              {
                label: '生效日期',
                render: (r) => <span className="mono">{day(r.effectiveDate)}</span>,
              },
              { label: '审批状态', render: (r) => <StatusBadge status={r.status} /> },
              {
                label: '',
                render: (r) => (
                  <button
                    type="button"
                    className="text table-action"
                    data-action="open-transfer"
                    data-id={r.id}
                    onClick={() => onOpenTransfer(r.id)}
                  >
                    {r.status === 'PENDING' ? '核对并审批' : '查看详情'}
                  </button>
                ),
              },
            ]}
          />
        ) : (
          <EmptyState
            title="没有符合条件的调岗申请"
            sub="审批人只能看到已分配员工的申请。"
          />
        )}
      </div>
      <div id="pagination">
        <div className="list-footer">
          <span>已加载 {rows.length} 条权限范围内的申请</span>
          {rows.length && rows.length % 100 === 0 ? (
            <button
              type="button"
              className="text"
              data-action="more-transfers"
              disabled={loadingMore}
              onClick={loadMore}
            >
              {loadingMore ? '正在加载…' : '加载更早申请'}
            </button>
          ) : null}
        </div>
      </div>
    </>
  );
}

function NewTransferForm({
  departments,
  onClose,
  onCreated,
}: {
  departments: Department[];
  onClose: () => void;
  onCreated: (id: number) => Promise<void>;
}) {
  const [employeeId, setEmployeeId] = useState('');
  const [targetDepartmentId, setTargetDepartmentId] = useState('');
  const [effectiveDate, setEffectiveDate] = useState('');
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const t = await api<TransferRequest>('transfer-requests', {
        method: 'POST',
        body: {
          employeeId: employeeId ? Number(employeeId) : null,
          targetDepartmentId: targetDepartmentId ? Number(targetDepartmentId) : null,
          effectiveDate,
          reason: reason.trim(),
        },
      });
      await onCreated(t.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="transfer" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="employeeId">员工编号</label>
        <input
          id="employeeId"
          name="employeeId"
          type="number"
          required
          min={1}
          step={1}
          value={employeeId}
          onChange={(e) => setEmployeeId(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="targetDepartmentId">目标部门</label>
        <select
          id="targetDepartmentId"
          name="targetDepartmentId"
          required
          value={targetDepartmentId}
          onChange={(e) => setTargetDepartmentId(e.target.value)}
        >
          <option value="">选择部门</option>
          {departments.map((d) => (
            <option key={d.id} value={d.id}>
              {d.name}（{d.id}）
            </option>
          ))}
        </select>
      </div>
      <div className="field">
        <label htmlFor="effectiveDate">业务生效日期</label>
        <input
          id="effectiveDate"
          name="effectiveDate"
          type="date"
          required
          value={effectiveDate}
          onChange={(e) => setEffectiveDate(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="reason">调岗原因</label>
        <textarea
          id="reason"
          name="reason"
          required
          maxLength={500}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
        />
      </div>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="button" data-action="close-dialog" onClick={onClose}>
          取消
        </button>
        <button type="submit" className="primary" disabled={busy}>
          {busy ? '正在处理…' : '创建待审批申请'}
        </button>
      </div>
    </form>
  );
}

export function TransferDetailView({
  transfer,
  materials,
  employee,
  summaryRow,
  user,
  onBack,
  onReload,
  onOpenEmployee,
  onHandoverTransfer,
  openDialog,
  closeDialog,
  notify,
}: {
  transfer: TransferRequest;
  materials: EvidenceItem[];
  employee: Employee;
  summaryRow?: TransferRequest;
  user: UserInfo;
  onBack: () => void;
  onReload: (id: number) => Promise<void>;
  onOpenEmployee: (id: number) => void;
  onHandoverTransfer: (id: number) => Promise<void>;
  openDialog: DialogSetter;
  closeDialog: () => void;
  notify: (msg: string) => void;
}) {
  const [handoverBusy, setHandoverBusy] = useState(false);

  const name = summaryRow?.employeeName || employee.name;
  const src = summaryRow?.sourceDepartmentName || `部门 ${transfer.sourceDepartmentId}`;
  const dst = summaryRow?.targetDepartmentName || `部门 ${transfer.targetDepartmentId}`;

  function openReviewDialog(approve: boolean) {
    openDialog({
      title: approve ? '确认审批通过' : '确认驳回申请',
      render: () => (
        <ReviewTransferForm
          username={user.username}
          transferId={transfer.id}
          approve={approve}
          onClose={closeDialog}
          onDone={async () => {
            closeDialog();
            await onReload(transfer.id);
            notify('审批处理已完成。');
          }}
        />
      ),
    });
  }

  return (
    <>
      <div className="breadcrumb">
        <button type="button" className="text" data-action="transfers" onClick={onBack}>
          调岗审批
        </button>
        <Icon name="chevron" />
        <span>申请 #{transfer.id}</span>
      </div>
      <PageHead
        kicker={`TRANSFER ORDER · #${transfer.id}`}
        title={`${name}的调岗申请`}
        subtitle={`员工编号 ${transfer.employeeId} · 提交于 ${fmt(transfer.createdAt)}`}
        actions={<StatusBadge status={transfer.status} />}
      />
      <StepsBar
        ariaLabel="审批进度"
        labels={['提交申请', '权限与范围核验', '审批处理', '档案更新']}
        allDone={transfer.status === 'APPROVED'}
        rejectedIndex={transfer.status === 'REJECTED' ? 2 : undefined}
        currentIndex={transfer.status === 'PENDING' ? 2 : undefined}
      />
      <GuardStrip
        items={[
          `申请 #${transfer.id}`,
          `生效日期 ${day(transfer.effectiveDate)}`,
          { text: '审批身份取自服务端', tone: 'ok' },
        ]}
      />

      <div className="split wide">
        <section className="stack">
          <div className="panel">
            <div className="section-head">
              <h2>业务变更对照</h2>
              <span className="small">申请 #{transfer.id}</span>
            </div>
            <div className="compare-grid">
              <div className="compare-card">
                <span className="compare-label">调岗前</span>
                <strong>{src}</strong>
                <p>原任职部门 · 当前档案 {employee.departmentName}</p>
              </div>
              <div className="compare-arrow" aria-hidden="true">
                →
              </div>
              <div className="compare-card target">
                <span className="compare-label">调岗后</span>
                <strong>{dst}</strong>
                <p>
                  目标任职部门 · <span className="mono">{day(transfer.effectiveDate)}</span> 生效
                </p>
              </div>
            </div>
            <p className="compare-note">
              通过后：原任职 valid_to = 生效日，新任职 valid_from = 生效日，不保留未来中间态。
            </p>
            <dl className="meta">
              <dt>业务生效日期</dt>
              <dd className="mono">{day(transfer.effectiveDate)}</dd>
              <dt>系统提交时间</dt>
              <dd className="mono">{fmt(transfer.createdAt)}</dd>
              <dt>调岗原因</dt>
              <dd>{transfer.reason}</dd>
              <dt>申请状态</dt>
              <dd>
                <StatusBadge status={transfer.status} />
              </dd>
            </dl>
            {transfer.status === 'APPROVED' ? (
              <div className="notice success">
                已通过。可在员工档案中用 asOf 日期核对变更前后。
              </div>
            ) : null}
          </div>

          <div className="panel">
            <div className="section-head">
              <h2>关联依据</h2>
              <span className="small">{materials.length} 份 · 仅关联</span>
            </div>
            {materials.length ? (
              materials.map((m) => (
                <div className="source" key={m.id}>
                  <div className="source-header">
                    <span>
                      {m.title} · #{m.id}
                    </span>
                    <span className="mono">录入于 {fmt(m.recordedAt)}</span>
                  </div>
                  <div className="source-body">{m.content}</div>
                </div>
              ))
            ) : (
              <EmptyState
                title="暂未关联材料"
                sub="可在“关联材料”补充依据；未找到材料不等于事实不存在。"
              />
            )}
          </div>
        </section>

        <aside className="stack">
          <div className="panel">
            <h2>审批处理</h2>
            <p className="small">以当前登录身份审批，权限由服务端校验。</p>
            {transfer.status === 'PENDING' ? (
              <>
                <div className="notice">
                  通过后更新任职区间与当前部门；同一员工仅允许一条待审批，重复提交返回 409。
                </div>
                <div className="actions">
                  <button
                    type="button"
                    className="primary"
                    data-action="approve"
                    onClick={() => openReviewDialog(true)}
                  >
                    审批通过
                  </button>
                  <button
                    type="button"
                    className="danger"
                    data-action="reject"
                    onClick={() => openReviewDialog(false)}
                  >
                    驳回申请
                  </button>
                </div>
              </>
            ) : (
              <dl className="meta">
                <dt>处理结果</dt>
                <dd>
                  <StatusBadge status={transfer.status} />
                </dd>
                <dt>审批人</dt>
                <dd>{transfer.reviewer || '—'}</dd>
                <dt>处理时间</dt>
                <dd className="mono">{fmt(transfer.reviewedAt)}</dd>
              </dl>
            )}
            <div className="notice">
              生效日期是业务归属时间，审批时间是系统处理时间。
              {transfer.status === 'REJECTED' ? '驳回不改变任职历史。' : ''}
            </div>
            {transfer.status === 'APPROVED' &&
            (user.role === 'ADMIN' || user.role === 'HR') ? (
              <button
                type="button"
                data-op="handover-transfer"
                data-id={transfer.id}
                disabled={handoverBusy}
                onClick={async () => {
                  setHandoverBusy(true);
                  try {
                    await onHandoverTransfer(transfer.id);
                  } finally {
                    setHandoverBusy(false);
                  }
                }}
              >
                办理权限与交接
              </button>
            ) : null}
            <button
              type="button"
              className="text"
              data-action="employee-detail"
              data-id={transfer.employeeId}
              onClick={() => onOpenEmployee(transfer.employeeId)}
            >
              查看员工任职
            </button>
          </div>
        </aside>
      </div>
    </>
  );
}

function ReviewTransferForm({
  username,
  transferId,
  approve,
  onClose,
  onDone,
}: {
  username: string;
  transferId: number;
  approve: boolean;
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await api(`transfer-requests/${transferId}/${approve ? 'approve' : 'reject'}`, {
        method: 'POST',
        body: {},
      });
      await onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <p>
        你将以 {username} 的身份{approve ? '批准' : '驳回'}调岗申请 #{transferId}。
      </p>
      <div className="notice">
        {approve
          ? '审批通过将更新该员工的任职档案，请确保已核对原文、身份、部门与生效日期。'
          : '驳回后不会改变员工当前部门和任职历史。'}
      </div>
      <form data-form="review" onSubmit={handleSubmit}>
        <input type="hidden" name="operation" value={approve ? 'approve' : 'reject'} />
        <label className="check">
          <input
            type="checkbox"
            required
            checked={checked}
            onChange={(e) => setChecked(e.target.checked)}
          />
          <span>我已核对申请与依据，确认{approve ? '通过' : '驳回'}。</span>
        </label>
        <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
        <div className="form-footer">
          <button type="button" data-action="close-dialog" onClick={onClose}>
            取消
          </button>
          <button type="submit" className={approve ? 'primary' : 'danger'} disabled={busy}>
            {busy ? '正在处理…' : `确认${approve ? '通过' : '驳回'}`}
          </button>
        </div>
      </form>
    </>
  );
}
