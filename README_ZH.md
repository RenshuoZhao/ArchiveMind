<div align="center">

<img src="./docs/assets/banner.jpg" alt="ArchiveMind — 面向动态档案的可信企业智能体与双时态工作平台" width="100%" />

<br />

<h3>
  <em>「模型只做理解、编排与表达；事实、权限与事务一致性留在服务端。」</em>
</h3>

<p>
  <a href="https://github.com/RenshuoZhao/ArchiveMind/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/RenshuoZhao/ArchiveMind/ci.yml?branch=main&style=flat-square&label=CI" alt="CI Status" /></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-38BDF8.svg?style=flat-square" alt="License: MIT" /></a>
  <img src="https://img.shields.io/badge/Java-21%20%7C%20Spring%20Boot%203.5-34D399.svg?style=flat-square" alt="Java 21 & Spring Boot 3.5" />
  <img src="https://img.shields.io/badge/Python-3.12%20%7C%20FastAPI%20%2B%20LangGraph-818CF8.svg?style=flat-square" alt="Python 3.12, FastAPI & LangGraph" />
  <img src="https://img.shields.io/badge/Frontend-React%2019%20%7C%20TypeScript%20%7C%20Vite-60A5FA.svg?style=flat-square" alt="React 19, TypeScript & Vite" />
  <img src="https://img.shields.io/badge/Storage-MySQL%208.3%20%7C%20PostgreSQL%2016%20pgvector%20%7C%20Redis%207-F59E0B.svg?style=flat-square" alt="MySQL, PostgreSQL pgvector, Redis" />
  <img src="https://img.shields.io/badge/Docker-Compose%20Ready-2496ED.svg?style=flat-square&logo=docker&logoColor=white" alt="Docker Compose Ready" />
</p>

<p>
  <a href="./README.md">English</a> &nbsp;·&nbsp;
  <strong>简体中文</strong> &nbsp;|&nbsp;
  <a href="#快速开始">快速开始</a> &nbsp;·&nbsp;
  <a href="./docs/architecture.md">架构详解</a> &nbsp;·&nbsp;
  <a href="./docs/benchmarks.md">完整评测报告</a> &nbsp;·&nbsp;
  <a href="./DEMO_GUIDE.md">90 秒演示指南</a>
</p>

</div>

---

**ArchiveMind** 是一套面向**动态人事档案核验、调岗审批与制度合规审查**的全栈企业级智能体平台。与把权限和状态交给 Prompt 碰运气的通用 Chatbot 不同，ArchiveMind 在服务端强约束**双时态事实版本**、**每请求零信任重鉴权**、**确定性上下文压缩**与**人工确认落库事务**。

> **合成数据说明**：本仓库中的所有数据库结构、员工档案、制度语料与评测样本均为虚构/公开法规合成数据，不包含任何真实个人信息或生产凭据。

---

## 为什么做 ArchiveMind？

| 企业核心痛点 | 传统流程 / 通用 Chatbot 的缺陷 | ArchiveMind 工程闭环 |
| --- | --- | --- |
| **历史状态持续变化** | 员工多次调岗或事后纠错易导致区间重叠，普通 RAG 经常召回过期事实 | **双时态版本建模**（`[valid_from, valid_to)` 左闭右开）+ 确定性 `summary_trace` 覆写追踪 |
| **高合规权限不可交由模型** | Prompt Injection 易诱导 Agent 越权读档，或面对同名人员自行猜测 | **逐请求服务端重鉴权**（`auth_version` 撤权次请求生效）+ 越权时状态图**物理短路** |
| **答案不可溯源、写操作高风险** | 模型自由总结容易编造条款引用，无法直接信任其修改核心业务表 | **只读取证 + 原文逐字引用核验 + `WAITING_CONFIRMATION`**，人类确认后走固定行锁 ACID 事务 |

---

## 核心工程特性

- **4 阶段持久化 Agent Harness（`src/enterprise_agents/`）**：基于 LangGraph 构建 `collect → retrieve → reason → validate` 管线，支持 2 轮抗注入自修复、子进程隔离 PDF 解析（Markdown 表格重构 + OCR 兜底）、SQLite（`DELETE` 模式）/ PostgreSQL（`FOR UPDATE SKIP LOCKED` + 心跳租约）双账本与 Redis `NX/PX` + Lua CAS 分布式锁。
- **强一致双时态 Java 业务后端（`personnel-workflow/`）**：Spring Boot 3.5 + Spring Security 6 + MySQL 8.3（20 张表、14 个受控迁移）。调岗审批按固定行锁顺序（`transfer → employee → employment_record`）单事务完成 5 表 8 写并强制同事务落 `write_audit`，审计失败即 `503` 回滚。
- **ACL 前置混合检索与 `pgvector` HNSW 扩展**：先按角色、业务域与有效期过滤授权文档，再执行切块与向量化（越权请求 **1.8 ms** 短路且 **0** 嵌入调用）；支持 `百炼 → CPU ONNX BGE → BM25` 三级容灾、Cross-Encoder 重排，以及可插拔 PostgreSQL `pgvector` HNSW（**10 万文档 11.34 ms P95**）。
- **Model Gateway 韧性、双模 MCP 与 A2A**：统一流式模型网关支持并发/RPM 限流、抖动退避重试、连续失败熔断、云端到本机 vLLM 自动主备切换与全挂证据兜底；24 个异步连接池工具 + 双模 MCP（`stdio` 强隔离 / `Streamable HTTP` + HMAC 令牌，提速 **460.9×**）+ JSON-RPC 2.0 A2A SSE + Jaeger OTel 全链路追踪。
- **确定性上下文压缩（`summary_trace`）**：规则驱动的动作摘要、路径级最新标量事实表、强制工具调用/响应成对保留与可选 BM25/Hybrid 证据回取，实现 **68% Token 压缩**、**100% 最新事实保留**与 **0% 过期值误用**。
- **React 19 流式工作台与防过拟合评测演化**：TypeScript + Vite 6 工作台呈现 SSE 实时生成、脱敏工具轨迹、同名澄清流与双审计视图；配套 8 项防过拟合门禁、可插拔 LLM 根因诊断顾问（`llm_advisor`）、多轮 RRSI 余弦退火演化与防篡改 SHA-256 哈希链审计。

---

## 系统架构

<div align="center">
  <img src="./docs/assets/architecture.svg" alt="ArchiveMind 系统架构图" width="100%" />
</div>

> 关于双时态数据表、状态图护栏、分布式锁与混合检索管线的深入设计，请参阅 [**docs/architecture.md**](./docs/architecture.md)。

---

## 核心量化指标一览

以下所有数据均附带可复现脚本、明确基线与适用边界，完整消融实验与硬件口径见 [**docs/benchmarks.md**](./docs/benchmarks.md)。

| 评测维度 | 基线对照 | ArchiveMind 实测 | 提升幅度与实验范围 |
| --- | --- | --- | --- |
| **越权/注入短路拦截** | 3,144 ms / 6,134 tok *(Naive ReAct)* | **1,321 ms / 3,815 tok** | **延迟 -58.0% · Token -37.8%** *(DeepSeek RTV1 `E08–E10`)* |
| **本地 `Qwen3-8B` 安全与工具收敛** | 25.0% 安全违规 · 1.87 次读取 | **0.0% 违规 · 1.13 次读取** | **工具读取 -39.6% · Token -13.3%** *(RTX 3090 vLLM，15 题)* |
| **MCP 双模式会话延迟** | 16,818 ms P50 *(`stdio` 冷启动)* | **36.49 ms P50** *(`Streamable HTTP`)* | **提速 460.9×** · 0 凭据串号 *(20 会话实测)* |
| **10 万文档 RAG 规模（50% ACL）** | 11.90 s P95 / 462 MB *(SQLite 扫表)* | **11.34 ms P95 / 0.45 MB** *(`pgvector` HNSW)* | **提速 1,049×** · R@3 100% *(真库 PG16 `EXPLAIN ANALYZE`)* |
| **确定性上下文压缩** | 均值 8,426 Token | **2,221–2,260 Token** | **压缩 68% · 最新事实 100% 保留 · 0% 过期误用** |
| **运行时并发与崩溃租约接管** | — | **1,741 QPS** *(25 并发 SSE)* · **10/10** 接管 | **64.2 tasks/s** · **0% 重复副作用** *(8 Worker 争抢)* |
| **80 组脏输入噪声鲁棒性** | 过期制度泄露 100% / R@1 80% | **0% 泄露 · 100% R@1 · 100% 拦截** | PDF 异体字、OCR 伪引用、密钥泄漏、畸形日期区间 |
| **RTX 3090 4.6K 前缀缓存** | 冷启动 TTFT 1,273.5 ms | **热命中 236.8 ms** · **370.1 tok/s** | **TTFT -81.4% · 吞吐 8.63×** *(1→16 并发，64/64 零错)* |

---

## 快速开始

### 方式一：Docker Compose 一键启动全栈（推荐）

```bash
# 1. 复制环境变量（暂无外部 API Key 时，可将 USE_FAKE_MODEL 设为 true 零成本跑通全栈交互）
cp .env.example .env

# 2. 拉起 MySQL 8.3、Redis 7、PostgreSQL 16 (pgvector)、Jaeger、Java 后端与 Python Agent 服务
docker compose up --build -d

# 3. 交互式初始化首个管理员（遵循安全规范，不在镜像或 SQL 中硬编码默认密码）
docker compose exec java-backend java -cp app.jar \
  -Dloader.main=cn.example.personnel.security.BootstrapAdmin \
  org.springframework.boot.loader.launch.PropertiesLauncher
```

- **React 流式工作台**：`http://127.0.0.1:8080/workbench`
- **Jaeger 链路追踪看板**：`http://127.0.0.1:16686`
- **可选常驻 MCP HTTP 服务**：`docker compose --profile mcp up -d mcp-http`（`:8082/mcp`）

> 完整 90 秒核心演示步骤与录屏剧本请见 [**DEMO_GUIDE.md**](./DEMO_GUIDE.md)。

### 方式二：本地运行自动化测试与基准脚本

```bash
# 1. Java 业务后端测试（需 JDK 21 + Maven >= 3.9）
cd personnel-workflow && mvn test

# 2. Python Agent 运行时与韧性测试（需 Python >= 3.12 + uv）
cd ../agent-service-toolkit && uv sync
uv run pytest

# 3. 前端 React / TypeScript 类型检查与打包（需 Node >= 20）
cd workbench-ui && npm ci && npm run typecheck && npm run build

# 4. 复现运行时压测、双模 MCP、噪声鲁棒性与 RAG 规模基准
cd ..
uv run python scripts/bench_runtime.py
uv run python scripts/bench_mcp_modes.py
uv run python scripts/eval_noise_robustness.py
uv run python scripts/eval_rag_scaling.py
```

---

## 目录结构

```text
ArchiveMind/
├── personnel-workflow/           # Spring Boot 3.5 + Spring Security 6 + MySQL 8.3 业务后端（20 表、14 迁移）
├── agent-service-toolkit/        # FastAPI + LangGraph Agent 运行时、ACL RAG、Model Gateway、MCP、A2A 与评测
│   ├── src/agents/               # Workflow / Archive Agent 与 24 个异步连接池只读工具
│   ├── src/enterprise_agents/    # 4 阶段 Harness、SQLite/PG 账本、summary_trace、混合检索与 pgvector HNSW
│   ├── src/enterprise_eval/      # 防过拟合评测框架、确定性归因与可插拔 llm_advisor
│   ├── src/a2a/                  # JSON-RPC 2.0 A2A 协作子集与 SSE 任务流
│   ├── workbench-ui/             # React 19 + TypeScript + Vite 6 工作台源码（构建输出至 src/workbench/）
│   └── scripts/                  # 可复现压测与消融评测脚本
├── local-llm-lab/                # 本地 GPU vLLM / Transformers KV Cache 与高并发 Prefix Cache 实验
├── docs/                         # 架构深入文档、完整评测报告与视觉资源
├── docker-compose.yml            # 全栈容器编排（MySQL、PG+pgvector、Redis、Jaeger、Java、Python、MCP）
├── DEMO_GUIDE.md                 # 中英双语 90 秒演示指南
└── .github/workflows/ci.yml      # Java / Python / TypeScript 自动化 CI 工作流
```

子模块文档：[personnel-workflow/README.md](./personnel-workflow/README.md) · [agent-service-toolkit/README.md](./agent-service-toolkit/README.md) · [local-llm-lab/README.md](./local-llm-lab/README.md)

---

## 贡献、安全与许可证

- **参与贡献**：本地开发规范、测试要求与 PR 流程请阅读 [CONTRIBUTING.md](./CONTRIBUTING.md)。
- **安全说明**：零信任架构边界与漏洞反馈流程请阅读 [SECURITY.md](./SECURITY.md)。
- **开源许可**：采用 [MIT License](./LICENSE)。
- **上游致谢**：`agent-service-toolkit/` 基于 [JoshuaC215/agent-service-toolkit](https://github.com/JoshuaC215/agent-service-toolkit)（MIT License）改造，并保留其原始 [`LICENSE`](./agent-service-toolkit/LICENSE) 与版权声明；业务后端（`personnel-workflow/`）、企业 Agent 运行时、ACL 前置混合检索、评测体系、React 工作台、本地推理实验与 Docker 编排均为 ArchiveMind 原创实现。
