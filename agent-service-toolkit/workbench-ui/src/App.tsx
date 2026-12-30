import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  api,
  bumpAuthEpoch,
  getAuthEpoch,
  refreshCSRF,
  setUnauthorizedHandler,
} from './api/client';
import { Icon, type IconName } from './components/Icons';
import {
  Brand,
  DialogModal,
  ErrorNotice,
  PageHead,
  SetupRecovery,
} from './components/UiPrimitives';
import type {
  AccountUser,
  AppliedCorrection,
  ArchiveRevision,
  AuditRecord,
  ChangeConflictReport,
  ChangeFollowup,
  ChangeReport,
  ChangeReview,
  ChatMessage,
  Department,
  Employee,
  EmploymentRecord,
  EvidenceItem,
  EvidenceWithdrawal,
  FactVersion,
  MaterialTask,
  OperationsCatalog,
  OperationsTask,
  QuerySession,
  ReviewReopen,
  Role,
  SystemSchemaStatus,
  TraceEvent,
  TransferRequest,
  UserInfo,
  ViewKey,
} from './types';
import { roles } from './utils/format';
import { AccountsView } from './views/AccountsView';
import { AuditView } from './views/AuditView';
import { EvidenceView } from './views/EvidenceView';
import { LoginView } from './views/LoginView';
import {
  type DialogSetter,
  MaterialDetailView,
  MaterialsListView,
} from './views/MaterialsView';
import {
  OperationDetailView,
  OperationsListView,
  PromptsView,
  loadOperationsCatalog,
  opsApi,
} from './views/OperationsView';
import {
  PeopleListView,
  type PersonBundle,
  PersonDetailView,
} from './views/PeopleView';
import { QueryView } from './views/QueryView';
import { TransferDetailView, TransfersListView } from './views/TransfersView';

const QUERY_STORE = 'workbench.query.sessions.v1';

const NAV_DEFS: Array<[ViewKey, string, IconName, Role[]]> = [
  ['operations', '运营任务中心', 'check', ['ADMIN', 'HR']],
  ['materials', '材料办理', 'file', ['ADMIN', 'HR']],
  ['transfers', '调岗审批', 'check', ['ADMIN', 'HR', 'REVIEWER']],
  ['query', '档案查询', 'search', ['ADMIN', 'HR', 'REVIEWER', 'EMPLOYEE']],
  ['people', '人员与部门', 'people', ['ADMIN', 'HR']],
  ['evidence', '关联材料', 'folder', ['ADMIN', 'HR', 'REVIEWER']],
  ['prompts', '提示词与技能', 'settings', ['ADMIN', 'HR']],
  ['audit', '审计记录', 'audit', ['ADMIN']],
  ['accounts', '账户与权限', 'settings', ['ADMIN']],
];

function getNavItems(role?: Role) {
  if (!role) return [];
  return NAV_DEFS.filter((x) => x[3].includes(role));
}

function getInitialView(role: Role): ViewKey {
  const allowed = getNavItems(role).map((x) => x[0]);
  const wanted = window.location.hash.slice(1).split('/')[0] as ViewKey;
  if (allowed.includes(wanted)) return wanted;
  if (role === 'REVIEWER') return 'transfers';
  if (role === 'EMPLOYEE') return 'query';
  return 'materials';
}

function readStoredSessions(username: string): QuerySession[] {
  try {
    const raw = sessionStorage.getItem(QUERY_STORE);
    const data = raw ? JSON.parse(raw) : null;
    const items = Array.isArray(data) ? data : data?.items;
    if (!Array.isArray(items) || (data?.owner && data.owner !== username)) {
      return [];
    }
    return items.filter(
      (x): x is QuerySession =>
        !!x && typeof x.thread === 'string' && Array.isArray(x.chat),
    );
  } catch {
    return [];
  }
}

function writeStoredSessions(username: string, sessions: QuerySession[]) {
  try {
    const items = [...sessions]
      .sort((a, b) => String(b.updatedAt).localeCompare(String(a.updatedAt)))
      .slice(0, 10);
    sessionStorage.setItem(QUERY_STORE, JSON.stringify({ owner: username, items }));
  } catch {
    // 隐私模式禁用存储时不影响查询
  }
}

function clearStoredSessions() {
  try {
    sessionStorage.removeItem(QUERY_STORE);
  } catch {
    // ignore
  }
}

const optionalRead = <T,>(path: string) =>
  api<T>(path).catch((e) => {
    if (e?.status && [403, 404, 500, 503].includes(e.status)) return null;
    throw e;
  });

export function App() {
  const [booting, setBooting] = useState(true);
  const [user, setUser] = useState<UserInfo | null>(null);
  const [view, setView] = useState<ViewKey>('materials');
  const [routeStr, setRouteStr] = useState('');
  const [navOpen, setNavOpen] = useState(false);

  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<unknown>(null);

  const [filter, setFilter] = useState('ALL');
  const [search, setSearch] = useState('');
  const [auditType, setAuditType] = useState<'write' | 'access'>('write');

  // View payloads
  const [materials, setMaterials] = useState<MaterialTask[]>([]);
  const [activeTask, setActiveTask] = useState<MaterialTask | null>(null);

  const [transfers, setTransfers] = useState<TransferRequest[]>([]);
  const [activeTransfer, setActiveTransfer] = useState<{
    transfer: TransferRequest;
    materials: EvidenceItem[];
    employee: Employee;
  } | null>(null);

  const [opsTasks, setOpsTasks] = useState<OperationsTask[]>([]);
  const [activeOpsTask, setActiveOpsTask] = useState<OperationsTask | null>(null);
  const [opsCatalog, setOpsCatalog] = useState<OperationsCatalog | null>(null);

  const [employees, setEmployees] = useState<Employee[]>([]);
  const [departments, setDepartments] = useState<Department[]>([]);
  const [activePerson, setActivePerson] = useState<PersonBundle | null>(null);

  const [auditRows, setAuditRows] = useState<AuditRecord[]>([]);
  const [accounts, setAccounts] = useState<AccountUser[]>([]);

  // Query state
  const [sessions, setSessions] = useState<QuerySession[]>([]);
  const [queryThread, setQueryThread] = useState<string | null>(null);
  const [queryChat, setQueryChat] = useState<ChatMessage[]>([]);
  const [queryTrace, setQueryTrace] = useState<TraceEvent[]>([]);

  // Global notice & dialog
  const [notice, setNotice] = useState('');
  const noticeTimerRef = useRef<number | undefined>(undefined);
  const [dialogCfg, setDialogCfg] = useState<{
    title: string;
    variant?: '' | 'drawer';
    render: () => React.ReactNode;
  } | null>(null);

  const loadTokenRef = useRef(0);
  const menuBtnRef = useRef<HTMLButtonElement>(null);

  const notify = useCallback((msg: string) => {
    setNotice(msg);
    if (noticeTimerRef.current) window.clearTimeout(noticeTimerRef.current);
    noticeTimerRef.current = window.setTimeout(() => setNotice(''), 4500);
  }, []);

  const openDialog: DialogSetter = useCallback((cfg) => {
    setDialogCfg(cfg);
  }, []);

  const closeDialog = useCallback(() => {
    setDialogCfg(null);
  }, []);

  const updateRoute = useCallback((path: string) => {
    setRouteStr(path);
    if (window.location.hash.slice(1) !== path) {
      window.location.hash = path;
    }
  }, []);

  const resetSessionLocal = useCallback(() => {
    bumpAuthEpoch();
    setUser(null);
    setActiveTask(null);
    setActiveTransfer(null);
    setActiveOpsTask(null);
    setActivePerson(null);
    setSessions([]);
    setQueryThread(null);
    setQueryChat([]);
    setQueryTrace([]);
    setDialogCfg(null);
    clearStoredSessions();
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(resetSessionLocal);
  }, [resetSessionLocal]);

  const loadViewData = useCallback(
    async (
      targetView: ViewKey,
      currentUser: UserInfo,
      options: { preserve?: boolean; auditKind?: 'write' | 'access' } = {},
    ) => {
      const allowed = getNavItems(currentUser.role).map((x) => x[0]);
      const resolvedView = allowed.includes(targetView)
        ? targetView
        : getInitialView(currentUser.role);

      setView(resolvedView);
      setNavOpen(false);
      setActiveTask(null);
      setActiveTransfer(null);
      setActiveOpsTask(null);
      setActivePerson(null);
      if (!options.preserve) {
        setFilter('ALL');
        setSearch('');
      }
      updateRoute(resolvedView);
      setLoadError(null);

      if (resolvedView === 'query' || resolvedView === 'evidence') {
        setLoading(false);
        return;
      }

      setLoading(true);
      const token = ++loadTokenRef.current;
      const epoch = getAuthEpoch();

      try {
        if (resolvedView === 'materials') {
          const rows = await api<MaterialTask[]>('material-tasks');
          if (token !== loadTokenRef.current || epoch !== getAuthEpoch()) return;
          setMaterials(rows);
        } else if (resolvedView === 'transfers') {
          const rows = await api<TransferRequest[]>('transfer-requests?limit=100');
          if (token !== loadTokenRef.current || epoch !== getAuthEpoch()) return;
          setTransfers(rows);
        } else if (resolvedView === 'operations') {
          const rows = await opsApi<OperationsTask[]>('tasks');
          if (token !== loadTokenRef.current || epoch !== getAuthEpoch()) return;
          setOpsTasks(rows);
        } else if (resolvedView === 'prompts') {
          const cat = await loadOperationsCatalog();
          if (token !== loadTokenRef.current || epoch !== getAuthEpoch()) return;
          setOpsCatalog(cat);
        } else if (resolvedView === 'people') {
          const rows = await api<Employee[]>('employees?limit=100');
          const depts = ['HR', 'ADMIN'].includes(currentUser.role)
            ? await api<Department[]>('departments')
            : [];
          if (token !== loadTokenRef.current || epoch !== getAuthEpoch()) return;
          setEmployees(rows);
          setDepartments(depts);
        } else if (resolvedView === 'audit') {
          const kind = options.auditKind ?? auditType;
          const rows = await api<AuditRecord[]>(
            `${kind === 'write' ? 'write-audit' : 'access-audit'}?limit=100`,
          );
          if (token !== loadTokenRef.current || epoch !== getAuthEpoch()) return;
          setAuditRows(rows);
        } else if (resolvedView === 'accounts') {
          const rows = await api<AccountUser[]>('users');
          if (token !== loadTokenRef.current || epoch !== getAuthEpoch()) return;
          setAccounts(rows);
        }
      } catch (err) {
        if (token === loadTokenRef.current && epoch === getAuthEpoch()) {
          setLoadError(err);
        }
      } finally {
        if (token === loadTokenRef.current && epoch === getAuthEpoch()) {
          setLoading(false);
        }
      }
    },
    [auditType, updateRoute],
  );

  const openMaterialTask = useCallback(
    async (id: string) => {
      setView('materials');
      setNavOpen(false);
      setLoadError(null);
      setLoading(true);
      const token = ++loadTokenRef.current;
      try {
        const t = await api<MaterialTask>(`material-tasks/${id}`);
        if (token !== loadTokenRef.current) return;
        setActiveTask(t);
        setActiveTransfer(null);
        setActiveOpsTask(null);
        setActivePerson(null);
        updateRoute(`materials/${id}`);
      } catch (err) {
        if (token === loadTokenRef.current) setLoadError(err);
      } finally {
        if (token === loadTokenRef.current) setLoading(false);
      }
    },
    [updateRoute],
  );

  const openTransferDetail = useCallback(
    async (id: number) => {
      setView('transfers');
      setNavOpen(false);
      setLoadError(null);
      setLoading(true);
      const token = ++loadTokenRef.current;
      try {
        const [transfer, evidence] = await Promise.all([
          api<TransferRequest>(`transfer-requests/${id}`),
          api<EvidenceItem[]>(`transfer-requests/${id}/evidence`),
        ]);
        const employee = await api<Employee>(`employees/${transfer.employeeId}`);
        if (token !== loadTokenRef.current) return;
        setActiveTransfer({ transfer, materials: evidence, employee });
        setActiveTask(null);
        setActiveOpsTask(null);
        setActivePerson(null);
        updateRoute(`transfers/${id}`);
      } catch (err) {
        if (token === loadTokenRef.current) setLoadError(err);
      } finally {
        if (token === loadTokenRef.current) setLoading(false);
      }
    },
    [updateRoute],
  );

  const openOperationDetail = useCallback(
    async (id: string) => {
      setView('operations');
      setNavOpen(false);
      setLoadError(null);
      setLoading(true);
      const token = ++loadTokenRef.current;
      try {
        const t = await opsApi<OperationsTask>(`tasks/${id}`);
        if (token !== loadTokenRef.current) return;
        setActiveOpsTask(t);
        setActiveTask(null);
        setActiveTransfer(null);
        setActivePerson(null);
        updateRoute(`operations/${id}`);
      } catch (err) {
        if (token === loadTokenRef.current) setLoadError(err);
      } finally {
        if (token === loadTokenRef.current) setLoading(false);
      }
    },
    [updateRoute],
  );

  const openPersonDetail = useCallback(
    async (id: number, currentUser?: UserInfo | null) => {
      const activeU = currentUser ?? user;
      if (!activeU) return;
      setView('people');
      setNavOpen(false);
      setLoadError(null);
      setLoading(true);
      const token = ++loadTokenRef.current;
      try {
        const [employee, history, revisions, versions, conflicts] = await Promise.all([
          api<Employee>(`employees/${id}`),
          api<EmploymentRecord[]>(`employees/${id}/employment-history`),
          api<ArchiveRevision[]>(`employees/${id}/archive-revisions`),
          optionalRead<FactVersion[]>(`employees/${id}/fact-versions`),
          optionalRead<ChangeConflictReport[]>(`employees/${id}/change-conflicts`),
        ]);
        if (token !== loadTokenRef.current) return;
        const baseBundle: PersonBundle = {
          employee,
          history,
          revisions,
          versions,
          conflicts,
          changeBundle: null,
        };
        setActivePerson(baseBundle);
        setActiveTask(null);
        setActiveTransfer(null);
        setActiveOpsTask(null);
        setLoading(false);

        if (['ADMIN', 'HR', 'REVIEWER'].includes(activeU.role)) {
          try {
            const [
              reports,
              reviews,
              evidence,
              followups,
              withdrawals,
              reopens,
              corrections,
              factVersions,
            ] = await Promise.all([
              api<ChangeReport[]>(`employees/${id}/change-reports`),
              api<ChangeReview[]>(`employees/${id}/change-reviews`),
              api<EvidenceItem[]>(`employees/${id}/employment-evidence`),
              api<ChangeFollowup[]>(`employees/${id}/change-followups`).catch((e) => {
                if (e.status === 404 || (e.status === 503 && e.code === 'SCHEMA_NOT_READY'))
                  return null;
                throw e;
              }),
              api<EvidenceWithdrawal[]>(`employees/${id}/change-evidence-withdrawals`).catch(
                (e) => {
                  if (
                    e.status === 403 ||
                    e.status === 404 ||
                    (e.status === 503 && e.code === 'SCHEMA_NOT_READY')
                  )
                    return null;
                  throw e;
                },
              ),
              api<ReviewReopen[]>(`employees/${id}/change-review-reopens`).catch((e) => {
                if (
                  e.status === 403 ||
                  e.status === 404 ||
                  (e.status === 503 && e.code === 'SCHEMA_NOT_READY')
                )
                  return null;
                throw e;
              }),
              api<AppliedCorrection[]>(`employees/${id}/applied-corrections`).catch((e) => {
                if (
                  e.status === 403 ||
                  e.status === 404 ||
                  (e.status === 503 && e.code === 'SCHEMA_NOT_READY')
                )
                  return null;
                throw e;
              }),
              api<FactVersion[]>(`employees/${id}/fact-versions`).catch((e) => {
                if (
                  e.status === 403 ||
                  e.status === 404 ||
                  (e.status === 503 && e.code === 'SCHEMA_NOT_READY')
                )
                  return null;
                throw e;
              }),
            ]);
            if (token !== loadTokenRef.current) return;
            setActivePerson((prev) =>
              prev && prev.employee.id === id
                ? {
                    ...prev,
                    changeBundle: {
                      reports,
                      reviews,
                      evidence,
                      followups,
                      withdrawals,
                      reopens,
                      corrections,
                      factVersions,
                    },
                  }
                : prev,
            );
          } catch (changeErr) {
            if (token !== loadTokenRef.current) return;
            setActivePerson((prev) =>
              prev && prev.employee.id === id ? { ...prev, changeError: changeErr } : prev,
            );
          }
        }
      } catch (err) {
        if (token === loadTokenRef.current) {
          setLoadError(err);
          setLoading(false);
        }
      }
    },
    [user],
  );

  const restoreRouteForUser = useCallback(
    async (me: UserInfo) => {
      const path = window.location.hash.slice(1);
      const [hashView, id] = path.split('/') as [ViewKey, string | undefined];
      setRouteStr(path);

      if (
        hashView === 'operations' &&
        id &&
        /^[0-9a-f-]{36}$/.test(id) &&
        ['HR', 'ADMIN'].includes(me.role)
      ) {
        await openOperationDetail(id);
        return;
      }
      if (
        getNavItems(me.role).some((x) => x[0] === hashView) &&
        id &&
        ((hashView === 'materials' && /^[0-9a-f-]{36}$/.test(id)) ||
          (hashView === 'transfers' && /^\d+$/.test(id)))
      ) {
        if (hashView === 'materials') await openMaterialTask(id);
        else await openTransferDetail(Number(id));
        return;
      }
      await loadViewData(getInitialView(me.role), me);
    },
    [loadViewData, openMaterialTask, openOperationDetail, openTransferDetail],
  );

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        await refreshCSRF();
        const me = await api<UserInfo>('me');
        if (!active) return;
        setUser(me);
        setSessions(readStoredSessions(me.username));
        await restoreRouteForUser(me);
      } catch {
        if (active) setUser(null);
      } finally {
        if (active) setBooting(false);
      }
    })();
    return () => {
      active = false;
    };
  }, [restoreRouteForUser]);

  useEffect(() => {
    const onHashChange = () => {
      if (user && window.location.hash.slice(1) !== routeStr) {
        void restoreRouteForUser(user).catch((e) =>
          notify(e instanceof Error ? e.message : String(e)),
        );
      }
    };
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, [user, routeStr, restoreRouteForUser, notify]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && navOpen) {
        setNavOpen(false);
        menuBtnRef.current?.focus();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [navOpen]);

  async function handleLoginSuccess(me: UserInfo) {
    setUser(me);
    clearStoredSessions();
    setQueryThread(null);
    setQueryChat([]);
    setQueryTrace([]);
    setSessions(readStoredSessions(me.username));
    await loadViewData(getInitialView(me.role), me);
  }

  async function handleLogout() {
    try {
      await api('auth/logout', { method: 'POST' });
    } catch {
      // still reset client state
    }
    resetSessionLocal();
    setRowsOnLogout();
  }

  function setRowsOnLogout() {
    setMaterials([]);
    setTransfers([]);
    setOpsTasks([]);
    setEmployees([]);
    setAuditRows([]);
    setAccounts([]);
  }

  async function handleRefresh() {
    if (!user) return;
    if (window.location.hash.includes('/')) {
      if (activeTask && view === 'materials') {
        await openMaterialTask(activeTask.id);
        return;
      }
      if (activeTransfer && view === 'transfers') {
        await openTransferDetail(activeTransfer.transfer.id);
        return;
      }
      if (activeOpsTask && view === 'operations') {
        await openOperationDetail(activeOpsTask.id);
        return;
      }
    }
    if (activePerson && view === 'people') {
      await openPersonDetail(activePerson.employee.id);
      return;
    }
    await loadViewData(view, user, { preserve: true });
  }

  async function handleSchemaCheck() {
    try {
      const status = await api<SystemSchemaStatus>('system/schema');
      openDialog({
        title: '材料模块环境检查',
        render: () => (
          <>
            <p>
              {status.materialReady
                ? '材料表结构完整，请检查后端日志中的其他错误。'
                : status.materialTableExists
                  ? '材料表存在，但字段不完整，需要人工核对升级。'
                  : '缺少 material_task 表，尚未执行材料功能迁移。'}
            </p>
            <div className="notice">{status.repair}</div>
            <p>在业务后端目录运行修复脚本，密码在终端隐藏输入。已有材料表不会被覆盖。</p>
          </>
        ),
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleCreateOpsFromLink(
    business: 'material_review' | 'access_handover',
    id: string | number,
  ) {
    try {
      const input = {
        business,
        request_key: crypto.randomUUID(),
        ...(business === 'material_review'
          ? { material_id: String(id) }
          : { transfer_id: Number(id) }),
      };
      const t = await opsApi<OperationsTask>('tasks', { method: 'POST', body: input });
      await openOperationDetail(t.id);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err));
    }
  }

  const updateQueryState = useCallback(
    (
      updater: (prev: {
        thread: string | null;
        chat: ChatMessage[];
        trace: TraceEvent[];
      }) => {
        thread: string | null;
        chat: ChatMessage[];
        trace: TraceEvent[];
      },
    ) => {
      const next = updater({ thread: queryThread, chat: queryChat, trace: queryTrace });
      setQueryThread(next.thread);
      setQueryChat(next.chat);
      setQueryTrace(next.trace);

      if (user && next.thread && next.chat.length) {
        const now = new Date().toISOString();
        setSessions((prev) => {
          const copy = prev.map((s) => ({ ...s }));
          let rec = copy.find((s) => s.thread === next.thread);
          if (!rec) {
            const firstHuman = next.chat.find((m) => m.type === 'human');
            rec = {
              thread: next.thread!,
              title: (firstHuman?.content || '未命名会话').slice(0, 24),
              updatedAt: now,
              chat: [],
              trace: [],
            };
            copy.push(rec);
          }
          rec.chat = next.chat.map((m) => ({ ...m }));
          rec.trace = next.trace.slice(0, 64);
          rec.updatedAt = now;
          writeStoredSessions(user.username, copy);
          return copy;
        });
      }
    },
    [queryThread, queryChat, queryTrace, user],
  );

  if (booting) {
    return (
      <div className="boot">
        <img src="/workbench/assets/mark.svg" alt="" width="34" height="34" />
        <p>正在连接动态档案工作台…</p>
      </div>
    );
  }

  if (!user) {
    return (
      <>
        <LoginView onSuccess={handleLoginSuccess} />
        <div id="notice" role="status" aria-live="polite">
          {notice}
        </div>
        <DialogModal
          open={!!dialogCfg}
          title={dialogCfg?.title || ''}
          variant={dialogCfg?.variant}
          onClose={closeDialog}
        >
          {dialogCfg?.render()}
        </DialogModal>
      </>
    );
  }

  const navItems = getNavItems(user.role);
  const currentNavLabel = navItems.find((x) => x[0] === view)?.[1] || '';

  return (
    <>
      <aside
        id="workbench-nav"
        className={`sidebar${navOpen ? ' open' : ''}`}
        aria-label="工作台导航"
      >
        <Brand subtitle="ARCHIVEMIND · 卷宗台" />
        <div className="nav-label">
          <span>业务工作区</span>
          <span className="nav-code">FOLIO I</span>
        </div>
        <nav className="nav">
          {navItems
            .filter((x) => !['audit', 'accounts'].includes(x[0]))
            .map(([key, label, iconName], idx) => (
              <button
                key={key}
                type="button"
                data-view={key}
                className={view === key ? 'active' : undefined}
                aria-current={view === key ? 'page' : undefined}
                onClick={() => void loadViewData(key, user)}
              >
                <span className="nav-idx" aria-hidden="true">
                  {String(idx + 1).padStart(2, '0')}
                </span>
                <Icon name={iconName} />
                <span>{label}</span>
              </button>
            ))}
        </nav>

        {user.role === 'ADMIN' ? (
          <>
            <div className="nav-label">
              <span>管理与追溯</span>
              <span className="nav-code">FOLIO II</span>
            </div>
            <nav className="nav">
              {navItems
                .filter((x) => ['audit', 'accounts'].includes(x[0]))
                .map(([key, label, iconName], idx) => (
                  <button
                    key={key}
                    type="button"
                    data-view={key}
                    className={view === key ? 'active' : undefined}
                    aria-current={view === key ? 'page' : undefined}
                    onClick={() => void loadViewData(key, user)}
                  >
                    <span className="nav-idx" aria-hidden="true">
                      {String(idx + 8).padStart(2, '0')}
                    </span>
                    <Icon name={iconName} />
                    <span>{label}</span>
                  </button>
                ))}
            </nav>
          </>
        ) : null}

        <div className="sidebar-bottom">
          <div className="account">
            <span className="avatar" aria-hidden="true">
              {user.username.slice(0, 1).toUpperCase()}
            </span>
            <div>
              <strong>{user.username}</strong>
              <small>{roles[user.role]}</small>
            </div>
          </div>
          <div className="session-state">
            {user.role === 'REVIEWER' ? '范围由服务端限制' : '会话有效'}
          </div>
          <button
            type="button"
            className="text"
            data-action="logout"
            onClick={() => void handleLogout()}
          >
            <Icon name="logout" />
            退出登录
          </button>
          <p className="environment">本机演示环境 · 虚构档案数据</p>
        </div>
      </aside>

      {navOpen ? (
        <div
          className="nav-overlay"
          onClick={() => {
            setNavOpen(false);
            menuBtnRef.current?.focus();
          }}
        />
      ) : null}

      <header className="topbar">
        <div className="context">
          <button
            ref={menuBtnRef}
            type="button"
            className="icon-button mobile-menu"
            data-action="menu"
            aria-label="打开导航"
            aria-expanded={navOpen}
            aria-controls="workbench-nav"
            onClick={() => setNavOpen((v) => !v)}
          >
            <Icon name="menu" />
          </button>
          <span className="ctx">
            <span className="ctx-label">身份</span>
            <b>
              {roles[user.role]} · {user.username}
            </b>
          </span>
          <span className="ctx ctx-metric">
            <span className="ctx-label">时间口径</span>
            <code>[valid_from, valid_to)</code>
          </span>
        </div>
        <div className="actions">
          <span className="guard-pill">虚构数据 · 非生产</span>
          <button
            type="button"
            className="text"
            data-action="refresh"
            onClick={() => void handleRefresh()}
          >
            <Icon name="refresh" />
            刷新
          </button>
        </div>
      </header>

      <main
        className={`sheet${view === 'query' && !loading && !loadError ? ' query-mode' : ''}`}
        id="content"
        tabIndex={-1}
      >
        {loading ? (
          <>
            <PageHead title={currentNavLabel} subtitle="正在加载当前账户可见的记录…" />
            <div className="skeleton" />
            <div className="skeleton" />
            <div className="skeleton" />
          </>
        ) : loadError ? (
          activeTask || activeTransfer || activeOpsTask ? (
            <>
              <PageHead
                title={view === 'operations' ? '任务不可用' : '记录不可用'}
                subtitle="请核对记录编号与当前账户权限。"
              />
              <ErrorNotice error={loadError} />
              <button
                type="button"
                data-action="back"
                onClick={() => void loadViewData(view, user)}
              >
                返回列表
              </button>
            </>
          ) : (
            <>
              <PageHead title={currentNavLabel} subtitle="当前数据未能加载。" />
              <SetupRecovery
                error={loadError}
                role={user.role}
                onSchemaCheck={() => void handleSchemaCheck()}
                onGoQuery={() => void loadViewData('query', user)}
                onReload={() => void handleRefresh()}
              />
            </>
          )
        ) : view === 'operations' ? (
          activeOpsTask ? (
            <OperationDetailView
              task={activeOpsTask}
              onBack={() => void loadViewData('operations', user)}
              onRefreshTask={openOperationDetail}
              onUpdateTask={setActiveOpsTask}
              openDialog={openDialog}
              closeDialog={closeDialog}
              notify={notify}
            />
          ) : (
            <OperationsListView
              rows={opsTasks}
              user={user}
              onOpenTask={(id) => void openOperationDetail(id)}
              openDialog={openDialog}
              closeDialog={closeDialog}
            />
          )
        ) : view === 'prompts' && opsCatalog ? (
          <PromptsView catalog={opsCatalog} openDialog={openDialog} notify={notify} />
        ) : view === 'materials' ? (
          activeTask ? (
            <MaterialDetailView
              task={activeTask}
              onBack={() => void loadViewData('materials', user)}
              onRefreshTask={openMaterialTask}
              onOpenTransfer={(id) => void openTransferDetail(id)}
              onReviewMaterialOp={(id) => handleCreateOpsFromLink('material_review', id)}
              openDialog={openDialog}
              notify={notify}
            />
          ) : (
            <MaterialsListView
              rows={materials}
              filter={filter}
              search={search}
              user={user}
              onFilterChange={setFilter}
              onSearchChange={setSearch}
              onOpenTask={(id) => void openMaterialTask(id)}
              onReload={() => loadViewData('materials', user, { preserve: true })}
              openDialog={openDialog}
              closeDialog={closeDialog}
              notify={notify}
            />
          )
        ) : view === 'transfers' ? (
          activeTransfer ? (
            <TransferDetailView
              transfer={activeTransfer.transfer}
              materials={activeTransfer.materials}
              employee={activeTransfer.employee}
              summaryRow={transfers.find((r) => r.id === activeTransfer.transfer.id)}
              user={user}
              onBack={() => void loadViewData('transfers', user)}
              onReload={openTransferDetail}
              onOpenEmployee={(id) => void openPersonDetail(id)}
              onHandoverTransfer={(id) => handleCreateOpsFromLink('access_handover', id)}
              openDialog={openDialog}
              closeDialog={closeDialog}
              notify={notify}
            />
          ) : (
            <TransfersListView
              rows={transfers}
              filter={filter}
              search={search}
              user={user}
              departments={departments}
              onFilterChange={setFilter}
              onSearchChange={setSearch}
              onOpenTransfer={(id) => void openTransferDetail(id)}
              onAppendRows={(older) => setTransfers((prev) => [...prev, ...older])}
              openDialog={openDialog}
              closeDialog={closeDialog}
              notify={notify}
            />
          )
        ) : view === 'query' ? (
          <QueryView
            user={user}
            sessions={sessions}
            thread={queryThread}
            chat={queryChat}
            trace={queryTrace}
            onUpdateQueryState={updateQueryState}
            onNavigate={(v) => void loadViewData(v, user)}
          />
        ) : view === 'people' ? (
          activePerson ? (
            <PersonDetailView
              bundle={activePerson}
              user={user}
              onBack={() => void loadViewData('people', user)}
              onReloadEmployee={(id) => openPersonDetail(id)}
              openDialog={openDialog}
              closeDialog={closeDialog}
              notify={notify}
            />
          ) : (
            <PeopleListView
              rows={employees}
              departments={departments}
              search={search}
              onSearchChange={setSearch}
              onOpenEmployee={(id) => void openPersonDetail(id)}
              onReloadPeople={() => loadViewData('people', user, { preserve: true })}
              openDialog={openDialog}
              closeDialog={closeDialog}
              notify={notify}
            />
          )
        ) : view === 'evidence' ? (
          <EvidenceView
            user={user}
            openDialog={openDialog}
            closeDialog={closeDialog}
            notify={notify}
          />
        ) : view === 'audit' ? (
          <AuditView
            auditType={auditType}
            rows={auditRows}
            filter={filter}
            search={search}
            onSwitchType={(kind) => {
              setAuditType(kind);
              setFilter('ALL');
              setSearch('');
              void loadViewData('audit', user, { auditKind: kind });
            }}
            onFilterChange={setFilter}
            onSearchChange={setSearch}
            onAppendRows={(older) => setAuditRows((prev) => [...prev, ...older])}
            openDialog={openDialog}
            notify={notify}
          />
        ) : view === 'accounts' ? (
          <AccountsView
            rows={accounts}
            search={search}
            onSearchChange={setSearch}
            onReload={() => loadViewData('accounts', user, { preserve: true })}
            openDialog={openDialog}
            closeDialog={closeDialog}
            notify={notify}
          />
        ) : null}
      </main>

      <div id="notice" role="status" aria-live="polite">
        {notice}
      </div>
      <DialogModal
        open={!!dialogCfg}
        title={dialogCfg?.title || ''}
        variant={dialogCfg?.variant}
        onClose={closeDialog}
      >
        {dialogCfg?.render()}
      </DialogModal>
    </>
  );
}
