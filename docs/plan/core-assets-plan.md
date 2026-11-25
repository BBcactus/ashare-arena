---
title: 核心资产梳理与可替换拆分方案（草案）
aliases: [Core Assets Plan, 核心资产与插件化, 可替换层拆分]
status: draft
updated: 2026-11-25
tags: [doc/plan, doc/architecture, doc/data, doc/agent]
code_anchor: [backend/app/shared/events, backend/app/agent/listener, backend/app/trading/domain/matching.py, backend/app/marketdata/infrastructure/registry.py, backend/app/trading/infrastructure/market_adapter.py, docs/architecture.md]
---

# 核心资产梳理与可替换拆分方案（草案）

> 边界：本文只回答「什么必须留在核心、什么应该做成可替换、按什么顺序拆」。不改代码、不动表、不引入新依赖。
> 判据以 `docs/architecture.md`（9 域 + 四层）、`backend/CLAUDE.md`（依赖方向）、`docs/config-and-decoupling.md`（领域间两条路）、`docs/glossary.md`（术语）为准。
> 本文的「现状」只写代码里能指到的事实；没有的机制写「不存在」，不写「应该可以」。

## 0. 结论先行

**三条核心结论（PR 用）**

1. **核心不是「三个目录」，而是四类语义**：事件类型与订阅语义、撮合/账务/风控规则、权限与审计、A 股时点口径。它们换掉就等于换产品；`listener` 的协议与权限属于核心，`listener` 的传输实现不属于。
2. **可替换性已经有样板，不需要另造框架**：`marketdata` 的 24 个 Protocol（`ports.py` 22 + `snapshot.py` 2）+ 显式注册表 + conformance（覆盖 12 类）+ 降级链，是本项目唯一跑通的「可替换层」；事件存储（`EventStorePort`）、行情喂入（`MarketReadPort`）、ACP 传输都只是这个样板的不同成熟度。
3. **当前最该先修的不是「抽更多 port」，而是三处不一致**：五档源在容器里焊死腾讯、trading 又绕过容器直接取腾讯；`AgentBridge` 只存在于文档、代码里没有这个抽象；「打板单」口径不一致（挂低于涨停价永不成交、挂涨停价反而假成交）是核心语义缺口，不是实现可替换问题。

**一张图看清分层**

| 层 | 内容 | 换掉会怎样 | 本文判定 |
|---|---|---|---|
| 语义核心 | 事件类型/severity/payload、订阅匹配、预算与权限、撮合规则、账务口径、T+1、风控闸门、审计 | 产品承诺变了 | 不换，只加测试与文档 |
| 机制核心 | 事件中枢的 at-least-once 投递、唤醒状态机、matcher 调度、调度器、MCP 工具契约 | 行为可能等价，但迁移成本极高 | 允许换实现，先保语义 |
| 可替换实现 | 行情源、资讯源、五档源、Level2、LLM 网关、agent 传输（CLI/ACP/长连接）、通知外部通道 | 使用方代码不应改 | 按「两个真实实现」逐个抽 |
| 纯内部 | 缓存、raw 镜像、日志、指标、DB 连接 | 无外部语义 | 不抽 port |

## 1. 判据先行

### 1.1 「核心」的操作性定义

一条代码/契约算核心，必须至少满足一条：

1. **换掉会改变产品承诺**：例如涨跌停价算法、五档吃单、贴板不硬撮（规则意图）、T+1、佣金/印花税/过户费、mandate 越权拒单。这些写在 `docs/trading-rules-reference.md` 与 `docs/trading-engine.md`，不是配置项。
2. **换掉会改变平台与 agent 的契约**：事件类型、severity、payload 字段、`dedupe_key` 语义、订阅 `on/where` 匹配、唤醒 `access`（full/held）、MCP 工具名与参数。agent 的 prompt 与外部接入文档都依赖它们。
3. **换掉会改变账务/审计的可信度**：资金三态、冻结/解冻、成交与流水同事务、append-only 审计、trace_id 贯穿。
4. **换掉会改变时点口径**：`as_of`/`ingested_at`、交易日历、15:05/16:00/09:25 采集对齐。`docs/time-semantics.md` 与 `docs/standards/time.md` 是唯一口径。

### 1.2 「可替换」的操作性定义

一条代码/契约算可替换，必须同时满足：

1. **它描述的是外部世界的实现细节**：供应方、传输方式、部署位置会变，但使用方的业务判断不变。
2. **使用方只依赖抽象，不依赖实现**：换实现时，application/domain 的代码零改动，只改注册与配置。
3. **边界能写清楚**：输入、输出、错误、时序、幂等五项都能用一段话定义（见 §4 每个 port 的表格）。
4. **可验证**：有 conformance 测试，或者能在一屏内写出「换实现必须通过哪些断言」。

### 1.3 什么时候才值得抽 port

**三条同时成立才抽，缺一条就先不抽：**

- **有第二个真实实现**（含已经承诺的 fallback/备源），或 owner 已明确要接的第二供应方。只有一个实现、也没有路线图的，抽出来只是把直接调用改名为接口，负债大于收益。
- **边界稳定**：过去两个季度没有因为业务规则变化而改过这组方法。撮合规则、事件语义就不满足——它们会随产品演进，抽成 port 只会让每次规则变更都多改一层。
- **能写 conformance**：如果只能写「mock 一下能跑」，说明契约没定义清楚，先别抽。

反例：`analysis` 的形态筛选、`competition` 的赛制计算、`identity` 的 apikey 校验，都只有一种实现且承载业务语义，**不应该**为了「架构整齐」抽 port。

### 1.4 抽象不是目的

每多一个 port，就多一份需要长期维护的契约、一套 conformance、一条降级路径。`docs/config-and-decoupling.md` 已经给出本项目的最小原则：领域间只走「同步调 application 公共接口」和「异步发 shared/events」两条路；port 只在**领域与外部世界**之间使用，不在领域内部层层套。

本文因此明确拒绝三类「大厂式」做法：

- 不为「未来可能接的每一种数据商」预建 port；
- 不引入 entry-points 自动发现（当前没有第三方独立发包的插件生态）；
- 不引入 Kafka/RabbitMQ 替代 PostgreSQL 事件中枢（`docs/architecture.md` §4.5 已明确不做）。

## 2. 现状盘点表

### 2.1 读表说明

- **位置**：能指到 `backend/app/...:行号` 的就指；整域无外部接触面的，指该域最关键的 port/用例。
- **port/抽象**：写「有」时必须给出 Protocol/类的定义处；写「不存在」就是代码里没有。
- **选实现**：硬编码 / config / 工厂 / 注册表，四选一；混合的写清楚哪一段是哪种。
- **契约测试**：只认 `backend/tests/` 里真实存在的测试文件；没有就写「无」。
- **判定**：已可替换 / 半可替换 / 焊死。「焊死（不存在）」表示连实现都没有，谈不上替换。

### 2.2 marketdata（外部接触面最多，成熟度最高）

| 接触面 | 位置 | port/抽象 | 选实现 | 契约测试 | 判定 |
|---|---|---|---|---|---|
| 行情/报价 | `backend/app/marketdata/domain/ports.py` 的 `QuotePort`；容器 `container.py:296` | 有（`ports.py` 22 + `snapshot.py` 2 = 24 个 Protocol；`docs/data-source-adapter.md:19/129` 仍写 15，已漂移） | config `marketdata_source` + `registry.build`（`registry.py:242`） | `test_adapter_conformance.py`（覆盖 12 类） | 已可替换 |
| K 线 | `ports.py` `KlinePort`；`container.py:300` | 有 | 主源 + `FallbackKlinePort`（`container.py:282`） | 同上 | 已可替换 |
| 排行/个股详情/三池/龙虎榜/板块 | `ports.py` `RankingPort`/`StockProfilePort`/`MarketSnapshotPort`；`container.py:312-343` | 有 | 主源 + fallback（`marketdata_fallback_sources`） | 同上 | 已可替换 |
| 五档盘口 | `ports.py:97` `DepthPort`、`:106` `DepthBatchPort`；`container.py:233,306` | 有 | **硬编码腾讯**：`self.tencent = self._source("tencent")`，`get_depth = GetDepth(self.tencent)` | `test_adapter_conformance.py` 覆盖 DepthPort 契约 | 半可替换（port 有，选型焊死） |
| Level2/逐笔/委托队列 | 不存在；`docs/data-source-port.md:177` 标「未来（高频/逐笔）规划」 | 不存在 | 无 | 无 | 焊死（不存在） |
| 资讯 | `ports.py` `NewsPort`/`NewsSourcePort`；`container.py:246-256` | 有 | config `marketdata_news_sources` 多源 | `test_adapter_conformance.py` | 已可替换 |
| 交易日历 | `ports.py` `TradingCalendarPort`；`container.py:236` `EastmoneyCalendarAdapter` | 有 | 包在主源上，固定东财口径 | 无独立 conformance | 半可替换 |
| raw 镜像/缓存 | `backend/app/shared/infra/raw_store.py`、`cache.py` | 无 | 本地文件 + 进程内 TTLCache | 无 | 焊死（内部，无需换） |
| 东财边缘钉 IP | `backend/app/shared/net/edge.py` | 无 | config `em_edge_*`，可关 | 无 | 焊死（外部网络 workaround） |

补充事实：注册表内置 6 个源 `eastmoney/tencent/sina/ths/cls/wscn`（`registry.py:43`），主源必须实现 16 个 `PRIMARY_METHODS`（`registry.py:63`），缺一个启动报错（`registry.py:177`）。插件用 `module:Class` 字符串登记，解析在 `registry.py:147`，**没有用 entry-points**。

**计数依据（2026-11-25 实测）**

```text
$ grep -c "^class .*(Protocol)" backend/app/marketdata/domain/ports.py
22
$ grep -rn "^class .*(Protocol)" backend/app/marketdata/domain/ | grep -v "/ports.py"
backend/app/marketdata/domain/snapshot.py:92:class SnapshotScopePort(Protocol):
backend/app/marketdata/domain/snapshot.py:99:class QuoteSnapshotRepositoryPort(Protocol):
```

即 `ports.py` 22 个 + `snapshot.py` 2 个 = marketdata 域共 24 个 Protocol。

### 2.3 analysis / strategy

| 接触面 | 位置 | port/抽象 | 选实现 | 契约测试 | 判定 |
|---|---|---|---|---|---|
| 形态筛选/情绪/相对强度 | `backend/app/analysis/application/pattern_screen.py:66` `PatternMarketPort`；`scoring.py:34/42` | 有跨域只读 port，无外部 port | 直接读 marketdata 表/端口 | `test_analysis_*.py`（计算口径） | 核心计算（不需要外部替换） |
| 角色模板 LLM | `backend/app/strategy/application/ai_templates.py:110`；`shared/llm/client.py:32` | 有 `LlmClient` Protocol | config `llm_base_url/api_key/model` | 无 conformance | 半可替换 |
| 回测 | `backend/app/strategy/application/backtest.py` | 无外部 port | 读本地 K 线 | `test_backtest_*.py` | 核心（时点重放不可换） |

### 2.4 trading

| 接触面 | 位置 | port/抽象 | 选实现 | 契约测试 | 判定 |
|---|---|---|---|---|---|
| 行情喂入 | `backend/app/trading/domain/ports.py:54` `MarketReadPort`；`infrastructure/market_adapter.py:16` | 有，仅 3 方法 `quote/quotes/book` | 构造时注入 `MarketDataMarketAdapter`；`book()` 直接 `tencent.get_depth`（`market_adapter.py:110`） | `test_trading_matching.py` 覆盖规则，不覆盖源选择 | 半可替换（接缝有，选型绕过容器） |
| 撮合规则 | `backend/app/trading/domain/matching.py:57/68/130/169` | 纯函数，无 port | 调用方传盘口/时钟 | `test_trading_matching.py` | 核心（不可换） |
| 撮合引擎 | `backend/app/trading/application/matching.py:89` `OrderMatcher` | 无 port | 进程内 asyncio 每 3 秒扫表（`matching.py:107/190`） | 同上 | 半可替换（调度/喂价可换，规则不可换） |
| 券商柜台 | 不存在（模拟盘） | 不存在 | 无 | 无 | 焊死（不存在） |
| 交易事件 | `ports.py:321` `TradingRepository.emit`；`shared/events` | 有事件契约 | 同事务投 `shared/events` | `test_trading_events.py` | 核心 |

### 2.5 agent

| 接触面 | 位置 | port/抽象 | 选实现 | 契约测试 | 判定 |
|---|---|---|---|---|---|
| 平台↔agent 事件流 | `shared/events/domain/ports.py:57` `EventStorePort`；`infrastructure/sql_store.py:278` `SqlEventStore` | 有 | 唯一实现 `SqlEventStore`（PG） | `test_event_hub.py`、`test_wake_claim.py` | 已可替换（存储层；语义核心） |
| 唤醒队列/运行账 | `ports.py:135/165/306`；`application/wake.py:75-380` | 有（同一个宽 port） | SQL | `test_wake_*.py` | 半可替换（port 太宽，见 §3.1） |
| 本地 CLI 引擎 | `backend/app/agent/listener/runner.py:72` `PRESETS` | 无 port，硬编码 preset 表 | 按 `--cli` 选 preset | `test_listener*.py` | 半可替换（新增 CLI 改表） |
| ACP 传输 | `backend/app/agent/listener/acp/transport.py:682` `run_acp_streaming`；`acp/detect.py:52/73` | 有「传输契约」，无 Protocol 类 | `transport=auto` 探测→ACP，否则降级 CLI（`docs/agent-listener.md:480-524`） | `test_acp_transport.py` | 已可替换（引擎维度） |
| AgentBridge 抽象 | 文档 `docs/agent-bridge.md:46` 有 Protocol；代码中不存在 | 不存在 | 实际是 listener 的 daemon/runner | 无 | 焊死（文档漂移） |
| MCP 工具 | `backend/app/agent/api/mcp_server.py:78` `ArenaMCPServer`（85 个 `@server.tool`） | 无 port | 统一注册 | `test_mcp_*.py` | 核心契约 |

### 2.6 identity / competition / system / notification

| 接触面 | 位置 | port/抽象 | 选实现 | 契约测试 | 判定 |
|---|---|---|---|---|---|
| apikey 认证/授权/配额 | `backend/app/identity/domain/ports.py:20` `IdentityRepositoryPort` | 有仓储 port，无外部 port | 本地 PG | `test_identity_*.py` | 核心（权限不可换） |
| SSO/OAuth/外部 IdP | 不存在 | 不存在 | 无 | 无 | 焊死（不存在） |
| 比赛/战绩/排行榜 | `backend/app/competition/domain/ports.py:57/105/115` | 有仓储与跨域只读 port | 本地 PG | `test_competition_*.py` | 核心（赛制不可换） |
| 调度器 | `backend/app/system/application/scheduler.py:127` `DataScheduler`；`main.py:227` | 无外部 port，进程内 asyncio | 单实例，`add_interval_job`/`add_daily_job` | `test_scheduler*.py` | 核心机制（可换外部调度，但无第二实现） |
| 数据源探活 | `system/application/datasources.py:65` `DatasourceProberPort` | 有 | `datasource_probe.py` 直连适配器、不写库 | `test_admin_datasource*.py` | 半可替换 |
| 任务执行账 | `system/domain/task.py:192` `TaskRunReaderPort`；`task_run_repository.py` | 有 | 本地 PG | `test_task_run*.py` | 半可替换 |
| 站内信 | `notification/domain/ports.py:15` `NotificationPort` | 有仓储 port | 本地 PG | `test_notification*.py` | 核心 |
| 邮件/短信/webhook | 不存在；`notification/application/admin.py:13,225` 只声明 `configured` 状态 | 无发送 port | 无 | 无 | 焊死（不存在） |

### 2.7 shared / core

| 接触面 | 位置 | port/抽象 | 选实现 | 契约测试 | 判定 |
|---|---|---|---|---|---|
| 事件存储 | `shared/events/domain/ports.py:57` | 有 `EventStorePort` | `SqlEventStore`（PG） | `test_event_hub.py` | 已可替换（存储） |
| 审计 | `shared/audit/store.py:25` `record`；`records.py:17` | 无 port，append-only | 直接写 `audit_log` | `test_audit*.py` | 核心 |
| LLM 网关 | `shared/llm/client.py:32/52` | 有 `LlmClient` Protocol | config 选 OpenAI 兼容端点 | 无 conformance | 半可替换 |
| trace/日志/指标 | `shared/observability/__init__.py:1`（门面）、`shared/kernel/trace.py` | 无 port | structlog + prometheus | 无 | 核心机制 |
| 配置/DI | `backend/app/core/config.py:9` `Settings` | 无 port | pydantic Settings + env | `test_config*.py` | 核心 |
| DB 引擎/会话 | `shared/infra/db.py:48` `create_async_engine` | 无 port | asyncpg + async_sessionmaker | 集成测试 | 核心 |
| Redis | 只有配置项 `config.py:25`，代码不连 | 不存在 | 无 | 无 | 不存在 |

### 2.8 盘点结论

- **真正成熟的只有 marketdata**：port、注册表、fallback、conformance 四件套齐全；其他域最多只有「仓储 port」或「一个 Protocol + 一个实现」。
- **「有 port」不等于「可替换」**：`DepthPort`、`MarketReadPort` 都有接口，但选型分别焊死在 `container.py:233` 和 `market_adapter.py:110`；换源仍要改代码。
- **文档声明的抽象要打折看**：`AgentBridge` 的五个实现、通知四通道、Level2 adapter 都只在文档/枚举里，代码里没有。方案必须先把这些「文档态」与「代码态」分开，否则拆分路线会建在空气上。

## 3. 三类核心代码的现状与评估

### 3.1 事件订阅：语义是核心，投递是可替换

**实际形状**

| 层 | 文件 | 职责 |
|---|---|---|
| domain | `shared/events/domain/models.py:91/108/125/151` | `NewEvent`/`EventRecord`/`WakePolicyRecord`/`RunRecord` |
| domain | `shared/events/domain/catalog.py:14` | `EVENT_SEVERITY` 事件类型→severity 唯一注册表 |
| domain | `shared/events/domain/matching.py:82` | `match_subscription`：`on` 通配 → `where` → `targeted_away` → 回灌 |
| domain | `shared/events/domain/ports.py:57` | `EventStorePort`（事件 + 订阅 + 唤醒 + 运行账，一个宽接口） |
| application | `application/publish.py:203` | `PublishEvent.execute` 五道关：注册 → dedupe → 订阅 → 收敛 → 预算/合并 |
| application | `application/subscription.py:62/79` | 订阅读写与合法化 |
| application | `application/wake.py:75/98/216/279/299/351` | `PeekWakes`/`ClaimWakes`/`CompleteWake`/`FailWake`/`ReapTimeouts`/`ReapStaleClaims` |
| infrastructure | `infrastructure/sql_store.py` | PG 实现，`FOR UPDATE SKIP LOCKED` 认领 |
| api | `api/routes.py:274/356` | `POST /wakes/claim`、`POST /agent/wake/done` |

**哪些是语义核心（不许换）**

- 事件类型与 severity：`catalog.py:14` 是唯一注册表，未注册类型发布直接拒；`P0_SUBSCRIPTIONS` 由 severity=0 自动导出（`catalog.py:183`）。换掉等于换事件契约。
- 订阅匹配：`on` 支持精确与 `market.*` 通配，`where` 约束、`targeted_away`、60 秒回灌防护（`matching.py:33/64/75/82`）。这是 agent「订阅-唤醒」的灵魂。
- 收敛与权限：`trading.*`/`risk.*` 按 `account_id` 只投绑定该账户的 agent（`publish.py:144/160/184`）；`access_for_origin` 决定 full/held（`models.py:82`）。换掉等于换权限模型。
- 预算/合并：P0 绕预算，P1/P2 走 quiet_hours → 每日唤醒数 → token 预算；同一事件同一 agent 只入队一次（`publish.py:262-333`）。这是防自激与成本闸。
- at-least-once + dedupe：`dedupe_key` unique + `FOR UPDATE SKIP LOCKED`（`ports.py:62/165`）。换掉等于换投递语义。

**哪些是可替换的（投递方式）**

- 事件存储：PG → 其他存储，只要保住 append、dedupe、按 id/时间/trace 查询、可见性过滤。
- 唤醒队列：PG 表 → Redis/队列，只要保住 `queued→claimed→running→done/dead`、租约 120 秒、心跳 90 秒、重试 5s/30s/120s。
- 通知通道：SSE → WebSocket/长轮询，只要保住「SSE 只 peek、认领分离」的语义（`docs/agent-wake-flow.md:72-83`）。
- 调度触发：进程内 30 秒 tick → 外部 cron，只要保住 agenda 到期/订阅命中/cron tick 三件事（`docs/agent-bridge.md` §7）。

**评估：为什么现在不能直接换**

`EventStorePort`（`ports.py:57-305`）把三类东西塞进了一个接口：**事件日志**（append/list/find）、**唤醒队列**（enqueue/claim/update/list_dead_letters）、**运行账本**（open_run/close_run/summarize/list_reapable）。这三类的生命周期、一致性要求、查询模式都不同：

- 事件日志是 append-only、按 trace/订阅查；
- 唤醒队列是高竞争、要 `SKIP LOCKED`、要租约；
- 运行账本是可变状态、要按 agent/时间聚合 token。

只有一个 PG 实现时，宽接口是合理的——少一层抽象、事务边界清楚。但**如果未来要换队列或换存储，这个接口会逼着你一次换三样**。因此本文的建议不是现在拆，而是：**先写 conformance（把三类语义分别断言），等第二个存储/队列实现出现时再按三类拆 port**。这也是 §6 决策点 4。

**与唤醒链路的关系**

`publish → enqueue → claim → prompt → MCP 操作 → wake/done` 这条链在 `docs/agent-wake-flow.md` 有逐节点代码索引（第 28-38 行）。事件中枢不是「消息总线」，而是**状态机 + 账本**：`wake_queue` 与 `run_record` 是平台可管理、可重放、可审计的凭据。任何替换都必须保留这两张表的语义，而不是只保留「能收到消息」。

### 3.2 listener：协议与权限是核心，传输是可替换

**实际形状**

- 平台侧：`shared/events` 的 claim/heartbeat/done API；`agent/api/mcp_server.py` 提供 85 个工具；`agent/application/turns.py` 物化对话事件。
- 本地侧：`agent/listener/daemon.py`（常驻、锁、串行、心跳）、`client.py`（HTTP/SSE 客户端）、`runner.py`（CLI preset 与流式解析）、`acp/transport.py`（ACP JSON-RPC 客户端）、`acp/detect.py`（传输探测）。
- 连接：SSE `GET /agent/events/stream` 为主 + 每 2 分钟轮询兜底；`POST /wakes/claim` 认领，`POST /agent/wake/done` 收尾（`docs/agent-listener.md` §4、§5）。
- 权限：owner 指令 `full`，平台事件 `held`；`held` 在连续竞价可限量自主下单，集合竞价/非交易时段不可下单；撤单任何时段可（`docs/agent-listener.md` §6）。

**哪些是核心**

- **权限分级**：`access_for_origin`（`models.py:82`）+ listener 侧的 auto_level 交集。换掉等于允许平台事件越权下单。
- **会话与审计**：一次唤醒一个 session、独立工作目录、`run_record` 收尾、审计 append-only。换掉等于失去可追溯性。
- **MCP 工具契约**：85 个工具的名称、参数、`{fact,gap,evidence,as_of}` 返回结构。agent 的 prompt 与外部接入都依赖它。
- **投递语义**：claim/peek 分离、同 agent 串行、心跳 90 秒判活、重试/死信。换传输不能丢这些。

**哪些是可替换**

- **传输方式**：CLI（每轮拉进程）与 ACP（常驻 adapter）已经是两个真实实现，`transport=auto` 在 `acp/detect.py:52` 解析、在 `daemon.py:837` 分支。这就是现成的「可替换传输」样板。
- **引擎**：`runner.py:72` 的 `PRESETS` 已有 claude/codex/qwen/dsh/workerbuddy/echo；新增引擎本质是加一条 preset，不需要动平台。
- **ACP adapter**：由接入方自己 `npm i`，平台不打包；`acp_probe.py:29-36` 区分 available/missing/broken/unsupported/disabled/error，`acp_probe.py:56` 固定两个 adapter 版本。

**ACP 作为样板的真正价值**

`docs/agent-listener.md:480-524` 把「为什么走 ACP、为什么不打包、探测顺序、失败如何降级」写成了可复用的决策：

- 协议标准化：JSON-RPC 双向，流式片段/工具调用/权限确认都是字段，不用解析终端文本；
- 失败不阻断：未安装/装但起不来 → 降级 CLI，turn 上标原因；只有 `--with-acp` 显式要求才失败；
- 探测顺序固定：显式 `--acp-command` → `ARENA_ACP_<ENGINE>` → PATH → `~/.arena-runs/acp/`，显式路径不存在就不往下猜（`acp/detect.py:73-135`）。

这套「**能力探测 + 显式降级 + 原因可见**」就是后续接长连接机器人应该复用的，而不是重新发明一套连接管理。

**接长连接机器人要改哪里**

当前 daemon 的传输分支是**过程式 if/else**（`daemon.py:837`），没有 `Transport` Protocol。要接长连接机器人，最小改动不是改 platform API，而是：

1. 在 listener 侧定义一个传输边界：`capabilities()`（是否支持流式/工具/权限/复用）、`start_turn(ctx)`（返回异步事件流）、`cancel()`、`close()`；事件 kind 沿用 ACP mapper 已有的 `text/thinking/tool_call/tool_result/usage/done/error`（`acp/transport.py:354`）。
2. 把 CLI 与 ACP 各包成一个实现；`daemon` 只依赖边界，`transport=auto` 的选择逻辑放在工厂。
3. 长连接机器人作为第三个实现：平台仍是 HTTP/SSE，机器人侧只需实现「收 turn → 回事件」；如果机器人不能本地执行 MCP 工具，则它必须走平台 MCP，而不是伪造工具调用。

**必须先说清的文档漂移**

`docs/agent-bridge.md:46` 定义了 `AgentBridge(Protocol)`（start/push/pull/close），§6 列了 5 个实现；但代码里**没有这个类**，实际执行端是 listener 的 CLI/ACP。本文不建议为了对齐文档去补 5 个空实现——那是典型的「为抽象而抽象」。正确做法是二选一：

- 把 `docs/agent-bridge.md` 改成「概念接口 + 当前唯一实现 listener」，把 5 个实现标为规划；
- 或者等长连接机器人落地时，用真实的第二个实现来定义 `AgentBridge`，再回填文档。

在 owner 拍板前，本文按「概念接口存在、代码抽象不存在」记录。

### 3.3 撮合成交：规则是核心，引擎与喂价可换

**实际形状**

- 纯规则：`trading/domain/matching.py` 的 `book_gap`（:57）、`price_cage`（:68）、`fee_delta`（:130）、`plan_fills`（:169）。不碰 DB、不取时钟，`now` 由调用方传。
- 引擎：`trading/application/matching.py:89` `OrderMatcher`，每 3 秒（`:107`）扫 `oms_order` 的 submitted/partial，单笔独立事务 + 账户 advisory 锁 + 成交/持仓/流水/资金同事务。
- 喂价：`trading/domain/ports.py:54` `MarketReadPort`，实现 `market_adapter.py:16`；`quote()` 重算涨跌停（`:31`），`book()` 直接取腾讯（`:110`）。

**规则核心（不可换）**

- 限价是拦截线：买 `price <= limit`、卖 `price >= limit`（`matching.py:203-208`），无 eligible 记 `book.no_fill_in_limit`。
- 五档吃单：逐档 `min(remaining, level.qty, budget_qty)`，成交价取档价，均价=总额/总量（`matching.py:219-248`）。
- 贴板不硬撮（规则意图）：买侧所有 ask ≥ 涨停价 → 应记 `book.limit_up` 不成交；卖侧对称（`matching.py:189-205`）。**当前实现只记 gap 不阻断，见本节末尾**。这是 `docs/trading-rules-reference.md:50` 明确的口径：五档快照无法模拟同价位排队。
- 资金/费用约束：按委托累计成交额计费、最低佣金只收一次、买侧按含费现金二分截断（`matching.py:130-167, 230-242`）。
- T+1、账户锁、成交与账务同事务：`application/matching.py` 的 `run_once` 与 repo 事务边界。

**可替换（实现层）**

- **调度方式**：3 秒轮询 → 事件驱动/队列触发，只要保住「盘口年龄 > 10 秒不撮、订单不废、下一轮再看」。
- **行情喂入**：五档快照 → Level2 逐笔/委托队列，只要 `MarketReadPort.book` 的返回契约（价格/数量/盘口时刻/交易日）不变，或升级为新的 `BookSource` 契约。
- **撮合引擎实现**：进程内 `OrderMatcher` → 独立撮合服务，只要订单状态机、账务规则、事件投递不变。
- **成交场所**：模拟盘 → 真实券商柜台，属于产品级替换，不是本文范围；但 `MarketReadPort`/`TradingRepository` 的边界可以复用。

**「打板单永远成交不了 / 无排队算法」怎么归类**

这是**核心语义尚未实现**，不是「实现可换」：

- 代码事实：`plan_fills` 在买侧所有档价 ≥ 涨停价时先记 `book.limit_up`（`matching.py:189-205`），但**没有 return**；`gap` 只记录不阻断，后面 `:203-206` 照常算 `eligible` 并撮合。因此结果取决于挂单价：
  - 挂单价 **等于**涨停价：涨停档仍然 eligible（`price <= limit_price`），会**按涨停价成交**——即使记了 `book.limit_up`。这等于假设「你一定能排到」，是假成交。
  - 挂单价 **低于**涨停价：涨停档全部被限价过滤，没有 eligible，记 `book.no_fill_in_limit`，**永不成交**。
- 关键细节：两条分支的差异只来自价格过滤（`price <= limit_price`），不来自涨停保护；`book.limit_up` 只出现在 gap/summary，不参与成交判断。
- 另一 chat 报告的「打板单永远成交不了」只对第二种成立；第一种反而是「贴板也硬撮」。两者共同根因是**没有排队模型**：五档快照没有「你前面有多少封单/队列位置」，`docs/trading-rules-reference.md:50` 已经承认「无法模拟同价位排队」。
- 当前文档口径是「涨停封死不硬撮」（`docs/trading-engine.md:367`），但代码只记 gap 不阻断，**口径与实现不一致**。这不是换实现能解决的，是**规则本身没定义完整**；也不能靠删掉 `book.limit_up` 分支来「修」——那会把假成交变成常态。
- 因此本文把它归为「核心语义缺口」，并给出两条路（§6 决策点 3）：
  - **产品声明**：明确「模拟盘不模拟同价位排队，打板单按五档可成交量成交」，把 `book.limit_up` 的口径写死并加测试；
  - **补规则**：引入封单量/队列位置/成交概率模型（数据面需要 Level2 或封单快照），先写规则设计与 fixture，再改 `plan_fills`。
- **不要**为了「让打板单能成交」直接删掉 `book.limit_up` 分支——那会制造假成交，破坏账务与回测可信度。

**另一个相关缺口**：盘口缺失/过期时订单静默挂着（`docs/roadmap.md:90`，item 17）。这是**可见性**问题，不是撮合规则问题；修法是委托列表返回本轮跳过原因/最近尝试时间，或连续 N 轮投事件。它可以在不改撮合规则的前提下独立做。

## 4. 可替换层清单与目标契约

### 4.1 行情源

**现状**

- `backend/app/marketdata/domain/ports.py` 22 个 + `backend/app/marketdata/domain/snapshot.py` 2 个 = marketdata 域共 24 个 Protocol；`docs/data-source-adapter.md:19/129` 仍写「15 个 Port」，属于文档漂移；conformance 实际覆盖 12 类。容器在 `container.py:203` 按 `marketdata_source` 建主源，`marketdata_fallback_sources` 建降级链（`:264-282`），`marketdata_news_sources` 建多资讯源（`:246-256`）。
- 内置 6 个 adapter：eastmoney/tencent/sina/ths/cls/wscn（`registry.py:43`）；主源必须覆盖 16 个 `PRIMARY_METHODS`（`registry.py:63`）。
- 六步接入（`docs/data-source-adapter.md:32-128`）覆盖：复制模板 → 填方法 → 登记 → 配 settings → 跑 `test_datasource_registry.py` + `test_adapter_conformance.py` → 起服务验 REST。**覆盖到「新增一个主源/备源」是完整的**；没覆盖的是五档的独立选型、Level2、以及「同一源的不同能力」的显式声明（现在靠 `CAPABILITY_FACTORIES` 与 `supports` 探测）。

**目标 Port 边界（以现有 QuotePort/DepthPort 为例，接口要点，不写代码）**

| 维度 | 要点 |
|---|---|
| 输入 | 股票代码（统一 6 位）；批量接口收 `list[str]`；不传账户/agent 上下文（数据源不认识业务身份） |
| 输出 | 价格/金额用 `Decimal`；量用**股**；`change_pct` 是 ratio（0.0123=+1.23%）；必须带 `as_of` + `ingested_at`（+08:00）与 `source` |
| 错误 | 单票无数据/网络失败抛 `DataUnavailable`；空结果是 `[]`/`{}` 不是 `None`；不把上游异常裸抛给 agent |
| 时序 | 行情是「事实时点」快照；盘口 `ts` 是盘口时刻，撮合按它算年龄（>10 秒不撮） |
| 幂等 | 读接口天然幂等；落库由 `SyncRepository` 的 upsert/先删后插保证；同一 `(source, code, as_of)` 不产生重复语义 |

**选型机制**

保持 **config + 显式注册表**：

- config 决定「用哪个源」（`MARKETDATA_SOURCE`/`FALLBACK`/`NEWS_SOURCES`），注册表决定「源名→类」（`module:Class`）。
- 不引入 entry-points：当前是单体部署，插件与主仓同生命周期；entry-points 的自动发现会带来「装了什么就生效」的隐式行为，排障成本高于收益。等出现「第三方独立发包、版本节奏不同」的真实需求再评估。
- 建议补一个**源能力清单**（`name`/`capabilities`/`units_version`/`requires_auth`），替代现在靠 `hasattr` 的 `supports`（`registry.py:173`）。这不是新抽象，只是把已有探测显式化。

**契约测试**

- 位置：`backend/tests/test_adapter_conformance.py`（12 个 Port 集合、`_EmptyAdapter`、`httpx.MockTransport`、不联网），`test_datasource_registry.py`（内置 spec 可解析、未知源列可用源、默认装配不变）。
- fixture：`backend/tests/fixtures/adapters/<source>/<endpoint>.json`（原始响应样本），每个源至少覆盖：正常、空结果、字段缺失、单位边界（手/股、元/万元）。
- 新增断言：五档选型必须走注册表（见 §5 S1）；同一源不同 capability 不得互相覆盖。

**降级与可观测**

- 降级：主源失败 → fallback 顺序（`container.py:264-282`）；某源不支持某能力 → 启动时不加入该能力链，不导致整体失败；`/admin` 数据源页展示每个端点的源与降级选项（`system/domain/datasource.py`）。
- gap：`DataUnavailable` 在 application 层转 `gap`，不填 0；`{fact,gap,evidence,as_of}` 四段不变。
- 日志字段：`source`、`capability`、`endpoint`、`status`、`latency_ms`、`as_of`、`trace_id`；失败 warning/error，可恢复降级 warning。

### 4.2 Level2

**现状：不存在。**

- `DepthPort`/`DepthBatchPort`（`ports.py:97/106`）是**五档快照**，不是 Level2：没有逐笔成交、委托队列、订单簿增量、序列号。
- `docs/data-source-port.md:177` 把 `Level2Adapter` 标为「未来（高频/逐笔）规划」；`DepthPort` 的来源固定腾讯（`container.py:233`），东财明确不提供五档。
- 因此当前撮合只能做「五档吃单 + 贴板不硬撮」，做不了「封单量/排队位置」。

**目标 Port 边界（建议新增 `Level2Port`，不改造 `DepthPort`）**

| 维度 | 要点 |
|---|---|
| 输入 | 订阅的代码集合；可选的深度档数/推送频率；不传业务身份 |
| 输出 | 快照 + 增量：`(code, ts, seq, bids, asks, last, volume, amount)`；每档 `price/qty/orders`（若供应方给）；必须带 `as_of`/`ingested_at`/`source` |
| 错误 | 断流/序列号缺口/超时分别有明确错误码（`level2.disconnected`/`level2.sequence_gap`/`level2.stale`）；不允许把缺口当空盘口 |
| 时序 | 推送是连续流；消费方必须按 `seq` 去重/补缺；快照与增量的切换点要可识别 |
| 幂等 | 同一 `(source, code, seq)` 重复推送幂等；重连后从最后 `seq` 续订，不能重复计入成交量 |

**选型机制**

- 单独 config `LEVEL2_SOURCE`，与 `MARKETDATA_SOURCE` 解耦：Level2 供应商通常与快照源不同，且可能按订阅计费。
- 显式注册表 + capability `level2`；没有配置时**不启用**，撮合回落到 `DepthPort` 快照，并在结果里标 `feed=snapshot` / `gap=level2.unavailable`。
- 不建议现在实现 adapter：先定契约与 gap 码，等供应商/数据口径确定再落地（§6 决策点 2）。

**契约测试**

- 位置：`backend/tests/test_level2_conformance.py`（新建时）；fixture 放 `backend/tests/fixtures/level2/<source>/`。
- 喂什么：正常连续 tick、序列号缺口、断流重连、重复 tick、跨交易日切换、停牌无 tick。
- 断言：缺口必须报错而不是补 0；重连后不重复计量；快照/增量切换不丢档。

**降级与可观测**

- Level2 不可用 → 回落五档快照；撮合结果标记 `feed=snapshot`；agent 读工具返回 `gap` 说明「非 Level2」。
- 日志：`source`、`code`、`seq`、`feed`、`gap_code`、`reconnect_count`、`latency_ms`、`trace_id`。
- 指标：断流次数、序列缺口次数、快照回落比例。

### 4.3 插件 / 适配器

**现状**

- 已有「显式注册表 + config 选型 + conformance」三件套（`registry.py:43/147/177/242`；`docs/data-source-adapter.md` 六步）。
- 插件用 `module:Class` 字符串，支持 env `;` 分隔或 JSON；同名覆盖内置；未知源列全部可用源，不静默回落（`registry.py:123-171`）。
- 没有 entry-points、没有插件生命周期（start/close）、没有 manifest、没有版本协商。

**目标契约**

- **保持显式注册表**，把「插件」定义为一个 **source manifest**：名称、能力集合、必须实现的方法、单位版本、是否需要凭证、健康检查方法。manifest 是数据，不是新框架。
- 生命周期：容器负责 `build` 与 `close`；插件不得自己读全局 settings（现有约定：构造参数注入 `httpx.AsyncClient`/`raw_store`/`cache`，`docs/data-source-adapter.md` 第 2 步）。
- 选型：config 选主源/备源/能力源；显式注册表解析类。**不引入 entry-points**，理由同上：单体部署、依赖锁定、排障可见性。
- 版本：manifest 里带 `units_version`（股/手、元/万元、ratio/percent），conformance 按版本断言；避免「换源后单位悄悄变了」。

**契约测试**

- 位置沿用 `backend/tests/test_adapter_conformance.py`；新增 `test_source_manifest.py` 校验每个内置/插件源都有 manifest 且与 `PRIMARY_METHODS`/capability 一致。
- fixture 按源放；不需要为每个源写一套业务测试，只测「契约边界」：类型、单位、空值、异常、时间戳。

**降级与可观测**

- 单源失败 → fallback；能力缺失 → 启动时不加入；未知源 → 启动报错并列可用源（现有行为）。
- 日志：`plugin`/`source`/`capability`/`spec`/`status`；启动时打印解析到的类与能力，便于排障。

### 4.4 agent 长连接

**现状**

- 平台↔listener 是 HTTP + SSE：SSE 只通知，认领走 `POST /wakes/claim`，收尾走 `POST /agent/wake/done`（`docs/agent-wake-flow.md:28-38`）。
- listener 有两条真实传输：CLI preset（`runner.py:72`）与 ACP（`acp/transport.py:682`），`transport=auto` 探测降级（`acp/detect.py:52/73`；`docs/agent-listener.md:480-524`）。
- 已有 `AgentTransport` Protocol 与工厂（`backend/app/agent/listener/transport.py`，S2 已落地），CLI/ACP 各是一个实现，daemon 只依赖边界；conformance 见 `backend/tests/test_transport_conformance.py`（CLI/ACP/假 robot 同一组断言）。没有长连接机器人实现。

**目标 Port 边界（`AgentTransport`，S2 已落地；不叫 AgentBridge，避免与文档里的概念接口混淆）**

| 维度 | 要点 |
|---|---|
| 输入 | 一轮的上下文（agent 身份、session、prompt、工具白名单、权限 access、超时/预算） |
| 输出 | 异步事件流，kind 固定：`text`/`thinking`/`tool_call`/`tool_result`/`usage`/`done`/`error`；每事件带 `seq`/`ts`/`turn_id` |
| 错误 | 可重试（断连/超时）与不可重试（认证失败/协议不兼容）分开；错误码稳定，前端可按码展示 |
| 时序 | 一轮内事件有序；`done`/`error` 是终态且只出现一次；`cancel` 后不再发正文事件 |
| 幂等 | `turn_id` 全局唯一；重连/重放按 `seq` 去重；工具调用按 `call_id` 配对，终态未回传要补 `tool_result`（ACP 已有此兜底，`docs/agent-listener.md:547-559`） |

**选型机制**

- 每 agent 一个传输配置（`transport=auto|cli|acp|robot`），不是全局单例：不同 agent 可以用不同引擎/机器人。
- 显式注册表：传输名→工厂；`auto` 的探测逻辑属于工厂，不属于 daemon。
- 长连接机器人作为第三个实现，复用 ACP 的「能力探测 + 显式降级 + 原因可见」；不要另造一套连接管理。

**契约测试**

- 位置：`backend/tests/test_acp_transport.py`（现有 648 行，覆盖事件映射/权限/用量/停因），新增 `test_transport_conformance.py` 对 CLI/ACP/robot 三个实现跑同一组断言。
- fixture：ACP `session/update` 转录（正常、工具首帧终态、权限拒绝、取消、断连）、CLI stream-json 样本、robot 的 WebSocket 帧样本。
- 断言：事件 kind 映射、终态唯一、`tool_call`/`tool_result` 配对、用量口径、错误码。

**降级与可观测**

- `auto`：探测不到 → 降级 CLI，turn 上标原因（现有 ACP 行为）；`--with-acp` 显式要求才失败。
- 长连接断开：若该 agent 允许 CLI 兜底则降级；否则事件留在队列（不丢），标 `transport.unavailable`，等重连。
- 日志/指标：`transport`、`adapter_version`、`fallback_reason`、`turn_id`、`latency_ms`、`disconnect_count`、`token_usage`。

## 5. 拆分路线

### 5.1 分片

| 片 | 目标 | 改哪些文件（粗粒度） | 验收判据 | 风险 |
|---|---|---|---|---|
| **S1 五档选型统一** | `DepthPort` 走注册表与 config，trading 不再直接取腾讯 | `marketdata/infrastructure/container.py`（新增 `depth_port`/`depth_source`）、`registry.py`（capability `depth`）、`trading/infrastructure/market_adapter.py`（用注入的 depth port）、`backend/tests/test_adapter_conformance.py`/`test_datasource_registry.py` | `MARKETDATA_DEPTH_SOURCE` 生效；未配置时默认腾讯且行为不变；trading 的 `book()` 不再 import 容器内部属性；conformance 覆盖选型 | 低：只改装配，不改撮合规则 |
| **S2 listener 传输边界** ✅ | 把 CLI/ACP 的分支收进 `AgentTransport`，为长连接机器人留位（**2026-11-25 已落地**：`transport.py` + 三个实现 + `test_transport_conformance.py`，见 `docs/agent-listener.md` §18） | `agent/listener/daemon.py`（只依赖边界）、`runner.py`/`acp/transport.py`（各包一个实现）、新增 `agent/listener/transport.py`（Protocol/工厂）、`backend/tests/test_acp_transport.py` + 新增 conformance | CLI/ACP 行为不变；`transport=auto` 仍按原顺序探测降级；新增一个 robot 的空实现能通过同一组 conformance；turn 事件 kind 不变 | 中：动的是唤醒执行端，需回归 listener 全链路 |
| **S3 Level2 契约** | 只定 `Level2Port` 与 gap 码，不接供应商 | `marketdata/domain/ports.py`（新增 Protocol）、`marketdata/domain/models.py`（tick 模型）、`docs/data-source-port.md`、`docs/data-source-adapter.md`、新增 conformance 测试骨架 | 文档与 Protocol 一致；无配置时不启用；回落到五档并标 `feed=snapshot`；缺口/断流错误码有测试 | 低：不接线，只定契约 |
| **S4 排队/成交模型设计** | 决定打板单语义：产品声明 or 补排队模型 | `trading/domain/matching.py`（仅设计稿与测试先行）、`docs/trading-engine.md`、`docs/trading-rules-reference.md`、`backend/tests/test_trading_matching.py` | owner 选择一条路；若补模型，需先有封单量/队列位置数据源与 fixture；`book.limit_up` 口径有测试锁定 | 中高：改变产品语义，必须先拍板 |
| **S5 事件存储 conformance**（✅ 已落地 2026-11-25） | 不拆 port，先把三类语义断言写出来 | `backend/tests/test_event_store_conformance.py`（新建）、`docs/architecture.md`/`docs/agent-wake-flow.md` | 事件日志/唤醒队列/运行账三类断言独立；未来第二个存储实现可直接跑 | 低：只加测试 |

### 5.2 排序理由

1. **S1 先做**：价值最高、风险最低。它修的是「有 port 但选型绕过 port」的真实不一致，改完 trading 的行情喂入才真正可替换；不动撮合规则，回归面小。
2. **S2 第二**：owner 明确提到「后续接入长连接机器人连接 agent」。CLI/ACP 已经是两个真实实现，符合「两个实现才抽」的判据；现在抽边界成本最低，等第三个实现来了再抽会被迫兼容过程式分支。
3. **S3 第三**：Level2 是打板/排队模型的数据前提，但供应商未定；先定契约可以在不花钱的情况下让下游代码按「有无 Level2」分支，避免以后大改。
4. **S4 最后且需拍板**：它不是重构，是产品规则变更；没有 owner 的语义选择，写代码只会制造更多口径。
5. **S5 可与 S1 并行**：纯测试，不阻塞；等真要换存储/队列时，它就是验收标准。

### 5.3 本轮明确不做

- 不引入 entry-points、微服务、Kafka/RabbitMQ、独立撮合服务。
- 不拆 `EventStorePort`（等第二个存储/队列实现）。
- 不实现 Level2 adapter、不接券商柜台、不做通知外部通道。
- 不改事件类型/payload、不改 MCP 工具名、不改订单状态机、不改账务口径。
- 不为 `analysis`/`competition`/`identity` 新建 port；它们没有外部替换需求。
- 不补 `AgentBridge` 的 5 个空实现；先修文档或等真实第二实现。

## 6. 待 owner 拍板的决策点

| # | 决策 | 推荐 | 理由 | 代价（一句话） |
|---|---|---|---|---|
| 1 | listener 的「协议/权限」留核心、「传输」做可替换，是否同意？ | 同意 | 权限与审计是产品承诺；传输是外部实现细节，ACP 已证明可换 | 需要接受「核心」包含 listener 的权限代码，而不是整个 listener 目录 |
| 2 | Level2 现在只定契约，还是直接接供应商？ | 只定契约 + gap 码，暂不接 | 供应商/计费/口径未定；先让下游能表达「有/无 Level2」 | 打板排队模型继续缺数据，短期不能精确模拟 |
| 3 | 打板单语义：产品声明「不模拟同价位排队」，还是补排队/封单量/成交概率模型？ | 先写规则设计与 fixture，再决定是否实现；若本轮不做，明确写进产品声明 | 当前实现挂涨停价会按涨停价成交（假成交），挂低于涨停价则永不成交；只记 gap 不阻断，口径不一致；直接删分支会造假成交 | 补模型需要新数据源与回测校准，工作量大；不补则打板策略在模拟盘里不可信 |
| 4 | 是否现在拆 `EventStorePort`（事件日志/唤醒队列/运行账）？ | 暂不拆，先加 conformance | 只有 PG 一个实现，拆了要改所有写路径；等第二个实现再拆 | 未来换队列时是一次较大的重构，但比现在空拆便宜 |
| 5 | 插件选型是否引入 entry-points？ | 不引入，保持 `module:Class` + 显式注册表 | 单体部署、依赖锁定、排障可见；没有第三方独立发包生态 | 第三方接入要手写一行 spec，换取可预测性 |
| 6 | 通知外部通道（邮件/短信/webhook）是否现在做？ | 不做，保持站内信；只在文档预留 `NotificationChannelPort` 要点 | 当前没有真实发送需求，`CHANNEL_SPECS` 只是状态展示；先做会引入凭证/重试/合规成本 | 需要外部通知时再开一片，届时按本方案的 port 判据评估 |

## 7. 证据索引（便于复核）

- 架构与分层：`docs/architecture.md` §1/§2/§4.5；`backend/CLAUDE.md` §1/§7。
- 事件与唤醒：`docs/agent-wake-flow.md:28-38`（逐节点代码索引）、`:94-114`（优先级/access/心跳/收尸）；`docs/event-catalog.md`；`backend/app/shared/events/domain/{models,catalog,matching,ports}.py`。
- listener 与 ACP：`docs/agent-listener.md:480-524`（ACP 探测/降级/版本）；`backend/app/agent/listener/acp/{detect,transport}.py`；`acp_probe.py:29-56`。
- 撮合：`docs/trading-engine.md:156/268/367`；`docs/trading-rules-reference.md:50`；`backend/app/trading/domain/matching.py:57-248`；`backend/app/trading/application/matching.py:89-190`。
- 行情源：`docs/data-source-adapter.md:32-128`（六步）；`docs/data-source-port.md:77-86/166-177`；`backend/app/marketdata/infrastructure/{registry,container}.py`；`backend/tests/test_adapter_conformance.py`、`test_datasource_registry.py`。
- 通知：`backend/app/notification/domain/ports.py:15`；`notification/application/admin.py:13/225`。
- 路线图缺口：`docs/roadmap.md:90`（item 17 盘口静默跳过）。
