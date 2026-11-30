# Food Agent (v1.0.0)

基于真实食客评论取证的本地美食探店助手。系统通过 **小红书评论区** 挖掘本地人推荐与避雷线索，结合 **大众点评** 补全门店评分、人均价格、地址与实拍图集，支持多轮追问、长期口味记忆与评价争议核验。

---

## 核心功能

- **小红书评论筛店**：深入笔记评论与楼中楼回复，提取本地人口碑店名，过滤纯营销打卡帖。
- **大众点评档案对齐**：按目标城市/区县匹配门店权威评分、人均消费、招牌菜与实拍照片。
- **多轮记忆与追问**：自动记住会话城市、预算与忌口；追问时优先复用当前会话已采评论，按需增量补采。
- **可视化工作台与运维台**：提供实时 6 步调研进度流、结构化 Markdown 总结、店铺详情抽屉、多店对比表及 `/ops` 运维监控页面。

---

## 服务与端口一览

| 服务 | 默认地址 | 作用 |
| :--- | :--- | :--- |
| 前端工作台 (`frontend`) | `http://127.0.0.1:5173` | 用户对话界面与 `/ops` 运维后台 |
| 后端 API (`api.main:app`) | `http://127.0.0.1:8000` | REST 接口与 SSE 实时流（文档见 `/docs`） |
| Temporal Research Worker | 队列 `research` (`:7233` / UI `:8233`) | 异步执行多轮探店调研工作流 |
| 小红书 MCP (`xhs-mcp-service`) | `http://127.0.0.1:8101` | 笔记、详情、评论检索与小红书会话管理 |
| 大众点评 MCP (`dz-engine`) | `http://127.0.0.1:8102` | 商户搜索、详情、评价采集与风控过盾 |
| 携程 MCP (`ctrip-protocol-mcp`) | `http://127.0.0.1:8100` | 交通与出行地点辅助查询（免登录） |
| PostgreSQL + `pgvector` | `127.0.0.1:5432` | 会话历史、收藏、商户库与长期记忆存储 |
| Redis | `127.0.0.1:6379` | 热态缓存与 SSE 事件流广播 |

---

## 快速启动

### 1. 环境准备

- Python `3.12`（推荐使用 `uv`）
- Node.js `20+` 与 `npm` / `pnpm`
- PostgreSQL `15+`（启用 `vector` 扩展）、Redis `7+`、Temporal Server（开发模式可用 `temporal server start-dev`）

```bash
# 安装后端依赖
uv sync --extra dev

# 安装前端依赖
cd frontend && npm install
```

### 2. 配置 `.env`

复制模板并填入模型密钥、数据库连接及上游 MCP 服务地址：

```bash
cp .env.example .env
```

关键配置项（完整字段见 `.env.example`）：

```dotenv
OPENAI_API_KEY="sk-xxx"
OPENAI_API_BASE="https://your-llm-endpoint/v1"
DEFAULT_LLM_MODEL="gpt-5.6-sol"

REDIS_URL="redis://127.0.0.1:6379/0"
MODULAR_DATABASE_URL="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/food_agent"
MODULAR_TEMPORAL_ADDRESS="127.0.0.1:7233"
MODULAR_RELIABLE_TASK_LIFECYCLE=true
```

执行数据库迁移：

```bash
uv run alembic upgrade head
```

### 3. 启动各进程

确保 PostgreSQL、Redis、Temporal 与上游 MCP 服务（`:8101` 小红书、`:8102` 大众点评）已启动后，依次启动 Worker、后端与前端：

```bash
# 1) 启动 Temporal 调研 Worker
uv run python scripts/run_research_worker.py

# 2) 启动 FastAPI 后端
uv run uvicorn api.main:app --host 0.0.0.0 --port 8000

# 3) 启动前端开发服务
cd frontend && npm run dev -- --host 127.0.0.1 --port 5173
```

浏览器打开 `http://127.0.0.1:5173` 即可开始对话。

---

## 平台账号登录与风控处理

在前端左下角状态栏（或 `/ops/services` 服务目录）点击对应平台即可管理登录状态：

1. **扫码登录**：默认展示平台实时二维码，手机 App 扫码确认即可连通。
2. **受控浏览器辅助登录（小红书）**：若扫码触发二次滑块/短信验证（`HTTP 461/471`），可在弹窗中一键拉起本机 Chrome 完成验证并自动回写会话。
3. **Cookie 导入（小红书）**：支持粘贴浏览器已登录的 Cookie 字符串（含 `a1` 与 `web_session`）直接激活会话。
4. **手动过盾链接（大众点评）**：当大众点评返回安全验证拦截时，弹窗提供验证页面 URL 一键复制，在浏览器完成滑块验证后即可恢复采集。

---

## 常用开发与测试命令

```bash
# 运行后端单元与契约测试（无需联网爬虫）
uv run pytest -q -m "not live"

# 校验后端 OpenAPI 与接口文档一致性
uv run pytest tests/test_backend_api_documentation.py -q

# 运行前端类型检查与单元测试
cd frontend && npm run typecheck && npm test
```

---

## 目录结构与相关文档

```text
food-agent/
├── src/
│   ├── api/                  # FastAPI 路由、SSE 流与平台账号控制接口
│   └── food_agent/
│       ├── orchestrator/     # 意图分流、流式 Markdown 总结与任务编排
│       ├── research/         # 评论优先自适应调研工作流与会话语料复用
│       ├── domain_packs/     # 餐饮意图语义解析、城市记忆融合与候选清洗
│       ├── personalization/  # 用户长期记忆提取与检索
│       ├── gateways/         # MCP 与上游账号服务 HTTP/JSON-RPC 网关
│       └── services/         # LLM、Redis、PostgreSQL 与会话存储服务
├── frontend/                 # React 19 + TypeScript 工作台与运维控制台
├── scripts/                  # Temporal Worker 启动与运维脚本
├── contracts/openapi.yaml    # 导出的后端 OpenAPI 规范
└── tests/                    # 单元、集成与架构边界测试
```

- **版本更新记录**：[CHANGELOG.md](CHANGELOG.md)
- **后端接口清单与协议说明**：[docs/backend-api.md](docs/backend-api.md)
- **上游账号与 MCP 服务接入约定**：[docs/account-services.md](docs/account-services.md)
- **API 路由层说明**：[src/api/README.md](src/api/README.md)
- **基础存储服务说明**：[src/food_agent/services/README.md](src/food_agent/services/README.md)
