# ArchiveMind Demo & 90-Second Walkthrough Guide

> [中文指南](#中文快速演示指南) | [English Walkthrough](#english-90-second-walkthrough)

This guide shows how to spin up the full **ArchiveMind** stack locally with Docker Compose and walk through its signature workflow: **SSE streaming responses + live redacted tool traces + homonym disambiguation + human-in-the-loop confirmation**.

---

## English 90-Second Walkthrough

### 1. Start the Full Stack (Docker Compose)

```bash
# 1. Copy environment template and optionally add DEEPSEEK_API_KEY / COMPATIBLE_API_KEY
#    (or set USE_FAKE_MODEL=true to explore the UI without external API keys)
cp .env.example .env

# 2. Launch MySQL 8.3 (auto-schema + 30 synthetic employees), Redis 7, Postgres 16 (pgvector),
#    Jaeger, Java Business Backend (:8081), and Python Agent Service + React Workbench (:8080)
docker compose up --build -d

# 3. Interactively bootstrap the first administrator account (no hard-coded default passwords)
docker compose exec java-backend java -cp app.jar \
  -Dloader.main=cn.example.personnel.security.BootstrapAdmin \
  org.springframework.boot.loader.launch.PropertiesLauncher
```

Open the React Workbench at **`http://127.0.0.1:8080/workbench`** (Jaeger traces at **`http://127.0.0.1:16686`**).

### 2. 90-Second Demo Script

1. **`00:00 – 00:25` · Streaming Query & Live Tool Trace (HR View)**
   - Open **Archive Query**, ask: `Which department did employee 1001 belong to on 2024-03-01?` (or in Chinese: `员工编号 1001 在 2024 年 3 月 1 日属于哪个部门？`)
   - Observe live redacted tool nodes (`workflow_employment_at`, status `ok`) appearing alongside streamed Markdown explaining the half-open `[valid_from, valid_to)` assignment interval.
2. **`00:25 – 00:50` · Homonym Disambiguation & Anti-Guessing Guardrail**
   - Ask about a shared name: `林舟在 2024 年 3 月 1 日属于哪个部门？`
   - Observe the LangGraph router halting unverified lookups and requesting birth date or employee ID instead of guessing.
3. **`00:50 – 01:20` · Material Review & Human-in-the-Loop Confirmation**
   - Switch to **Material & Operations Center**, upload a synthetic transfer notice, and run **Policy Review**.
   - Observe verbatim policy/evidence citations in the generated review report; high-impact mutations pause at `WAITING_CONFIRMATION` until explicitly approved by an authenticated human operator.
4. **`01:20 – 01:30` · Instant Revocation & Audit Trail**
   - Open **Audit Logs** to inspect `access_audit` and `write_audit` entries, demonstrating `auth_version`-based immediate revocation and fail-closed auditing.

---

## 中文快速演示指南

### 1. 一键启动全栈

```bash
cp .env.example .env
# 若暂无外部 API Key，可将 .env 中 USE_FAKE_MODEL 设为 true 体验全栈流程
docker compose up --build -d

# 交互式创建首个管理员（不硬编码默认口令）
docker compose exec java-backend java -cp app.jar \
  -Dloader.main=cn.example.personnel.security.BootstrapAdmin \
  org.springframework.boot.loader.launch.PropertiesLauncher
```

启动后访问 React 工作台：**`http://127.0.0.1:8080/workbench`**（Jaeger 追踪面板：**`http://127.0.0.1:16686`**）。

### 2. 90 秒核心演示剧本

1. **`00:00 – 00:25`｜流式查询与实时工具轨迹（HR 视角）**：在「档案查询」询问 `员工编号 1001 在 2024 年 3 月 1 日属于哪个部门？`，展示右侧脱敏工具节点与左侧流式左闭右开区间结论。
2. **`00:25 – 00:50`｜同名消歧与防猜测护栏**：询问 `林舟在 2024 年 3 月 1 日属于哪个部门？`，展示状态图拦截未确认身份的查档请求，主动追问出生日期或编号。
3. **`00:50 – 01:20`｜材料制度审查与人工二次确认闭环**：在「材料办理 / 运营任务中心」提交虚构调岗通知并触发制度审查，展示带原文逐字引用的审查报告，高敏操作停留在 `WAITING_CONFIRMATION`，由人类确认后经 Java 事务落库。
4. **`01:20 – 01:30`｜实时撤权与双审计留痕**：查看 `access_audit` 与 `write_audit`，展示 `auth_version` 次请求即时生效与审计失败即回滚机制。
