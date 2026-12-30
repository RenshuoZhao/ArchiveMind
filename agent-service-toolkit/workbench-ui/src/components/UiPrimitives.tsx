import React, { useEffect, useRef } from 'react';
import { ApiError } from '../api/client';
import type { Role } from '../types';
import { stateNames } from '../utils/format';
import { Icon } from './Icons';

export function Brand({ subtitle = '人员异动与业务核验' }: { subtitle?: string }) {
  return (
    <div className="brand">
      <div className="brand-mark">
        <img src="/workbench/assets/mark.svg" alt="" width="32" height="32" />
      </div>
      <div>
        <strong>动态档案</strong>
        <small>{subtitle}</small>
      </div>
    </div>
  );
}

export function PageHead({
  title,
  subtitle,
  actions,
  kicker,
}: {
  title: React.ReactNode;
  subtitle: React.ReactNode;
  actions?: React.ReactNode;
  kicker?: string;
}) {
  return (
    <div className="page-head">
      <div className="page-head-main">
        {kicker ? <div className="page-kicker">{kicker}</div> : null}
        <h1>{title}</h1>
        <p>{subtitle}</p>
      </div>
      {actions ? <div className="actions">{actions}</div> : <div className="actions" />}
    </div>
  );
}

export type GuardChipItem = string | { text: string; tone?: 'ok' | 'warn' | '' };

export function GuardStrip({ items }: { items: GuardChipItem[] }) {
  return (
    <div className="guard-strip">
      <b>核验边界</b>
      {items.map((x, idx) => {
        const chip = typeof x === 'string' ? { text: x, tone: '' } : x;
        return (
          <span key={idx} className={`guard-chip ${chip.tone || ''}`}>
            {chip.text}
          </span>
        );
      })}
    </div>
  );
}

export function MetricPill({ label, detail }: { label: string; detail: string }) {
  return (
    <details className="metric-pill">
      <summary>{label}</summary>
      <p>{detail}</p>
    </details>
  );
}

export function StatusBadge({ status }: { status?: string | null }) {
  const key = String(status || '').toLowerCase();
  return (
    <span className={`status ${key}`}>
      {(status && stateNames[status]) || status || '—'}
    </span>
  );
}

export function EmptyState({ title, sub = '' }: { title: string; sub?: string }) {
  return (
    <div className="empty">
      <span className="empty-seal" aria-hidden="true">
        ARCHIVE · NULL
      </span>
      <strong>{title}</strong>
      {sub ? <p>{sub}</p> : null}
    </div>
  );
}

export function ErrorNotice({ error }: { error: unknown }) {
  const message =
    error instanceof Error ? error.message : typeof error === 'string' ? error : '操作未完成。';
  return (
    <div className="notice error" role="alert">
      {message}
    </div>
  );
}

export function StepsBar({
  labels,
  currentIndex,
  rejectedIndex,
  allDone,
  ariaLabel,
}: {
  labels: string[];
  currentIndex?: number;
  rejectedIndex?: number;
  allDone?: boolean;
  ariaLabel: string;
}) {
  return (
    <div className="steps" aria-label={ariaLabel}>
      {labels.map((label, i) => {
        let cls = '';
        if (allDone) {
          cls = 'done';
        } else if (rejectedIndex !== undefined) {
          cls = i < rejectedIndex ? 'done' : i === rejectedIndex ? 'rejected' : '';
        } else if (currentIndex !== undefined) {
          cls = i < currentIndex ? 'done' : i === currentIndex ? 'current' : '';
        }
        return (
          <div key={label} className={`step ${cls}`}>
            <i>{cls === 'done' ? <Icon name="tick" /> : String(i + 1).padStart(2, '0')}</i>
            <span>{label}</span>
          </div>
        );
      })}
    </div>
  );
}

export interface Column<T> {
  label: string;
  num?: boolean;
  render: (row: T) => React.ReactNode;
}

export function DataTable<T>({
  columns,
  rows,
  mobile = true,
  rowKey,
}: {
  columns: Column<T>[];
  rows: T[];
  mobile?: boolean;
  rowKey?: (row: T, idx: number) => React.Key;
}) {
  return (
    <div className={`table-wrap ${mobile ? 'mobile-list' : ''}`}>
      <table>
        <thead>
          <tr>
            {columns.map((c, idx) => (
              <th key={idx} className={c.num ? 'num' : ''}>
                {c.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, rIdx) => (
            <tr key={rowKey ? rowKey(row, rIdx) : rIdx}>
              {columns.map((c, cIdx) => (
                <td key={cIdx} data-label={c.label} className={c.num ? 'num' : ''}>
                  {c.render(row)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export interface TabItem {
  key: string;
  label: string;
  count?: number;
}

export function TabsBar({
  items,
  selected,
  onSelect,
  kind = 'state',
}: {
  items: TabItem[];
  selected: string;
  onSelect: (key: string) => void;
  kind?: string;
}) {
  return (
    <div className="tabs" role="tablist" aria-label="记录筛选">
      {items.map((item) => {
        const active = item.key === selected;
        const dataProps =
          kind === 'audit' ? { 'data-audit': item.key } : { 'data-state': item.key };
        return (
          <button
            key={item.key}
            type="button"
            role="tab"
            aria-selected={active}
            className={active ? 'active' : ''}
            onClick={() => onSelect(item.key)}
            {...dataProps}
          >
            {item.label}
            {item.count !== undefined ? <span className="count">{item.count}</span> : null}
          </button>
        );
      })}
    </div>
  );
}

export function SearchToolbar({
  placeholder,
  value,
  onChange,
  countText,
  extra,
}: {
  placeholder: string;
  value: string;
  onChange: (value: string) => void;
  countText: string;
  extra?: React.ReactNode;
}) {
  return (
    <div className="toolbar">
      <div className="search">
        <Icon name="search" />
        <input
          type="search"
          id="list-search"
          data-filter="search"
          placeholder={placeholder}
          aria-label={placeholder}
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      </div>
      <div className="actions">
        <span className="small ledger-count" id="row-count">
          {countText}
        </span>
        {extra}
      </div>
    </div>
  );
}

export function SetupRecovery({
  error,
  role,
  onSchemaCheck,
  onGoQuery,
  onReload,
}: {
  error: unknown;
  role: Role;
  onSchemaCheck: () => void;
  onGoQuery: () => void;
  onReload: () => void;
}) {
  const code = error instanceof ApiError ? error.code : undefined;
  return (
    <>
      <ErrorNotice error={error} />
      {code === 'AGENT_RESTART_REQUIRED' ? (
        <div className="setup-recovery">
          <h2>新页面需要新版 Agent 接口</h2>
          <p>
            在 VS Code 切换到运行 Python Agent 的终端，按 Ctrl+C 停止后，重新运行
            start_archive_service.ps1。等待启动完成，再点击重新加载。
          </p>
          <p>Java 业务服务与 MySQL 保持运行，已有账户和档案继续保留。</p>
        </div>
      ) : null}
      {code === 'SCHEMA_NOT_READY' ? (
        <div className="setup-recovery">
          <h2>材料模块需要完成数据库升级</h2>
          <p>已有账户与档案可以继续保留。管理员可检查缺失项，再新增材料表。</p>
          {role === 'ADMIN' ? (
            <button
              type="button"
              className="primary"
              data-action="schema-check"
              onClick={onSchemaCheck}
            >
              检查环境
            </button>
          ) : null}
          <button type="button" className="text" data-action="query" onClick={onGoQuery}>
            进入档案查询
          </button>
          <p className="small">修复入口：personnel-workflow/scripts/repair_material_schema.ps1</p>
        </div>
      ) : null}
      <button type="button" data-action="refresh" onClick={onReload}>
        重新加载
      </button>
    </>
  );
}

export function DialogModal({
  open,
  title,
  variant = '',
  onClose,
  children,
}: {
  open: boolean;
  title: string;
  variant?: '' | 'drawer';
  onClose: () => void;
  children: React.ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open && !el.open) {
      el.showModal();
      const first = el.querySelector<HTMLElement>(
        'input:not([type=hidden]):not([type=checkbox]),select,textarea',
      );
      (first || el).focus();
    } else if (!open && el.open) {
      el.close();
    }
  }, [open, title]);

  return (
    <dialog
      id="dialog"
      ref={ref}
      className={variant}
      aria-labelledby="dialog-title"
      tabIndex={-1}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      {open ? (
        <>
          <div className="dialog-head">
            <div>
              <span className="dialog-kicker">ARCHIVE REGISTRY · 办理窗口</span>
              <h2 id="dialog-title">{title}</h2>
            </div>
            <button
              type="button"
              className="icon-button"
              data-action="close-dialog"
              aria-label="关闭弹窗"
              onClick={onClose}
            >
              <Icon name="close" />
            </button>
          </div>
          {children}
        </>
      ) : null}
    </dialog>
  );
}
