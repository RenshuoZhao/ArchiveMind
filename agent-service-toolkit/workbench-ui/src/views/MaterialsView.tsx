import React, { useEffect, useMemo, useState } from 'react';
import { api, parsePdfSandboxed } from '../api/client';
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
  MaterialDraft,
  MaterialReviewReport,
  MaterialTask,
  UserInfo,
} from '../types';
import { fmt, parseJSON, stateNames } from '../utils/format';

export type DialogSetter = (
  cfg: { title: string; variant?: '' | 'drawer'; render: () => React.ReactNode } | null,
) => void;

const QUOTE_LABELS: Record<string, string> = {
  employeeId: '员工编号',
  sourceDepartmentId: '原部门',
  targetDepartmentId: '目标部门',
  effectiveDate: '生效日期',
  reason: '办理原因',
};

const REF_LABELS: Record<string, string> = {
  employeeId: '员工身份',
  sourceDepartmentId: '原部门',
  targetDepartmentId: '目标部门',
  effectiveDate: '生效日期',
  reason: '原因',
};

export function MaterialsListView({
  rows,
  filter,
  search,
  user,
  onFilterChange,
  onSearchChange,
  onOpenTask,
  onReload,
  openDialog,
  closeDialog,
  notify,
}: {
  rows: MaterialTask[];
  filter: string;
  search: string;
  user: UserInfo;
  onFilterChange: (state: string) => void;
  onSearchChange: (q: string) => void;
  onOpenTask: (id: string) => void;
  onReload: () => Promise<void>;
  openDialog: DialogSetter;
  closeDialog: () => void;
  notify: (msg: string) => void;
}) {
  const pending = rows.filter((x) => ['UPLOADED', 'DRAFT', 'READY'].includes(x.state)).length;
  const blocked = rows.filter((x) => x.state === 'BLOCKED').length;
  const submitted = rows.filter((x) => x.state === 'SUBMITTED').length;

  const filteredRows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter(
      (r) =>
        (filter === 'ALL' || r.state === filter) &&
        (!q || `${JSON.stringify(r)} ${stateNames[r.state] || ''}`.toLowerCase().includes(q)),
    );
  }, [rows, filter, search]);

  function openUploadDialog() {
    openDialog({
      title: '上传调岗材料',
      render: () => (
        <UploadMaterialForm
          username={user.username}
          onClose={closeDialog}
          onUploaded={async (taskId) => {
            closeDialog();
            await onReload();
            onOpenTask(taskId);
            notify('材料已保存，可以提取字段或人工填写。');
          }}
        />
      ),
    });
  }

  return (
    <>
      <PageHead
        kicker="FOLIO 02 · 材料收件与核验队列"
        title="材料办理"
        subtitle="核对材料后提交申请，仅显示本人任务。"
        actions={
          <button type="button" className="primary" data-action="upload" onClick={openUploadDialog}>
            <Icon name="plus" />
            上传材料
          </button>
        }
      />
      <GuardStrip
        items={['仅本人任务', '提交后仍需审批', { text: '原文不可覆盖', tone: 'ok' }]}
      />
      <div className="summary-strip">
        <div>
          <span>待继续办理</span>
          <strong className="signal">{pending}</strong>
        </div>
        <div>
          <span>需补充核查</span>
          <strong>{blocked}</strong>
        </div>
        <div>
          <span>已提交申请</span>
          <strong>{submitted}</strong>
        </div>
      </div>

      <TabsBar
        items={[
          { key: 'ALL', label: '全部任务', count: rows.length },
          {
            key: 'READY',
            label: '待确认',
            count: rows.filter((x) => x.state === 'READY').length,
          },
          { key: 'BLOCKED', label: '需核查', count: blocked },
          { key: 'SUBMITTED', label: '已提交', count: submitted },
        ]}
        selected={filter}
        onSelect={onFilterChange}
      />

      <SearchToolbar
        placeholder="搜索材料标题或任务编号"
        value={search}
        onChange={onSearchChange}
        countText={`${filteredRows.length} 份材料`}
      />

      <div className="queue-layout">
        <div>
          <div id="list">
            {filteredRows.length ? (
              <DataTable
                rowKey={(r) => r.id}
                rows={filteredRows}
                columns={[
                  {
                    label: '材料名称',
                    render: (r) => (
                      <>
                        <button
                          type="button"
                          className="row-link"
                          data-task={r.id}
                          onClick={() => onOpenTask(r.id)}
                        >
                          {r.title}
                        </button>
                        <small className="mono">{r.id.slice(0, 8)}</small>
                      </>
                    ),
                  },
                  { label: '办理状态', render: (r) => <StatusBadge status={r.state} /> },
                  {
                    label: '最近更新',
                    render: (r) => <span className="mono">{fmt(r.updated_at)}</span>,
                  },
                  {
                    label: '关联申请',
                    num: true,
                    render: (r) =>
                      r.transfer_id ? (
                        <span className="mono">#{r.transfer_id}</span>
                      ) : (
                        <span className="muted">—</span>
                      ),
                  },
                  {
                    label: '',
                    render: (r) => (
                      <button
                        type="button"
                        className="text table-action"
                        data-action="open-task"
                        data-id={r.id}
                        onClick={() => onOpenTask(r.id)}
                      >
                        {r.state === 'SUBMITTED' ? '查看记录' : '继续办理'}
                      </button>
                    ),
                  },
                ]}
              />
            ) : (
              <EmptyState
                title={rows.length ? '没有符合条件的材料' : '还没有办理任务'}
                sub={
                  rows.length
                    ? '试试其他状态或搜索关键词。'
                    : '上传一份 UTF-8 文本调岗材料，开始字段提取与核验。'
                }
              />
            )}
          </div>
        </div>
        <aside className="queue-guide">
          <div className="guide-kicker">办理流程</div>
          <h2>材料 → 草案 → 申请</h2>
          <ol>
            <li>
              <b>提取与对照</b>
              <span>从原文得到草案，未知信息留待确认。</span>
            </li>
            <li>
              <b>审查与核验</b>
              <span>检查身份、任职、引用与重复申请。</span>
            </li>
            <li>
              <b>确认与审批</b>
              <span>人工提交，审批后更新档案。</span>
            </li>
          </ol>
          <p>
            当前有 <strong>{blocked}</strong> 份材料需要补充核查。
          </p>
        </aside>
      </div>
      <div className="list-footer">
        <span>统计基于本人最近 100 个任务。</span>
      </div>
    </>
  );
}

function UploadMaterialForm({
  username,
  onClose,
  onUploaded,
}: {
  username: string;
  onClose: () => void;
  onUploaded: (taskId: string) => Promise<void>;
}) {
  const [title, setTitle] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      if (!file || !file.size) throw new Error('请选择一份材料文件。');
      if (file.size > 2 * 1024 * 1024) throw new Error('文件不能超过 2 MB。');
      if (!/\.(txt|text|md|markdown|html?|docx|pdf)$/i.test(file.name)) {
        throw new Error('暂不支持该格式；可上传 .txt、.md、.html、.docx 或 .pdf。');
      }
      let bytes = new Uint8Array(await file.arrayBuffer());
      let uploadName = file.name;
      if (/\.pdf$/i.test(file.name)) {
        const text = await parsePdfSandboxed(bytes);
        bytes = new TextEncoder().encode(text);
        uploadName = file.name.replace(/\.pdf$/i, '.txt');
      }
      const trimmedTitle = title.trim();
      const titleBytes = new TextEncoder().encode(trimmedTitle);
      const combined = new Uint8Array(titleBytes.length + bytes.length);
      combined.set(titleBytes);
      combined.set(bytes, titleBytes.length);
      const fingerprint = Array.from(
        new Uint8Array(await crypto.subtle.digest('SHA-256', combined)),
      )
        .map((x) => x.toString(16).padStart(2, '0'))
        .join('');
      const keyName = `archive-upload:${username}:${fingerprint}`;
      let key: string;
      try {
        key = sessionStorage.getItem(keyName) || crypto.randomUUID();
        sessionStorage.setItem(keyName, key);
      } catch {
        key = crypto.randomUUID();
      }
      const query = new URLSearchParams({
        title: trimmedTitle,
        filename: uploadName,
        requestKey: key,
      });
      const t = await api<MaterialTask>(`material-tasks/upload?${query}`, {
        method: 'POST',
        body: bytes,
        raw: true,
      });
      await onUploaded(t.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="upload" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="title">材料标题</label>
        <input
          id="title"
          name="title"
          type="text"
          required
          maxLength={200}
          placeholder="例如：产品团队人员调岗通知"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />
      </div>
      <div className="upload-zone">
        <strong>选择一份材料文件</strong>
        <p>
          支持 .txt、.md、.html、.docx 与文本型 .pdf，最多 2 MB。PDF
          会在隔离沙箱提取纯文本后保存，原文不可覆盖。
        </p>
        <label className="hidden" htmlFor="material-file">
          材料文件
        </label>
        <input
          id="material-file"
          name="file"
          type="file"
          accept=".txt,.md,.markdown,.html,.htm,.docx,.pdf"
          required
          onChange={(e) => setFile(e.target.files?.[0] || null)}
        />
      </div>
      <div className="notice">材料仅进入你的办理任务，不会自动提交或批准调岗。</div>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="button" data-action="close-dialog" onClick={onClose}>
          取消
        </button>
        <button type="submit" className="primary" disabled={busy}>
          {busy ? '正在处理…' : '保存并开始办理'}
        </button>
      </div>
    </form>
  );
}

export function MaterialDetailView({
  task,
  onBack,
  onRefreshTask,
  onOpenTransfer,
  onReviewMaterialOp,
  openDialog,
  notify,
}: {
  task: MaterialTask;
  onBack: () => void;
  onRefreshTask: (id: string) => Promise<void>;
  onOpenTransfer: (id: number) => void;
  onReviewMaterialOp: (taskId: string) => Promise<void>;
  openDialog: DialogSetter;
  notify: (msg: string) => void;
}) {
  const draft = useMemo(() => parseJSON<MaterialDraft>(task.draft_json, {}), [task.draft_json]);
  const problems = useMemo(() => parseJSON<string[]>(task.validation_json, []), [task.validation_json]);
  const submitted = !!task.transfer_id;

  const [pane, setPane] = useState<'draft' | 'source'>('draft');
  const [employeeId, setEmployeeId] = useState(
    draft.employeeId !== undefined && draft.employeeId !== null ? String(draft.employeeId) : '',
  );
  const [sourceDepartmentId, setSourceDepartmentId] = useState(
    draft.sourceDepartmentId !== undefined && draft.sourceDepartmentId !== null
      ? String(draft.sourceDepartmentId)
      : '',
  );
  const [targetDepartmentId, setTargetDepartmentId] = useState(
    draft.targetDepartmentId !== undefined && draft.targetDepartmentId !== null
      ? String(draft.targetDepartmentId)
      : '',
  );
  const [effectiveDate, setEffectiveDate] = useState(draft.effectiveDate || '');
  const [reason, setReason] = useState(draft.reason || '');
  const [draftDirty, setDraftDirty] = useState(false);
  const [confirmChecked, setConfirmChecked] = useState(false);
  const [busyAction, setBusyAction] = useState<
    null | 'draft' | 'extract' | 'verify' | 'submit-task' | 'review-report' | 'review-material'
  >(null);
  const [formError, setFormError] = useState('');

  useEffect(() => {
    setEmployeeId(
      draft.employeeId !== undefined && draft.employeeId !== null ? String(draft.employeeId) : '',
    );
    setSourceDepartmentId(
      draft.sourceDepartmentId !== undefined && draft.sourceDepartmentId !== null
        ? String(draft.sourceDepartmentId)
        : '',
    );
    setTargetDepartmentId(
      draft.targetDepartmentId !== undefined && draft.targetDepartmentId !== null
        ? String(draft.targetDepartmentId)
        : '',
    );
    setEffectiveDate(draft.effectiveDate || '');
    setReason(draft.reason || '');
    setDraftDirty(false);
    setConfirmChecked(false);
    setFormError('');
  }, [task.id, task.version, task.draft_json, draft]);

  const stepIndex =
    { UPLOADED: 0, DRAFT: 1, BLOCKED: 2, READY: 3, SUBMITTED: 4 }[task.state] ?? 0;

  function markDirty() {
    setDraftDirty(true);
    setConfirmChecked(false);
  }

  async function handleSaveDraft(e: React.FormEvent) {
    e.preventDefault();
    if (busyAction) return;
    setBusyAction('draft');
    setFormError('');
    try {
      const nextDraft = {
        employeeId: employeeId.trim() ? Number(employeeId.trim()) : null,
        sourceDepartmentId: sourceDepartmentId.trim() ? Number(sourceDepartmentId.trim()) : null,
        targetDepartmentId: targetDepartmentId.trim() ? Number(targetDepartmentId.trim()) : null,
        effectiveDate: effectiveDate.trim() || null,
        reason: reason.trim() || null,
        quotes: draft.quotes || {},
      };
      await api(`material-tasks/${task.id}/draft`, {
        method: 'PUT',
        body: { version: task.version, draft: nextDraft },
      });
      await onRefreshTask(task.id);
      notify('草案已保存，请重新核验。');
    } catch (err) {
      setFormError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function runTaskOp(kind: 'extract' | 'verify' | 'submit-task') {
    if (busyAction) return;
    if (draftDirty) {
      notify('请先保存修改后的草案，再重新核验。');
      return;
    }
    if (kind === 'submit-task' && !confirmChecked) {
      notify('请先确认草案与依据。');
      return;
    }
    setBusyAction(kind);
    try {
      if (kind === 'extract') {
        notify('正在提取字段，请稍候…');
        await api('material-extract', {
          agent: true,
          method: 'POST',
          body: { task_id: task.id, version: task.version },
        });
        await onRefreshTask(task.id);
        notify('草案已保存，请对照原文核实。');
      } else if (kind === 'verify') {
        await api(`material-tasks/${task.id}/verify`, {
          method: 'POST',
          body: { version: task.version },
        });
        await onRefreshTask(task.id);
      } else {
        await api(`material-tasks/${task.id}/submit`, {
          method: 'POST',
          body: { version: task.version, requestKey: `submit_${task.id}`, confirmed: true },
        });
        await onRefreshTask(task.id);
        notify('待审批申请已创建。');
      }
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function openReviewReport() {
    if (busyAction) return;
    setBusyAction('review-report');
    try {
      const report = await api<MaterialReviewReport>(`material-tasks/${task.id}/review-report`);
      openDialog({
        title: '材料审查报告',
        render: () => (
          <>
            <div className={`notice ${report.findings.length ? 'warning' : 'success'}`}>
              {report.findings.length
                ? '存在待核查事项'
                : '业务规则未发现阻断项，仍需人工确认'}
            </div>
            <p className="small">基于任务版本 {report.taskVersion} 与当前档案快照</p>
            {report.employee ? (
              <p>
                核对人员：{report.employee.name}（{report.employee.id}），当前部门：
                {report.employee.departmentName}
              </p>
            ) : null}
            <h3>待处理事项</h3>
            <ul>
              {report.findings.length ? (
                report.findings.map((x, idx) => <li key={idx}>{x}</li>)
              ) : (
                <li>请逐项核对材料原文及其解释。</li>
              )}
            </ul>
            <h3>引用覆盖</h3>
            {(report.references || []).map((x, idx) => (
              <div className="quote" key={idx}>
                <b>
                  {REF_LABELS[x.field] || x.field}：
                  {x.hasOriginalQuote ? '有原文引用' : '待人工补充依据'}
                </b>
                {x.quote}
              </div>
            ))}
            <h3>建议下一步</h3>
            <ol>
              {report.nextActions.map((x, idx) => (
                <li key={idx}>{x}</li>
              ))}
            </ol>
            <p className="small">{report.limitations || '请先填写草案。'}</p>
          </>
        ),
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  return (
    <>
      <div className="breadcrumb">
        <button type="button" className="text" data-action="materials" onClick={onBack}>
          材料办理
        </button>
        <Icon name="chevron" />
        <span>任务详情</span>
      </div>
      <PageHead
        kicker={`CASE DOSSIER · ${task.id.slice(0, 8).toUpperCase()}`}
        title={task.title}
        subtitle={`任务 ${task.id.slice(0, 8)}　创建于 ${fmt(task.created_at)}`}
        actions={<StatusBadge status={task.state} />}
      />
      <StepsBar
        ariaLabel="办理进度"
        labels={['保存材料', '提取草案', '档案核验', '人工确认', '提交申请']}
        currentIndex={stepIndex}
      />

      <div className="tabs mobile-only" role="tablist" aria-label="材料对照">
        <button
          type="button"
          role="tab"
          aria-selected={pane === 'draft'}
          className={pane === 'draft' ? 'active' : ''}
          data-pane="draft"
          onClick={() => setPane('draft')}
        >
          核对草案
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={pane === 'source'}
          className={pane === 'source' ? 'active' : ''}
          data-pane="source"
          onClick={() => setPane('source')}
        >
          材料原文
        </button>
      </div>

      <div className="split material-detail-grid" data-pane={pane}>
        <section className="material-source">
          <div className="section-head">
            <h2>材料原文</h2>
            <span className="exhibit-badge">ORIGINAL EXHIBIT · 不可覆盖</span>
          </div>
          <div className="source">
            <div className="source-header">
              <span>原始留档件</span>
              <span className="mono">SHA-256 {task.content_sha256.slice(0, 12)}…</span>
            </div>
            <div className="source-body">{task.content}</div>
          </div>
          <dl className="meta small">
            <dt>任务编号</dt>
            <dd className="mono">{task.id}</dd>
            <dt>原文指纹</dt>
            <dd className="mono">{task.content_sha256}</dd>
          </dl>
          {Object.entries(draft.quotes || {}).length ? (
            <div className="panel">
              <h3>提取引用</h3>
              <p className="small">引用已逐字校验；解释仍需人工确认。</p>
              {Object.entries(draft.quotes || {}).map(([key, quote]) => (
                <blockquote className="quote" key={key}>
                  <b>{QUOTE_LABELS[key] || key}</b>
                  {quote}
                </blockquote>
              ))}
            </div>
          ) : null}
        </section>

        <section className="panel material-draft">
          <div className="section-head">
            <div>
              <h2>{submitted ? '提交结果' : '核对办理草案'}</h2>
              <p>草案版本 {task.version}，提交前会重新检查档案。</p>
            </div>
            <div className="actions">
              <button
                type="button"
                data-op="review-material"
                data-id={task.id}
                disabled={busyAction !== null}
                onClick={async () => {
                  setBusyAction('review-material');
                  try {
                    await onReviewMaterialOp(task.id);
                  } finally {
                    setBusyAction(null);
                  }
                }}
              >
                制度审查
              </button>
              <button
                type="button"
                className="text"
                data-action="review-report"
                disabled={busyAction !== null}
                onClick={openReviewReport}
              >
                审查报告
              </button>
              {!submitted ? (
                <button
                  type="button"
                  className="text"
                  data-action="extract"
                  disabled={busyAction !== null}
                  onClick={() => runTaskOp('extract')}
                >
                  {busyAction === 'extract' ? '正在提取…' : '提取字段'}
                </button>
              ) : null}
            </div>
          </div>

          {submitted ? (
            <>
              <div className="notice success">
                申请 #{task.transfer_id} 已创建，等待业务审批。
              </div>
              <dl className="meta">
                <dt>关联申请</dt>
                <dd className="mono">#{task.transfer_id}</dd>
                <dt>员工编号</dt>
                <dd>{draft.employeeId || '—'}</dd>
                <dt>原部门编号</dt>
                <dd>{draft.sourceDepartmentId || '—'}</dd>
                <dt>目标部门编号</dt>
                <dd>{draft.targetDepartmentId || '—'}</dd>
                <dt>生效日期</dt>
                <dd>{draft.effectiveDate || '—'}</dd>
              </dl>
              <div className="form-footer">
                <button
                  type="button"
                  className="primary"
                  data-action="open-transfer"
                  data-id={task.transfer_id!}
                  onClick={() => onOpenTransfer(task.transfer_id!)}
                >
                  查看调岗申请
                </button>
              </div>
            </>
          ) : (
            <>
              <form data-form="draft" onSubmit={handleSaveDraft}>
                <div
                  id="draft-unsaved"
                  className={`notice warning${draftDirty ? '' : ' hidden'}`}
                >
                  草案有未保存修改。请先保存，再重新核验。
                </div>
                <div className="form-grid">
                  <div className="field">
                    <label htmlFor="employeeId">员工编号</label>
                    <input
                      id="employeeId"
                      name="employeeId"
                      type="number"
                      min={1}
                      step={1}
                      placeholder="由材料或人工查人确认"
                      value={employeeId}
                      onChange={(e) => {
                        setEmployeeId(e.target.value);
                        markDirty();
                      }}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="sourceDepartmentId">材料所述原部门编号</label>
                    <input
                      id="sourceDepartmentId"
                      name="sourceDepartmentId"
                      type="number"
                      min={1}
                      step={1}
                      placeholder="请核对当前任职"
                      value={sourceDepartmentId}
                      onChange={(e) => {
                        setSourceDepartmentId(e.target.value);
                        markDirty();
                      }}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="targetDepartmentId">目标部门编号</label>
                    <input
                      id="targetDepartmentId"
                      name="targetDepartmentId"
                      type="number"
                      min={1}
                      step={1}
                      placeholder="请输入目标部门"
                      value={targetDepartmentId}
                      onChange={(e) => {
                        setTargetDepartmentId(e.target.value);
                        markDirty();
                      }}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="effectiveDate">业务生效日期</label>
                    <input
                      id="effectiveDate"
                      name="effectiveDate"
                      type="date"
                      value={effectiveDate}
                      onChange={(e) => {
                        setEffectiveDate(e.target.value);
                        markDirty();
                      }}
                    />
                  </div>
                </div>
                <div className="field">
                  <label htmlFor="reason">办理原因</label>
                  <textarea
                    id="reason"
                    name="reason"
                    maxLength={500}
                    placeholder="请根据材料核实办理原因"
                    value={reason}
                    onChange={(e) => {
                      setReason(e.target.value);
                      markDirty();
                    }}
                  />
                </div>
                <p className="small">编号请在“人员与部门”核对，系统不会按姓名猜测。</p>
                <div className="form-error">
                  {formError ? <ErrorNotice error={formError} /> : null}
                </div>
                <div className="form-footer">
                  <button type="submit" disabled={busyAction !== null}>
                    {busyAction === 'draft' ? '正在处理…' : '保存草案'}
                  </button>
                  {task.draft_json ? (
                    <button
                      type="button"
                      className={task.state === 'READY' ? '' : 'primary'}
                      data-action="verify"
                      disabled={busyAction !== null || draftDirty}
                      onClick={() => runTaskOp('verify')}
                    >
                      {busyAction === 'verify' ? '正在核验…' : '核验当前档案'}
                    </button>
                  ) : null}
                </div>
              </form>

              {task.state === 'BLOCKED' ? (
                <div className="notice error">
                  <strong>请先处理以下问题</strong>
                  <ul>
                    {problems.map((x, idx) => (
                      <li key={idx}>{x}</li>
                    ))}
                  </ul>
                </div>
              ) : null}

              {task.state === 'READY' ? (
                <>
                  <div className="notice success">
                    核验通过，请核对原文、人员与日期后提交。
                  </div>
                  <label className="check">
                    <input
                      id="task-confirm"
                      type="checkbox"
                      checked={confirmChecked}
                      disabled={draftDirty || busyAction !== null}
                      onChange={(e) => setConfirmChecked(e.target.checked)}
                    />
                    <span>我已核对草案和依据，确认创建待审批申请。</span>
                  </label>
                  <div className="form-footer">
                    <button
                      type="button"
                      className="primary"
                      data-action="submit-task"
                      disabled={busyAction !== null || !confirmChecked || draftDirty}
                      onClick={() => runTaskOp('submit-task')}
                    >
                      {busyAction === 'submit-task' ? '正在提交…' : '确认并提交申请'}
                    </button>
                  </div>
                </>
              ) : null}
            </>
          )}
        </section>
      </div>
    </>
  );
}
