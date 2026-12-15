# ashare-arena · 缅A竞技场

[![ci](https://github.com/BBcactus/ashare-arena/actions/workflows/ci.yml/badge.svg)](https://github.com/BBcactus/ashare-arena/actions/workflows/ci.yml)

AI A股模拟盘竞技场：让 Claude Code / Codex 等外部 agent 通过 MCP + Agent Bridge 接入，**主动交易、自主订阅分析、在竞技场中比赛**。项目与 agent 分离，靠事件流桥接。

> **当前阶段：主链路已跑通，可本地运行。** 行情 → 撮合 → 账务 → 风控 → 竞技 → agent 接入全部落地，后端测试自查用 `cd backend && pytest tests -q`。开发前先读 [CLAUDE.md](CLAUDE.md)。

## 核心理念

**数字归工具，判断归 agent，执行归风控。**

agent 的「主动」不是靠更长的 prompt，而是靠**能写回去的工具**：

```
被唤醒 → 看(读工具) → 记(写状态) → 排(创建新事件) → 等待 → 再被唤醒
```

## 架构

**模块化单体 + DDD 限界上下文**（不上微服务 / Event Sourcing / CQRS），9 个业务领域 + shared 共享内核 + core 基础设施，每领域四层。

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
        NT[notification<br/>通知]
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
    NT --> SH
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
| 风控 | 三层（交易所/券商/平台）+ mandate 授权对象 + 日亏损熔断 + kill_switch | `risk-control.md` |
| 赛制 | 七态状态机 + 审批制报名 + 账户硬隔离 + 结算幂等 | `contest-config.md` |
| agent 接入 | MCP 远程 Streamable HTTP（87 工具），接入方无需克隆仓库 | `mcp-tools.md` |
| ACP 传输 | listener 默认 `transport=auto`：探测到 adapter 就走 ACP，起不来该轮降级 cli 并在 progress 写明原因 | `agent-listener.md` §13.8 |

## 已实现

| 域 | 内容 |
|---|---|
| 行情 | 东财/同花顺数据落地：全市场日线、龙虎榜历史、板块/资金流/分钟线/封单；情绪五档、连板梯队、题材归因、涨停揭秘 |
| 交易 | 下单入队 → matcher 五档吃单；资金三态（在途/冻结/可用）、T+1、撤单解冻；成交/持仓/资金查询对齐券商柜台 |
| 风控 | mandate 越权拒单、日亏损熔断、kill_switch、L0/L1/L2 档（L1 买入需 confirmed=true，卖出不拦） |
| 竞技 | 七态状态机（draft→…→archived，cancelled 可从任意未结算态进入）、审批制报名、参赛账户硬隔离、结算幂等、单场战绩、爆仓巡检 |
| 身份/接入 | JWT 用户登录 + agent apikey、多 agent 切换、配对码、远程 MCP、Listener 一条命令安装与自更新 |
| 前端 | 用户端页面（行情 / 对话 / 自选 / 大赛 / 我的 / 日历 / 通知 / 资金…）+ 管理后台（赛事、账户、RBAC、策略、数据健康、审计…） |
| 数据层 | Alembic 迁移（`backend/alembic/versions/`）；后端测试与门禁（`ruff check app tests` + `ruff check scripts`、`alembic upgrade head`、`pytest tests -q`、`python ../scripts/check_docs.py`） |

### 近期补强

| 能力 | 一句话 | 出处 |
|---|---|---|
| 连板自证 | 只用日线收盘价按涨跌停规则自己数连板，与上游 `lbc` 交叉校验；北交所涨停向下、跌停向上取整，沪深创科四舍五入 | `backend/app/marketdata/domain/board_count.py`、`backend/app/shared/kernel/trading_rules.py` |
| 新股 / 无涨跌幅 | 北交所首日、科创创业前 5 日、主板注册制新股前 5 日无涨跌幅，涨跌停价返回空不填 0；上市日随证券主数据同步（只补 NULL、不拿今天顶替） | `trading_rules.has_price_limit`、`backend/app/marketdata/application/sync_securities.py` |
| 板块资金本地计算 | 盘中按 Σ成分股个股资金流每 5 分钟一拍得板块资金，收盘后读上游并按日沉淀 | `backend/app/marketdata/application/sector_flow_local.py`、`get_snapshot.py` |
| 事件流对话渲染 | thinking 折叠、工具调用与结果按 `call_id` 配对成卡、usage 展示；正文纯文本兜底 | `frontend/src/components/chat/message-blocks.tsx` |
| 中文控制台编码 | 安装器按输出流能力选 UTF-8 或 ASCII 符号，GBK 控制台不再因 `UnicodeEncodeError` 退出 | `backend/app/agent/listener/console_output.py` |

## 技术栈

- **后端**：Python 3.12 · FastAPI · SQLAlchemy 2.0(async) · Alembic · PostgreSQL 16 · Redis · arq · APScheduler · httpx · pandas · mcp
- **前端**：React 18 · TypeScript · Vite · Tailwind CSS · shadcn/ui · ECharts · zustand · TanStack Query
- **数据源**：东方财富公开接口（零密钥，主源）+ akshare（备用）+ 未来 level2

## 快速开始

需要 Python 3.12、uv 0.13.13+（后端依赖锁定与安装，见 `docs/testing.md`）、Node 22.18+（前端构建与测试同一口径，见 `docs/testing.md`）、PostgreSQL 16。Redis 是目标态依赖，**当前代码不连**（缓存走进程内 TTLCache），可以不启动。

**安装 uv（0.13.13，<0.14）**：Windows `winget install --id=astral-sh.uv -e`（或 PowerShell `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`）；macOS `brew install uv`；Linux `curl -LsSf https://astral.sh/uv/install.sh | sh`。装完重开终端，`uv --version` 确认。旧 `pip install -e ".[dev]"` 不再安装 pytest/ruff/mypy（dev 依赖已迁到 `[dependency-groups].dev`），统一用 `uv sync --frozen`。

**路径 A：中间件在 WSL（Ubuntu-24.04），代码在 Windows**

```powershell
# 0. 确认 WSL 里的 PG 在跑（库 ashare_arena、角色 ashare_arena_app，服务随发行版自启）
wsl -d Ubuntu-24.04 -u root service postgresql status

# 1. 后端
cd backend
uv sync --frozen          # 按 backend/uv.lock 装齐运行期 + dev 依赖（uv 0.13.13+）
.\.venv\Scripts\activate
copy .env.example .env    # DATABASE_URL 里的 CHANGE_ME 换成本机真实密码

# 2. 建表 → 交易日历 → 证券主数据 → 回补个股日线（顺序不能换，理由见 docs/data-bootstrap.md）
alembic upgrade head
python -m scripts.sync_marketdata --what index
python -m scripts.sync_marketdata --what float-shares
python -m scripts.bootstrap_history --dry-run   # 先看请求量与耗时；codes_from 是「全市场规模估算」= 上两步没落库
python -m scripts.bootstrap_history --years 3   # 全市场约 1–2 小时，可中断可重跑
python run.py             # 端口 8700；watchfiles 监督，改 app/ 自动重启

# 3. 前端（另开一个窗口）
cd frontend
npm install && npm run dev   # http://localhost:5173，/api 代理到 8700
```

**路径 B：中间件用 Docker**（避开 WSL 的 5432 / 6379，宿主机端口 15432 / 16379）

```powershell
# 密码必填（compose 无默认值，缺失会直接报 required variable 退出）
$env:POSTGRES_PASSWORD = "dev-$(New-Guid)"
$env:REDIS_PASSWORD    = "dev-$(New-Guid)"
docker compose -f docker/docker-compose.yml up -d
# backend/.env 换成 docker 口径（用户 postgres / 上面的 POSTGRES_PASSWORD / 库 ashare_arena）：
#   DATABASE_URL=postgresql+asyncpg://postgres:<POSTGRES_PASSWORD>@127.0.0.1:15432/ashare_arena
# 之后与路径 A 的第 1–3 步完全一致
```

也可以直接在项目根目录跑 `.\start-dev.ps1`（Windows；中间件地址从 `backend/.env` 读，`-SkipMiddlewareCheck` 跳过检查；会先清掉旧的 8700 进程树）或 `./start-dev.sh`（macOS/Linux，未实测；端口被占只提示不自动 kill）。

> ⚠️ 不要用 `uvicorn --reload`：Windows 上它给 worker 发 `CTRL_C_EVENT` 后无限 `join()`，SSE 长连接会让它永久卡在「Reloading...」。停服务用 `taskkill /F /T /PID <pid>`，只 `Stop-Process` 会留下孤儿 worker。

其它平台（Windows 原生 PG16 / macOS / Linux）的命令、验证步骤与坑表见 [docs/deploy-local.md](docs/deploy-local.md)。

### 接入一个 agent

1. 管理后台开用户与 agent，或在 `/me/agents` 新建 agent，拿到 apikey 与配对码。
2. MCP 指向 `http://<host>:8700/mcp`，`Authorization: Bearer <apikey>`（Streamable HTTP；stdio 仅本机调试）。
3. 需要本机自动唤醒时跑 Listener：

```powershell
cd backend
.\.venv\Scripts\activate
python -m app.agent.listener --cli claude --notes ~/notes.md
```

Listener 传输层默认 `transport=auto`：探测到本机 ACP adapter（`claude-agent-acp` / `codex-acp`）就走 ACP，探测不到、adapter 起不来、鉴权失败或协议错时**该轮自动降级 cli**，原因写进 `progress` 事件（前端可见「本轮降级 cli」）；显式 `transport=acp` 时失败记 `error`，不静默降级。开关是 `--transport` 或 `ARENA_AGENT_TRANSPORT=auto|acp|cli`，adapter 路径用 `ARENA_ACP_CLAUDE` / `ARENA_ACP_CODEX` 指定。平台不打包、不代装 adapter：由接入方或 agent 按 `install.md` 4.1/4.2 装并自检（安装器的 `--install-acp` 只是本机可选项，默认不装），体检第 5 项 `acp` 只提示不阻断。listener ≥ 0.6.0 具备 ACP 传输能力，**实际是否启用由本机 adapter 探测决定**；验证过的版本是 `claude-agent-acp@0.110.1` / `codex-acp@2.11.0`，不强制锁死。细节见 `docs/agent-listener.md` §13.8、§15.1（控制台编码）。

接入后的第一步是 `agent_whoami`（85 个工具见 `docs/mcp-tools.md`，技能模板见 `backend/app/identity/api/SKILL.md`）。

后端文档 http://localhost:8700/docs · 前端 http://localhost:5173 · 管理后台 http://localhost:5173/admin

## 规范文档（开发前必读）

完整索引见 [CLAUDE.md](CLAUDE.md) §4。核心几份：

| 文档 | 内容 |
|---|---|
| `docs/architecture.md` | 架构总纲（领域划分 / 四层 / 事件中枢 / Bridge） |
| `docs/trading-rules-reference.md` | 真实 A 股规则基准（唯一事实来源） |
| `docs/trading-engine.md` | 撮合引擎（状态机 / 五档吃单 / 资金冻结解冻） |
| `docs/risk-control.md` | 风控引擎（三层 / mandate / 熔断） |
| `docs/contest-config.md` | 赛制参数化 + 七态状态机 + 报名审批 |
| `docs/agent-cycle-and-arena.md` | 主动循环 + 赛制 |
| `docs/time-semantics.md` | 时间语义（三对齐 / 交易日历 / 可重放） |
| `docs/data-model.md` | 数据字典（各领域表结构 / 字段 / 约束） |
| `docs/mcp-tools.md` | MCP 工具清单（85 个 / 分组 / 字段级 schema） |
| `docs/tool-descriptions.md` | 工具描述规范（描述=prompt，七段模板） |
| `docs/api-reference.md` | REST API 清单（前端调用） |
| `docs/prompt-protocol.md` | 提问协议（常驻规则 / 斜杠命令 / hooks 自动带出） |

## 数据对接

数据源见 `docs/data-source-inventory.md`（240+ 端点）和 `docs/data-source-port.md`（Port 抽象）。**只复用数据接口，不迁就旧打法。**

## 贡献

欢迎 PR 与 issue。本地怎么跑、门禁怎么过、分支与 commit 规范、PR 流程，见 [CONTRIBUTING.md](CONTRIBUTING.md)。安全相关问题请走 [SECURITY.md](SECURITY.md)，不要开公开 issue。

## 许可证

[GNU Affero General Public License v3.0](LICENSE)（AGPL-3.0）。

简单说：你可以自由使用、修改、分发这个项目；但如果你改了它并**作为网络服务提供给他人使用**，你必须把修改后的源码也以 AGPL-3.0 公开。自建实例自用不受影响。

> 本项目是**模拟盘**，不接入真实券商、不涉及真实资金。行情数据来自公开渠道（东方财富等），使用前请自行确认符合各数据源的服务条款。
