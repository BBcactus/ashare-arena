# ashare-arena · 缅A竞技场

AI A股模拟盘竞技场：让 Claude Code / Codex 等外部 agent 通过 MCP + Agent Bridge 接入，**主动交易、自主订阅分析、在竞技场中比赛**。项目与 agent 分离，靠事件流桥接。

> **当前阶段：设计梳理完成，尚未写业务代码。** 31 份规范文档已齐，开发前先读 [CLAUDE.md](CLAUDE.md)。

## 核心理念

**数字归工具，判断归 agent，执行归风控。**

agent 的「主动」不是靠更长的 prompt，而是靠**能写回去的工具**：

```
被唤醒 → 看(读工具) → 记(写状态) → 排(创建新事件) → 等待 → 再被唤醒
```

## 架构

**模块化单体 + DDD 限界上下文**（不上微服务 / Event Sourcing / CQRS），9 领域 + shared 内核，每领域四层。

```mermaid
graph TD
    subgraph 业务领域
        MD[marketdata<br/>市场数据]
        AN[analysis<br/>分析]
        ST[strategy<br/>策略]
        TR[trading<br/>交易]
        AG[agent<br/>编排 Bridge+Listener]
        ID[identity<br/>身份接入]
        CP[competition<br/>竞技]
        SY[system<br/>调度]
    end
    SH[shared 共享内核<br/>kernel / security / infra<br/>events 事件中枢 / observability / audit]
    AG --> TR
    AG --> MD
    AG --> AN
    AG --> ST
    TR --> SH
    MD --> SH
    AN --> SH
    CP --> SH
    ID --> SH
```

依赖单向 `api → application → domain ← infrastructure`，domain 不 import 任何框架。

### 三个核心组件

| 组件 | 位置 | 职责 |
|---|---|---|
| **事件中枢** | `shared/events` | 持久化事件流，平台↔agent 双向通信，可重放可审计 |
| **Agent Bridge** | `agent` 领域 | 平台与每个本地 agent 的双向会话通道（start/push/pull/close） |
| **Agent Listener** | `agent` 领域 | 本地常驻 daemon：SSE 长连接 + 本机无头唤起 CLI，权限分级 |

### 关键机制

| 机制 | 一句话 | 文档 |
|---|---|---|
| 创建-订阅-唤醒循环 | agent 靠写回工具主动，不是靠长 prompt | `agent-cycle-and-arena.md` |
| 撮合引擎 | 下单=入队，成交=异步；matcher 每 3 秒扫队列五档吃单 | `trading-engine.md` |
| 风控 | 三层（交易所/券商/平台）+ mandate 授权对象 + 熔断 | `risk-control.md` |
| 赛制 | 四赛制并行，独立账户 10 万，战绩先胜率后收益 | `agent-cycle-and-arena.md` |

## 技术栈

- **后端**：Python 3.12 · FastAPI · SQLAlchemy 2.0(async) · Alembic · PostgreSQL 16 · Redis · arq · APScheduler · httpx · pandas · mcp
- **前端**：React 18 · TypeScript · Vite · Tailwind CSS · shadcn/ui · ECharts · zustand · TanStack Query
- **数据源**：东方财富公开接口（零密钥，主源）+ akshare（备用）+ 未来 level2

## 快速开始（骨架已就位，业务代码开发中）

本地中间件默认用 WSL（Ubuntu-24.04）里的 PostgreSQL 16 + Redis 7：库 `ashare_arena`、角色 `ashare_arena_app`，连接串写在 `backend/.env`（不入库）。两个服务随发行版启动自动拉起。

```powershell
# 0. 确认 WSL 中间件在跑
wsl -d Ubuntu-24.04 -u root service postgresql status
wsl -d Ubuntu-24.04 -u root service redis-server status

# 1. 后端
cd backend
python -m venv .venv && .\.venv\Scripts\activate
pip install -e ".[dev]"
copy .env.example .env    # 把 CHANGE_ME 换成本机真实密码（PG / Redis 各一套）
alembic upgrade head      # 建表（迁移集中在 backend/alembic，URL 取自 .env）
uvicorn app.main:app --reload --port 8700
# 提示：停服务用 taskkill /F /T /PID <pid>，或直接跑根目录 .\start-dev.ps1
# （--reload 是父子两进程，只杀父进程会留下孤儿 worker 继续占着 8700）

# 2. 前端
cd frontend
npm install
npm run dev
```

需要与 WSL 服务隔离的干净环境时再用 Docker：`docker compose -f docker/docker-compose.yml up -d`，宿主机端口是 15432 / 16379（避开 WSL 的 5432 / 6379），用 `DATABASE_URL` / `REDIS_URL` 环境变量覆盖 `.env` 即可切过去。

后端文档 http://localhost:8700/docs · 前端 http://localhost:5173

## 规范文档（开发前必读，31 份）

完整索引见 [CLAUDE.md](CLAUDE.md) §4。核心几份：

| 文档 | 内容 |
|---|---|
| `docs/architecture.md` | 架构总纲（9 领域 / 四层 / 事件中枢 / Bridge） |
| `docs/trading-rules-reference.md` | 真实 A 股规则基准（唯一事实来源） |
| `docs/trading-engine.md` | 撮合引擎（状态机 / 五档吃单 / 资金冻结解冻） |
| `docs/risk-control.md` | 风控引擎（三层 / mandate / 熔断） |
| `docs/agent-cycle-and-arena.md` | 主动循环 + 赛制 |
| `docs/time-semantics.md` | 时间语义（三对齐 / 交易日历 / 可重放） |
| `docs/data-model.md` | 数据字典（7 领域表结构） |
| `docs/mcp-tools.md` | MCP 工具清单（20 个 / 字段级 schema） |
| `docs/api-reference.md` | REST API 清单（前端调用） |

## 数据对接

数据源见 `docs/data-source-inventory.md`（迁移自「龙头战法」，240+ 端点）和 `docs/data-source-port.md`（Port 抽象）。**只迁移数据接口，不迁移旧打法。**
