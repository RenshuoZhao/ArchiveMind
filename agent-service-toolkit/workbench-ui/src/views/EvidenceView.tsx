import React, { useState } from 'react';
import { api } from '../api/client';
import { Icon } from '../components/Icons';
import { EmptyState, ErrorNotice, GuardStrip, PageHead } from '../components/UiPrimitives';
import type { EvidenceItem, UserInfo } from '../types';
import { fmt } from '../utils/format';
import type { DialogSetter } from './MaterialsView';

export function EvidenceView({
  user,
  openDialog,
  closeDialog,
  notify,
}: {
  user: UserInfo;
  openDialog: DialogSetter;
  closeDialog: () => void;
  notify: (msg: string) => void;
}) {
  const [kind, setKind] = useState<'transfer' | 'employment'>('transfer');
  const [id, setId] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [results, setResults] = useState<EvidenceItem[] | null>(null);

  async function handleRead(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const path =
        kind === 'transfer'
          ? `transfer-requests/${Number(id)}/evidence`
          : `employees/${Number(id)}/employment-evidence`;
      const data = await api<EvidenceItem[]>(path);
      setResults(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  function openAddEvidence() {
    openDialog({
      title: '添加来源材料',
      render: () => (
        <AddEvidenceForm
          onClose={closeDialog}
          onSaved={() => {
            closeDialog();
            notify('来源材料已保存。');
          }}
        />
      ),
    });
  }

  return (
    <>
      <PageHead
        kicker="FOLIO 06 · 原始留档材料库"
        title="关联材料"
        subtitle="查阅来源材料；关联不代表内容已被证实。"
      />
      <GuardStrip
        items={['先核对员工与编号', '仅关联来源', { text: '不证明事实', tone: 'warn' }]}
      />
      <div className="split">
        <section className="panel">
          <h2>查阅来源材料</h2>
          <form data-form="evidence-read" onSubmit={handleRead}>
            <div className="field">
              <label htmlFor="source-kind">材料类型</label>
              <select
                id="source-kind"
                name="kind"
                value={kind}
                onChange={(e) => setKind(e.target.value as 'transfer' | 'employment')}
              >
                <option value="transfer">调岗申请材料</option>
                <option value="employment">任职来源材料</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor="id">申请编号或员工编号</label>
              <input
                id="id"
                name="id"
                type="number"
                required
                min={1}
                step={1}
                value={id}
                onChange={(e) => setId(e.target.value)}
              />
            </div>
            <button type="submit" className="primary" disabled={busy}>
              {busy ? '正在处理…' : '查看材料'}
            </button>
            <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
          </form>
        </section>

        <aside className="panel">
          <h2>录入与补充</h2>
          <p className="small">补充调岗依据或初始任职来源，保留原文。</p>
          <div className="notice">先核对员工与编号，避免关联到同名人员。</div>
          {user.role === 'ADMIN' || user.role === 'HR' ? (
            <button type="button" data-action="new-evidence" onClick={openAddEvidence}>
              <Icon name="plus" />
              添加来源材料
            </button>
          ) : null}
        </aside>
      </div>

      <section id="evidence-results">
        {results !== null ? (
          <>
            <div className="section-head">
              <h2>来源材料</h2>
              <span className="small">{results.length} 份</span>
            </div>
            {results.length ? (
              results.map((x) => (
                <article className="panel" key={x.id}>
                  <div className="source">
                    <div className="source-header">
                      <span>
                        {x.title} · 材料 #{x.id}
                      </span>
                      <span className="mono">{fmt(x.recordedAt)}</span>
                    </div>
                    <div className="source-body">{x.content}</div>
                  </div>
                </article>
              ))
            ) : (
              <EmptyState
                title="没有关联材料"
                sub="未找到材料不等于该任职或调岗事实不存在。"
              />
            )}
          </>
        ) : null}
      </section>
    </>
  );
}

function AddEvidenceForm({
  onClose,
  onSaved,
}: {
  onClose: () => void;
  onSaved: () => void;
}) {
  const [kind, setKind] = useState<'transfer' | 'employment'>('transfer');
  const [ownerId, setOwnerId] = useState('');
  const [employmentId, setEmploymentId] = useState('');
  const [title, setTitle] = useState('');
  const [content, setContent] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      if (kind === 'employment' && !employmentId.trim()) {
        throw new Error('请输入任职记录编号。');
      }
      const path =
        kind === 'transfer'
          ? `transfer-requests/${Number(ownerId)}/evidence`
          : `employees/${Number(ownerId)}/employment-evidence`;
      await api(path, {
        method: 'POST',
        body: {
          title: title.trim(),
          content: content.trim(),
          ...(kind === 'employment' ? { employmentId: Number(employmentId) } : {}),
        },
      });
      onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="evidence-add" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="evidence-kind">关联类型</label>
        <select
          id="evidence-kind"
          name="kind"
          value={kind}
          onChange={(e) => setKind(e.target.value as 'transfer' | 'employment')}
        >
          <option value="transfer">调岗申请材料</option>
          <option value="employment">任职来源材料</option>
        </select>
      </div>
      <div className="form-grid">
        <div className="field">
          <label htmlFor="ownerId">申请编号 / 员工编号</label>
          <input
            id="ownerId"
            name="ownerId"
            type="number"
            required
            min={1}
            step={1}
            value={ownerId}
            onChange={(e) => setOwnerId(e.target.value)}
          />
        </div>
        <div className="field">
          <label htmlFor="employmentId">任职记录编号（任职来源时必填）</label>
          <input
            id="employmentId"
            name="employmentId"
            type="number"
            min={1}
            step={1}
            value={employmentId}
            onChange={(e) => setEmploymentId(e.target.value)}
          />
        </div>
      </div>
      <div className="field">
        <label htmlFor="title">材料标题</label>
        <input
          id="title"
          name="title"
          type="text"
          required
          maxLength={200}
          value={title}
          onChange={(e) => setTitle(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="content">材料内容</label>
        <textarea
          id="content"
          name="content"
          required
          maxLength={10000}
          value={content}
          onChange={(e) => setContent(e.target.value)}
        />
      </div>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="button" data-action="close-dialog" onClick={onClose}>
          取消
        </button>
        <button type="submit" className="primary" disabled={busy}>
          {busy ? '正在处理…' : '保存材料'}
        </button>
      </div>
    </form>
  );
}
