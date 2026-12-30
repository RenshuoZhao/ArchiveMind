import React, { useEffect, useRef, useState } from 'react';
import { ApiError, api, getAuthEpoch } from '../api/client';
import {
  DataTable,
  EmptyState,
  ErrorNotice,
  PageHead,
} from '../components/UiPrimitives';
import type {
  OperationsCatalog,
  OperationsTask,
  OpsBusiness,
  OpsEventItem,
  ProceduralMemory,
  PromptSpec,
  TraceSpan,
  UserInfo,
} from '../types';
import {
  fmtUnix,
  opsBusinessLabels,
  opsEventNames,
  opsStates,
  opsStopReasons,
  promptNames,
  promptOrder,
} from '../utils/format';
import type { DialogSetter } from './MaterialsView';

export const opsApi = <T = unknown>(
  path: string,
  options: Parameters<typeof api>[1] = {},
) => api<T>(path, { ...options, operations: true });

export async function loadOperationsCatalog(): Promise<OperationsCatalog> {
  const value = await opsApi<OperationsCatalog>('catalog');
  if (!Array.isArray(value.memory_recipes)) {
    throw new ApiError(
      '当前 Agent 服务尚未加载输入记录与流程经验接口，请重启 Agent 服务后刷新；Java 和 MySQL 保持运行。',
      404,
      'AGENT_RESTART_REQUIRED',
    );
  }
  return value;
}

function OpsStatusBadge({ state }: { state: string }) {
  const cls =
    state === 'FAILED' || state === 'BLOCKED'
      ? 'deny'
      : state === 'COMPLETED'
        ? 'allow'
        : '';
  return <span className={`status ${cls}`}>{opsStates[state] || state}</span>;
}

export function OperationsListView({
  rows,
  user,
  onOpenTask,
  openDialog,
  closeDialog,
}: {
  rows: OperationsTask[];
  user: UserInfo;
  onOpenTask: (id: string) => void;
  openDialog: DialogSetter;
  closeDialog: () => void;
}) {
  const waiting = rows.filter((x) => x.state === 'WAITING_CONFIRMATION').length;
  const completed = rows.filter((x) => x.state === 'COMPLETED').length;

  function openNewTask() {
    openDialog({
      title: '新建运营任务',
      render: () => (
        <NewOpsTaskForm
          user={user}
          onCreated={async (id) => {
            closeDialog();
            onOpenTask(id);
          }}
        />
      ),
    });
  }

  return (
    <>
      <PageHead
        kicker="FOLIO 01 · 运行时运营台"
        title="运营任务中心"
        subtitle="材料审查、权限交接与审计分析共用任务记录。"
        actions={
          <button type="button" className="primary" data-op="new" onClick={openNewTask}>
            新建业务任务
          </button>
        }
      />
      <div className="summary-strip">
        <div>
          <span>本人最近任务</span>
          <strong>{rows.length}</strong>
        </div>
        <div>
          <span>等待人工确认</span>
          <strong className={waiting ? 'signal' : ''}>{waiting}</strong>
        </div>
        <div>
          <span>已完成</span>
          <strong>{completed}</strong>
        </div>
      </div>

      <div className="ops-overview">
        <section>
          <h2>从档案到办理</h2>
          <p>先核验档案，再检索制度，最后人工确认执行。</p>
          <div className="ops-domain-list">
            <div>
              <b>材料与制度审查</b>
              <span>字段草案 · 当前档案 · 生效制度</span>
            </div>
            <div>
              <b>调岗权限与交接</b>
              <span>批准记录 · 模拟撤权 · 交接工单</span>
            </div>
            <div>
              <b>档案审计分析</b>
              <span>任职冲突 · 来源缺口 · 有界样本</span>
            </div>
          </div>
        </section>
        <aside>
          <h3>执行约定</h3>
          <p>
            模型报告只提供建议；权限动作仅在本项目模拟账本执行，目标部门权限不会自动授予。
          </p>
          <p>失败任务可在重新授权后恢复；同一任务重试不会重复建立交接工单。</p>
        </aside>
      </div>

      {rows.length ? (
        <DataTable
          rowKey={(t) => t.id}
          rows={rows}
          columns={[
            {
              label: '业务任务',
              render: (t) => (
                <>
                  <button
                    type="button"
                    className="row-link"
                    data-op="open"
                    data-id={t.id}
                    onClick={() => onOpenTask(t.id)}
                  >
                    {opsBusinessLabels[t.business] || t.business}
                  </button>
                  <small className="mono">{t.id.slice(0, 8)}</small>
                </>
              ),
            },
            { label: '任务状态', render: (t) => <OpsStatusBadge state={t.state} /> },
            { label: '执行次数', num: true, render: (t) => t.attempts },
            { label: '最近更新', render: (t) => fmtUnix(t.updated) },
            {
              label: '',
              render: (t) => (
                <button
                  type="button"
                  data-op="open"
                  data-id={t.id}
                  onClick={() => onOpenTask(t.id)}
                >
                  查看任务
                </button>
              ),
            },
          ]}
        />
      ) : (
        <EmptyState
          title="还没有运营任务"
          sub="从已保存的材料或已批准的调岗申请开始。"
        />
      )}
    </>
  );
}

function NewOpsTaskForm({
  user,
  onCreated,
}: {
  user: UserInfo;
  onCreated: (id: string) => Promise<void>;
}) {
  const [business, setBusiness] = useState<OpsBusiness>('material_review');
  const [reference, setReference] = useState('');
  const [asOf, setAsOf] = useState(() =>
    new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Shanghai' }),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const ref = reference.trim();
      const body: Record<string, unknown> = {
        business,
        request_key: crypto.randomUUID(),
        as_of: asOf,
      };
      if (business === 'material_review') {
        body.material_id = ref;
      } else {
        if (!/^[1-9]\d*$/.test(ref) || !Number.isSafeInteger(Number(ref))) {
          throw new Error('请输入有效的正整数编号。');
        }
        body[business === 'access_handover' ? 'transfer_id' : 'employee_id'] = Number(ref);
      }
      const t = await opsApi<OperationsTask>('tasks', { method: 'POST', body });
      await onCreated(t.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-ops-form="new" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="ops-business">业务方向</label>
        <select
          id="ops-business"
          name="business"
          value={business}
          onChange={(e) => setBusiness(e.target.value as OpsBusiness)}
        >
          {(Object.entries(opsBusinessLabels) as Array<[OpsBusiness, string]>)
            .filter(([k]) => k !== 'audit_analysis' || user.role === 'ADMIN')
            .map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
        </select>
      </div>
      <div className="field">
        <label htmlFor="ops-reference">业务记录编号</label>
        <input
          id="ops-reference"
          name="reference"
          required
          placeholder="材料任务UUID / 调岗申请编号 / 员工编号"
          value={reference}
          onChange={(e) => setReference(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="as_of">制度适用日期（当前档案仍会实时读取）</label>
        <input
          id="as_of"
          name="as_of"
          type="date"
          required
          value={asOf}
          onChange={(e) => setAsOf(e.target.value)}
        />
      </div>
      <p className="small">
        材料审查输入材料任务的完整UUID；权限交接输入已批准调岗申请编号；审计分析输入员工编号。
      </p>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button className="primary" type="submit" disabled={busy}>
          {busy ? '正在处理…' : '保存任务'}
        </button>
      </div>
    </form>
  );
}

export function OperationDetailView({
  task,
  onBack,
  onRefreshTask,
  onUpdateTask,
  openDialog,
  closeDialog,
  notify,
}: {
  task: OperationsTask;
  onBack: () => void;
  onRefreshTask: (id: string) => Promise<void>;
  onUpdateTask: (next: OperationsTask) => void;
  openDialog: DialogSetter;
  closeDialog: () => void;
  notify: (msg: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [confirmChecked, setConfirmChecked] = useState(false);
  const esRef = useRef<EventSource | null>(null);

  useEffect(() => {
    setConfirmChecked(false);
    return () => {
      esRef.current?.close();
      esRef.current = null;
    };
  }, [task.id]);

  const r = task.result;
  const a = r?.assessment;
  const m = r?.metrics || {};

  async function runAction(
    op: 'run' | 'confirm' | 'cancel' | 'approve-memory' | 'approve-handover',
    extraBody: Record<string, unknown> = {},
  ) {
    if (busy) return;
    if (op === 'cancel' && !window.confirm('确认取消此任务？已取消任务不能继续执行。')) {
      return;
    }
    setBusy(true);
    const epoch = getAuthEpoch();
    const taskId = task.id;
    let es: EventSource | null = null;
    if (op === 'run' && typeof EventSource !== 'undefined') {
      es = new EventSource(`/workbench/operations/tasks/${encodeURIComponent(taskId)}/events`);
      esRef.current = es;
      es.onmessage = (ev) => {
        if (epoch !== getAuthEpoch()) return;
        let item: OpsEventItem;
        try {
          item = JSON.parse(ev.data) as OpsEventItem;
        } catch {
          return;
        }
        if (!task.events.some((x) => x.seq === item.seq)) {
          onUpdateTask({
            ...task,
            events: [...task.events, item],
          });
        }
      };
      es.addEventListener('access_lost', () => {
        es?.close();
        notify('当前账户权限或记录已变化，执行已中止。');
      });
    }

    try {
      const endpoint =
        op === 'approve-memory'
          ? 'remember'
          : op === 'approve-handover'
            ? 'acknowledge'
            : op;
      const result = await opsApi<OperationsTask>(`tasks/${taskId}/${endpoint}`, {
        method: 'POST',
        body: {
          version: task.version,
          confirmed:
            op === 'confirm' || op === 'approve-memory' || op === 'approve-handover',
          ...extraBody,
        },
      });
      if (epoch !== getAuthEpoch()) return;
      onUpdateTask(result);
      if (op === 'approve-memory' || op === 'approve-handover') closeDialog();
      notify(op === 'run' ? '本次处理完成，请核对报告和来源。' : '操作已记录。');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    } finally {
      es?.close();
      esRef.current = null;
      setBusy(false);
    }
  }

  function exportReport() {
    const blob = new Blob([JSON.stringify(task, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `运营任务-${task.id}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  }

  async function openMemories() {
    const epoch = getAuthEpoch();
    try {
      const items = await opsApi<ProceduralMemory[]>('memories');
      if (epoch !== getAuthEpoch()) return;
      openMemoriesDialog(items, openDialog, notify);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    }
  }

  async function openRemember() {
    if (busy) return;
    const epoch = getAuthEpoch();
    try {
      const catalog = await loadOperationsCatalog();
      if (epoch !== getAuthEpoch()) return;
      const recipes = catalog.memory_recipes.filter((x) => x.business === task.business);
      openDialog({
        title: '保存流程经验',
        render: () => (
          <RememberDialogContent
            recipes={recipes}
            busy={busy}
            onApprove={async (code) => {
              await runAction('approve-memory', { memory_code: code });
            }}
            notify={notify}
          />
        ),
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    }
  }

  function openAcknowledge() {
    openDialog({
      title: '确认交接完成',
      render: () => (
        <AcknowledgeDialogContent
          busy={busy}
          onApprove={async () => {
            await runAction('approve-handover');
          }}
          notify={notify}
        />
      ),
    });
  }

  async function openContexts() {
    const epoch = getAuthEpoch();
    try {
      const items = await opsApi<Array<{ id: string }>>(`tasks/${task.id}/contexts`);
      if (epoch !== getAuthEpoch()) return;
      if (!items.length) {
        notify('此任务尚无保留的输入记录。');
        return;
      }
      const snapshot = await opsApi(`tasks/${task.id}/contexts/${items[0].id}`);
      if (epoch !== getAuthEpoch()) return;
      openDialog({
        title: '核对本次完整输入',
        render: () => (
          <>
            <p>下方保留原始输入和实际选入的内容；其中的材料文字仅供核对。</p>
            <pre className="ops-json">{JSON.stringify(snapshot, null, 2)}</pre>
          </>
        ),
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    }
  }

  async function openTraces() {
    const epoch = getAuthEpoch();
    const spanNames: Record<string, string> = {
      'enterprise.run': '整次执行',
      'node.collect': '读取档案',
      'node.retrieve': '检索制度',
      'node.reason': '生成报告',
      'node.validate': '核对输出',
      'model.invoke': '模型调用',
    };
    try {
      const data = await opsApi<{ spans: TraceSpan[] }>(`tasks/${task.id}/traces`);
      if (epoch !== getAuthEpoch()) return;
      openDialog({
        title: '各步骤耗时',
        render: () =>
          data.spans.length ? (
            <DataTable
              rowKey={(_, idx) => idx}
              rows={data.spans}
              columns={[
                { label: '步骤', render: (x) => spanNames[x.name] || x.name },
                {
                  label: '耗时',
                  render: (x) => `${((x.end_ns - x.start_ns) / 1e6).toFixed(1)} 毫秒`,
                },
                {
                  label: '结果',
                  render: (x) =>
                    x.attributes?.['execution.outcome'] === 'interrupted'
                      ? '已中断'
                      : x.status === 'ERROR'
                        ? '失败'
                        : '已结束',
                },
              ]}
            />
          ) : (
            <p>追踪记录尚未产生或已超出保留范围。</p>
          ),
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <>
      <div className="breadcrumb">
        <button type="button" data-op="back" onClick={onBack}>
          运营任务中心
        </button>
        <span>任务 {task.id.slice(0, 8)}</span>
      </div>
      <PageHead
        kicker={`OPERATIONS RECORD · ${task.id.slice(0, 8).toUpperCase()}`}
        title={opsBusinessLabels[task.business] || task.business}
        subtitle={`创建于 ${fmtUnix(task.created)} · 版本 ${task.version}`}
        actions={<OpsStatusBadge state={task.state} />}
      />

      <div className="ops-task-grid">
        <section className="stack">
          <div className="panel">
            <div className="section-head">
              <h2>处理结论</h2>
              <div className="actions">
                <button
                  type="button"
                  data-op="open"
                  data-id={task.id}
                  onClick={() => onRefreshTask(task.id)}
                >
                  刷新记录
                </button>
                {r ? (
                  <button type="button" data-op="export" onClick={exportReport}>
                    导出报告
                  </button>
                ) : null}
              </div>
            </div>

            {task.error_code ? (
              <div
                className={`notice ${task.state === 'INTERRUPTED' ? 'warning' : 'error'}`}
              >
                本次停止：{opsStopReasons[task.error_code] || task.error_code}
                。已用执行次数保留，不会自动提交权限变更。
              </div>
            ) : null}

            {(r?.warnings || []).map((w, idx) => (
              <div className="notice warning" role="status" key={idx}>
                <b>报告依据提示</b>
                <p>{w.message}</p>
              </div>
            ))}

            {a ? (
              <>
                <p className="ops-answer">{a.summary}</p>
                {r?.findings.length ? (
                  <div className="notice warning">
                    <b>规则发现的核查事项</b>
                    <ul>
                      {r.findings.map((x, idx) => (
                        <li key={idx}>{x}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
                <h3>观察与建议</h3>
                <ul>
                  {a.observations.map((x, idx) => (
                    <li key={idx}>{x}</li>
                  ))}
                </ul>
                <h3>尚未确认</h3>
                <ul>
                  {a.uncertainties.length ? (
                    a.uncertainties.map((x, idx) => <li key={idx}>{x}</li>)
                  ) : (
                    <li>仍需人工核对模型解释，结构校验不等于语义正确。</li>
                  )}
                </ul>
                <h3>下一步</h3>
                <ol>
                  {a.suggested_next_steps.map((x, idx) => (
                    <li key={idx}>{x}</li>
                  ))}
                </ol>
              </>
            ) : (
              <p>任务已保存。点击执行后读取当前授权档案、检索制度并生成带引用的报告。</p>
            )}

            <div className="actions ops-task-actions">
              {!['COMPLETED', 'CANCELLED'].includes(task.state) ? (
                <>
                  <button
                    type="button"
                    className="primary"
                    data-op="run"
                    disabled={busy}
                    onClick={() => runAction('run')}
                  >
                    {task.state === 'CREATED' ? '执行任务' : '重新核验 / 恢复'}
                  </button>
                  <button
                    type="button"
                    data-op="cancel"
                    disabled={busy}
                    onClick={() => runAction('cancel')}
                  >
                    取消任务
                  </button>
                </>
              ) : null}
              {r ? (
                <button
                  type="button"
                  data-op="remember"
                  disabled={busy}
                  onClick={openRemember}
                >
                  保存流程经验
                </button>
              ) : null}
            </div>
          </div>

          {r?.plan ? (
            <div className="panel">
              <h2>权限与交接计划</h2>
              <div className="notice">
                仅影响本项目模拟系统，不会操作真实账户或自动授予权限。
              </div>
              <dl className="meta">
                <dt>调岗申请</dt>
                <dd>#{r.plan.transfer_id}</dd>
                <dt>员工编号</dt>
                <dd>{r.plan.employee_id}</dd>
                <dt>撤销原部门</dt>
                <dd>{r.plan.source_department_id}</dd>
                <dt>建立交接工单</dt>
                <dd>目标部门 {r.plan.target_department_id}</dd>
              </dl>
              {r.receipt ? (
                <>
                  <div className="notice success">
                    {r.receipt.postcondition_passed
                      ? '已核对：原部门模拟权限关闭，交接工单已存在，目标权限未自动授予。'
                      : '执行待核对'}
                  </div>
                  <p>
                    交接工单：
                    {r.receipt.handover_state === 'COMPLETED'
                      ? '已由业务人员确认完成'
                      : '待业务人员交接'}
                  </p>
                  {r.receipt.handover_state !== 'COMPLETED' ? (
                    <button
                      type="button"
                      data-op="acknowledge"
                      disabled={busy}
                      onClick={openAcknowledge}
                    >
                      确认交接已完成
                    </button>
                  ) : null}
                </>
              ) : task.state === 'WAITING_CONFIRMATION' ? (
                <>
                  <label className="check">
                    <input
                      type="checkbox"
                      id="ops-confirm"
                      checked={confirmChecked}
                      onChange={(e) => setConfirmChecked(e.target.checked)}
                    />
                    <span>我已核对人员、批准记录和模拟动作，确认执行。</span>
                  </label>
                  <button
                    type="button"
                    className="primary"
                    data-op="confirm"
                    disabled={!confirmChecked || busy}
                    onClick={() => runAction('confirm')}
                  >
                    确认执行模拟撤权与交接
                  </button>
                </>
              ) : (
                <p className="small">存在阻断项，暂不能执行。</p>
              )}
            </div>
          ) : null}

          {a ? (
            <div className="panel">
              <h2>可核对的来源</h2>
              {a.citations.map((c, idx) => (
                <blockquote className="quote" key={idx}>
                  <b>{c.source_id}</b>
                  {c.quote}
                </blockquote>
              ))}
              <details>
                <summary>查看本次检索来源与业务快照</summary>
                <pre className="ops-json">
                  {JSON.stringify({ sources: r?.sources, facts: r?.facts }, null, 2)}
                </pre>
              </details>
            </div>
          ) : null}
        </section>

        <aside className="stack">
          <div className="panel">
            <h2>执行轨迹</h2>
            <ol className="ops-timeline">
              {task.events.map((e, idx) => (
                <li key={`${e.seq ?? idx}-${e.name}`}>
                  <strong>{opsEventNames[e.name] || e.name}</strong>
                  <span>{fmtUnix(e.at)}</span>
                  {Object.keys(e.detail || {}).length ? (
                    <details>
                      <summary>节点信息</summary>
                      <pre className="ops-json">{JSON.stringify(e.detail, null, 2)}</pre>
                    </details>
                  ) : null}
                </li>
              ))}
            </ol>
          </div>

          <div className="panel">
            <h2>运行信息</h2>
            <dl className="meta">
              <dt>执行次数</dt>
              <dd>{task.attempts} / 5</dd>
              <dt>模型调用</dt>
              <dd>{m.model_calls ?? '尚未调用'}</dd>
              <dt>校验修正</dt>
              <dd>{m.validation_repairs ?? '尚未调用'}</dd>
              <dt>执行耗时</dt>
              <dd>{m.elapsed_seconds !== undefined ? `${m.elapsed_seconds} 秒` : '—'}</dd>
              <dt>提示词版本</dt>
              <dd>{m.prompt_version || '执行时绑定'}</dd>
              <dt>上下文</dt>
              <dd>{m.context_chars !== undefined ? `${m.context_chars} 字符` : '—'}</dd>
            </dl>
            {task.lease_until ? (
              <p className="small">
                执行租约至 {fmtUnix(task.lease_until)}；中断后到期可重新核验。
              </p>
            ) : null}
            <p className="small">来源与规则随执行保存；恢复时重新授权并读取业务数据。</p>
          </div>
        </aside>
      </div>

      {r ? (
        <section className="panel">
          <h2>本次输入与经验</h2>
          <p>
            采用 {m.memory_selection?.length || 0} 条已批准经验；历史省略{' '}
            {m.context?.omitted_history_records || 0} 条。办理时仍重新读取业务数据。
          </p>
          <div className="actions">
            <button type="button" data-op="contexts" onClick={openContexts}>
              核对完整输入
            </button>
            <button type="button" data-op="traces" onClick={openTraces}>
              查看各步骤耗时
            </button>
            <button type="button" data-op="memories" onClick={openMemories}>
              管理已保存经验
            </button>
          </div>
        </section>
      ) : null}
    </>
  );
}

function RememberDialogContent({
  recipes,
  busy,
  onApprove,
  notify,
}: {
  recipes: OperationsCatalog['memory_recipes'];
  busy: boolean;
  onApprove: (code: string) => Promise<void>;
  notify: (msg: string) => void;
}) {
  const [code, setCode] = useState(recipes[0]?.code || '');
  const [checked, setChecked] = useState(false);

  return (
    <>
      <p>
        请先核对本任务，再选择适用的流程经验。保存期限30天，经验不包含人员事实或模型原文。
      </p>
      <div className="field">
        <label htmlFor="ops-memory-code">适用经验</label>
        <select
          id="ops-memory-code"
          value={code}
          onChange={(e) => setCode(e.target.value)}
        >
          {recipes.map((x) => (
            <option key={x.code} value={x.code}>
              {x.title}：{x.text}
            </option>
          ))}
        </select>
      </div>
      <label className="check">
        <input
          id="ops-memory-confirm"
          type="checkbox"
          checked={checked}
          onChange={(e) => setChecked(e.target.checked)}
        />
        <span>我已核对这条经验适用于本任务，确认保存。</span>
      </label>
      <div className="form-footer">
        <button
          type="button"
          className="primary"
          data-op="approve-memory"
          disabled={busy}
          onClick={() => {
            if (!checked) {
              notify('请先勾选确认。');
              return;
            }
            void onApprove(code);
          }}
        >
          确认保存
        </button>
      </div>
    </>
  );
}

function AcknowledgeDialogContent({
  busy,
  onApprove,
  notify,
}: {
  busy: boolean;
  onApprove: () => Promise<void>;
  notify: (msg: string) => void;
}) {
  const [checked, setChecked] = useState(false);
  return (
    <>
      <p>请核对该模拟工单的交接事项已经人工完成。该操作不会授予目标部门权限。</p>
      <label className="check">
        <input
          id="ops-handover-confirm"
          type="checkbox"
          checked={checked}
          onChange={(e) => setChecked(e.target.checked)}
        />
        <span>我确认交接事项已人工完成。</span>
      </label>
      <div className="form-footer">
        <button
          type="button"
          className="primary"
          data-op="approve-handover"
          disabled={busy}
          onClick={() => {
            if (!checked) {
              notify('请先勾选确认。');
              return;
            }
            void onApprove();
          }}
        >
          确认完成交接
        </button>
      </div>
    </>
  );
}

function openMemoriesDialog(
  items: ProceduralMemory[],
  openDialog: DialogSetter,
  notify: (msg: string) => void,
) {
  openDialog({
    title: '本人流程经验',
    render: () =>
      items.length ? (
        <DataTable
          rowKey={(m) => `${m.business}-${m.code}`}
          rows={items}
          columns={[
            {
              label: '经验',
              render: (m) => (
                <>
                  <b>{m.title}</b>
                  <p>{m.text}</p>
                </>
              ),
            },
            { label: '有效期', render: (m) => fmtUnix(m.expires) },
            { label: '来源任务', render: (m) => m.source_task.slice(0, 8) },
            {
              label: '',
              render: (m) => (
                <button
                  type="button"
                  data-op="revoke-memory"
                  data-business={m.business}
                  data-code={m.code}
                  onClick={async () => {
                    try {
                      await opsApi(
                        `memories/${encodeURIComponent(m.business)}/${encodeURIComponent(m.code)}`,
                        { method: 'DELETE' },
                      );
                      notify('流程经验已撤销，后续任务不再使用。');
                      const next = await opsApi<ProceduralMemory[]>('memories');
                      openMemoriesDialog(next, openDialog, notify);
                    } catch (err) {
                      notify(err instanceof Error ? err.message : String(err));
                    }
                  }}
                >
                  撤销
                </button>
              ),
            },
          ]}
        />
      ) : (
        <p>尚无适用经验，或来源已失去访问权限。可在已核对的任务报告中批准保存。</p>
      ),
  });
}

export function PromptsView({
  catalog,
  openDialog,
  notify,
}: {
  catalog: OperationsCatalog;
  openDialog: DialogSetter;
  notify: (msg: string) => void;
}) {
  const ordered = [...(catalog.prompts || [])].sort((a, b) => {
    const rank = (id: string) => {
      const i = promptOrder.indexOf(id);
      return i < 0 ? promptOrder.length : i;
    };
    return rank(a.id) - rank(b.id);
  });

  const [selectedId, setSelectedId] = useState<string>(ordered[0]?.id || '');

  if (!ordered.length) {
    return (
      <>
        <PageHead title="提示词与技能" subtitle="当前没有可用模板" />
        <EmptyState
          title="没有可用的提示词模板"
          sub="Agent 服务未返回任何模板，请检查服务版本后刷新。"
        />
      </>
    );
  }

  const active: PromptSpec = ordered.find((p) => p.id === selectedId) || ordered[0];
  const promptName = (id: string) => promptNames[id] || '未登记名称的提示词';

  async function openMemories() {
    const epoch = getAuthEpoch();
    try {
      const items = await opsApi<ProceduralMemory[]>('memories');
      if (epoch !== getAuthEpoch()) return;
      openMemoriesDialog(items, openDialog, notify);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    }
  }

  const renderPartBody = (v: string | string[]) =>
    Array.isArray(v) ? (
      <ol>
        {v.map((x, idx) => (
          <li key={idx}>{x}</li>
        ))}
      </ol>
    ) : (
      <p>{v}</p>
    );

  return (
    <>
      <PageHead
        kicker="FOLIO 07 · 提示词与合约规范"
        title="提示词与技能"
        subtitle={`共 ${ordered.length} 个业务`}
        actions={
          <button type="button" data-op="memories" onClick={openMemories}>
            查看已保存经验
          </button>
        }
      />

      <div className="prompt-workspace">
        <nav aria-label="提示词模板">
          {ordered.map((p) => {
            const on = p.id === active.id;
            return (
              <button
                key={p.id}
                type="button"
                data-op="prompt"
                data-id={p.id}
                className={on ? 'active' : undefined}
                aria-current={on ? 'true' : undefined}
                onClick={() => setSelectedId(p.id)}
              >
                {promptName(p.id)}
              </button>
            );
          })}
        </nav>

        <section id="prompt-details" className="prompt-detail">
          <header className="prompt-detail-head">
            <h2>{promptName(active.id)}</h2>
            <span className="prompt-version">v{active.version}</span>
          </header>
          <div className="prompt-parts">
            {(
              [
                ['角色', active.role],
                ['任务', active.task],
                ['约束', active.constraints],
                ['输出格式', active.output_format],
              ] as Array<[string, string | string[]]>
            ).map(([k, v]) => (
              <section className="prompt-part" key={k}>
                <h3>{k}</h3>
                <div>{renderPartBody(v)}</div>
              </section>
            ))}
          </div>
          <details className="prompt-digest">
            <summary>内容摘要</summary>
            <code>SHA-256 {active.sha256}</code>
          </details>
        </section>
      </div>

      <p className="prompt-foot">
        每次执行最多 {catalog.model_call_budget} 次模型调用、{catalog.attempt_budget}{' '}
        次执行；引用逐字核对，校验失败即停止。
      </p>
    </>
  );
}
