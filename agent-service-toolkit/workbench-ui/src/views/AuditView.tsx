import { useMemo, useState } from 'react';
import { api } from '../api/client';
import {
  DataTable,
  EmptyState,
  GuardStrip,
  MetricPill,
  PageHead,
  SearchToolbar,
  StatusBadge,
  TabsBar,
} from '../components/UiPrimitives';
import type { AuditRecord } from '../types';
import { actionNames, fmt, stateNames } from '../utils/format';
import type { DialogSetter } from './MaterialsView';

export function AuditView({
  auditType,
  rows,
  filter,
  search,
  onSwitchType,
  onFilterChange,
  onSearchChange,
  onAppendRows,
  openDialog,
  notify,
}: {
  auditType: 'write' | 'access';
  rows: AuditRecord[];
  filter: string;
  search: string;
  onSwitchType: (type: 'write' | 'access') => void;
  onFilterChange: (decision: string) => void;
  onSearchChange: (q: string) => void;
  onAppendRows: (older: AuditRecord[]) => void;
  openDialog: DialogSetter;
  notify: (msg: string) => void;
}) {
  const [loadingMore, setLoadingMore] = useState(false);

  const filteredRows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter(
      (r) =>
        (filter === 'ALL' || r.decision === filter) &&
        (!q ||
          `${JSON.stringify(r)} ${(r.decision && stateNames[r.decision]) || ''} ${actionNames[r.action] || ''}`
            .toLowerCase()
            .includes(q)),
    );
  }, [rows, filter, search]);

  async function loadMore() {
    if (!rows.length || loadingMore) return;
    setLoadingMore(true);
    try {
      const endpoint = auditType === 'write' ? 'write-audit' : 'access-audit';
      const older = await api<AuditRecord[]>(
        `${endpoint}?limit=100&beforeId=${rows[rows.length - 1].id}`,
      );
      onAppendRows(older);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingMore(false);
    }
  }

  function openDetail(row: AuditRecord) {
    const write = auditType === 'write';
    openDialog({
      title: write ? '写操作审计详情' : '访问决定审计详情',
      variant: 'drawer',
      render: () => (
        <>
          <dl className="meta">
            <dt>审计编号</dt>
            <dd className="mono">{row.id}</dd>
            <dt>业务操作</dt>
            <dd>
              {actionNames[row.action] || row.action}
              <br />
              <span className="mono small">{row.action}</span>
            </dd>
            <dt>操作人</dt>
            <dd>{row.actor}</dd>
            {write ? (
              <>
                <dt>业务对象</dt>
                <dd>
                  <span className="mono">{row.targetId}</span> · {row.targetType}
                </dd>
              </>
            ) : (
              <>
                <dt>目标员工</dt>
                <dd>
                  {row.targetEmployeeId ? `员工 ${row.targetEmployeeId}` : '权限范围内列表'}
                </dd>
                <dt>访问决定</dt>
                <dd>
                  <StatusBadge status={row.decision} />
                </dd>
              </>
            )}
            <dt>记录时间</dt>
            <dd className="mono">{fmt(row.recordedAt)}</dd>
          </dl>
          <div className="notice">
            {write
              ? '记录服务端已接受的业务动作，结果以接口返回为准。'
              : '记录服务端的允许或拒绝判断；前端不参与授权。'}
          </div>
        </>
      ),
    });
  }

  return (
    <>
      <PageHead
        kicker="FOLIO 08 · 合规与授权追溯账簿"
        title="审计记录"
        subtitle="追溯关键业务操作；筛选仅作用于已加载记录。"
      />
      <GuardStrip
        items={[
          auditType === 'write' ? '写操作审计' : '访问决定审计',
          `已加载 ${rows.length} 条`,
          { text: '筛选仅作用已加载', tone: 'warn' },
        ]}
      />
      <TabsBar
        kind="audit"
        selected={auditType}
        onSelect={(key) => onSwitchType(key as 'write' | 'access')}
        items={[
          { key: 'write', label: '写操作审计' },
          { key: 'access', label: '访问决定审计' },
        ]}
      />
      <SearchToolbar
        placeholder="搜索操作人、目标或操作名称"
        value={search}
        onChange={onSearchChange}
        countText={`${filteredRows.length} 条审计记录`}
        extra={
          <select
            id="audit-decision"
            data-filter="decision"
            aria-label="筛选访问决定"
            className={auditType === 'write' ? 'hidden' : ''}
            value={filter}
            onChange={(e) => onFilterChange(e.target.value)}
          >
            <option value="ALL">全部决定</option>
            <option value="ALLOW">允许访问</option>
            <option value="DENY">拒绝访问</option>
          </select>
        }
      />
      <div id="list">
        {filteredRows.length ? (
          <DataTable
            rowKey={(r) => `${auditType}-${r.id}`}
            rows={filteredRows}
            columns={[
              {
                label: '业务操作',
                render: (r) => (
                  <>
                    <strong>{actionNames[r.action] || r.action}</strong>
                    <small className="mono">{r.action}</small>
                  </>
                ),
              },
              { label: '操作人', render: (r) => r.actor },
              {
                label: '目标',
                render: (r) =>
                  auditType === 'write' ? (
                    <>
                      <span className="mono">{r.targetId}</span>
                      <small>{r.targetType}</small>
                    </>
                  ) : r.targetEmployeeId ? (
                    `员工 ${r.targetEmployeeId}`
                  ) : (
                    '权限范围内列表'
                  ),
              },
              {
                label: auditType === 'write' ? '审计编号' : '访问决定',
                num: auditType === 'write',
                render: (r) =>
                  auditType === 'write' ? (
                    <span className="mono">{r.id}</span>
                  ) : (
                    <StatusBadge status={r.decision} />
                  ),
              },
              {
                label: '记录时间',
                render: (r) => <span className="mono">{fmt(r.recordedAt)}</span>,
              },
              {
                label: '',
                render: (r) => (
                  <button
                    type="button"
                    className="text table-action"
                    data-action="audit-detail"
                    data-id={r.id}
                    onClick={() => openDetail(r)}
                  >
                    查看
                  </button>
                ),
              },
            ]}
          />
        ) : (
          <EmptyState title="没有符合条件的审计记录" sub="尝试其他操作人或筛选条件。" />
        )}
      </div>
      <div id="pagination">
        <div className="list-footer">
          <span>已加载 {rows.length} 条；筛选仅作用于已加载记录。</span>
          <div className="actions">
            <MetricPill
              label="口径"
              detail="编号与时间原样来自服务端；读写审计分表展示。"
            />
            {rows.length && rows.length % 100 === 0 ? (
              <button
                type="button"
                className="text"
                data-action="more-audit"
                disabled={loadingMore}
                onClick={loadMore}
              >
                {loadingMore ? '正在加载…' : '加载更早记录'}
              </button>
            ) : null}
          </div>
        </div>
      </div>
    </>
  );
}
