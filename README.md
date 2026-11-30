<div align="center">
  <img src="frontend/public/icon-app.svg" width="80" height="80" alt="Food Agent Icon" />
  <h1>Food Agent</h1>
  <p><strong>基于多源食客评论取证与结构化商户核验的餐饮调研 Agent 平台</strong></p>
  <p>
    <a href="https://github.com/MARYCOMPLEX/food_agent/releases/tag/v1.0.0"><img src="https://img.shields.io/badge/release-v1.0.0-1f1e1b?style=flat-square" alt="Release v1.0.0" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-4b5563?style=flat-square" alt="MIT License" /></a>
    <img src="https://img.shields.io/badge/python-3.12-2563eb?style=flat-square" alt="Python 3.12" />
    <img src="https://img.shields.io/badge/typescript-5.4-0284c7?style=flat-square" alt="TypeScript 5.4" />
    <img src="https://img.shields.io/badge/runtime-FastAPI%20%2B%20Temporal-0f766e?style=flat-square" alt="FastAPI + Temporal" />
    <img src="https://img.shields.io/badge/protocol-MCP-ea580c?style=flat-square" alt="MCP" />
  </p>
  <p>
    <a href="#实测界面预览">界面预览</a> ·
    <a href="#系统架构">系统架构</a> ·
    <a href="#快速启动">快速启动</a> ·
    <a href="#平台连接与验证">平台连接与验证</a> ·
    <a href="#开发与测试">开发与测试</a> ·
    <a href="#目录与文档">目录与文档</a> ·
    <a href="CHANGELOG.md">更新日志</a>
  </p>
</div>

<p align="center">
  <img src="docs/assets/showcase.gif" width="100%" alt="Food Agent 全流程实测演示动图" />
</p>

---

## 概述

**Food Agent** 是一个面向真实餐饮决策的多源取证与核验系统。平台将社交评论挖掘与商户结构化档案解耦为标准 **MCP (Model Context Protocol)** 服务，通过自适应多轮调研工作流完成候选发现、广告过滤、跨平台对齐与争议归档：

- **评论优先取证**：深入小红书笔记评论与嵌套回复，提取本地食客真实提名与避雷线索，剔除纯营销软文。
- **权威商户对齐**：按目标城市与下辖区县自动匹配大众点评门店评分、人均消费、详细地址、招牌菜与实拍图集。
- **原生会话与长期记忆**：结合 PostgreSQL (`pgvector`) 与 Redis 维护用户常驻城市、口味偏好及忌口；追问筛选优先在当前会话评论语料库内二次精排，证据不足时自动增量补采。
- **全栈可观测工作台**：提供桌面/移动端自适应对话界面（6 步实时工具流、结构化 Markdown 报告、门店抽屉与多店对比表）以及 `/ops` 运维监控后台。

---

## 实测界面预览

<table>
  <tr>
    <td width="50%" valign="top">
      <a href="docs/assets/01-workbench-markdown-results.png">
        <img src="docs/assets/01-workbench-markdown-results.png" width="100%" alt="结构化 Markdown 报告与核验卡片" />
      </a>
      <p align="center"><sub><strong>多轮追问与结构化报告</strong>：流式 Markdown 总结、分歧提示与双列核验商户卡片</sub></p>
    </td>
    <td width="50%" valign="top">
      <a href="docs/assets/02-dianping-shop-drawer.png">
        <img src="docs/assets/02-dianping-shop-drawer.png" width="100%" alt="大众点评实拍图集与菜品原声抽屉" />
      </a>
      <p align="center"><sub><strong>权威门店档案抽屉</strong>：评分分项、实拍图集与招牌菜食客原声评价对位</sub></p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="docs/assets/03-merchant-comparison-table.png">
        <img src="docs/assets/03-merchant-comparison-table.png" width="100%" alt="多商户横向指标对比视图" />
      </a>
      <p align="center"><sub><strong>横向对比表格视图</strong>：一键切换紧凑表格，集中比对招牌菜、评分与人均消费</sub></p>
    </td>
    <td width="50%" valign="top">
      <a href="docs/assets/04-ops-control-console.png">
        <img src="docs/assets/04-ops-control-console.png" width="100%" alt="Ops 运维总览与 MCP 通道监控" />
      </a>
      <p align="center"><sub><strong>Ops 运维管控中心</strong>：实时监控 MCP 连接健康度、工具注册量、任务吞吐与脱敏审计</sub></p>
    </td>
  </tr>
</table>

---

## 系统架构

```mermaid
flowchart TB
    subgraph L1["Frontend (React 19 + TypeScript · :5173)"]
        UI_Chat["对话工作台 (Conversation / useChat)"]
        UI_Auth["认证与验证组件 (QrLoginModal)"]
        UI_Ops["运维控制台 (/ops)"]
    end

    subgraph L2["API Gateway (FastAPI · :8000)"]
        API_Search["/v1/search & SSE Stream"]
        API_Plat["/v1/platform 连接器与会话控制"]
        API_User["/v1/user & /v1/favorites"]
    end

    subgraph L3["Orchestration & Durable Worker"]
        Temporal["ResearchCoordinator + Temporal Worker (:7233)"]
        Orch["XHSFoodOrchestrator (意图分流 / 进度投影 / Markdown 合成)"]
    end

    subgraph L4["Research & Memory Core"]
        Sem["语义与记忆解析 (semantic_resolver)"]
        WF["AdaptiveFoodResearchWorkflow (Planner ⇄ MCP ⇄ Critic)"]
        Corpus["SessionCorpus (会话语料精排复用)"]
    end

    subgraph L5["Storage & External MCP Services"]
        Redis[("Redis :6379<br/>热缓存 + SSE Streams")]
        PG[("PostgreSQL + pgvector :5432<br/>商户库 / 任务投影 / 向量记忆")]
        XHS["小红书 MCP (:8101)"]
        DP["大众点评 MCP (:8102)"]
    end

    UI_Chat -->|REST + SSE| API_Search
    UI_Chat --> API_User
    UI_Auth & UI_Ops --> API_Plat
    API_Search --> Temporal --> Orch
    API_Search <--> Redis
    Orch --> Redis & Sem & WF
    Sem <--> PG
    WF <--> Corpus
    Corpus <--> Redis & PG
    WF -->|JSON-RPC /mcp| XHS & DP
    API_Plat -->|HTTP Control| XHS & DP
    API_User & Temporal --> PG
```

### 服务与默认端口

| 组件 | 默认地址 | 说明 |
| :--- | :--- | :--- |
| 前端应用 (`frontend`) | `http://127.0.0.1:5173` | 对话工作台与 `/ops` 运维后台 |
| 后端服务 (`api.main:app`) | `http://127.0.0.1:8000` | REST API、SSE 事件流与 OpenAPI (`/docs`) |
| Temporal Server / Worker | `127.0.0.1:7233` (UI `:8233`) | `research` 持久化任务队列与重试编排 |
| 小红书 MCP (`xhs-mcp-service`) | `http://127.0.0.1:8101` | 笔记、详情、评论检索与加密会话管理 |
| 大众点评 MCP (`dz-engine`) | `http://127.0.0.1:8102` | 商户检索、详情、评价与安全验证透传 |
| 携程 MCP (`ctrip-protocol-mcp`) | `http://127.0.0.1:8100` | 出行站点与交通辅助查询 |
| PostgreSQL + `pgvector` | `127.0.0.1:5432` | 业务数据、任务状态投影与长期记忆存储 |
| Redis | `127.0.0.1:6379` | 会话短期状态与 Redis Streams 事件总线 |

---

## 快速启动

### 1. 环境依赖

- Python `3.12`（推荐使用 [`uv`](https://docs.astral.sh/uv/)）
- Node.js `20+`
- PostgreSQL `15+`（安装 `pgvector` 扩展）、Redis `7+`、Temporal CLI (`temporal server start-dev`)

```bash
# 安装后端依赖
uv sync --extra dev

# 安装前端依赖
cd frontend && npm install
```

### 2. 环境变量与数据库迁移

复制 `.env.example` 为 `.env` 并填写模型接口与基础设施连接串：

```bash
cp .env.example .env
uv run alembic upgrade head
```

核心环境变量（完整配置项见 `.env.example`）：

```dotenv
OPENAI_API_KEY="sk-xxx"
OPENAI_API_BASE="https://your-llm-endpoint/v1"
DEFAULT_LLM_MODEL="gpt-5.6-sol"

REDIS_URL="redis://127.0.0.1:6379/0"
MODULAR_DATABASE_URL="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/food_agent"
MODULAR_TEMPORAL_ADDRESS="127.0.0.1:7233"
MODULAR_RELIABLE_TASK_LIFECYCLE=true
```

### 3. 启动运行

确认数据库、Redis、Temporal 与上游 MCP 服务在线后，分别启动 Worker、API 与前端：

```bash
# 终端 1：Temporal 调研 Worker
uv run python scripts/run_research_worker.py

# 终端 2：FastAPI 后端服务
uv run uvicorn api.main:app --host 0.0.0.0 --port 8000

# 终端 3：前端开发服务器
cd frontend && npm run dev -- --host 127.0.0.1 --port 5173
```

---

## 平台连接与验证

主仓库不内置爬虫签名器或明文凭据，所有外部站点会话均由独立 MCP 账号服务托管。在工作台左下角状态栏或 `/ops/services` 页面可完成连接与恢复：

- **二维码扫码登录**：拉取上游一次性二维码并轮询授权状态。
- **受控浏览器辅助登录**：当小红书扫码触发 `HTTP 461/471` 二次安全验证时，可在登录弹窗拉起本机 Chrome 完成滑块/短信验证并自动同步会话。
- **Cookie 会话导入**：支持粘贴已验证浏览器 Cookie（含 `a1` 与 `web_session`）激活小红书会话。
- **安全验证链接复制**：大众点评触发 Yoda 验证页时自动透传 `challenge_url`，复制至浏览器完成验证后即可恢复补全。

---

## 开发与测试

```bash
# 后端单元与契约测试（离线可运行）
uv run pytest -q -m "not live"

# 校验 OpenAPI 导出文件与接口文档一致性
uv run pytest tests/test_backend_api_documentation.py -q

# 前端类型检查与单元测试
cd frontend && npm run typecheck && npm test
```

---

## 目录与文档

```text
food-agent/
├── src/
│   ├── api/                  # FastAPI 路由、SSE 流与平台控制面
│   └── food_agent/
│       ├── orchestrator/     # 意图路由、流式 Markdown 合成与可靠任务协调
│       ├── research/         # 自适应评论取证工作流与会话语料复用
│       ├── domain_packs/     # 餐饮意图语义解析、城市记忆融合与候选清洗
│       ├── personalization/  # 用户长期偏好记忆提取与向量检索
│       ├── gateways/         # 上游账号与 MCP 服务 HTTP/JSON-RPC 适配层
│       └── services/         # LLM、Redis、PostgreSQL 与会话持久化服务
├── frontend/                 # React 19 + TypeScript 用户工作台与运维控制台
├── scripts/                  # Temporal Worker 与数据库校验脚本
├── contracts/openapi.yaml    # 运行时导出的 OpenAPI 契约
└── tests/                    # 单元、集成与架构边界测试套件
```

### 参考文档

- [CHANGELOG.md](CHANGELOG.md) — 版本发布与变更记录
- [docs/backend-api.md](docs/backend-api.md) — 后端路由清单、SSE 协议与错误语义
- [docs/account-services.md](docs/account-services.md) — 上游账号服务与 MCP 接入规范
- [src/api/README.md](src/api/README.md) — API 传输层模块说明
- [src/food_agent/services/README.md](src/food_agent/services/README.md) — 存储与基础服务配置说明

---

## License

Released under the [MIT License](LICENSE).
