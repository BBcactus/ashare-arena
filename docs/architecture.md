---
title: 架构设计
aliases: [Architecture, 架构]
status: stable
updated: 2026-11-25
tags: [doc/reference, domain/shared]
code_anchor: [backend/app]
---

# 架构设计（v0.2）

> 核心决策：**模块化单体 + DDD 限界上下文**。一个后端进程，一套 PostgreSQL，按业务领域分模块，每个领域内再分层。
> 不用微服务、不用 Event Sourcing / CQRS——模拟盘单体足够，拆微服务只增加运维负担。

### 核心闭环（运行时数据流）

```mermaid
flowchart LR
    A[数据源<br/>东财/腾讯/新浪/财联社/申万] -->|采集| B[marketdata<br/>涨停池/盘口/K线/资讯]
    B --> C[analysis<br/>板块水位/情绪/题材/龙头识别]
    C --> D{events 事件中枢}
    D -->|Push 唤醒| E[agent 编排<br/>Agent Bridge + 订阅]
    E -->|MCP 工具 Pull| F[strategy<br/>Role/Playbook/Plan]
    E -->|下单/撤单| G[trading<br/>前置风控 → 撮合引擎]
    G --> H[(PostgreSQL)]
    B --> H
    E -->|配对/apikey| I[identity 身份接入]
    G -->|战绩| J[competition 竞技]
    K[system 调度器] -->|时间 tick| E
```

> 主线：**采集 → 分析 → 事件唤醒 → agent 决策 → 下单 → 撮合成交**。撮合细节见 `docs/trading-engine.md`。

## 1. 限界上下文（领域划分）

| 领域 | 目录 | 职责 | 对应旧技术分层 |
|---|---|---|---|
| 市场数据 | `marketdata` | 东财/财联社/申万数据源接入、涨停池、K线/分时、板块、龙虎榜、集合竞价、资讯 | 原 `gateway` + 部分 `data` |
| 分析 | `analysis` | 板块水位、市场情绪、题材热度、龙头/连板识别、个股画像 | 原 `services` 中偏分析部分 |
| 策略 | `strategy` | Role(授权)/Playbook(打法模板，数据非代码)/Plan(交易计划，状态机)、回测引擎 | 原 `services` 中偏策略部分 |
| 交易 | `trading` | 模拟账户、持仓、订单（状态机）、成交、交割单导入、盈亏、风控规则、撮合引擎（见 `docs/trading-engine.md`） | 原 `services` 中偏交易部分 |
| Agent 编排 | `agent` | Agent Bridge(桥接本地agent)、Listener(本地常驻监听进程)、订阅/唤醒、MCP 工具注册、会话管理 | 原 `orchestration` + `mcp` |
| 身份接入 | `identity` | agent 注册、配对码(pairing)签发/兑换、apikey 签发/吊销、认证授权、调用配额 | 原 `guard` 的鉴权部分 |
| 竞技 | `competition` | 四赛制(1/3/6/12月)、entry独立账户、战绩(胜率→爆仓率→收益)、排行榜 | —（新增） |
| 系统 | `system` | 任务调度、自检、配置管理 | 原 `workers` |
| 通知 | `notification` | 站内信、通知通道、Push 唤醒 | —（从 `system` 拆出） |
| 共享内核 | `shared` | 横切基础设施，不属于任何业务 | 原 `guard` + `core` 通用部分 |
| 基础设施 | `core` | 配置与依赖注入（Settings / 中间件 / 容器），非业务领域 | 原 `core` |

## 2. 每个领域的内部四层

```
marketdata/
├── domain/           # 实体、值对象、领域服务、仓储协议(port)  —— 零外部依赖
├── application/      # 用例服务（SyncZtPool、GetKline…），编排领域对象
├── infrastructure/   # 数据源适配器、仓储实现(adapter)，实现 domain 的 port
└── api/              # REST 路由 + MCP 工具定义
```

**依赖方向（单向，永远指向 domain）**：

```mermaid
flowchart LR
    API[api 层] --> APP[application 层] --> DOM[domain 纯业务]
    INFRA[infrastructure 层] -->|实现 domain 的 port| DOM
```

- `domain` 不 import 任何框架/DB/HTTP，是纯业务规则。
- `infrastructure` 实现 `domain` 定义的接口（依赖倒置）：数据源从东财换成 tushare，只改 infrastructure，domain/application 不动。
- `api` 只做参数解析、调用 application、返回响应。

## 3. 共享内核 `shared/`

```
shared/
├── kernel/        # 通用类型：Result[T]、领域异常、时间/Decimal 工具、TraceContext
├── security/      # 防护层：鉴权(API Token)、限流、输入校验 —— 全局中间件
├── infra/         # DB session 工厂、Redis、httpx 客户端封装、日志/metrics 采集器
├── events/        # 事件中枢（核心组件）：持久化事件流，平台↔agent 双向通信（见 docs/agent-bridge.md）
├── observability/ # 可观测性门面：get_tracer / get_logger / get_meter（见 docs/observability.md）
└── audit/         # 审计：agent 操作留痕，append-only 不可篡改（见 docs/observability.md）
```

## 4. 跨领域协作

1. **默认**：领域间直接调用对方的 application service（如 `agent` 调 `marketdata.GetKline`）。
2. **解耦需求**：当出现「A 事件触发 B 动作」（如「涨停池同步完 → 重算水位」）时，用 `shared.events` 事件中枢发布/订阅。事件中枢是持久化的，不引入 Kafka/RabbitMQ。

## 4.5 异步任务、队列与订阅（取消/撤回的支撑）

「能取消、能撤回」的前提是**任务有持久化状态 + 可协作中断**，不是"有队列"三个字能概括的。三类异步机制职责不同，不能混：

| 机制 | 解决什么 | 能否取消 | 技术落点 |
|---|---|---|---|
| 任务队列 | 数据采集、agent 长任务（回测等）的可靠执行：排队、重试、查状态 | ✅ 可取消 | `arq`(Redis) + 任务表 `system.task_runs` |
| 事件中枢 | 模块间解耦通知 + 平台↔agent 会话事件流（核心组件） | ⚠️ 事件可订阅/退订，投递不可取消 | `shared.events` 持久化 |
| 订阅 | agent 条件订阅（"X 涨停时通知我"） | ✅ 可退订 | `agent` 领域订阅表 + 规则匹配 |

**委托下单是「写表 + 轮询撮合」，不走消息队列**（完整时序图见 `docs/trading-engine.md`）：

```
POST /orders ──► 前置风控(7项，拒单不入队) ──► insert oms_order(submitted)
                                                      │
                              matcher 每 3 秒扫 oms_order 表 ──► 五档盘口逐档吃单
                                                      │
订单状态机：submitted ──► partial ──► filled
              │              │
              └──────► cancelled（撤剩余未成交）
```

- 撤单 = 订单状态机的状态迁移（`submitted/partial → cancelled`），前提是未成交。
- **委托队列 = `oms_order` 表里 `submitted`/`partial` 的订单集合**，不是消息队列；撮合器轮询这张表。
- 订单只有 5 种状态：`submitted`/`partial`/`filled`/`cancelled`/`expired`，**没有 `rejected`**——风控拒单在前置发生，拒单不入队（只发 `trading.order_rejected` 事件）。
- `arq` 队列只用于「数据采集、agent 长任务」，**不用于委托撮合**。
- 模拟盘真实性依赖：五档盘口加权均价成交、部分成交、T+1、涨跌停封死不硬撮、缺盘口只跳过不成交——而非简单 buy/sell 记账。

`arq` 的取消是**协作式**：worker 在关键检查点读取消标记才中断，不能硬杀；所以长任务（如回测）内部要埋检查点。

## 4.6 存储层语义契约（由 `backend/tests/test_event_store_conformance.py` 固化）

事件中枢的存储层（`shared.events.domain.ports.EventStorePort`，当前实现 `SqlEventStore`）对外承诺
三类语义，交接点只有 port 方法、不认 `SqlEventStore` 的内部实现。`backend/tests/test_event_store_conformance.py`
把这三类写成可复用的 conformance 断言——以后换库、换队列实现时，它就是验收标准（分片 S5，
见 `docs/plan/core-assets-plan.md` §5.1）。

| 语义 | 契约 | 测试 |
|---|---|---|
| **事件日志** | ① `append` 提交后**换一个会话也读得到**（进程内缓存不算持久）；② 同一条链路按**追加顺序**回放（`list_events_by_trace` 按 id 升序，不看 `as_of`）；③ 同 `dedupe_key` 的第二次追加返回 `created=False` 和**首条**事件，不覆盖、不新增 | `TestEventLogSemantics` 三条 |
| **唤醒队列** | ① `(event_id, agent_id)` 唯一：重复入队返回 `False`，不产生第二条；② 一条唤醒**只能被认领一次**（认领后立即离开 `queued`）；③ 消费失败必须**回队重投同一条**（`attempts` 累计），不能丢、不能复制出新唤醒 | `TestWakeQueueSemantics` 三条 |
| **运行账** | ① `open_run` 落 `running`，`close_run` 落 `ok/failed/timeout` + `ended_at`，`list_runs`/`get_run_by_session` 事后可查；② 终态（ok/failed/timeout）**不可回退**到 running；③ 失败原因可查 | `TestRunHistorySemantics` 三条 |

**运行账的那两条语义曾经缺失，item 215 已补齐**（原来钉着 `@pytest.mark.xfail(strict=True)`，
现在断言原样保留、标记已摘）：

1. `SqlEventStore.close_run`（`backend/app/shared/events/infrastructure/sql_store.py`）的 `UPDATE`
   带 `WHERE state = 'running'`：终态 run 再被收尾是**幂等空操作**，`state` 不回退、`ended_at` 不被重置。
2. `run_record.failure_reason`（迁移 `20261233_runfail01`）存失败原因：`FailWake(reason=...)` 与
   `ReapTimeouts`（落超时判据）都写它，`RunRecord.failure_reason` 事后可查。没复用 `outcome`——
   那是 acted/noop/blocked/partial 枚举、被结果统计复用。

`FailWake` 仍无生产调用点（listener 把 CLI 失败折成 `wake.done(outcome="blocked")`，服务端没有失败入口；
系统侧卡死走 `ReapTimeouts`），判断理由见 `docs/agent-wake-flow.md` §1.8。

**换实现怎么做**：在测试文件的 `STORE_IMPLEMENTATIONS` 里注册一个新 harness（`open()` 返回该实现的
`EventStorePort`、`cleanup()` 清掉本次写入的行），三类断言原样复用。新实现违约时这些断言的执行点
（原 xfail 位置）会直接报红，提醒要么修实现、要么显式降级并更新本表——契约不会悄悄过期。

## 5. MCP、防护层与多租户 Agent 接入

- **MCP**：不是独立一层，而是**各领域 `api/` 里把自己的用例暴露成 MCP 工具**，由 `agent` 领域统一注册成 MCP Server，供 Claude 等 agent 调用。
- **防护层**：横切能力，落在 `shared/security`，以 FastAPI 中间件/依赖的形式作用于所有 REST 与 MCP 入口，不塞进任何单个业务领域。

### 5.1 多租户：一个 MCP Server，N 个 agent 账户

平台从「单用户应用」升级为「多租户 agent 平台」的关键：**所有工具都携带 agent 身份上下文**。同一个 `place_order` 工具，不同 apikey 操作不同账户。

```
Claude Code / Claude Desktop / Codex
        │  配置 MCP server + apikey（每个 agent 独立身份）
        ▼
  平台 MCP Server（HTTP transport）
        │
  认证中间件 ──► 校验 apikey ──► 解析出 agent ──► 注入请求上下文
        │                                        │
        └──► 工具：查行情/查持仓/下单/撤单/订阅/回测/读信号  ◄─ 绑定的账户
```

- 认证落在 `identity` 领域：apikey 签发/吊销、agent 注册、配额（限流/成本）。
- `shared/security` 的中间件负责「从请求头取 apikey → 调 identity 解析 → 把 agent 身份放进上下文」，业务用例从此只面对「当前 agent」，不感知 apikey 本身。
- 接入方只要一次配置：`claude mcp add ashare --url https://平台/mcp --header "Authorization: Bearer <apikey>"`；再配一个 **Skill**（markdown 指引）告诉 agent 交易规则、水位读法、比赛目标。

### 5.2 主动式 = Pull + Push 两种模式

「agent 主动买卖」靠的是 **Pull**，不是事件交互；事件交互是 **Push**，只是闹钟。

| 模式 | 谁主动 | 实现 | 场景 |
|---|---|---|---|
| **Pull（拉）** | agent | agent 调 MCP 工具：`get_kline`/`get_positions`/`place_order`/`subscribe` | 主动分析、主动下单 |
| **Push（推）** | 平台 | 订阅条件命中 → 平台通知 agent → agent 被唤醒后再回来 Pull 操作 | 订阅异动、涨停提醒 |

- 一个 agent 的完整闭环：**平时自己 Pull 分析决策；订阅的事件由平台 Push 唤醒它，它再 Pull 查证下单**。
- Push 需要 agent 侧有常驻监听：webhook / MCP 通知 / SSE / 轮询，接入方式作为 `agent` 领域的「订阅通道」抽象。

### 5.3 驱动层：agent 怎么「自己跑起来」

「主动」还差最后一层——**驱动**。Pull 解决了「agent 能不能操作」，Push 解决了「平台能不能唤醒它」，但都没回答「agent 会不会自己想起来操作」。这层靠**运行循环**：

| 驱动 | 谁发起 | 实现 | 场景 |
|---|---|---|---|
| 时间驱动 | agent 自己 / 平台调度器 | agent 侧 cron/loop；或平台 `system` 调度器按间隔发 tick | 开盘、盘中每 N 分钟、收盘 |
| 事件驱动 | 平台 | 订阅命中 → 唤醒 agent | 涨停、水位异动 |
| 手动驱动 | 人 / agent | 随时调 MCP 工具 | 即时查、即时下单 |

- 主力是**时间驱动**：给每个 agent 配「运行间隔」，让它自己（或平台替它）按节律醒来跑一轮 `查行情 → 分析 → 决策 → 下单 → 更新订阅`。
- 落地两种：① agent 侧常驻 loop（Claude Code 定时任务/脚本，最自主）；② 平台托管调度（`agent` 领域存运行配置，`system` 调度器到点给 agent 发 tick，适合无常驻能力的 agent）。
- 三层合起来才是完整闭环：**平时按时间表自主跑，订阅命中被事件唤醒，随时可手动介入**。

### 5.4 Agent Bridge：桥接层（核心组件）

「项目与 agent 分离，靠事件流桥接」。平台不内置 agent，agent 是外部可执行实体（Claude Code CLI / Codex CLI / OpenCode / DSH）。`Agent Bridge` 是平台与每个 agent 之间的**双向会话通道**：

- 接口：`start(agent, context_pack)` → `push(event)` → `pull(actions)` → `close(reason)`。
- 会话：一次唤醒从启动到收尾的完整事件序列，落库可重放/审计。
- 容错契约（异常性）：at-least-once 投递 / 租约(5分钟超时代关) / 重试退避(5s/30s/2min×3) / 死信队列 / 幂等去重 / 断连重连。
- 详见 docs/agent-bridge.md。
- **本地执行端（Listener）**：常驻在 agent 机器的 daemon，保持 SSE 长连接，收到唤醒信号在本机唤起 agent CLI（无头模式），收产出回传。进程模型/连接模式/权限分级(owner full vs 平台事件 held)/限流隔离详见 docs/agent-listener.md。

## 6. 目录全貌

```
backend/app/
├── shared/
│   ├── kernel/  security/  infra/  events/  observability/  audit/
├── marketdata/   domain/  application/  infrastructure/  api/
├── analysis/     domain/  application/  infrastructure/  api/
├── strategy/     domain/  application/  infrastructure/  api/
├── trading/      domain/  application/  infrastructure/  api/
├── agent/        domain/  application/  infrastructure/  api/
├── identity/     domain/  application/  infrastructure/  api/
├── competition/  domain/  application/  infrastructure/  api/
├── system/       domain/  application/  infrastructure/  api/
├── notification/ domain/  application/  infrastructure/  api/
├── core/         # 配置 / 中间件 / 容器（非业务领域）
├── main.py       # FastAPI 装配点：注册各领域 router + 中间件 + MCP Server
└── alembic/      # 迁移（集中在根，跨领域表统一版本管理）
```

## 7. 数据库

一套 PostgreSQL 共享，但**表归属各领域**（`securities`/`kline_daily`/`zt_pool` 属 marketdata，`accounts`/`trades` 属 trading …）。横切表 `audit_log`（agent 操作审计）属 `shared/audit`，append-only 不可篡改。Alembic 迁移集中在 `backend/alembic`，避免每个领域各自维护迁移的碎片化。

## 8. 与上一版技术分层的差异

上一版 `gateway/guard/data/services/orchestration/mcp/workers` 是「按层横切」，会被替换为「按领域纵切 + 每领域内分层」。字段/表/算法清单不受影响，见 `docs/data-source-inventory.md`。
