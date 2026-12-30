import React, { useEffect, useRef, useState } from 'react';
import { ApiError, getAuthEpoch, streamConversation } from '../api/client';
import { Icon } from '../components/Icons';
import { GuardStrip, MetricPill } from '../components/UiPrimitives';
import type { ChatMessage, QuerySession, TraceEvent, UserInfo, ViewKey } from '../types';
import { fmt, traceArgNames, traceStatusNames, traceToolNames } from '../utils/format';
import { MarkdownContent } from '../utils/markdown';

const NEAR_BOTTOM = 80;

const SUGGESTIONS = [
  '员工编号 1001 在 2024 年 3 月 1 日属于哪个部门？请说明任职记录依据。',
  '林舟在 2024 年 3 月 1 日属于哪个部门？',
  '查询员工编号 1030 的任职历史和调岗修订依据。',
];

function traceTone(status?: string): 'ok' | 'deny' | 'pending' {
  if (status === 'ok') return 'ok';
  if (
    status &&
    ['forbidden', 'unauthenticated', 'identity_unverified', 'invalid_argument'].includes(status)
  ) {
    return 'deny';
  }
  return 'pending';
}

function traceBadge(tone: 'ok' | 'deny' | 'pending'): string {
  return tone === 'ok' ? 'ready' : tone === 'deny' ? 'blocked' : 'pending';
}

function TracePanel({ trace, busy }: { trace: TraceEvent[]; busy: boolean }) {
  const calls = trace.filter((t) => t.type === 'tool_call');
  const results = trace.filter((t) => t.type === 'tool_result');

  if (!calls.length && !results.length) {
    return busy ? (
      <div className="trace-pending" aria-live="polite">
        <span className="trace-wait" />
        <span className="trace-wait" />
        <span className="trace-wait" />
        <p className="small">正在等待工具返回…</p>
      </div>
    ) : (
      <p className="small">完成查询后展示工具、参数与状态；不展示凭据或原始结果。</p>
    );
  }

  const queues = new Map<string, Record<string, unknown>[]>();
  for (const call of calls) {
    const list = queues.get(call.tool) || [];
    list.push(call.arguments || {});
    queues.set(call.tool, list);
  }

  const completedItems = results.map((item, idx) => {
    const args = (queues.get(item.tool) || []).shift() || {};
    const tone = traceTone(item.status);
    const pairs = Object.entries(args);
    const argText = pairs
      .map(([k, v]) => `${traceArgNames[k] || k} ${String(v)}`)
      .join(' · ');
    const brief = pairs
      .slice(0, 2)
      .map(([k, v]) => `${traceArgNames[k] || k} ${String(v)}`)
      .join(' · ');
    return (
      <li key={`res-${idx}`} className={`trace-step ${tone}`}>
        <details>
          <summary>
            <span className="trace-dot" />
            <strong>{traceToolNames[item.tool] || '未登记工具'}</strong>
            {brief ? <span className="trace-brief">{brief}</span> : null}
            <span className={`status ${traceBadge(tone)}`}>
              {(item.status && traceStatusNames[item.status]) || item.status || '—'}
            </span>
          </summary>
          <div className="trace-detail">
            {argText ? <p className="trace-args">{argText}</p> : null}
            <p className="small">只含工具名、参数与状态，不含凭据或原始结果。</p>
          </div>
        </details>
      </li>
    );
  });

  const pendingItems: React.ReactNode[] = [];
  if (busy) {
    let pIdx = 0;
    for (const [tool, pendingList] of queues.entries()) {
      for (const args of pendingList) {
        const brief = Object.entries(args)
          .slice(0, 2)
          .map(([k, v]) => `${traceArgNames[k] || k} ${String(v)}`)
          .join(' · ');
        pendingItems.push(
          <li key={`pend-${pIdx++}`} className="trace-step pending">
            <details open>
              <summary>
                <span className="trace-dot" />
                <strong>{traceToolNames[tool] || '未登记工具'}</strong>
                {brief ? <span className="trace-brief">{brief}</span> : null}
                <span className="status pending">调用中</span>
              </summary>
            </details>
          </li>,
        );
      }
    }
  }

  return (
    <>
      <ol className="trace-steps trace-list">
        {completedItems}
        {pendingItems}
      </ol>
      {busy ? <p className="small">正在实时执行…</p> : null}
    </>
  );
}

export function QueryView({
  user,
  sessions,
  thread,
  chat,
  trace,
  onUpdateQueryState,
  onNavigate,
}: {
  user: UserInfo;
  sessions: QuerySession[];
  thread: string | null;
  chat: ChatMessage[];
  trace: TraceEvent[];
  onUpdateQueryState: (updater: (prev: {
    thread: string | null;
    chat: ChatMessage[];
    trace: TraceEvent[];
  }) => {
    thread: string | null;
    chat: ChatMessage[];
    trace: TraceEvent[];
  }) => void;
  onNavigate: (view: ViewKey) => void;
}) {
  const [draft, setDraft] = useState('');
  const [newTopic, setNewTopic] = useState(false);
  const [queryBusy, setQueryBusy] = useState(false);
  const [streamContent, setStreamContent] = useState('');
  const [showJump, setShowJump] = useState(false);

  const followRef = useRef(true);
  const queryTokenRef = useRef(0);
  const scrollRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const formRef = useRef<HTMLFormElement>(null);

  function chatAtBottom(el = scrollRef.current): boolean {
    return !el || el.scrollHeight - el.scrollTop - el.clientHeight <= NEAR_BOTTOM;
  }

  function syncJump() {
    const el = scrollRef.current;
    const away = !!el && el.scrollHeight - el.clientHeight > NEAR_BOTTOM && !chatAtBottom(el);
    setShowJump(away);
  }

  function scrollToBottom(smooth = false) {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
    followRef.current = true;
    setTimeout(syncJump, smooth ? 320 : 60);
  }

  useEffect(() => {
    if (followRef.current) {
      requestAnimationFrame(() => scrollToBottom(false));
    } else {
      syncJump();
    }
  }, [chat, streamContent, queryBusy]);

  useEffect(() => {
    const ta = textareaRef.current;
    if (!ta) return;
    ta.style.height = 'auto';
    ta.style.height = `${Math.min(ta.scrollHeight, 168)}px`;
  }, [draft]);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    const question = draft.trim();
    if (queryBusy || !question) return;

    const queryEpoch = getAuthEpoch();
    const token = ++queryTokenRef.current;
    const answering = !newTopic;

    setQueryBusy(true);
    setStreamContent('');
    setDraft('');
    followRef.current = true;

    const userMsg: ChatMessage = {
      type: 'human',
      content: question,
      ts: new Date().toISOString(),
    };
    onUpdateQueryState((prev) => ({
      thread: prev.thread,
      chat: [...prev.chat, userMsg],
      trace: [],
    }));

    try {
      const result = await streamConversation(
        {
          message: question,
          thread_id: thread || undefined,
          include_trace: true,
          answering_clarification: answering,
        },
        {
          onStatus: (st) => {
            if (getAuthEpoch() !== queryEpoch || queryTokenRef.current !== token) return;
            if (st.thread_id) {
              onUpdateQueryState((prev) => ({ ...prev, thread: st.thread_id || prev.thread }));
            }
          },
          onTrace: (item) => {
            if (getAuthEpoch() !== queryEpoch || queryTokenRef.current !== token) return;
            onUpdateQueryState((prev) => ({ ...prev, trace: [...prev.trace, item] }));
          },
          onToken: (chunk) => {
            if (getAuthEpoch() !== queryEpoch || queryTokenRef.current !== token) return;
            setStreamContent((prev) => prev + chunk);
          },
        },
      );
      if (getAuthEpoch() !== queryEpoch || queryTokenRef.current !== token) return;
      const aiMsg: ChatMessage = {
        type: 'ai',
        content: result.answer.content,
        pending: result.clarification_pending,
        ts: new Date().toISOString(),
      };
      onUpdateQueryState((prev) => ({
        thread: result.thread_id,
        chat: [...prev.chat, aiMsg],
        trace: result.trace || prev.trace,
      }));
      setNewTopic(false);
    } catch (err) {
      if (getAuthEpoch() !== queryEpoch || queryTokenRef.current !== token) return;
      const apiErr = err instanceof ApiError ? err : null;
      setDraft(question);
      onUpdateQueryState((prev) => ({
        thread: apiErr?.status === 404 ? null : prev.thread,
        chat: [
          ...prev.chat,
          {
            type: 'ai',
            content:
              apiErr?.status === 404
                ? '对话已失效，请新建对话后重新输入完整问题。'
                : err instanceof Error
                  ? err.message
                  : String(err),
            ts: new Date().toISOString(),
          },
        ],
        trace: prev.trace,
      }));
    } finally {
      if (getAuthEpoch() === queryEpoch) {
        setQueryBusy(false);
        setStreamContent('');
      }
    }
  }

  function handleNewQuery() {
    queryTokenRef.current += 1;
    setQueryBusy(false);
    setStreamContent('');
    setNewTopic(false);
    setDraft('');
    followRef.current = true;
    onUpdateQueryState(() => ({ thread: null, chat: [], trace: [] }));
  }

  function handleSwitchSession(record: QuerySession) {
    queryTokenRef.current += 1;
    setQueryBusy(false);
    setStreamContent('');
    setNewTopic(false);
    setDraft('');
    followRef.current = true;
    onUpdateQueryState(() => ({
      thread: record.thread,
      chat: record.chat.map((m) => ({ ...m })),
      trace: record.trace || [],
    }));
  }

  const sortedSessions = [...sessions].sort((a, b) =>
    String(b.updatedAt).localeCompare(String(a.updatedAt)),
  );

  return (
    <>
      <div className="chat-head">
        <div className="chat-head-main">
          <div className="page-kicker">FOLIO 04 · 档案检索台</div>
          <h1>档案查询</h1>
          <p>按当前权限查阅人员与任职记录，每次提问重新校验授权。</p>
        </div>
        <div className="actions">
          <button
            type="button"
            className="text"
            data-action="new-query"
            onClick={handleNewQuery}
          >
            <Icon name="plus" />
            新建对话
          </button>
        </div>
      </div>

      <GuardStrip
        items={['权限逐次校验', '材料仅关联，不证明事实', { text: '请写明目标日期', tone: 'warn' }]}
      />

      <div className="query-layout">
        <section className="chat-panel" aria-label="档案查询对话">
          <div className="chat-scroll-wrap">
            <div
              className="chat-scroll"
              id="chat-scroll"
              ref={scrollRef}
              role="log"
              aria-live="polite"
              aria-label="对话记录"
              onScroll={() => {
                followRef.current = chatAtBottom();
                syncJump();
              }}
            >
              {chat.map((m, idx) => {
                const time = m.ts ? fmt(m.ts).slice(11, 16) : '';
                if (m.type === 'human') {
                  return (
                    <article className="msg human" key={idx}>
                      <div className="msg-bubble">{m.content}</div>
                      {time ? (
                        <div className="msg-foot">
                          <span className="msg-time">{time}</span>
                        </div>
                      ) : null}
                    </article>
                  );
                }
                return (
                  <article className="msg agent" key={idx}>
                    <div className="msg-avatar" aria-hidden="true">
                      AM
                    </div>
                    <div className="msg-body">
                      <div className="msg-head">
                        <b>档案助手</b>
                        <span className={`status ${m.pending ? 'pending' : 'ready'}`}>
                          {m.pending ? '待澄清' : '已回答'}
                        </span>
                        {time ? <span className="msg-time">{time}</span> : null}
                      </div>
                      <div className="msg-bubble answer">
                        <MarkdownContent raw={m.content} />
                      </div>
                      {m.pending ? (
                        <div className="notice warning" id="clarify-note">
                          {newTopic
                            ? '已选择「作为新问题」：下一次提问不再带上原问题。'
                            : '请补充出生日期或员工编号；系统会带上原问题重新查询。'}
                          <button
                            type="button"
                            className="text"
                            data-action="new-topic"
                            onClick={() => {
                              setNewTopic((v) => !v);
                              textareaRef.current?.focus();
                            }}
                          >
                            {newTopic ? '改回补充身份' : '作为新问题提交'}
                          </button>
                        </div>
                      ) : null}
                    </div>
                  </article>
                );
              })}

              {queryBusy ? (
                <article className="msg agent msg-thinking">
                  <div className="msg-avatar" aria-hidden="true">
                    AM
                  </div>
                  <div className="msg-body">
                    <div className="msg-head">
                      <b>档案助手</b>
                      <span className="status pending">
                        {streamContent ? '生成中' : '执行中'}
                      </span>
                    </div>
                    <div id="streaming-msg" className="msg-bubble">
                      {streamContent ? (
                        <MarkdownContent raw={streamContent} />
                      ) : (
                        <div className="thinking">
                          <span className="thinking-dots">
                            <i />
                            <i />
                            <i />
                          </span>
                          <em>正在核对授权范围并读取业务记录…</em>
                        </div>
                      )}
                    </div>
                  </div>
                </article>
              ) : null}

              {!chat.length && !queryBusy ? (
                <div className="chat-empty">
                  <h3>从一个可核对的问题开始</h3>
                  <p>回答会附上本次读取的工具与状态；同名员工会先请你确认身份。</p>
                  <div className="suggestions">
                    {SUGGESTIONS.map((q) => (
                      <button
                        key={q}
                        type="button"
                        data-action="suggest"
                        data-question={q}
                        onClick={() => {
                          setDraft(q);
                          textareaRef.current?.focus();
                        }}
                      >
                        {q}
                      </button>
                    ))}
                  </div>
                </div>
              ) : null}
            </div>

            <button
              type="button"
              className={`jump-latest${showJump ? ' show' : ''}`}
              id="jump-latest"
              data-action="jump-latest"
              aria-label="跳到最新消息"
              onClick={() => scrollToBottom(true)}
            >
              最新消息 ↓
            </button>
          </div>

          <form className="chat-composer" data-form="query" ref={formRef} onSubmit={handleSubmit}>
            <div className="composer">
              <label className="hidden" htmlFor="question">
                档案问题
              </label>
              <textarea
                id="question"
                name="question"
                ref={textareaRef}
                rows={1}
                maxLength={3000}
                required
                placeholder="输入问题，Enter 发送，Shift + Enter 换行"
                disabled={queryBusy}
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                onKeyDown={(e) => {
                  if (
                    e.key !== 'Enter' ||
                    e.shiftKey ||
                    e.nativeEvent.isComposing ||
                    e.keyCode === 229
                  ) {
                    return;
                  }
                  e.preventDefault();
                  if (queryBusy || !draft.trim()) return;
                  formRef.current?.requestSubmit();
                }}
              />
              <div className="composer-bar">
                <span className="composer-hint">
                  {newTopic
                    ? '已选择「作为新问题」提交'
                    : '同名请补充出生日期；请写明目标日期'}
                </span>
                <button type="submit" className="send" disabled={queryBusy}>
                  {queryBusy ? '正在检索' : '发送'}
                  <span className="send-icon">
                    {queryBusy ? <span className="send-spin" /> : <Icon name="search" />}
                  </span>
                </button>
              </div>
            </div>
            <div className="form-error" />
          </form>
        </section>

        <aside className="query-aside stack">
          <div className="panel">
            <div className="section-head">
              <h2>本次会话</h2>
            </div>
            <dl className="meta small">
              <dt>数据源</dt>
              <dd>业务后端</dd>
              <dt>会话</dt>
              <dd>{thread ? '已建立' : '尚未建立'}</dd>
              <dt>消息</dt>
              <dd>{chat.length} 条</dd>
              <dt>同名规则</dt>
              <dd>补充出生日期，以编号为准</dd>
            </dl>
          </div>

          <div className="panel">
            <div className="section-head">
              <h2>历史会话</h2>
              <span className="small">最近更新在前</span>
            </div>
            <div className="session-scroll">
              {sortedSessions.length ? (
                <ul className="session-list">
                  {sortedSessions.map((s) => {
                    const active = !!s.thread && s.thread === thread;
                    const count = s.chat.filter((m) => m.type === 'human').length;
                    return (
                      <li key={s.thread}>
                        <button
                          type="button"
                          className={`session-item${active ? ' active' : ''}`}
                          data-action="switch-query"
                          data-thread={s.thread}
                          aria-current={active ? 'true' : undefined}
                          onClick={() => handleSwitchSession(s)}
                        >
                          <span className="session-title">{s.title || '未命名会话'}</span>
                          <span className="session-meta">
                            {fmt(s.updatedAt)} · {count} 问
                          </span>
                        </button>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <p className="small">
                  还没有历史会话。提问后自动记录，仅限当前浏览器标签页。
                </p>
              )}
            </div>
          </div>

          <div className="panel">
            <div className="section-head">
              <h2>本轮工具轨迹</h2>
              <MetricPill
                label="说明"
                detail="只含工具名、参数与状态，不含凭据或原始结果。"
              />
            </div>
            <div id="trace">
              <TracePanel trace={trace} busy={queryBusy} />
            </div>
          </div>

          <div className="panel">
            <div className="section-head">
              <h2>证据与边界</h2>
            </div>
            <ul className="help-list">
              <li>
                <strong>核对路径</strong>
                结论可回到员工档案、调岗申请或关联材料核对。
              </li>
              <li>
                <strong>区间口径</strong>
                任职区间含开始日、不含结束日。
              </li>
              <li>
                <strong>材料不是事实</strong>
                关联材料不自动证明内容真实。
              </li>
            </ul>
            <div className="actions">
              {['ADMIN', 'HR', 'REVIEWER'].includes(user.role) ? (
                <button
                  type="button"
                  data-view="evidence"
                  className="text"
                  onClick={() => onNavigate('evidence')}
                >
                  查阅关联材料
                </button>
              ) : null}
              {user.role === 'ADMIN' ? (
                <button
                  type="button"
                  data-view="audit"
                  className="text"
                  onClick={() => onNavigate('audit')}
                >
                  审计记录
                </button>
              ) : null}
            </div>
          </div>
        </aside>
      </div>
    </>
  );
}
