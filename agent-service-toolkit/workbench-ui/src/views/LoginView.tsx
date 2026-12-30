import React, { useState } from 'react';
import { api, bumpAuthEpoch, refreshCSRF } from '../api/client';
import { Icon } from '../components/Icons';
import { Brand, ErrorNotice } from '../components/UiPrimitives';
import type { UserInfo } from '../types';

export function LoginView({
  initialError = '',
  onSuccess,
}: {
  initialError?: string;
  onSuccess: (user: UserInfo) => Promise<void>;
}) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>(initialError);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await refreshCSRF();
      await api('auth/login', {
        method: 'POST',
        body: { username: username.trim(), password },
        form: true,
      });
      await refreshCSRF();
      const me = await api<UserInfo>('me');
      bumpAuthEpoch();
      await onSuccess(me);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login-layout" id="content">
      <section className="login-story">
        <div className="dossier-cover">
          <div className="dossier-top-rule">
            <span>ARCHIVEMIND · REGISTRY FOLIO</span>
            <span>BITEMPORAL PERSONNEL LEDGER</span>
          </div>
          <Brand subtitle="动态人事档案工作台" />
          <p className="login-eyebrow">卷宗准入与核验准则</p>
          <h1>
            每一次人员异动，
            <br />
            都有据可循。
          </h1>
          <p className="dossier-lead">
            以双时态版本事实、逐次实时鉴权与逐字原文引用为边界，确保每次查询、核验与审批都可回溯。
          </p>
          <div className="archive-graphic">
            <p>
              <span>
                <em className="clause">§ 01</em> 材料原文
              </span>
              <span>SHA-256 不可覆盖留档</span>
            </p>
            <p>
              <span>
                <em className="clause">§ 02</em> 时态口径
              </span>
              <span>[valid_from, valid_to)</span>
            </p>
            <p>
              <span>
                <em className="clause">§ 03</em> 权限边界
              </span>
              <span>逐次实时重授权</span>
            </p>
            <p>
              <span>
                <em className="clause">§ 04</em> 高敏落库
              </span>
              <span>人工二次确认生效</span>
            </p>
          </div>
          <div className="dossier-stamp-row" aria-hidden="true">
            <span className="archival-seal">档案只读核验 · READ-ONLY AUDIT</span>
            <span className="dossier-colophon">LOCAL PROTOTYPE</span>
          </div>
        </div>
      </section>

      <section className="login-box">
        <div className="login-box-band">
          <span>ACCESS CREDENTIALS</span>
          <span>同源会话鉴权</span>
        </div>
        <h2>登录工作台</h2>
        <p>使用管理员分配的业务账户进入对应权限卷宗</p>
        <form data-form="login" onSubmit={handleSubmit}>
          <div className="field">
            <label htmlFor="username">用户名</label>
            <input
              id="username"
              name="username"
              type="text"
              required
              autoComplete="username"
              maxLength={64}
              placeholder="请输入用户名"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
            />
          </div>
          <div className="field">
            <label htmlFor="password">密码</label>
            <div className="password-wrap">
              <input
                id="password"
                name="password"
                type={showPassword ? 'text' : 'password'}
                required
                autoComplete="current-password"
                maxLength={128}
                placeholder="请输入密码"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
              <button
                type="button"
                className="icon-button"
                data-action="toggle-password"
                aria-label={showPassword ? '隐藏密码' : '显示密码'}
                onClick={() => setShowPassword((v) => !v)}
              >
                <Icon name="eye" />
              </button>
            </div>
          </div>
          <div id="login-error">{error ? <ErrorNotice error={error} /> : null}</div>
          <button className="primary" type="submit" disabled={busy}>
            {busy ? '正在核验凭证…' : (
              <>
                进入工作台 <Icon name="chevron" />
              </>
            )}
          </button>
        </form>
        <p className="footnote">
          本机演示环境，数据均为虚构；权限由服务端逐次校验，会话令牌不落前端存储。
        </p>
      </section>
    </main>
  );
}
