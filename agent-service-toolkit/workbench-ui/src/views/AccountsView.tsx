import React, { useMemo, useState } from 'react';
import { api } from '../api/client';
import { Icon } from '../components/Icons';
import {
  DataTable,
  ErrorNotice,
  GuardStrip,
  PageHead,
  SearchToolbar,
} from '../components/UiPrimitives';
import type { AccountUser, Role } from '../types';
import { roles } from '../utils/format';
import type { DialogSetter } from './MaterialsView';

export function AccountsView({
  rows,
  search,
  onSearchChange,
  onReload,
  openDialog,
  closeDialog,
  notify,
}: {
  rows: AccountUser[];
  search: string;
  onSearchChange: (q: string) => void;
  onReload: () => Promise<void>;
  openDialog: DialogSetter;
  closeDialog: () => void;
  notify: (msg: string) => void;
}) {
  const filteredRows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter(
      (r) =>
        !q || `${JSON.stringify(r)} ${roles[r.role] || ''}`.toLowerCase().includes(q),
    );
  }, [rows, search]);

  function openNewAccount() {
    openDialog({
      title: '创建业务账户',
      render: () => (
        <NewAccountForm
          onClose={closeDialog}
          onCreated={async () => {
            closeDialog();
            await onReload();
            notify('账户已创建。');
          }}
        />
      ),
    });
  }

  function openManageAccount(account: AccountUser) {
    openDialog({
      title: `账户管理 · ${account.username}`,
      render: () => (
        <ManageAccountForm
          account={account}
          onClose={closeDialog}
          onUpdated={async () => {
            closeDialog();
            await onReload();
            notify('账户权限已更新。');
          }}
        />
      ),
    });
  }

  return (
    <>
      <PageHead
        kicker="FOLIO 09 · 业务身份与范围授权"
        title="账户与权限"
        subtitle="管理业务账户与审批范围。"
        actions={
          <button
            type="button"
            className="primary"
            data-action="new-account"
            onClick={openNewAccount}
          >
            <Icon name="plus" />
            创建账户
          </button>
        }
      />
      <GuardStrip
        items={['角色由服务端校验', '停用即时失效', { text: '启用不恢复已撤销范围', tone: 'warn' }]}
      />
      <SearchToolbar
        placeholder="搜索用户名、角色或员工编号"
        value={search}
        onChange={onSearchChange}
        countText={`${filteredRows.length} 个账户`}
      />
      <div id="list">
        <DataTable
          rowKey={(r) => r.username}
          rows={filteredRows}
          columns={[
            { label: '业务账户', render: (r) => <strong>{r.username}</strong> },
            { label: '角色', render: (r) => roles[r.role] || r.role },
            {
              label: '关联员工',
              num: true,
              render: (r) =>
                r.employeeId ? <span className="mono">{r.employeeId}</span> : '—',
            },
            {
              label: '状态',
              render: (r) => (
                <span className={`status ${r.enabled ? 'allow' : 'deny'}`}>
                  {r.enabled ? '已启用' : '已停用'}
                </span>
              ),
            },
            {
              label: '',
              render: (r) => (
                <button
                  type="button"
                  className="text table-action"
                  data-action="manage-account"
                  data-id={r.username}
                  onClick={() => openManageAccount(r)}
                >
                  管理
                </button>
              ),
            },
          ]}
        />
      </div>
      <div className="notice">停用或重置密码后旧会话失效；启用不恢复已撤销范围。</div>
    </>
  );
}

function NewAccountForm({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: () => Promise<void>;
}) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [role, setRole] = useState<Role>('EMPLOYEE');
  const [employeeId, setEmployeeId] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await api('users', {
        method: 'POST',
        body: {
          username: username.trim(),
          password,
          role,
          employeeId: employeeId.trim() ? Number(employeeId.trim()) : null,
        },
      });
      await onCreated();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="account" onSubmit={handleSubmit}>
      <div className="form-grid">
        <div className="field">
          <label htmlFor="username">用户名</label>
          <input
            id="username"
            name="username"
            type="text"
            required
            pattern="[A-Za-z0-9._-]{3,64}"
            maxLength={64}
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
        </div>
        <div className="field">
          <label htmlFor="password">初始密码（至少12位）</label>
          <input
            id="password"
            name="password"
            type="password"
            required
            minLength={12}
            maxLength={72}
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>
      </div>
      <div className="field">
        <label htmlFor="new-role">业务角色</label>
        <select
          id="new-role"
          name="role"
          value={role}
          onChange={(e) => setRole(e.target.value as Role)}
        >
          {(['EMPLOYEE', 'REVIEWER', 'HR', 'ADMIN'] as Role[]).map((x) => (
            <option key={x} value={x}>
              {roles[x]}
            </option>
          ))}
        </select>
      </div>
      <div className="field">
        <label htmlFor="employeeId">绑定员工编号（员工角色必填）</label>
        <input
          id="employeeId"
          name="employeeId"
          type="number"
          min={1}
          step={1}
          value={employeeId}
          onChange={(e) => setEmployeeId(e.target.value)}
        />
      </div>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="button" data-action="close-dialog" onClick={onClose}>
          取消
        </button>
        <button type="submit" className="primary" disabled={busy}>
          {busy ? '正在处理…' : '创建账户'}
        </button>
      </div>
    </form>
  );
}

function ManageAccountForm({
  account,
  onClose,
  onUpdated,
}: {
  account: AccountUser;
  onClose: () => void;
  onUpdated: () => Promise<void>;
}) {
  const defaultOp = account.role === 'REVIEWER' ? 'status' : 'status';
  const [operation, setOperation] = useState<'status' | 'password' | 'grant' | 'revoke'>(
    defaultOp,
  );
  const [newPassword, setNewPassword] = useState('');
  const [scopeId, setScopeId] = useState('');
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy || account.role === 'ADMIN') return;
    setBusy(true);
    setError('');
    try {
      if (!/^[A-Za-z0-9._-]{3,64}$/.test(account.username)) {
        throw new Error('用户名格式不正确。');
      }
      if (operation === 'status') {
        await api(`users/${account.username}/status`, {
          method: 'PUT',
          body: { enabled: !account.enabled },
        });
      } else if (operation === 'password') {
        if (newPassword.length < 12) throw new Error('新密码至少12位。');
        await api(`users/${account.username}/password`, {
          method: 'POST',
          body: { password: newPassword },
        });
      } else {
        const sid = scopeId.trim() ? Number(scopeId.trim()) : null;
        if (!sid) throw new Error('请输入员工编号。');
        await api(
          `users/${account.username}/reviewer-scope${operation === 'revoke' ? `/${sid}` : ''}`,
          {
            method: operation === 'revoke' ? 'DELETE' : 'POST',
            ...(operation === 'revoke' ? {} : { body: { employeeId: sid } }),
          },
        );
      }
      await onUpdated();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form data-form="account-manage" onSubmit={handleSubmit}>
      <div className="field">
        <label htmlFor="account-operation">选择操作</label>
        <select
          id="account-operation"
          name="operation"
          value={operation}
          onChange={(e) =>
            setOperation(e.target.value as 'status' | 'password' | 'grant' | 'revoke')
          }
        >
          {account.role !== 'ADMIN' ? (
            <>
              <option value="status">{account.enabled ? '停用' : '启用'}账户</option>
              <option value="password">重置密码</option>
            </>
          ) : null}
          {account.role === 'REVIEWER' ? (
            <>
              <option value="grant">分配审批员工</option>
              <option value="revoke">撤销审批员工</option>
            </>
          ) : null}
        </select>
      </div>
      {account.role === 'ADMIN' ? (
        <div className="notice">管理员账户的状态和密码不能通过此入口修改。</div>
      ) : (
        <div className="field">
          <label htmlFor="newPassword">新密码（仅重置时填写，至少12位）</label>
          <input
            id="newPassword"
            name="newPassword"
            type="password"
            autoComplete="new-password"
            maxLength={72}
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
          />
        </div>
      )}
      {account.role === 'REVIEWER' ? (
        <div className="field">
          <label htmlFor="scopeId">员工编号（分配或撤销范围时填写）</label>
          <input
            id="scopeId"
            name="scopeId"
            type="number"
            min={1}
            step={1}
            value={scopeId}
            onChange={(e) => setScopeId(e.target.value)}
          />
        </div>
      ) : null}
      <label className="check">
        <input
          type="checkbox"
          required
          checked={checked}
          onChange={(e) => setChecked(e.target.checked)}
        />
        <span>我已确认本次权限变更的对象和影响。</span>
      </label>
      <div className="form-error">{error ? <ErrorNotice error={error} /> : null}</div>
      <div className="form-footer">
        <button type="button" data-action="close-dialog" onClick={onClose}>
          关闭
        </button>
        <button
          type="submit"
          className="primary"
          disabled={account.role === 'ADMIN' || busy}
        >
          {busy ? '正在处理…' : '确认变更'}
        </button>
      </div>
    </form>
  );
}
