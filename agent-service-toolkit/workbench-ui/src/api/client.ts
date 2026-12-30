import type { CsrfToken, TraceEvent } from '../types';

export class ApiError extends Error {
  status?: number;
  code?: string;
  stale?: boolean;

  constructor(message: string, status?: number, code?: string, stale?: boolean) {
    super(message);
    this.status = status;
    this.code = code;
    this.stale = stale;
  }
}

export interface ApiOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'DELETE';
  body?: unknown;
  agent?: boolean;
  form?: boolean;
  operations?: boolean;
  raw?: boolean;
}

export interface StreamHandlers {
  onStatus?: (payload: { thread_id?: string }) => void;
  onTrace?: (item: TraceEvent) => void;
  onToken?: (chunk: string) => void;
}

export interface StreamDoneResult {
  thread_id: string;
  answer: { content: string };
  trace?: TraceEvent[];
  clarification_pending?: boolean;
}

const STATUS_MESSAGES: Record<number, string> = {
  401: '登录会话已失效，请重新登录。',
  403: '当前账户无权执行此操作。',
  404: '记录不存在或不属于当前账户。',
  409: '记录已变化，请刷新后重新核对。',
  503: '业务服务暂不可用，请稍后重试。',
  502: '提取未通过校验，请重试或人工填写草案。',
  422: '请求字段不正确，请核对输入。',
};

let authEpoch = 0;
let csrfToken: CsrfToken | null = null;
let unauthorizedHandler: (() => void) | null = null;

export function getAuthEpoch(): number {
  return authEpoch;
}

export function bumpAuthEpoch(): number {
  authEpoch += 1;
  return authEpoch;
}

export function setUnauthorizedHandler(fn: () => void): void {
  unauthorizedHandler = fn;
}

export function getCsrfToken(): CsrfToken | null {
  return csrfToken;
}

export async function refreshCSRF(): Promise<CsrfToken> {
  csrfToken = await api<CsrfToken>('auth/csrf');
  return csrfToken;
}

export async function api<T = unknown>(path: string, options: ApiOptions = {}): Promise<T> {
  const {
    method = 'GET',
    body,
    agent = false,
    form = false,
    operations = false,
    raw = false,
  } = options;
  const epoch = authEpoch;
  const headers: Record<string, string> = {};
  if ((method !== 'GET' || operations) && csrfToken) {
    headers[csrfToken.headerName] = csrfToken.token;
  }
  if (body !== undefined) {
    headers['Content-Type'] = raw
      ? 'application/octet-stream'
      : form
        ? 'application/x-www-form-urlencoded'
        : 'application/json';
  }

  let response: Response;
  const prefix = operations ? 'operations' : agent ? 'agent' : 'business';
  try {
    response = await fetch(`/workbench/${prefix}/${path}`, {
      method,
      credentials: 'same-origin',
      headers,
      body:
        body === undefined
          ? undefined
          : raw
            ? (body as BodyInit)
            : form
              ? new URLSearchParams(body as Record<string, string>)
              : JSON.stringify(body),
      cache: 'no-store',
    });
  } catch {
    throw new ApiError('无法连接工作台。请检查服务状态后重试。');
  }

  const text = await response.text();
  let data: Record<string, unknown> | null = null;
  try {
    data = text ? (JSON.parse(text) as Record<string, unknown>) : null;
  } catch {
    data = null;
  }

  if (epoch !== authEpoch) {
    throw new ApiError('登录身份已变化，请重试。', undefined, undefined, true);
  }

  if (operations && response.status === 404 && data?.detail === 'Not Found') {
    throw new ApiError(
      '当前 Python Agent 仍在运行旧版接口，请重启 Agent 服务，再刷新页面。Java 和 MySQL 无需重启。',
      404,
      'AGENT_RESTART_REQUIRED',
    );
  }

  if (!response.ok) {
    const detailStr = typeof data?.detail === 'string' ? data.detail : null;
    const msgStr = typeof data?.message === 'string' ? data.message : null;
    const message =
      msgStr ||
      (path === 'auth/login' && response.status === 401
        ? '用户名或密码不正确，或账户已停用。'
        : null) ||
      (detailStr && /[\u3400-\u9fff]/.test(detailStr) ? detailStr : null) ||
      STATUS_MESSAGES[response.status] ||
      `操作未完成（HTTP ${response.status}）。`;

    if (response.status === 401) {
      unauthorizedHandler?.();
    }
    throw new ApiError(
      message,
      response.status,
      typeof data?.code === 'string' ? data.code : undefined,
    );
  }

  return data as T;
}

export async function parsePdfSandboxed(bytes: Uint8Array): Promise<string> {
  const headers: Record<string, string> = { 'Content-Type': 'application/pdf' };
  if (csrfToken) headers[csrfToken.headerName] = csrfToken.token;
  const res = await fetch('/workbench/agent/parse-pdf', {
    method: 'POST',
    credentials: 'same-origin',
    headers,
    body: bytes as unknown as BodyInit,
    cache: 'no-store',
  });
  const parsed = (await res.json().catch(() => ({}))) as { text?: string; detail?: string };
  if (!res.ok) throw new ApiError(parsed?.detail || 'PDF 解析失败。', res.status);
  return parsed.text || '';
}

export async function streamConversation(
  body: {
    message: string;
    thread_id?: string;
    include_trace: boolean;
    answering_clarification: boolean;
  },
  handlers: StreamHandlers = {},
): Promise<StreamDoneResult> {
  const epoch = authEpoch;
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (csrfToken) headers[csrfToken.headerName] = csrfToken.token;

  let response: Response;
  try {
    response = await fetch('/workbench/agent/conversation-stream', {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: JSON.stringify(body),
      cache: 'no-store',
    });
  } catch {
    throw new ApiError('无法连接工作台。请检查服务状态后重试。');
  }

  if (epoch !== authEpoch) {
    throw new ApiError('登录身份已变化，请重试。', undefined, undefined, true);
  }

  if (response.status === 404) {
    return await api<StreamDoneResult>('conversation', {
      agent: true,
      method: 'POST',
      body,
    });
  }

  if (!response.ok) {
    let data: { detail?: string; message?: string } | null = null;
    try {
      data = (await response.json()) as { detail?: string; message?: string };
    } catch {
      data = null;
    }
    const streamMessages: Record<number, string> = {
      401: '登录会话已失效，请重新登录。',
      403: '当前账户无权执行此操作。',
      404: '对话已失效，请新建对话后重新输入完整问题。',
      409: '上一轮查询仍在进行，请稍候。',
      503: '业务服务暂不可用，请稍后重试。',
    };
    const msg =
      data?.detail ||
      data?.message ||
      streamMessages[response.status] ||
      `操作未完成（HTTP ${response.status}）。`;
    if (response.status === 401) {
      unauthorizedHandler?.();
    }
    throw new ApiError(msg, response.status);
  }

  const reader = response.body!.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let doneResult: StreamDoneResult | null = null;

  const dispatch = (evt: string, raw: string) => {
    if (!raw) return;
    let payload: unknown;
    try {
      payload = JSON.parse(raw);
    } catch {
      return;
    }
    if (evt === 'status') handlers.onStatus?.(payload as { thread_id?: string });
    else if (evt === 'trace') handlers.onTrace?.(payload as TraceEvent);
    else if (evt === 'token') handlers.onToken?.((payload as { content?: string }).content || '');
    else if (evt === 'done') doneResult = payload as StreamDoneResult;
    else if (evt === 'error') {
      const errPayload = payload as { detail?: string; status?: number };
      throw new ApiError(
        errPayload.detail || '查询执行失败，请稍后重试。',
        errPayload.status || 500,
      );
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buffer.indexOf('\n\n')) !== -1) {
      const block = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      let eventName = 'message';
      const dataLines: string[] = [];
      for (const line of block.split(/\r?\n/)) {
        if (line.startsWith('event:')) eventName = line.slice(6).trim();
        else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
      }
      dispatch(eventName, dataLines.join('\n'));
    }
  }

  if (!doneResult) throw new ApiError('流式响应提前结束，请重试。');
  return doneResult;
}
