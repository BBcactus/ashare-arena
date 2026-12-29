---
title: 声明式盘中策略执行层设计（影子验证到模拟盘小预算执行）
aliases: [intraday-strategy-execution, 盘中策略规则执行, 声明式策略执行层]
status: draft
updated: 2026-12-25
tags: [doc/design, domain/strategy, domain/trading, domain/marketdata, domain/analysis]
code_anchor: [backend/app/strategy/domain/trial_budget.py, backend/app/strategy/application/trial_budgets.py, backend/app/strategy/infrastructure/trial_budget_guard.py, backend/app/strategy/infrastructure/trial_replay_adapter.py, backend/app/strategy/api/routes.py, backend/app/trading/application/orders.py, backend/app/trading/application/matching.py, backend/app/trading/application/trigger_engine.py, backend/app/trading/application/protection.py, backend/app/trading/application/kill_switch.py, backend/app/trading/application/autoexec_gate.py, backend/app/trading/application/session_window.py, backend/app/trading/infrastructure/container.py, backend/app/trading/infrastructure/sql_repository.py, backend/app/marketdata/domain/quote_stream.py, backend/app/marketdata/domain/quote_stream_signals.py, backend/app/marketdata/domain/market_temperature.py, backend/app/analysis/application/run_intraday_replay.py, backend/app/analysis/domain/intraday_replay.py, backend/app/marketdata/application/strategy_temperature.py, backend/app/system/application/scheduler.py, backend/app/agent/api/mcp_server.py]
---

# 声明式盘中策略执行层设计

> 本文只做设计（item 637，设计阶段），不含实现。文中拟新增的表名、字段、状态码、REST 路由、MCP 工具名、配置键均为草案；实现时按 §9.5 清单同步 `docs/data-model.md`、`docs/mcp-tools.md`、`docs/api-reference.md`、`docs/glossary.md` 与 `docs/changelog.md`。本次不改业务代码、迁移、前端、配置或真实数据。

## 0. 结论先行

| 顺序 | 决策 | 一句话 | 为什么 |
|---|---|---|---|
| 1 | 模型 | 版本化不可变的声明式 JSON（白名单条件 DSL + 意图计算），无脚本/表达式求值/SQL/外部调用 | 可审计、可回放、可静态校验；任意脚本等于把风控决策交回模型 |
| 2 | 领域归属 | 规则定义/校验/生命周期/runner 归 `strategy` 域；`trading` 域只认 `oms_order` 上的 `strategy_*` 归属列与两个窄 hook，不反向依赖 `strategy` | 与 item 634/635（打法、试验预算）同域；`trading` 保持对策略无感（与试验预算同模式） |
| 3 | 门槛链 | `draft → validated → replay_checked → shadow → active`，不可跳步；回放门槛只用 636 `summary.conclusion_allowed` 与 `input.engine_version`，不自造阈值 | 复用已验证的回放围栏；跳过任一步即可「未经检验的规则直接下单」 |
| 4 | 影子 | `shadow` 只评估、写信号与覆盖观测，不下单、不模拟成交；需覆盖 ≥1800s 且评估 ≥20 次才允许启用 | 先证明「在有行情的真实盘面里稳定跑得通、不会空转/误触发」，再花预算 |
| 5 | 执行 | 新增 `strategy-rule-runner` 3s 调度 job（`DataScheduler.add_interval_job`），单飞 advisory lock，每 tick 预算 1.0s；只读 631 3s ring（`QuoteStreamRing.series`），不调模型、不调外部接口 | 不阻塞事件循环、不新增无界轮询；与 matcher 同节拍，321 拍外不空转 |
| 6 | 下单 | 复用 `trading` 域既有 `place_order`：`origin="strategy"`、`priority=50`、`session_access=held`（过 `ensure_autoexec_allowed`），走全部既有闸门 + 635 试验预算守卫，之后才过策略守卫 | 不新建执行通道；风控、账本、审计、撮合一件事只做一次 |
| 7 | 幂等 | 每笔策略下单先认领 `strategy_signal`（`idempotency_key` 唯一），再用同一 key 调 `place_order`；重启/重放/多实例不重复下单 | 复用 `uq_oms_order_idempotency_key` 全局唯一；三段式与 `trigger_engine` 同型 |
| 8 | 止损止盈 | 实盘买入单带 `protect`（OCO 保护腿，由既有 `trigger_engine` 执行）；回放由 `RuleReplayStrategy` 用同一 `ratio_price` 纯函数模拟 | 保护腿不依赖策略进程存活；回放与实盘同公式，时间差记录为口径差异 |
| 9 | 自动停用 | 任何 `auto_stop` 原因：先落 `auto_stopped` + 审计，再 best-effort 撤销该版本未成交 BUY 挂单（失败记 `auto_stop_cancel` gap 不阻塞落库），之后成交前守卫 `allow_strategy_fill` 拒 BUY 成交 | 对齐 635「停用即撤在途」与 kill_switch「新单拒、撤单放行」；不允许「停用但挂单还能成交」 |
| 10 | 人工暂停 | `pause` 是 drain-only：停止新开仓，在途买单保留可成交，退出（含 OCO）继续；`cancel_open_buys=true` 可选同时撤单 | 人工暂停用于「先不开新仓」，需要立刻撤离时明确选撤单，两者差异写进审计与界面 |
| 11 | 总闸 | 全局 `strategy_rules_enabled`（默认 False）+ 账户级 `strategy_account_switch`（新表，owner/admin 可写、agent 只读）+ 既有 `kill_switch` + 既有 `agent.autoexec_enabled` + 试验预算 | 四层各有语义：功能开关、账户止血、平台级事故、自动执行授权、预算上限 |
| 12 | 记录 | `strategy_signal`（shadow/placed/rejected/error/claimed）+ `strategy_code_state` / `strategy_daily_state` / `strategy_skip_stat` / `strategy_shadow_observation` / `strategy_replay_gate` / `strategy_fill` / `strategy_position`；未触发只做 skip 聚合；MVP 不新增事件中心事件类型 | 全部可查、可审计、有界；信号流不进事件表 |
| 13 | 权限 | 规则是用户私有资源：owner 与拥有该账户的 agent 可创建/走完生命周期；admin 只读全部 + 紧急 `pause`/`retire` + 账户开关，不可创建/激活；复用现有 admin 会话，不新增权限点 | 与打法/试验预算同一 `current_actor` 口径；admin 紧急动作走同一路由与 CSRF 闸 |
| 14 | 迁移 | 三条迁移单链：`20261314_strategy_rules` → `20261315_strategy_gate_shadow` → `20261316_strategy_execution`，down_revision 接 `20261313_trial_fills` | 每片一迁移，可独立合并、可回滚 |

**一句话架构**：agent 离线写一份规则 JSON → 平台校验 + 回放门槛 + 影子观察 → 小预算启用 → 3s runner 只读 631 行情流判定触发 → 调一次 `place_order`（风控→预算→策略守卫→撮合→账本→审计）→ 结果回写信号表 → OCO 保护腿兜底退出。

```
                        ┌──────────────────── strategy 域 ────────────────────┐
 agent / owner ──REST──▶│ rules / versions / signals / gate / shadow 用例      │
 agent ──────────MCP───▶│   ├─ rule_spec(纯校验)  rule_condition(Kleene)        │
                        │   ├─ rule_intent(价格/手数/ratio_price 同源)          │
                        │   ├─ rule_replay(RuleReplayStrategy, 实现 636 协议)   │
                        │   └─ strategy-rule-runner 3s job（StrategyRuleRunner）│
                        └──────┬───────────────────────────────┬──────────────┘
                               │ 读 features（只读 ring）        │ 调 place_order / cancel
              marketdata: QuoteStreamRing(631)          trading: orders.place_order(既有)
              marketdata: quote_stream_signals(631)      ├─ 既有闸门 → _authorize_trial(635)
              marketdata: market_temperature(633)        ├─ 策略守卫(_authorize_strategy)
                               ▲                         ├─ 入队 → matcher 3s → 撮合/账本
              analysis: RunIntradayReplay(636) ── kind=rule └─ settle_fills hooks:
              （S2 门槛）                                      allow/attribute_strategy_trade
```

### 0.1 切片总览

| 切片 | 主题 | 迁移 | MCP 工具（累计） | 工具总数（含账户 server 2） | 是否含前端 |
|---|---|---|---|---|---|
| S1 | 规则模型 + 校验 + CRUD/权限 | `20261314_strategy_rules` | 131–135（5 个） | 135（137） | 否 |
| S2 | 回放门槛 + 影子 | `20261315_strategy_gate_shadow` | 136–138（3 个） | 138（140） | 否 |
| S3 | 执行 runner + 幂等 + 守卫 + 总闸 | `20261316_strategy_execution` | 139–142（4 个） | 142（144） | 否（仅 health API） |
| S4 | 可观测 API + 用户端 + admin-v2 + 文档同步 | 无 | 143–144（2 个） | 144（146） | 是 |

### 0.2 术语（实现时并入 `docs/glossary.md`）

- **策略规则（strategy rule）**：绑定一个账户与一个 executor agent 的声明式盘中打法；下辖不可变版本。
- **规则版本（rule version）**：一次发布单元；spec 一经 `validated` 不可改，改配置 = 新版本。
- **门槛（gate）**：`replay_checked` 所依赖的 636 回放结果记录。
- **影子（shadow）**：真实行情下只评估记录、不下单的运行态。
- **信号（signal）**：一条写入 `strategy_signal` 的触发/下单结果行（shadow / placed / rejected / error / claimed）；未触发与 skip 聚合在 `strategy_skip_stat`。
- **触发序号（fire_seq）**：`strategy_code_state` 上按 `(版本, 代码)` 单调递增（跨日不清零）的序号，进入幂等键。
- **总闸（switch）**：全局功能开关、账户策略开关、平台 kill switch、agent 自动执行开关。

### 0.3 复用的既有能力（不重复造）

| 能力 | 复用对象 | 位置 |
|---|---|---|
| 3s 行情流 | `QuoteStreamRing`（600 拍/代码，仅连续竞价 09:30–11:30 / 13:00–14:57 采）、`QuoteStreamFrame`/`StreamTick`/`StreamBook` | `backend/app/marketdata/domain/quote_stream.py` |
| 滚动特征 | `evaluate_stream_signals` 同口径指标（`ret_30s`/`ret_60s`/`window_return`/`volume_delta`/`volume_surge_ratio`/`book_imbalance`/`spread_bps`） | `backend/app/marketdata/domain/quote_stream_signals.py` |
| 市场/个股温度 | `compute_microstructure`/`build_market_temperature`（仅实时快照，个股微观严格 as-of） | `backend/app/marketdata/domain/market_temperature.py` |
| 盘中回放 | `RunIntradayReplay` / `run_intraday_replay` / `DeclarativeStrategy` / `OrderIntent` / `conclusion_allowed` | `backend/app/analysis/application/run_intraday_replay.py`、`backend/app/analysis/domain/intraday_replay.py` |
| 下单链路 | `place_order`（幂等、kill_switch、autoexec、held 时段、角色/比赛/窗口/资金/mandate/笼子/账户规则/预算） | `backend/app/trading/application/orders.py` |
| 试验预算 | `SqlTrialBudgetGuard.authorize_order`、`trial_budget`/`trial_budget_event`/`trial_budget_trade` | `backend/app/strategy/infrastructure/trial_budget_guard.py` |
| 保护腿 | `validate_protect`、`build_protection_triggers`、`ratio_price`（S2 公开）、`trigger_engine._fire` 继承归属 | `backend/app/trading/application/protection.py`、`backend/app/trading/application/trigger_engine.py` |
| 成交 hook 模式 | `settle_fills` 内 `getattr(repo, ...)`：`allow_trial_fill` / `attribute_trial_trade` / `notify_trial_settled`；守卫经 `SqlTradingRepository(..., trial_guard=)` 在 `TradingContainer._guarded_repo_scope` 装配 | `backend/app/trading/application/matching.py`、`backend/app/trading/infrastructure/sql_repository.py`、`backend/app/trading/infrastructure/container.py` |
| 调度 | `DataScheduler.add_interval_job`（冷却、防重入、`task_run` 留痕、异常兜底） | `backend/app/system/application/scheduler.py`、`backend/app/main.py` |
| 额度/状态 | 角色 `role.trading_disabled`、`ensure_not_killed`、`ensure_autoexec_allowed`、`ensure_held_window`、`order_window` | `backend/app/trading/application/*.py` |
| 审计 | `audit_record(AuditRecord(...))` | `backend/app/strategy/api/routes.py` 的 `_audit` |

## 1. 目标、非目标与原则

### 1.1 目标

1. 让 agent 在盘前把已验证的打法写成**确定性、可审计**的规则；盘中由服务端按 3 秒行情流判定并触发，**不每 tick 调模型**。
2. 每条规则必须依次过：静态校验 → 636 回放门槛 → 影子观察 → 小预算模拟盘启用；每一步有可查记录与明确失败原因。
3. 所有订单走既有 `place_order`、风控、试验预算、撮合、账本、审计，不绕路。
4. 失败可停：全局/账户/规则三级可停；任何停用都不允许「在途 BUY 挂单还能成交」。
5. 可回放：同一版本 spec 可在 636 回放引擎里重放，门槛结果与信号快照可复现（含 `as_of`、指纹）。

### 1.2 非目标（本阶段不做）

- 不做任意脚本/公式语言、不接外部 HTTP/数据库/文件、不调用模型做盘中判定。
- 不做真钱/实盘券商通道；只作用于模拟盘 `capital_account`。
- 不做历史 `playbook_version` 回放（636 已知缺口）；规则回放只用版本自带内联 spec。
- 不做自动调参、自动晋级预算（635 评价只给建议）；不做自动平仓（除规则自身的退出/OCO 保护腿）。
- 不做跨账户/跨规则共享仓位池；一条规则只作用于自己的版本与归属持仓。
- 不新增事件中心事件类型（MVP）；不新增 admin 权限点。
- 不统一 633 概览/板块的历史 as-of（后续边界）。

### 1.3 设计原则

1. **单一执行路径**：策略订单必须经过 `place_order`，禁止 runner 直接写订单/持仓/账本。
2. **数字归工具、判断归模型、执行归风控**：规则只表达「何时想买/卖、买多少」，能不能成交由既有闸门决定。
3. **失败可见、默认安全**：缺数据写 gap 不当 0；功能开关默认关；停用即拒新单并拦在途 BUY 成交。
4. **不可变版本**：任何改动产新版本，旧版本与门槛、影子、信号、成交全链路可追溯到具体 `version_id`。
5. **有界**：codes、次数、金额、记录行数、tick 时长、单版本数量都有上限；超限显式报错或截断并记录。
6. **复用优先**：能复用 631/633/636/635/`place_order`/OCO/`DataScheduler` 的不另造。

## 2. 现状基线与缺口

| 现状 | 事实（已读代码） | 本设计如何用 |
|---|---|---|
| 633 温度/微观结构 | 概览与板块仅实时快照；个股微观严格 as-of | §4.3 特征目录按「实时可用」开放，历史回放里该特征记 `feature_unavailable` gap（S2） |
| 631 行情流 | `QuoteStreamRing` 容量 600 拍、3s 固定节拍、默认 `quote_stream_enabled=False`；scope=持仓∪在途委托∪观察池∪活跃池（默认 50，硬顶 100）；`series(code, limit=)` 可取历史拍；订阅租约是进程内 `InMemoryStreamSubscriptionRegistry` | runner 只读 ring（`frames`/`latest`/`series`），镜像指标复用 `evaluate_stream_signals` 的纯函数公式；不依赖订阅租约（仅需 ring 有该代码） |
| 636 回放 | `RunIntradayReplay(market, screen_market=None)`；`kind` 支持 `declarative`/`screen`/`playbook`/`signals`；`DecisionContext.latest` 只给每票最新合并帧，无历史帧序列；`OrderIntent` 已有显式 `price`/`qty`；`summary.conclusion_allowed` 来自围栏（非合成、平仓 ≥30 笔、覆盖缺失 ≤50%、交易日 ≥2、无阻断告警）；`input.engine_version="intraday-replay/1"` | S2 增 `kind="rule"`、`DecisionContext.recent` 有界帧窗口、`RuleReplayStrategy`；门槛只看 `conclusion_allowed` 与 `engine_version` |
| 634/635 打法与预算 | `playbook`/`playbook_version` 只追加；`trial_budget` 绑定 `(account_id, playbook_key, playbook_version)`；`SqlTrialBudgetGuard.authorize_order` 在既有闸门之后；停用同事务撤在途买单；`strategy` 域 `Actor`/`JournalViewer`/`_audit` 已成型 | 规则版本绑定一个 active 预算与打法版本；每笔订单仍由预算守卫按预算口径二次校验 |
| 下单链路 | `PlaceOrderCommand` 已有 `origin`/`priority`/`session_access`/`protect`/`trial_budget_id`/`playbook_key`/`playbook_version`；`oms_order.origin` 是 `TEXT server_default 'agent'`，**无 DB CHECK**，注释列 `agent|risk_trigger|conditional|replace|admin|liquidation`；`risk_trigger = cmd.origin == "risk_trigger"` 是唯一特判；held = `is_held(cmd) and not risk_trigger`，held 与 full 同权挂单，只多「非交易时段拒 `risk.held_session_forbidden`」与「过 `ensure_autoexec_allowed`」 | S3 增 `origin="strategy"`（加进模型注释）、命令加 3 个可选归属字段；策略单用 `session_access="held"`，从而受 `agent.autoexec_enabled` 与时段闸约束，其它闸门全走 |
| 成交链路 | `OrderMatcher.settle_fills` 是 `@staticmethod async def ...(*, repo, order, account, position, plan, quote, now, summary, protection_enabled, match_type="continuous")`；同事务落 trade/ledger/position；通过 `getattr(repo, "allow_trial_fill")`、`attribute_trial_trade`、`notify_trial_settled` 三个可选仓储方法调守卫；`TradingContainer._guarded_repo_scope` 构造 `SqlTradingRepository(session, trial_guard=SqlTrialBudgetGuard(session))` | S3 同模式增加 `allow_strategy_fill` / `attribute_strategy_trade`，仓储构造加 `strategy_guard=SqlStrategyExecutionGuard(session)` |
| 保护腿 | `trigger_engine._fire` 从 `parent` 读 `trial_budget_id/playbook_key/playbook_version` 塞进子单 `PlaceOrderCommand`（`origin="risk_trigger"`，跳过授权类闸门） | S3 同步继承 `strategy_rule_id/strategy_version_id/strategy_signal_id`，只做归属，不拦 OCO 卖出 |
| 调度 | `DataScheduler.add_interval_job` 已有 matcher、`watch-evaluate` 30s、`quote-snapshot` 30s 等；当前单进程调度，无 Redis/多实例协调；`collection-schedule.md` 有 `pg_try_advisory_lock`/`collector_lease` 先例 | runner 用同 API 注册 3s job；多实例靠 tick 级 `pg_try_advisory_xact_lock` 单飞 |
| 迁移 | 单 head `20261313_trial_fills`；revision 名 `20261313_trial_fills`（≤32 字符）；风格：同域 FK + `CheckConstraint` +命名索引 | 新迁移从 `20261314_*` 起接链 |
| MCP | `test_mcp_tools_inventory.py` 断言 `EXPECTED_TOOL_COUNT = 130`；工具 123–130 为 `trial_budget_*` | 新工具从 131 起连续编号，按片递增总数 |

**本设计要补的缺口**：规则表达与校验、回放门槛、影子态、受控执行与幂等、停用安全语义、信号级可观测、用户端与后台入口。

## 3. 领域归属与跨层集成

### 3.1 归属

| 能力 | 归属领域 | 层 | 说明 |
|---|---|---|---|
| 规则 spec 校验、DSL 求值、特征目录 | `strategy/domain` | domain（纯函数） | 零框架、零 IO |
| 意图计算（价格/手数/`ratio_price` 同源） | `strategy/domain/rule_intent.py` | domain | 实盘 runner 与回放策略共用 |
| `RuleReplayStrategy` | `strategy/domain/rule_replay.py` | domain | 实现 636 `ReplayStrategy` 协议 |
| 版本状态机迁移函数 | `strategy/domain/rule_state.py` | domain | 纯函数：`can_transition/next_status/auto_stop_reason` |
| 规则/版本/门槛/影子/信号用例 | `strategy/application/rules.py`、`rule_lifecycle.py`、`rule_signals.py` | application | 依赖 domain + 仓储端口 |
| `StrategyRuleRunner` | `strategy/application/rule_runner.py` | application | 3s job 用例；不依赖 FastAPI |
| SQL 仓储/守卫/回放适配 | `strategy/infrastructure/rule_repository.py`、`strategy_execution_guard.py`、`rule_replay_adapter.py` | infrastructure | 实现端口；跨域只读用 `table()` 投影 |
| 成交归属 hook | `trading/infrastructure/sql_repository.py` + `strategy/infrastructure/strategy_execution_guard.py` | 窄集成 | 同 635 `trial_guard` 模式 |
| 回放 `kind="rule"` | `analysis/application/run_intraday_replay.py` + `analysis/domain/intraday_replay.py` 小改 | 窄集成 | 仅扩展分派与 `DecisionContext.recent` |
| REST/MCP | `strategy/api/routes.py`、`agent/api/mcp_server.py` | api | 只做鉴权、参数校验、调用例、审计 |

依赖方向：`strategy/api → strategy/application → strategy/domain ← strategy/infrastructure`；`strategy/infrastructure` 可 import `trading`/`marketdata`/`analysis` 的 application 与 infrastructure（先例：`trial_replay_adapter.py` 调 `analysis.application`）；`trading` 不 import `strategy`（`trial_guard` 已是鸭子类型 `object | None`），策略守卫同理用 `getattr(repo, "strategy_guard", None)`。

### 3.2 跨层集成点（逐点写清接口与语义）

1. **行情流只读**（S3）：`app.state.quote_stream_ring` 为 `None` 时 runner 记 `ring_unavailable` 并退出本轮；存在时调 `ring.last_frame()`、`ring.frames()`、`ring.series(code, limit=N)`。不改 `QuoteStreamRing`/`QuoteStreamRunner`，不向 `CompositeSnapshotScope` 新增 loader（规则 codes 是显式的 1–20 个，标的有行情才评估，缺行情记 `no_quote`，不需要把 codes 塞进全市场扫描目标集）。
2. **下单命令**（S3）：`PlaceOrderCommand` 新增可选字段 `strategy_rule_id: int | None = None`、`strategy_version_id: int | None = None`、`strategy_signal_id: int | None = None`；`origin` 合法值补 `"strategy"`（更新 `trading/domain/models.py` 注释与 `oms_order.origin` 注释，不加 DB CHECK——现有列无 CHECK，加 CHECK 会拒历史值风险且与现有风格不一致）。`place_order` 既有顺序不变，在 `_authorize_trial` 之后追加 `_authorize_strategy(...)`（见 §6.7）。
3. **保护子单继承**（S3）：`trigger_engine._fire` 读 `parent` 时同样带出 3 个 `strategy_*` 列，写入子单 `PlaceOrderCommand`；子单 `origin="risk_trigger"`，策略守卫对 SELL 一律放行，所以自动停用后 OCO 仍能止损止盈。
4. **成交前守卫**（S3）：`matching.settle_fills` 在 `allow_trial_fill` 之后、写 trade 循环之前调 `allow_strategy_fill = getattr(repo, "allow_strategy_fill", None)`；返回 `False` 时与 `allow_trial_fill` 相同：直接 `return`（不落成交），守卫内部同事务把该单标为撤销/拒成交并记 gap。
5. **成交归属**（S3）：`settle_fills` 现有循环内 `attribute_trial_trade` 之后追加 `attribute_strategy_trade(order=order, trade=last_trade, now=now)`：写 `strategy_fill`（`trade_id` 唯一幂等）并更新 `strategy_position`。`SqlTradingRepository.attribute_strategy_trade` 按 `self.strategy_guard` 鸭子类型转发，未装配时原样返回 `trade`。
6. **回放 `kind="rule"`**（S2）：`RunIntradayReplay` 的 `request.strategy.kind` 分派增加 `rule`；`DeclarativeStrategy`/`screen`/`playbook` 不变。
7. **调度**（S3）：`main.py` 在 `settings.strategy_rules_enabled` 为真时构造 `StrategyRuleRunner` 并 `scheduler.add_interval_job("strategy-rule-runner", settings.strategy_rule_runner_interval_seconds, runner.run_tick)`；关闭时不注册 job。

## 4. 可审计声明式策略模型

### 4.1 版本化与不可变

- `strategy_rule` 是稳定身份（`rule_key`、名称、绑定 `account_id`/`agent_id`/归属 `user_id`）；`strategy_rule_version` 承载 spec 与生命周期状态。
- 创建规则时同时落 version 1（`draft`，可空 spec）；每个新版本 `version = max(version)+1`，受 `strategy_max_versions=20` 限制。
- `spec` 在 `draft` 可改（`PUT .../versions/{version}`）；进入 `validated` 后**不可再改**，`spec_hash = sha256(canonical_json(spec))` 落库；改配置必须新建版本。
- 绑定信息（`account_id`、`agent_id`、`user_id`、`trial_budget_id`、`playbook_key`、`playbook_version`）存在**版本行**上，不随规则改名变化：因为预算/打法版本会随版本重新绑定（新预算须是新版本）。

### 4.2 规则 spec v1（JSON，严格白名单）

```json
{
  "schema_version": 1,
  "dsl_version": "strategy-dsl.v1",
  "feature_catalog_version": "strategy-features.v1",
  "universe": {"codes": ["600519", "000001"]},
  "entry": {
    "window": {"start": "09:35", "end": "14:30"},
    "when": {
      "all": [
        {"feature": "pct_chg", "op": "gte", "value": 3.0},
        {"feature": "volume_surge_ratio", "op": "gte", "value": 2.5},
        {"feature": "book_imbalance", "op": "gte", "value": 0.5}
      ]
    },
    "sizing_pct": 10.0,
    "price_offset_bps": 20,
    "cooldown_seconds": 300
  },
  "exit": {
    "when": {"any": [{"feature": "ret_60s", "op": "lte", "value": -1.5}]},
    "time": "14:50",
    "price_offset_bps": 0,
    "cooldown_seconds": 60
  },
  "protect": {"stop_loss_pct": 5.0, "take_profit_pct": 8.0},
  "limits": {
    "max_entries_per_day": 3,
    "max_entries_per_code_per_day": 1,
    "max_orders_per_day": 6,
    "max_rejects_per_day": 5,
    "max_position_pct": 20.0
  },
  "binding": {
    "budget_id": 123,
    "playbook_key": "daban",
    "playbook_version": 3
  }
}
```

| 字段 | 类型/范围 | 必填 | 口径 |
|---|---|---|---|
| `schema_version` | 整数 = 1 | 是 | 不认识的版本拒 `spec.unsupported_schema` |
| `dsl_version` | 字符串 = `strategy-dsl.v1` | 是 | 同上 |
| `feature_catalog_version` | 字符串 = `strategy-features.v1` | 是 | 同上；升级目录 → 新版本 spec |
| `universe.codes` | 1–20 个 6 位 A 股代码 | 是 | 去重；非标的池外的代码由 `place_order` 既有行情闸门拒 |
| `entry.window.start/end` | `HH:MM`，`start < end`，均在 09:30–15:00 | 是 | 用 `now` 的上海时区时刻比较 |
| `entry.when` | 条件树 | 是 | §4.3；求值结果 `False` 不触发；`Unknown` 不触发（记 `feature_unknown`） |
| `entry.sizing_pct` | (0, 50] | 是 | 按 `equity × sizing_pct / 100` 估算名义金额再换手数（与 636 同公式），最终受可用资金/预算/账户规则约束 |
| `entry.price_offset_bps` | 整数 0–500 | 否，默认 0 | 买入限价 = 基准价 × (1 + bps/10000)，四舍五入到分，再夹在 `[limit_down, limit_up]` |
| `entry.cooldown_seconds` | 整数 30–3600 | 否，默认 300 | 成交入队成功后该代码的下一笔入场冷却 |
| `exit.when` | 条件树或 null | 否 | 有持仓时为真即发退出卖单 |
| `exit.time` | `HH:MM` 或 null | 否 | 到点对有持仓代码发退出卖单（时间退出）；可转债/停牌日无行情不触发 |
| `exit.price_offset_bps` | 整数 0–500 | 否，默认 0 | 卖出限价 = 基准价 × (1 − bps/10000)，夹在涨跌停内 |
| `exit.cooldown_seconds` | 整数 30–3600 | 否，默认 60 | 同一代码重复发退出单的最小间隔 |
| `protect.stop_loss_pct` | 数值 (0, 50] | 与 take 至少一个 | **正数**表示回撤百分比；适配层转成 OCO 的 `-pct` |
| `protect.take_profit_pct` | 数值 (0, 100] | 与 stop 至少一个 | 正数 |
| `limits.max_entries_per_day` | 整数 1–20 | 是 | 版本级成功入队的入场买单数 |
| `limits.max_entries_per_code_per_day` | 整数 1–5 | 是 | 单代码当日成功入场次数 |
| `limits.max_orders_per_day` | 整数 1–40 | 是 | 版本级所有策略发单尝试（入场+退出；shadow 不消耗） |
| `limits.max_rejects_per_day` | 整数 1–10 | 否，默认 `strategy_default_max_rejects_per_day=5` | 超限触发 §5.5 `rejects_limit` 自动停用 |
| `limits.max_position_pct` | 数值 (0, 100] | 否 | 该版本持仓市值占 equity 上限，发单前自查；与预算 `max_position_pct` 取更严 |
| `binding.budget_id` | 整数 ≥1 | 是 | 必须是绑定账户的 active `trial_budget`；`playbook_key/version` 必须与该预算一致 |

约束：必须满足「有 `exit.when` 或 `exit.time` 或 `protect` 至少其一」，否则拒 `spec.no_exit`；`protect` 至少一个百分比。spec 额外未知键一律拒 `spec.unknown_field`（禁止夹带隐藏语义）。

### 4.3 条件 DSL（最小子集）

- 节点两种：组合 `{"all": [...]}` / `{"any": [...]}`（二选一，子节点 1–4 个）；叶子 `{"feature": "<名>", "op": "<算子>", "value": <number>}`。
- 深度 ≤ 3（根为 1）、叶子 ≤ 8；超出拒 `spec.too_complex`。
- 算子：`gt`、`gte`、`lt`、`lte`、`between`（`value: [lo, hi]` 闭区间，`lo <= hi`）、`eq`。不支持正则/字符串/嵌套对象。
- 三值逻辑（Kleene）：叶子特征缺失 → `Unknown`；`all`：任一 `False` → `False`，否则任一 `Unknown` → `Unknown`，否则 `True`；`any`：任一 `True` → `True`，否则任一 `Unknown` → `Unknown`，否则 `False`。`Unknown` 在入场/退出判定里等同「不触发」，并在评估统计里记 `feature_unknown`（值为 `None` 的叶子记 `gap`，不补 0）。
- 特征目录 `strategy-features.v1`（白名单，全部来自 633/631 已有口径；名字与 `quote_stream_signals`/`market_temperature` 对齐）：

| 特征名 | 单位 | 来源 | 实时 | 回放（S2） |
|---|---|---|---|---|
| `price` | 元 | 最新 tick | 是 | 是 |
| `pct_chg` | %（涨跌幅） | tick `change_pct` | 是 | 是 |
| `high_day` / `low_day` | 元 | tick `high`/`low` | 是 | 是 |
| `limit_up` / `limit_down` | 元 | tick | 是 | 是 |
| `ret_30s` / `ret_60s` / `ret_180s` | %（与 `quote_stream_signals.window_return` 同公式×100） | ring `series` | 是 | 是（需 `recent` 窗口） |
| `volume_delta_60s` | 股 | 近 60s 末拍成交量增量 | 是 | 是 |
| `volume_surge_ratio` | 倍 | 近 60s 均量 / 前 60s 均量 | 是 | 是 |
| `book_imbalance` | -1..1 | `StreamBook.imbalance`（买一/卖一档比） | 是 | 是（回放有盘口帧时） |
| `spread_bps` | bps | `StreamBook.spread_bps` | 是 | 是（同上） |
| `bid1` / `ask1` | 元 | 盘口一档（缺失为 Unknown） | 是 | 是（同上） |
| `market_temperature_score` | 分 | 633 实时概览快照（`temperature.score`） | 是（633 快照可得时） | **否**（633 历史 as-of 未做 → 回放 Unknown，门槛报告会标 gap，不阻断其它特征） |
| `stock_microstructure_score` | 分 | 633 个股微观（严格 as-of；`stock_microstructure_score_from_micro` 折算） | 是 | 是（回放有帧时） |
| `sector_temperature_score` | 分 | 633 板块实时快照（`strength.rank_pct` × 100：同 kind 板块横截面 1.0 最强 / 0.0 最弱） | 是（633 快照可得时） | **否**（同概览） |

回放口径说明（S2 定死，与 `rule_features.py` / `market_temperature.py` 实现一致）：
- `high_day` / `low_day`：实时取 tick 自带 `high`/`low`；回放 `ReplayFrame` 没有日高/日低字段，由 `RuleReplayStrategy` 按**当日已见可见帧**（`ts <= now`）累计 running high/low（不读未来、不用 `kline_daily` 当日高低冒充），两路径最终都落到 `FeatureFrame.high/low` 同一公式。
- `stock_microstructure_score`：633 纯领域函数 `marketdata/domain/market_temperature.py::compute_microstructure`（严格 `ts <= now`）输出指标后，用固定透明权重 `stock_microstructure_score_from_micro` 折成 0–100 分（momentum 30 / volume 20 / imbalance 25 / spread 15 / pullback 10；可用权重 < 50% 返回 None，缺项不补 0）。回放与实时由同一 `compute_features` 计算（`temperature` 已带 633 值优先用，缺失才现算）。
- `market_temperature_score` / `sector_temperature_score`：只有实时 633 快照（runner 注入的 `temperature_provider`，含 633 `temperature.score` 与板块快照）能提供；拿不到或 provider 缺失时显式 None 并把 gap 记进 `snapshot.market_ctx.temperature_gaps` 与 observation/daily 的 gap 计数，不补 0、不阻断其它特征。
- 实时 633 适配器：`marketdata/application/strategy_temperature.py::StrategyTemperatureProvider`（`main.py` 装配进 runner 的 `temperature_provider`，随 `MarketDataContainer.strategy_temperature_provider` 构建）：
  - `market_temperature_score` = `GetMarketTemperature` 的 `fact.temperature.score`（`available=true` 且分数非空才给值）；
  - `stock_microstructure_score` = `GetStockTemperature(include_points=False, include_relative_strength=False, window_seconds=180)` 的 `fact.microstructure` 经 633 纯函数 `stock_microstructure_score_from_micro` 折成 0–100 分（按代码映射）；与回放/回退路径同一公式；
  - `sector_temperature_score` = 本地行业板块映射（`sector_members_by_board(kind="industry")` 反查，只取 `sector_meta.kind='industry'` 的板块，概念板块不混入；同代码属多个行业时按 board_code 升序取第一）→ 每唯一板块调 `GetSectorTemperature`，取 `fact.sector_temperature.strength.rank_pct`（0..1）× 100（按代码映射）；
  - 市场与板块查询重 DB 做 15s TTL 缓存、行业成分映射 300s 缓存；个股微观每拍实时读 ring，不缓存；
  - 任一子块缺失/异常写 `gaps`：`temperature.market_unavailable`、`temperature.sector_unavailable`、`temperature.sector_member_missing`、`temperature.sector_score_unavailable`、`temperature.stock_unavailable`（不含 0 占位）；runner 在 `temperature_gaps` 原样记录并把有 gap 的拍计入 observation/daily 的 `gaps_count`/`gap_ticks`（不阻断其它特征评估）。

窗口计算口径写进 `strategy/domain/rule_features.py` 纯函数：输入 `(code, now, frames: Sequence[RingEntry], temperature: Mapping | None)` 输出 `Mapping[str, Decimal | None]`；实时用 `ring.series(code, limit=...)`（lookback 默认 360s 即 120 拍，配置 `strategy_frame_lookback_seconds=360.0`），回放用 `DecisionContext.recent[code]` 同构转换。**实盘与回放的公式是同一个函数**（转成统一 `FeatureFrame` 输入）。

### 4.4 意图计算（价格/手数/止损止盈，实盘与回放同源）

`strategy/domain/rule_intent.py` 纯函数，被 runner（实盘）与 `RuleReplayStrategy`（回放）共同调用：

- `resolve_limit_price(side, ref_price, offset_bps, limit_up, limit_down) -> Decimal`：买入 `ref × (1+bps/10000)`、卖出 `ref × (1-bps/10000)`，`round 0.01` 后夹在 `[limit_down, limit_up]`；`ref_price` 实盘取「买用 `best_ask`（缺则 `price`）、卖用 `best_bid`（缺则 `price`）」，回放取可见帧的合并价（与 636 `_submit` 同口径）。
- `plan_buy_qty(equity, price, sizing_pct, code, available_cash) -> int`：与 636 `_submit` 同公式（`money(equity × sizing_pct/100) / price` → 向下按板块申报单位对齐，再按可用资金逐手递减至可付含费金额）；板块申报单位复用 `trading.domain` 的 `validate_buy_qty`/`align_lot`（若现有为私有则导出公开别名，记入 S3 改动清单）。
- `plan_sell_qty(attributed_qty, sellable_qty) -> int`：`min(attributed_qty, sellable_qty)`，不足 100 股按零股规则由既有 `validate_sell_qty` 裁决。
- `ratio_price(cost_price, pct) -> Decimal`：`round_price(cost_price × (1 + pct/100))`，`pct` 带符号（止损负、止盈正）；从 `trading/application/protection.py` 的 `_resolve_pct` 抽出为公开纯函数 `ratio_price`，OCO 与回放/守卫共用，**S2 完成抽出**。
- `to_protect(spec.protect, qty) -> dict | None`：`{"stop_loss_pct": "-5", "take_profit_pct": "8", "qty": qty}`（字符串化与 `validate_protect` 入参一致；符号转换只发生在这一个函数，单测钉住）。

**口径差异（明确记录、不当 bug）**：实盘止损止盈由 OCO 在 trigger engine 每轮按最新行情触发（无可见性延迟、价格由 OCO 解析）；回放由策略在决策点用 `recent` 可见帧按 `ratio_price` 模拟卖意图，且 636 `decision_lag_seconds` 带来延迟。二者阈值公式同源，成交时点不同（636 §已知缺口已有记录）。

### 4.5 两层校验

1. **静态校验（纯领域，`strategy/domain/rule_spec.py`）**：字段白名单/范围/深度、代码格式、窗口顺序、`protect` 符号、`binding` 必填；产出 `RuleSpecError(code, path, message)` 列表。错误码：`spec.invalid_json`、`spec.unsupported_schema`、`spec.unknown_field`、`spec.missing_field`、`spec.out_of_range`、`spec.too_complex`、`spec.no_exit`、`spec.bad_code`、`spec.bad_window`、`spec.bad_condition`、`spec.bad_op`、`spec.unknown_feature`、`spec.invalid_protect`。
2. **绑定校验（application，`ValidateRuleVersion`）**：账户存在且属于调用者；agent 存在、绑定到该账户（`agent_account_binding` active）且归属一致；`trial_budget` 存在、`account_id` 一致、`playbook_key/version` 等于 spec binding、`status == "active"`；`playbook`/`playbook_version` 存在；`universe.codes` 去重后 ≤20。错误码：`binding.account_not_found`、`binding.account_forbidden`、`binding.agent_not_bound`、`binding.budget_not_found`、`binding.budget_mismatch`、`binding.budget_inactive`、`binding.playbook_not_found`。
3. 校验失败：HTTP 422 `{fact, gap, evidence, as_of}`，`fact.errors[]` 带 code/path/message；**状态不变**（保持 `draft`），`validate_report` 记最后一次失败摘要。校验通过：`draft → validated`，`validate_report` 记 `{ok:true, spec_hash, checked_at, feature_catalog_version, warnings[]}`（例如 633 历史特征在回放会 Unknown → warning `feature.replay_unavailable`）。

### 4.6 为什么不是脚本/SQL/外部调用

- 脚本/模板表达式需要沙箱、资源限制与求值安全评审，且无法在静态阶段判断「它会下什么单」；白名单 DSL 可在校验阶段枚举全部可触发的意图形状。
- 规则必须能在 636 回放里以确定方式重放；任意外部调用会破坏回放复现与 `data_fingerprint` 的可信度。
- 板规/风控口径只能由平台代码定义；规则只做「选择」，不做「执行」。

## 5. 状态机、门槛与停用语义

### 5.1 状态集合（定死）

版本（`strategy_rule_version.status`）生命周期没有「漂移中的 failed」状态：失败要么是**转换被拒**（状态不变，本次请求返回错误），要么是**自动停用**（`active → auto_stopped`，带原因）。枚举只有 9 个：

`draft`、`validated`、`replay_checked`、`shadow`、`active`、`paused`、`standby`、`auto_stopped`、`retired`。

- `standby`：曾被 `active`，因同规则新版本被启用或被人工暂停后的旧活跃版本；不再评估、不再开新仓，**保留既有退出单与 OCO 保护腿**；可 `resume`（回 `active`，需满足 §5.5 总闸与预算 active）。
- `auto_stopped`：自动停用终态之一（不是终点，只能转 `retired` 或经人工 `resume` 回 `active`——`resume` 需重新通过 §5.4 的预算/门槛检查）。
- `strategy_rule.status` 是派生镜像：等于该规则**数值最大的未 `retired` 版本**的状态；`current_version` 也是最大未 `retired` 版本号。只有规则下所有版本都已 `retired` 时 `strategy_rule.status='retired'`（此时 `current_version` 保留全部版本中的最大版本号），规则级终态（所有版本不可再激活）。**单版本退役只改该版本，不让其它未 retired 版本失效**；新版本编号 `n+1` 始终按全部版本（含 retired）最大版本号 +1，不复用已退役编号。

### 5.2 状态转换表（全部入口，别的路径一律 `state.invalid_transition`）

| # | 动作 | 从 → 到 | 谁可调 | 前置与副作用 |
|---|---|---|---|---|
| 1 | 创建规则 | — → `draft`(v1) | owner / agent | 绑定 account/agent 校验；写 audit `strategy.rule.created` |
| 2 | 存草稿 | `draft` → `draft` | owner / agent | 仅 `draft` 可改 spec 与 binding；重算 `spec_hash`；写 audit `strategy.rule.draft_saved` |
| 3 | 新版本 | 任意非 `retired` → `draft`(v=n+1) | owner / agent | 可选 `copy_from_version`；`n+1 ≤ strategy_max_versions(20)`；规则若 `active` 不变，旧版仍跑 |
| 4 | 校验 | `draft` → `validated` | owner / agent | §4.5 两层校验全过；写 `spec_hash`、`validate_report`、audit `strategy.rule.validated`；失败 422 状态不变 |
| 5 | 回放门槛 | `validated` → `replay_checked`（仅当门槛通过） | owner / agent | 调 636 回放写 `strategy_replay_gate`；`conclusion_allowed=true` 且 `engine_version=1` 且 `spec_hash` 匹配才转；否则留 `validated` 返回门槛记录与失败原因（不是错误）。**重跑**：`validated` / `replay_checked` / `shadow` / `paused` / `standby` / `auto_stopped` 均允许重跑（门槛 30 天过期或从非 active 状态恢复前必须重跑；`standby` 被新版本降级后门槛过期时须原地重跑才能恢复）；只有 `validated` 通过时才推进状态，其它状态保持原状态、仅把版本 `replay_gate_id` 指向本次新记录；`draft` / `retired` / `active` 一律 409 `state.invalid_transition` |
| 6 | 进影子 | `replay_checked` → `shadow` | owner / agent | 门槛未过期（§5.3）；`shadow_reset` 清空影子观测起点；`strategy_shadow_observation` 建行；写 audit `strategy.rule.shadow_entered` |
| 7 | 启用 | `shadow` / `standby` / `auto_stopped` / `paused` → `active` | owner / agent | 门槛仍有效；影子资格达标（仅从 `shadow` 进时校验）；§5.5 总闸允许（否则 409 `strategy.switch_blocked`）；预算 `active` 且 binding 一致；同规则其它 `active` 版本转 `standby` 并 best-effort 撤其未成交 BUY；≤ `strategy_max_active_versions(200)`；写 audit |
| 8 | 暂停 | `active` → `paused`；或 `standby` → `paused`（规则级暂停时同规则所有 `active`/`standby` 一起） | owner / agent（admin 可紧急暂停，§9.3） | 仅停新开仓（drain-only，§5.6）；可选 `cancel_open_buys=true` 追加 best-effort 撤未成交 BUY；写 audit `strategy.rule.paused` |
| 9 | 恢复 | `paused` / `standby` / `auto_stopped` → `active`（或回 `standby` 如启用的是别的版本） | owner / agent | 门槛仍有效（过期先重跑门槛，`standby` 可原地重跑）；总闸允许；预算 active；写 audit `strategy.rule.resumed` |
| 10 | 退役 | 任意非 `retired` → `retired`（单版本或整规则） | owner / agent（admin 可紧急退役，§9.3） | 终态；同 auto_stop 的撤离步骤（撤未成交 BUY + 成交前守卫拒 BUY）；`retired` 后不可恢复；写 audit `strategy.rule.retired`；单版本退役只改该版本（规则镜像回最大未 retired 版本）；整规则退役要求规则尚未 `retired`，已 `retired` 再调整规则退役返回 409 `state.invalid_transition` 且不重复写审计 |
| 11 | 自动停用 | `active` → `auto_stopped` | 系统 | §5.7 原因触发；写 audit `strategy.rule.auto_stopped` |
| 12 | 账户策略开关 | `strategy_account_switch.enabled` 置 true/false | owner / admin | 不改变版本状态，只做执行闸与成交前守卫（§5.5）；写 audit `strategy.account_switch.set` |

---

### 5.3 回放门槛（复用 636，不自造阈值）

- 用例 `RecordReplayGate` 构造 636 请求：`start_date/end_date` 由调用方给（缺省最近 20 个交易日，跨度 ≤ 36 自然日——比 636 上限 90/20 更保守），`codes = spec.universe.codes`，`strategy.kind = "rule"`（§10 S2），`config = {let_ratio:1.0, queue_enabled:true, max_book_age_seconds:10, max_quote_age_seconds:60, max_orders: spec.limits.max_orders_per_day × 交易日数，account_rules: 目标预算对应账户的 mandate/allowed_boards/allowed_playbooks（取自既有账户规则查询）}`。
- 门槛通过判据（**只有这三条，全部来自 636 已有输出**）：
  1. `summary.conclusion_allowed == true`（636 围栏本身要求：非合成、平仓 ≥ `min_samples=10` 且围栏要求 ≥30 笔、覆盖缺失 ≤50%、交易日 ≥2、无阻断告警）；
  2. `input.engine_version == "intraday-replay/1"`；
  3. `input.spec_hash == version.spec_hash` 且 `input.data_fingerprint` 非空。
- 门槛参数由服务端固定生成（`codes` 来自 spec、`config` 取上面的默认值 + 账户 `account_rules`、`max_orders` 按交易日数放大），**API/MCP 调用方不传/接受 `config` 覆盖**（任何非空 `config` 返回 422 `strategy.gate.invalid_config`），防止调用方削弱门槛口径。`spec_hash` 由服务端对实际执行（重新归一化）的 `rule_spec` 重算后与版本一致才发起回放，执行时策略再按同一 canonical 值比对，636 回显的 `input.spec_hash` 必须等于该值。

门槛记录 `strategy_replay_gate` 不可改；多次回放保留多次，版本以 `replay_gate_id` 指向最新一条通过或失败记录；**最新一条决定门槛是否有效**（`gate_valid = latest.conclusion_allowed && created_at + strategy_gate_valid_days >= now`，POST/GET/进影子/启用/runner 统一走这一口径）。通过记录有效期 `strategy_gate_valid_days=30`（自然日，按 `created_at`）；过期后启用/恢复返回 409 `strategy.gate_expired`，需重跑门槛；可重跑状态为 `validated` / `replay_checked` / `shadow` / `paused` / `standby` / `auto_stopped`（`standby` 原地重跑保持 `standby`，`draft` / `active` / `retired` 409 `state.invalid_transition`）。同版本尽量串行化门槛执行（事务级 advisory lock + 写回时重查最新 gate 与版本状态，避免旧结果覆盖较新 gate）。spec 只要改动（新版本）`spec_hash` 变，旧门槛天然不匹配。
- 门槛失败不改状态、不计入任何限额；`GET .../replay-gate` 返回 636 的 `summary`、`warnings`、`data_fingerprint`、`as_of` 与失败条目的 `reason_code`（`gate.not_allowed` / `gate.insufficient_trades` 只是归类，实际原文在 `summary`）。

### 5.4 影子资格（定死，数值放配置但默认如下）

进入 `shadow` 后，runner 每拍照常评估但不调 `place_order`。观测汇总在 `strategy_shadow_observation`（单版本一行累计，跨日不清零）：`covered_seconds`（**墙钟口径**：本拍至少有一个代码被有效评估时 +1 个拍间隔秒数，不乘代码数，保证 `>= 1800` 等于连续竞价累计 30 分钟）、`evaluations`（逐代码有效评估次数）、`triggers`（实际落库的影子信号次数）、`gaps_count`、`invariant_errors`。启用（从 `shadow`）要求全部满足：

1. `covered_seconds >= strategy_shadow_min_seconds`（默认 1800 = 30 分钟连续竞价覆盖）；
2. `evaluations >= strategy_shadow_min_evals`（默认 20）；
3. `invariant_errors == 0`（不变量：同一拍 fire_seq 不重、未在非交易时段触发、未对 `Unknown` 触发）；
4. 门槛仍在有效期（§5.3）。

触发器（影子中的条件成立）**先按冷却节流**（`b` 腿用 `entry.cooldown_seconds`、`s` 腿用 `exit.cooldown_seconds`，影子共享 `strategy_code_state.last_shadow_at` 一列）再判单版本单日上限 `strategy_shadow_max_signals_per_day=2000`（超限后当日不再落行、不推进 `last_shadow_at`、只累计 `shadow_cap` skip 聚合，且**不虚增 `triggers`/`triggers_today`/`shadow_triggers`**）；影子记录**不模拟成交**、不进入任何预算/绩效口径。

### 5.5 总闸（五层，按检查顺序，互不冒充）

| 层 | 开关 | 存储 | 谁写 | 作用范围与语义 |
|---|---|---|---|---|
| 1 | `strategy_rules_enabled` | `Settings`（环境变量 `STRATEGY_RULES_ENABLED`，**默认 False**） | 运维/部署配置 | False 时不注册 runner job、不评估、影子/启用写接口返回 503 `strategy.feature_disabled` |
| 2 | `kill_switch`（既有） | `config` 表 `risk.kill_switch`（既有 `KillSwitch`） | admin（`risk:killswitch:write`） | 平台级事故：runner 评估跳过（skip 原因 `kill_switch`），`place_order` 拒新单；**已有挂单仍可成交**（既有语义，撤单不经过）；不自动停用版本 |
| 3 | `strategy_account_switch`（新表） | `strategy_account_switch.enabled` | owner / admin | 账户级止血：该账户下所有策略版本停新开仓（runner 跳过 `account_switch`）、best-effort 撤该账户策略未成交 BUY、成交前守卫拒 BUY 成交（fail-closed）；不改版本状态；退出卖单与 OCO 保护腿照常 |
| 4 | `agent.autoexec_enabled`（既有） | 既有 agent 记录 | owner | 策略单（含条件退出单）统一用 `session_access="held"`，过既有 `ensure_autoexec_allowed`：owner 关闭该 agent 自动执行时，`risk.autoexec_disabled` 拒绝新单。runner 在发单前预检该开关：关闭 → 直接 `auto_stop(reason='autoexec_disabled')`，不逐单撞拒；已挂 OCO 保护腿是既有 `origin="risk_trigger"`，不受此闸门影响 |
| 5 | `trial_budget` 状态（既有） | `trial_budget.status` | 635 用例/平台 | 预算非 `active` 或绑定不一致 → 发单前 `auto_stop(trial_budget_inactive / trial_budget_mismatch)`；预算额度类拒单走 `place_order` 内 `_authorize_trial` |

补充：`session_access="held"` 带来第二条约束——非交易时段 `ensure_held_window` 拒 `risk.held_session_forbidden`。runner 只在连续竞价 09:30–11:30 / 13:00–14:57 评估（ring 只在该时段有数据），因此正常不会命中；若系统时钟/边界竞态命中，按 reject 记录但**不**计入 auto_stop 阈值（原因 `risk.held_session_forbidden` 归入 `non_autostop_rejects`）。

### 5.6 人工暂停（drain-only）与自动停用的差异（定死）

| 维度 | 人工 `pause` | 系统 `auto_stop` |
|---|---|---|
| 谁触发 | owner / agent（admin 也可，见 §9.3） | 系统（§5.7 原因） |
| 新开仓 | 停 | 停 |
| 在途未成交 BUY 挂单 | **默认保留**（可被 matcher 继续成交）；传 `cancel_open_buys=true` 才 best-effort 撤 | **一律 best-effort 撤**（复用既有撤单用例，失败记 gap 不阻塞状态落库） |
| 成交前守卫 `allow_strategy_fill`（BUY） | 放行（因为仍在途、属人工选择保留） | **拒（fail-closed）**：版本非 `active` 或对应状态下订单仍试图成交 → 拒成交、同事务撤单、记 `fill_rejected` gap |
| 退出卖单与 OCO 保护腿 | 继续有效 | 继续有效（保护腿是 `origin="risk_trigger"`，SELL 在守卫一律放行） |
| 恢复 | `resume` | 人工 `resume`（重过门槛/总闸/预算） |
| 为什么不同 | 人工暂停用于「先不开新仓、让已有计划走完」；owner 可加 `cancel_open_buys=true` 立刻清空 | 自动停用由异常/预算/同意收回触发，语义必须与 635「预算停用即撤在途」和 kill_switch「新单拒」一致：不允许出现「规则已停用但挂单还能成交」的安全泄漏 |

### 5.7 自动停用原因（全集，无其它）

| 原因码 | 触发点 | 计数方式 |
|---|---|---|
| `rejects_limit` | 当日 reject 达到 `spec.limits.max_rejects_per_day` 或默认 `strategy_default_max_rejects_per_day=5` | 发单拒单后 |
| `trial_budget_inactive` | runner 发单前预查或 `place_order` 拒单码为 `strategy.trial_budget.{paused,exhausted,expired,retired,not_found,deadline_reached,not_active}` | 立即 |
| `trial_budget_mismatch` | 拒单码 `strategy.trial_budget.{account_mismatch,agent_mismatch,playbook_mismatch,playbook_version_mismatch}` | 立即 |
| `trial_budget_rejected` | 拒单码 `strategy.trial_budget.{daily_loss_limit,cumulative_loss_limit,drawdown_limit,trades_total_limit,trades_per_day_limit,per_trade_limit,position_limit,metrics_unavailable}`（`deadline_reached`/`not_active` 归 `trial_budget_inactive`） | 立即 |
| `autoexec_disabled` | runner 预检持有账户的 agent `autoexec_enabled=false` | 立即 |
| `role_trading_disabled` | 发单前预检 agent 角色 `trading_enabled=false`（拒单码 `role.trading_disabled`） | 立即 |
| `account_archived` | 发单前预检 `capital_account.archived_at` 非空 | 立即 |
| `strategy_guard_unavailable` | 策略守卫或试验预算守卫未装配（fail-closed，拒单码 `strategy.guard_unavailable`、`strategy.trial_budget.guard_unavailable`、`strategy.trial_budget.not_persisted`） | 立即 |
| `order_error` | `place_order` 抛出非 `DomainError` 的异常（记日志 + `strategy_signal.status='error'`） | 立即 |

**不触发自动停用**（无状态变化，只记 skip 或 reject）：`kill_switch`、`account_switch`、`strategy_rules_enabled=false`、`no_quote`/`quote_stale`/`ring_unavailable`（行情缺口）、`t1_locked`、`limit_up`/`limit_down`、`risk.held_session_forbidden`（边界竞态）、`risk.autoexec_disabled`（已被预检提前拦截，不会走到发单）。

### 5.8 自动停用执行顺序（安全关键）

1. **短事务 A**：`SELECT ... FOR UPDATE` 锁版本行；仅当状态为 `active` 时改 `auto_stopped` + `auto_stop_reason` + `auto_stop_detail` + `auto_stopped_at`，写审计 `strategy.rule.auto_stopped`；提交。状态位先落，保证「停用」对并发中后续评估/下单立即可见。
2. **撤离 B（best-effort，独立事务，不阻塞 A）**：列出 `oms_order` 中 `strategy_version_id = 该版本` 且 `status ∈ (pending, partial 未成交部分)` 的 BUY 订单，逐笔调用既有撤单用例（与 635 `_stop_budget` 相同的 `cancel_order_locked` 路径，释放冻结）。每笔失败记 `strategy_skip_stat(reason='auto_stop_cancel_failed')` 计数 + 结构化日志，接口不报错。
3. **成交前守卫 C（不依赖 B 成功）**：`allow_strategy_fill` 在每次 BUY 成交落库前读版本状态与账户开关（`active`/`paused` 且账户开关未启用才放行；账户开关启用**优先于**状态判定，即使 `paused` 也按 `account_switch` 拒绝）；其余一律拒绝并同事务撤单、记 `fill_rejected` gap（fail-closed；版本行不存在也拒）。守卫读取版本/规则/开关行加 `FOR SHARE` 锁，锁序 rule → version → switch，与自动停用/退役/开关写入互斥，避免「停用已提交但结算读到旧状态」。
4. 已成交持仓由规则自身退出条件与新版本的退出规则管理（持仓不随版本停用消失）；OCO 保护腿继续有效。停用后的残余持仓在详情与 health 里显式列出（`orphan_positions`），提示 owner 手动处理或新建版本接管。

## 6. 执行机制

### 6.1 runner 位置与调度

- 新增 `strategy/application/rule_runner.py` 的 `StrategyRuleRunner`，在 `backend/app/main.py` 当 `settings.strategy_rules_enabled` 为真时实例化并 `scheduler.add_interval_job("strategy-rule-runner", settings.strategy_rule_runner_interval_seconds, runner.run_tick)`；复用 `DataScheduler` 的冷却/防重入/`task_run` 留痕/异常兜底（不新建调度器、不加无界 `while` 轮询）。
- 与 `matcher`（3s）同节拍：matcher 负责成交撮合，runner 只负责策略判定与发单；一张策略买单从入队到成交最坏经过「下一拍 matcher」。
- **多实例/单飞**：每拍先取**事务级** `SELECT pg_try_advisory_xact_lock(hashtext('strategy-rule-runner'))`（常量 key；随本拍事务提交/回滚自动释放，异常回滚也不会把锁泄漏回连接池）；拿不到说明别的实例在跑，本拍跳过（记 `advisory_skipped` 计数，不写信号）。单进程部署下这个锁恒成功，无额外开销。
- **状态变更并发与锁序**：`PauseRule`/`ResumeRule`/`RetireRule`/`ActivateRule`/`auto_stop_version` 统一先对 `strategy_rule` 行 `SELECT ... FOR UPDATE`，再取 `pg_advisory_xact_lock(hashtext('strategy-rule-active-limit'))`（启用/恢复），最后锁版本行（锁序 rule → advisory → version；`auto_stop_version` 为 rule → version）。同一规则并发 `resume` 两个版本最终恰一个 `active`、另一个 `standby`；跨规则 `strategy_max_active_versions` 上限由同一 advisory 锁串行保护。
- **每拍时间预算** `strategy_rule_runner_tick_budget_seconds=1.0`：按版本顺序处理，超过 deadline 立即停手、剩余版本留到下一拍（不记 skip、记 `deadline_deferred` 计数）；`strategy_rule_runner_eval_budget_seconds=0.3` 为单个版本内特征计算的软上限（超出即停止剩余代码评估、记 `deferred_versions`，留到下一拍）。**逐版本 SAVEPOINT（`session.begin_nested()`）隔离**：某版本抛异常只回滚该版本 savepoint、继续后续版本，并把 `invariant_errors += 1` 持久化到该版本 `strategy_shadow_observation`（`qualified_at` 要求 `invariant_errors == 0`，因此不会再置位）；每版本评估耗时计入 `strategy_daily_state.duration_ms_total/duration_ms_max`。
- 评估对象：`strategy_rule_version.status IN ('active', 'shadow')` 且规则未退役的版本。active 版本走完整闸门；shadow 只写信号与观测。

### 6.2 每拍流程（定死顺序）

1. 先按上海时间检查连续竞价（`is_trading_day(to_cn(now).date())` 且 `is_continuous_trading(to_cn(now))`：09:30–11:30 / 13:00–14:57，与 quote_stream collector 同口径）；非交易日 / 非连续时段整拍返回 `ring_unavailable`，不读 ring、不评估、不写信号。再读 `ring = app.state.quote_stream_ring`；为 `None` 或 `ring.last_frame()` 为空（流未启用）→ 本轮 `ring_unavailable` 跳过（`strategy_rules_enabled=true` 但 `quote_stream_enabled=false` 是配置错误，启动时 warn 并 health 标 degraded）。
2. 一次查询取所有 active/shadow 版本（联合 rule 与 binding），按 `account_id, rule_id, version` 排序；按账户缓存总闸快照（`kill_switch`、`strategy_account_switch`、agent `autoexec_enabled`/角色 `trading_enabled`、`trial_budget.status`、账户 `archived_at`），每个账户每拍只查一次。
3. 对每个版本：
   - 若账户级/全局闸门阻断：对应版本只累计 skip（`kill_switch`/`account_switch`），active 版本若命中 `autoexec_disabled`/`trial_budget_inactive`/`role_trading_disabled`/`account_archived` → §5.8 自动停用；继续下一版本。
   - 读该版本当日 `strategy_daily_state`（没有则视为 0）和逐代码 `strategy_code_state`。
   - 对 `spec.universe.codes` 逐个：找 `ring.latest(code)`；无 → skip `no_quote`；帧 `ts` 年龄 > `strategy_quote_max_age_seconds(15.0)` → skip `quote_stale`；否则算特征（§4.3：`frames = ring.series(code, limit=lookback_frames)`，lookback 按 `strategy_frame_lookback_seconds=360.0` 折算拍数）+ 温度（仅 active/shadow 且 633 有快照时带 `market_temperature_score` 等）。
   - **入场评估**（仅 active；shadow 只判条件）：当前时刻在 `entry.window` 内、`entries < max_entries_per_day`、`code.entries_today < max_entries_per_code_per_day`、冷却已过（`now - last_entry_at ≥ entry.cooldown_seconds`）、当前无该代码在途策略买单（同一版本+代码有 pending BUY → skip `order_in_flight`）、报价不在涨停（`price >= limit_up` → skip `limit_up`）、`when` 求值 `True` → 走 §6.3 认领与下单；`False`/`Unknown` → 不写信号，累计 `evals`。
   - **退出评估**（active）：按顺序：① `protect` 止损止盈交给 OCO（runner 不发单，OCO 触发引擎负责）；② `exit.when` 对 `strategy_position` 中该版本有持仓代码求值 `True` 且持仓可卖 → 发退出单（受 `exit.cooldown_seconds`、当日 `max_orders_per_day` 限制）；③ 到 `exit.time` 且当前时刻 ≥ 该时刻、当日尚未为该代码发过时间退出单 → 发退出单（幂等键含 `x` leg，一天一次）。可卖数量 `sellable = min(strategy_position.qty, position.sellable_qty)`；`sellable ≤ 0` → skip `t1_locked`/`no_position`；报价在跌停（`price <= limit_down`）→ skip `limit_down`；同一代码已有策略 SELL 挂单 → skip `order_in_flight`。
   - shadow 版本同样跑入场/退出条件判定但不产生意图（不查 `order_in_flight`/可卖，只判条件）：入场只在 `entry.window`（闭区间 `[start, end]`，`rule_spec.in_entry_window`）内判，窗口外按 `window_closed` 聚合 skip（不入场）；退出独立判 `exit.when` 与 `exit.time`（`now ≥ exit.time` 起可按 `s` 腿触发，午休后第一拍即触发）；入场/退出分别按 `entry.cooldown_seconds` / `exit.cooldown_seconds` 节流；条件 `True` 且冷却已过、未超日限 → 写 `strategy_signal(mode='shadow', status='shadow')`，更新 `last_shadow_at` 与 `strategy_shadow_observation`；`snapshot.market_ctx` 写真实温度/微观分与 `temperature_source`/`temperature_gaps`。
4. 拍末把 `strategy_daily_state` 的今日计数（`evaluated_codes` 逐拍累加本拍有效评估代码数、`duration_ms_*` 累计/取最大）与 `strategy_shadow_observation` 的覆盖秒数（**墙钟**：本拍有有效评估代码时 +1 个拍间隔，不乘代码数）用一次提交写回；每 `strategy_stats_flush_interval_seconds=10.0` 或状态变化时立即回写。

### 6.3 幂等、认领与三段式下单

沿用 `trigger_engine` 的三段式（认领 → 调 `place_order` → 回写），但认领行落在 `strategy_signal`：

1. **认领（短事务 A）**：`INSERT INTO strategy_code_state ... ON CONFLICT DO NOTHING` 保证 `(version_id, code)` 行存在（新交易日把 `trade_date` 重置为今日、`entries_today` 清零）；`SELECT ... FOR UPDATE` 该行 + 锁 `strategy_daily_state(version_id, trade_date)` 行（upsert）；在锁内复查：版本仍 `active`、`entries < max_entries_per_day`、`code.entries_today < max_entries_per_code_per_day`、冷却已过、`orders < max_orders_per_day`；通过则 `fire_seq = fire_seq + 1`，组合 `idempotency_key = f"srule:{version_id}:{code}:{trade_date:%Y%m%d}:{fire_seq}:{leg}"`（`leg` ∈ `b` 入场 / `s` 条件退出 / `x` 时间退出；最长约 46 字符，`oms_order.idempotency_key` 为 `TEXT` 无长度限制），`INSERT strategy_signal(status='claimed', fire_seq, idempotency_key, features, ref_price, intent_price, intent_qty, as_of, snapshot)`；提交。唯一约束 `uq_strategy_signal_idempotency_key` 兜底，冲突即视为已认领。
2. **下单（独立事务 B）**：调 `order_uc.place_order(repo, market, settings, cmd, principal_id=None, now=now, trial_guard=getattr(repo, "trial_guard", None), limit_up_history=..., scene_memory=...)`，其中 `repo` 来自 `TradingContainer._guarded_repo_scope` 同款装配（`trial_guard=SqlTrialBudgetGuard(session)`、`strategy_guard=SqlStrategyExecutionGuard(session)`——S3 在 `container.py` 的 `_guarded_repo_scope` 里追加一项构造参数）。成功：`place_order` 返回订单（`duplicate=True` 表示该幂等键已有订单，说明崩溃恢复重试，直接采用）；`DomainError`：拿 `exc.code` 作为 `reject_code`。`place_order` 内部 `_authorize_strategy` 检查版本状态：非 `active` 抛 `strategy.version_inactive`（fail-closed）。
3. **回写（短事务 C）**：`UPDATE strategy_signal SET status='placed', order_id=...`，`UPDATE strategy_code_state SET last_entry_at=now, entries_today+=1`（或退出计 `last_exit_at`），`UPDATE strategy_daily_state SET entries+=1 / orders+=1`（或 `rejects+=1`）；若 `rejects` 达阈值 → 在同一事务后转 §5.8 自动停用。退出单（`s`/`x`）不占 `entries` 计数，但占 `orders` 与 `rejects`。

**崩溃/重放/并发恢复**：schema 上 `strategy_signal.status='claimed'` 且 `created_at` 超过 `strategy_claim_timeout_seconds=15.0` 的认领行，由下一拍（同一 advisory lock 内，单飞）认领修复：用该行的 `idempotency_key` 调 `find_order_by_idempotency`——查到 → 按 `placed` 回写（补 `order_id` 与计数）；查不到 → **不重发**，标记 `status='rejected'`, `reject_code='claim_unknown'`，计 `rejects`（保守：宁可漏一单不可重下一单；下次触发需等冷却）。`place_order` 自身用全局唯一 `idempotency_key` 兜底，即便重复调用同一 key 也返回原单不新建。

**`_authorize_strategy`（`trading/application/orders.py` 既有 `_authorize_trial` 之后）**：`if cmd.strategy_version_id is None: return`；否则调 `getattr(trial_guard 的对象?——不：单独 guard) ` 具体为 `place_order(..., strategy_guard=None)` 新关键字参数，由调用方（runner、trigger_engine 转发、REST 透传不涉及）传入；`strategy_guard.authorize_order(action=..., side, order fields)`：BUY 需版本 `active`、账户开关未启用且归属列齐全（`strategy_rule_id/strategy_version_id/strategy_signal_id` 均非空）；SELL 对该版本一律放行（退出/保护腿）；`guard` 未装配且带 `strategy_version_id` → 拒 `strategy.guard_unavailable`（fail-closed）。非策略命令不经过此函数（`strategy_version_id is None` 直接返回）。

### 6.4 冷却与计数口径（定死）

| 概念 | 存哪 | 口径 |
|---|---|---|
| `fire_seq` | `strategy_code_state.fire_seq`（`(version_id, code)` 唯一） | 每认领一次 +1，跨日不清零，只用于幂等键 |
| 入场冷却 `last_entry_at` | `strategy_code_state` | 仅在 `status='placed'` 回写时更新；被拒不算冷却 |
| 退出冷却 `last_exit_at` | `strategy_code_state` | 同上（条件退出）；时间退出另用幂等键 `x` leg 保证一天一次 |
| 影子冷却 `last_shadow_at` | `strategy_code_state` | 仅影子触发写信号时更新 |
| `entries_today`（代码级） | `strategy_code_state.trade_date` + `entries_today` | 进入新交易日时清零；只计入场 |
| `entries` / `orders` / `rejects_autostop` / `rejects_other`（版本级当日） | `strategy_daily_state`（`(version_id, trade_date)` 唯一） | `entries`=入场 placed；`orders`=全部发单尝试（每次调 `place_order` 计 1，含被拒）；`rejects_autostop`=§5.7 可自动停用类拒单（含 `order_error`、`claim_unknown`、`strategy.guard_unavailable`）；`rejects_other`=非停用类拒单（如 `risk.held_session_forbidden`）；`orders` 在认领成功时 +1，`rejects_*` 在回写 reject/error 时 +1；`account.busy` 可重试（见 §6.3）会回退 `orders`/`fire_seq` 并删除 claimed 信号，不落终态 |
| 阈值口径 | `strategy_daily_state.rejects_autostop` | 只与 `max_rejects_per_day`（或默认值）比较；`rejects_other` 永不触发自动停用 |

### 6.5 时段、T+1、停牌、缺口处理

| 场景 | 行为 |
|---|---|
| 非交易日 / 非连续竞价（09:30–11:30、13:00–14:57 之外） | runner 在调用 ring 前先按上海时间显式检查 `is_trading_day` + `is_continuous_trading`（与 quote_stream collector 同口径）；非连续时段整拍返回 `ring_unavailable`，不读 ring、不写信号不评估（不依赖 ring 碰巧无帧） |
| 午休（11:30–13:00） | ring 不采；尤其 `exit.time` 落在午休时，13:00 第一拍到点即触发（`now ≥ exit.time`） |
| 集合竞价 09:15–09:25 | 不评估（ring 无数据）；`entry.window.start` 强制 ≥ 09:30，`exit.time` 强制 ≤ 14:57 |
| 个股停牌/无行情 | `no_quote` skip，不补 0；`place_order` 仍有行情闸门兜底 |
| 帧陈旧 (>15s) / ring 为空 | `quote_stale` / `ring_unavailable` skip；不产生意图；`strategy_daily_state.gap_ticks += 1` |
| 流数据单个字段缺失（如无五档） | 依赖该特征的叶子为 `Unknown`，三值逻辑不触发；记 `feature_unknown` 计数 |
| T+1 | 退出只按 `min(strategy_position.qty, position.sellable_qty)` 下单；当日买入不可卖 → `t1_locked` skip（当天 `exit.when` 为真也不发） |
| 涨停 | 买入前预查 `price >= limit_up` → `limit_up` skip；跌停卖出 → `limit_down` skip；由 `place_order` 价格笼子/涨跌停校验再兜底 |
| 科创板/创业板/北交申报单位 | 复用 `plan_buy_qty` 的板块对齐与 `place_order` 的 `validate_buy_qty` |
| 资金不足 | 由 `place_order` 拒 `risk.insufficient_cash`，记 reject（计入阈值） |
| 已有在途策略单 | 同版本+代码存在 `pending` BUY（或 SELL 方向相反）→ `order_in_flight` skip |
| `kill_switch` / `account_switch` | 拍前预检（§5.5），skip `kill_switch` / `account_switch`，不落信号不计数 |

### 6.6 与订阅、watch、唤醒、预算的关系

- **不依赖也不改** `quote_stream_subscription` 租约与 `MarketWatchStreamAdapter`：runner 直接读 `ring.latest/series`；若某代码不在 ring scope（631 默认 scope=持仓∪在途委托∪观察池∪活跃池）→ `no_quote`（运维可在现有观察池加该代码，或后续把策略 codes 并入 scope loader，列 §13）。
- **不新增模型唤醒**：不写 `market.watch_hit`、不发对话/agent 唤醒事件；信号只落 `strategy_signal`，由 API 与页面读取；盘后复盘走既有唤醒与 `strategy_rule_signals` 工具。
- **预算**：策略单带 `trial_budget_id/playbook_key/playbook_version`，`_authorize_trial` 仍在策略守卫之前执行，规则版本内的 `limits.max_position_pct` 是额外收紧，不替代预算。

### 6.7 成交归属（S3 窄 hook）

- `TradingContainer._guarded_repo_scope` 构造 `SqlTradingRepository(session, trial_guard=SqlTrialBudgetGuard(session), strategy_guard=SqlStrategyExecutionGuard(session))`；`SqlTradingRepository` 新增 3 个与 trial 同型的方法：`allow_strategy_fill`、`attribute_strategy_trade`、`list_open_strategy_buy_orders(account_id, version_id)`（撤单用）。
- `allow_strategy_fill(*, order, account, position, now)`：只对 `order.side == BUY` 且 `order.strategy_version_id is not None` 生效；委托 `guard.allow_buy_settlement(...)`：版本 `active` 且账户开关未启用 → True；否则同事务把该订单剩余量按既有撤单原语处置、记 `fill_rejected` gap、返回 False（`settle_fills` 直接 return 不落 trade）。
- `attribute_strategy_trade(*, order, trade, now)`：对带 `strategy_version_id` 的订单（含 OCO 子单，子单在 `trigger_engine._fire` 继承列）写 `strategy_fill(trade_id 唯一)` 并按成本移动平均更新 `strategy_position`；幂等：`trade_id` 已存在则跳过。
- `trigger_engine._fire` 构造子单 `PlaceOrderCommand` 时把 `parent.strategy_rule_id/strategy_version_id/strategy_signal_id` 一并带出；`origin="risk_trigger"` 的 SELL 在 `_authorize_strategy` 与企业守一律放行。
- 未归属旧成交（无 `strategy_version_id`）：不触碰 `strategy_*` 表，行为与现状完全一致。

### 6.8 性能与容量边界

- 每拍最多处理 `strategy_max_active_versions=200` 个 active 版本 + 影子版本；每版本 ≤ 20 代码；单拍 200×20=4000 次特征计算在 0.3s 预算内（每代码 lookback 120 拍，纯函数）；超预算延迟到下一拍。
- 表增长上界：`strategy_signal` ≤ 200 版本 ×（每日停用/虚拟上限）——影子每版本每日 ≤ 2000 行、active 受 `max_orders_per_day ≤ 40` 与 `max_rejects_per_day` 约束（每版本每日 ≤ ~50 行）；保留期建议 `strategy_signal_retention_days=90`（运维清理 task_run 先行，首版不自动删）。
- 高频 skip 不进 `strategy_signal`，只进 `strategy_skip_stat` 聚合行（`(version_id, trade_date, reason)` 唯一），每版本每日最多约 20 行。

## 7. 可观测与审计

### 7.1 记录分层

| 表 | 粒度 | 内容 |
|---|---|---|
| `strategy_signal` | 事件行（每次触发/下单尝试） | §8.3 字段；shadow/placed/rejected/error/claimed |
| `strategy_code_state` | 每版本每代码一行 | `fire_seq`、冷却时间、当日代码级入场计数 |
| `strategy_daily_state` | 每版本每交易日一行 | 当日限额计数 + 覆盖/评估统计 + 延迟 |
| `strategy_shadow_observation` | 每版本一行（累计） | 影子资格观测（§5.4） |
| `strategy_skip_stat` | 每版本每交易日每原因一行 | 未触发/未发单的聚合计数与最近时间（不逐行留痕） |
| `strategy_replay_gate` | 每次门槛运行一行 | 636 回放结论、指纹、`as_of`、引擎版本 |
| `strategy_fill` / `strategy_position` | 成交/持仓 | 预算口径旁路归属（§6.7） |

**未触发为什么聚合而不逐行**：3s × 20 代码 × 200 版本每天可达千万级「条件不成立」评估，逐行写库会挤爆表与 IO；聚合行保留原因、次数、首次/最近时间和样本上下文（`sample jsonb` 仅存最近一次），足够回答「为什么一直没动」。§7.3 的 skip 原因全集可查。**触发级（条件成立、影子触发、发单、拒单、错误）逐行记录**，不可聚合。

### 7.2 信号快照 `snapshot`（有界，固定结构）

`strategy_signal.snapshot`：`{quote: {price, bid1, ask1, limit_up, limit_down, pct_chg, as_of, source, frame_ts, frame_seq}, features: {名: 值或 null}, market_ctx: {market_temperature_score?, sector_temperature_score?, stock_microstructure_score?, temperature_source, temperature_gaps[], feature_catalog_version, dsl_version, frame_lookback_seconds}, decision: {leg, rule_key, version, spec_hash 前 12 位, entry_window?, exit_time?}, shadow_mode: bool}`；大小上限 16KB（超限截断 `features` 并记 `snapshot_truncated` 标记）。必带 `as_of`（取自帧 `as_of` 或帧 `ts`，不取本地时钟；`strategy_signal.as_of` 列同值）与 `created_at`（DB 写入时间，`now` 服务器时钟）。

### 7.3 码表（统一，REST/MCP 共用）

- `strategy_signal.status`：`claimed`、`shadow`、`placed`、`rejected`、`error`。
- `strategy_signal.reject_code`（`DomainError.code` 原文或 runner 归类）：`risk.*`/`role.trading_disabled`/`account.not_found`/`quote.*`/`stock.not_found`/`strategy.trial_budget.*`/`strategy.version_inactive`/`strategy.guard_unavailable`/`claim_unknown`/`strategy.internal_error`。
- `strategy_skip_stat.reason`：`no_quote`、`quote_stale`、`t1_locked`、`limit_up`、`limit_down`、`order_in_flight`、`no_position`、`feature_unknown`、`kill_switch`、`account_switch`、`window_closed`（不在 entry.window）、`cooldown`、`daily_limit`（版本/代码次数上限）、`daily_orders_limit`、`shadow_cap`、`auto_stop_cancel_failed`、`fill_rejected`、`orphan_position`。
- `auto_stop_reason`：§5.7 九个。
- 错误 → 下一步提示沿用 `agent/api/mcp_server.py` 的 `CODE_HINT`（S4 补 `strategy.*` 条目）。

### 7.4 审计与事件

- 审计动作（`audit_record`，`entity_type="strategy_rule"` / `"strategy_rule_version"` / `"strategy_account_switch"`）：`strategy.rule.created`、`strategy.rule.draft_saved`、`strategy.rule.validated`、`strategy.rule.gate_recorded`、`strategy.rule.shadow_entered`、`strategy.rule.activated`、`strategy.rule.paused`、`strategy.rule.resumed`、`strategy.rule.retired`、`strategy.rule.auto_stopped`、`strategy.account_switch.set`。`detail` 带 `rule_key/version/status/reason/spec_hash/actor_scope`；策略订单本身的拒单/成交走既有 `trading.order_rejected` 审计与 `oms_order`，不另写重复审计。
- **不新增事件中心事件类型（MVP 明确取舍）**：信号量与状态变化频率会给事件表带来噪声；自动停用不主动唤醒 agent，agent 在下一次唤醒时经 `strategy_rule_get` 与 `strategy_rule_signals` 得知（`GET rules/{id}` 与 detail 返回 `auto_stop_reason`）。若后续要主动唤醒，作为 §13 的 item 注册 `strategy.rule.auto_stopped` 事件（P1，像 `market.watch_hit` 一样定向）。
- 指标（仅日志与 health 接口，不引入 Prometheus）：每拍一条 `strategy.rule.tick` 结构化日志（versions、codes、evaluated、placed、rejected、duration_ms、deferred）；自动停用、`auto_stop_cancel_failed`、`fill_rejected` 用 `WARNING`（含 rule_key/version/reason）。

### 7.5 健康接口 `GET /api/v1/strategy/strategy-health`

返回 `{fact, gap, evidence, as_of}`：`fact = {enabled, ring_available, last_tick_at, last_tick_ms, active_versions, shadow_versions, claimed_stale, auto_stopped_24h, expired_gates, kill_switch: bool, account_switches_on: int, orphan_positions: int, feature_catalog_version}`；`gap` 列出配置不一致（如 `enabled=true` 但 `quote_stream_enabled=false`、grace 内未跑过）。权限：owner/admin 看全局计数与其可见范围；agent 看自己可见版本统计。

### 7.6 与 635 预算/打法的衔接

规则版本在 `validate` 成功时钉住 `trial_budget_id` + `playbook_key` + `playbook_version` 三件套，写进版本行并进入每个策略单；因此：

- 预算账本 `trial_budget_trade`、打法 `trade_journal`（由 agent 写盘后复盘）仍按既有链路工作；本设计只新增 `strategy_signal`（「为什么发这单」）与 `strategy_fill`（「成交归属到哪个版本」，与 `trial_budget_trade` 并列、互不替代）。
- 预算评价用例 `evaluate_trial_budget` 不变；策略层面的统计（信号→拒单→成交→退出）在 `GET /rules/{id}/stats` 聚合 `strategy_signal` + `strategy_fill` + `strategy_daily_state`。

## 8. 数据模型与迁移（最终草案，唯一口径）

### 8.1 表清单与切片归属

| 表 | 切片 | 迁移 | 主键/唯一 | 说明 |
|---|---|---|---|---|
| `strategy_rule` | S1 | `20261314_strategy_rules` | `id`；`uq_strategy_rule_rule_key` | 规则聚合根 |
| `strategy_rule_version` | S1 | `20261314_strategy_rules` | `id`；`uq_strategy_rule_version(rule_id, version)` | 不可变版本 |
| `strategy_account_switch` | S1 | `20261314_strategy_rules` | `account_id` | 账户级策略开关（无 FK，同 `trial_budget.account_id` 口径） |
| `strategy_replay_gate` | S2 | `20261315_strategy_gate_shadow` | `id` | 门槛记录（append-only） |
| `strategy_shadow_observation` | S2 | `20261315_strategy_gate_shadow` | `version_id`（PK） | 影子资格累计 |
| `strategy_signal` | S2 | `20261315_strategy_gate_shadow` | `id`；`uq_strategy_signal_idempotency_key` | 触发/下单/拒单记录 |
| `strategy_code_state` | S2 | `20261315_strategy_gate_shadow` | `id`；`uq_strategy_code_state(version_id, code)` | 逐代码 fire_seq/冷却/当日计数 |
| `strategy_daily_state` | S2 | `20261315_strategy_gate_shadow` | `id`；`uq_strategy_daily_state(version_id, trade_date)` | 逐版本当日限额计数/统计 |
| `strategy_skip_stat` | S2 | `20261315_strategy_gate_shadow` | `id`；`uq_strategy_skip_stat(version_id, trade_date, reason)` | 未触发原因聚合 |
| `oms_order` 增量列 | S3 | `20261316_strategy_execution` | 既有 | +3 列 +2 索引 |
| `strategy_fill` | S3 | `20261316_strategy_execution` | `id`；`uq_strategy_fill_trade_id` | 成交归属 |
| `strategy_position` | S3 | `20261316_strategy_execution` | `id`；`uq_strategy_position(version_id, code)` | 版本归因持仓（含费成本） |

### 8.2 S1 表字段

**`strategy_rule`**

| 列 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | `BigInteger` identity | PK | |
| `rule_key` | `TEXT` | not null, unique；`CHECK (rule_key ~ '^[a-z0-9][a-z0-9_-]{2,39}$')` | 稳定业务键；不填时由应用生成 `rule_<8hex>` |
| `name` | `TEXT` | not null, 1–80 字符（应用校验） | |
| `account_id` | `Uuid` | not null | 绑定账户；无 FK（与 `trial_budget.account_id` 一致） |
| `agent_id` | `Uuid` | not null | 执行 agent；无 FK（同上） |
| `user_id` | `Uuid` | null | 归属用户；owner 创建=actor.user_id，agent 创建=`identity.user_id or agent.owner_user_id`（可为 null 的独立 agent），admin 不可创建 |
| `created_by_type` | `TEXT` | not null；`CHECK IN ('owner','agent')` | **不含 `admin`** |
| `created_by_actor_id` | `TEXT` | not null | `owner` 为 `user:<uuid>`；`agent` 为 agent uuid 串 |
| `current_version` | `Integer` | not null default 1 | 最大未 `retired` 版本号（全部 retired 时保留全部版本最大号） |
| `status` | `TEXT` | not null default `'draft'`；`CHECK IN ('draft','validated','replay_checked','shadow','active','paused','standby','auto_stopped','retired')` | 最大未 `retired` 版本的状态镜像（全部 retired 时为 `retired`） |
| `retired_at` / `created_at` / `updated_at` | `DateTime(timezone=True)` | | |

索引：`ix_strategy_rule_account_status(account_id, status)`、`ix_strategy_rule_agent_id(agent_id)`、`ix_strategy_rule_user_id(user_id)`。

**`strategy_rule_version`**

| 列 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | `BigInteger` identity | PK | |
| `rule_id` | `BigInteger` | FK `strategy_rule.id` ON DELETE CASCADE, not null | |
| `version` | `Integer` | not null, ≥1 | 与 `rule_id` 唯一 |
| `status` | `TEXT` | not null default `'draft'`；同 rule 枚举 | 生命周期唯一事实 |
| `spec` | `JSONB` | null（`draft` 可空，`validated` 起非空） | `strategy-dsl.v1` |
| `spec_hash` | `TEXT` | null | `sha256(canonical_json(spec))` hex；`validated` 起非空 |
| `validate_report` | `JSONB` | null | 最近一次校验/绑定报告（含 warnings） |
| `replay_gate_id` | `BigInteger` | null | 最新门槛记录 id（无 FK 避免环，应用校验同版本） |
| `trial_budget_id` | `BigInteger` | FK `trial_budget.id` ON DELETE SET NULL, null | 校验成功时钉住 |
| `playbook_key` | `TEXT` | null | 同上 |
| `playbook_version` | `Integer` | null | 同上 |
| `auto_stop_reason` / `auto_stop_detail` | `TEXT` / `JSONB` | null | `auto_stopped` 时写；`resume` 时清空 |
| `validated_at` / `activated_at` / `paused_at` / `auto_stopped_at` / `retired_at` | `DateTime(timezone=True)` | null | |
| `created_at` / `updated_at` | `DateTime(timezone=True)` | not null | |

索引：`uq_strategy_rule_version(rule_id, version)`、`ix_strategy_rule_version_status(status)`、`ix_strategy_rule_version_trial_budget_id(trial_budget_id)`。

**`strategy_account_switch`**：`account_id Uuid PK`、`enabled Boolean not null default false`、`reason TEXT null`、`by_type TEXT not null CHECK IN ('owner','admin')`、`by_actor_id TEXT not null`、`updated_at timestamptz not null`。无 FK（同 `trial_budget` 口径）；写入 upsert。

### 8.3 S2 表字段

**`strategy_replay_gate`**：`id BigInteger PK`、`rule_id`、`version_id BigInteger not null`（FK `strategy_rule_version.id` ON DELETE CASCADE；版本行不提供删除接口，CASCADE 与同域风格一致）、`account_id Uuid not null`、`spec_hash TEXT not null`、`engine_version TEXT not null`、`conclusion_allowed Boolean not null`、`exit_count Integer not null default 0`、`trading_days Integer not null default 0`、`missing_data_ratio Numeric(6,4) null`、`reason_code TEXT null`、`data_fingerprint TEXT null`、`request JSONB not null`（start/end/config，有界）、`summary JSONB not null`（636 summary 节选，≤32KB）、`warnings JSONB not null default '[]'`、`as_of timestamptz null`、`created_by_actor TEXT not null`、`created_at timestamptz not null`。索引 `ix_strategy_replay_gate_version(version_id, id desc)`。

**`strategy_shadow_observation`**（每版本一行累计）：`version_id BigInteger PK FK CASCADE`、`rule_id`、`started_at timestamptz not null`、`last_eval_at timestamptz null`、`last_code_tick_at timestamptz null`、`covered_seconds Integer not null default 0`、`evaluations Integer not null default 0`、`triggers Integer not null default 0`、`triggers_today Integer not null default 0`、`trade_date Date null`、`gaps_count Integer not null default 0`、`invariant_errors Integer not null default 0`、`qualified_at timestamptz null`、`updated_at timestamptz not null`。

**`strategy_signal`**

| 列 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `id` | `BigInteger` identity | PK | |
| `version_id` | `BigInteger` | FK `strategy_rule_version.id` CASCADE, not null | |
| `rule_id` | `BigInteger` | not null | 冗余便于按规则查 |
| `account_id` | `Uuid` | not null | |
| `code` | `TEXT` | not null, 6 位 | |
| `trade_date` | `Date` | not null | 上海交易日 |
| `fire_seq` | `Integer` | not null | 来自 `strategy_code_state`，**所有行非空**（skip 不在本表，见 §7.1） |
| `leg` | `TEXT` | not null；`CHECK IN ('b','s','x')` | b=入场，s=条件退出，x=时间退出 |
| `mode` | `TEXT` | not null；`CHECK IN ('live','shadow')` | |
| `status` | `TEXT` | not null；`CHECK IN ('claimed','shadow','placed','rejected','error')` | |
| `idempotency_key` | `TEXT` | not null, **unique** `uq_strategy_signal_idempotency_key` | `srule:{version_id}:{code}:{%Y%m%d}:{fire_seq}:{leg}`，最长 46 字符 |
| `order_id` | `BigInteger` | null | 下单成功回写 |
| `reject_code` | `TEXT` | null | rejected/error 时 |
| `ref_price` | `Numeric(12,2)` | null | 决策基准价 |
| `intent_price` | `Numeric(12,2)` | null | 限价（回放/实盘同函数） |
| `intent_qty` | `Integer` | null | 计划手数；`0` 表示资金不足未成手（placed 前拒） |
| `sizing_pct` | `Numeric(6,2)` | null | 入场时用 |
| `features` | `JSONB` | not null default `'{}'` | 参与求值的特征快照 |
| `snapshot` | `JSONB` | not null default `'{}'` | §7.2 结构，≤16KB |
| `as_of` | `DateTime(timezone=True)` | not null | 帧的 as_of（不取本地时钟） |
| `created_at` / `updated_at` | `DateTime(timezone=True)` | not null | |
| `placed_at` / `settled_at` | `DateTime(timezone=True)` | null | 订单入队/终态时间（S3 由成交 hook 补或留空） |

索引：`ix_strategy_signal_version_day(version_id, trade_date, id desc)`、`ix_strategy_signal_account_created(account_id, created_at desc)`、窄索引 `ix_strategy_signal_claimed(version_id, created_at)`（`WHERE status = 'claimed'`，恢复扫描用）。

**`strategy_code_state`**：`id BigInteger PK`、`version_id`（FK CASCADE）+ `code` 唯一、`trade_date Date null`（计数归属日）、`fire_seq Integer not null default 0`（跨日不清零）、`entries_today Integer not null default 0`（`trade_date` 变化即清零）、`last_entry_at timestamptz null`、`last_exit_at timestamptz null`、`last_shadow_at timestamptz null`、`updated_at timestamptz not null`。索引 `uq_strategy_code_state(version_id, code)`、`ix_strategy_code_state_last_entry(last_entry_at)`。

**`strategy_daily_state`**：`id BigInteger PK`、`version_id`（FK CASCADE）+ `trade_date` 唯一、`entries Integer not null default 0`（成功入场）、`orders Integer not null default 0`（全部发单尝试，含拒单）、`rejects_autostop Integer not null default 0`（§5.7 计入的拒单）、`rejects_other Integer not null default 0`（§6.4 非停用类拒单）、`evaluations Integer not null default 0`、`evaluated_codes Integer not null default 0`（有效评估代码拍数）、`gap_ticks Integer not null default 0`、`shadow_evals Integer not null default 0`、`shadow_triggers Integer not null default 0`、`duration_ms_total Integer not null default 0`、`duration_ms_max Integer not null default 0`、`last_run_at timestamptz null`、`updated_at timestamptz not null`。索引 `uq_strategy_daily_state(version_id, trade_date)`。

**`strategy_skip_stat`**：`id BigInteger PK`、`version_id`（FK CASCADE）+ `trade_date` + `reason` 唯一、`count Integer not null default 0`、`first_at timestamptz not null`、`last_at timestamptz not null`、`sample JSONB null`（**最近一次**上下文，写入前经 `truncate_skip_sample` 截断到 ≤2KB；upsert 以最新样本覆盖旧样本）、`updated_at timestamptz not null`。索引 `uq_strategy_skip_stat(version_id, trade_date, reason)`。

### 8.4 S3 增量列与表

- `oms_order` 增：`strategy_rule_id BigInteger NULL`、`strategy_version_id BigInteger NULL`、`strategy_signal_id BigInteger NULL`（跨域无 FK，同 `trial_budget_id` 口径）；索引 `ix_oms_order_strategy_version_id(strategy_version_id)`、`ix_oms_order_strategy_account_status(account_id, strategy_version_id, status)`。`oms_order.origin` 不加 CHECK（现列即无 CHECK，`server_default 'agent'`）；注释与 Pydantic/命令层合法值补 `strategy`。
- `strategy_fill`：`id BigInteger PK`、`trade_id BigInteger not null unique`、`order_id BigInteger not null`、`rule_id BigInteger not null`、`version_id BigInteger not null`、`signal_id BigInteger null`、`account_id Uuid not null`、`code TEXT not null`、`side TEXT not null CHECK IN ('buy','sell')`、`qty Integer not null`、`price Numeric(12,2) not null`、`amount Numeric(16,2) not null`、`fee Numeric(12,2) not null default 0`、`realized_pnl Numeric(16,2) null`、`trade_date Date not null`、`traded_at timestamptz not null`、`created_at timestamptz not null`。索引 `ix_strategy_fill_version_day(version_id, trade_date)`、`ix_strategy_fill_account_traded(account_id, traded_at desc)`。
- `strategy_position`：`id BigInteger PK`、`version_id BigInteger not null`、`rule_id BigInteger not null`、`account_id Uuid not null`、`code TEXT not null`、`qty Integer not null default 0`、`avg_cost Numeric(12,4) not null default 0`、`last_trade_at timestamptz null`、`updated_at timestamptz not null`；唯一 `uq_strategy_position(version_id, code)`、索引 `ix_strategy_position_account(account_id, version_id)`。成本口径：买入移动平均 `(qty×avg_cost + amount + fee) / (qty + buy_qty)`，卖出按 `avg_cost` 结转 `realized_pnl = amount − fee − sell_qty×avg_cost`（与 635 `trial_budget_trade` 成本法同思路但独立记账）。
- 成交/撤单语义完全复用 `oms_order`/`oms_trade`/`oms_position` 既有状态机；`strategy_*` 是并行的归因旁路，不改既有账本。

### 8.5 迁移链、锁与验证

- 新迁移文件与 revision：`20261314_strategy_rules`（`down_revision = "20261313_trial_fills"`）→ `20261315_strategy_gate_shadow`（`down_revision = "20261314_strategy_rules"`）→ `20261316_strategy_execution`（`down_revision = "20261315_strategy_gate_shadow"`）。全部 ≤32 字符、单链、在每片内成对提交；`downgrade()` 按逆序 drop（S3 先删增量索引/列，S1 最后 drop 规则表），必须可 `alembic downgrade -1` 无残余。
- 验证命令：`cd backend && alembic heads` 只输出 `20261316_strategy_execution (head)`（每片落地时是各自的 head）；`alembic upgrade head` → `downgrade -1` → `upgrade head` 往返；`pytest tests/test_migrations.py`（迁移链与 JSONB/索引断言）。所有迁移在单一事务内完成（PG 支持 DDL 事务）；建表锁极短（新表/新列 nullable），不进长事务；`oms_order` 加列 `ADD COLUMN` nullable 不重写表（PG11+ 元数据操作）。
- 并发/锁序：runner 认领时锁 `strategy_code_state` 行 → 锁 `strategy_daily_state` 行；停用事务锁 `strategy_rule_version` 行（`SELECT ... FOR UPDATE`）；与 `place_order`（锁账户/入队）不在同一事务，无交叉死锁路径；策略订单的冻结与撤单仍只经 `place_order`/既有撤单用例。
- 多实例：应用层不存进程内状态（无内存计数）；计数在 DB 行；单飞靠 §6.1 的 `pg_try_advisory_xact_lock`；幂等靠唯一键。

### 8.6 配置项（`backend/app/core/config.py`，S3 落地，默认值定死）

| 键 | 默认 | 说明 |
|---|---|---|
| `strategy_rules_enabled` | `False` | 总开关；False 不注册 runner、写接口 503 |
| `strategy_rule_runner_interval_seconds` | `3.0` | runner 调度间隔（≥1.0，≤30.0） |
| `strategy_rule_runner_tick_budget_seconds` | `1.0` | 单拍软预算 |
| `strategy_rule_runner_eval_budget_seconds` | `0.3` | 单版本特征计算软预算 |
| `strategy_quote_max_age_seconds` | `15.0` | 帧陈旧阈值 |
| `strategy_frame_lookback_seconds` | `360.0` | 特征窗口回看（对应 ring 120 拍） |
| `strategy_claim_timeout_seconds` | `15.0` | claimed 行恢复超时 |
| `strategy_stats_flush_interval_seconds` | `10.0` | 统计回写节流 |
| `strategy_skip_log_interval_seconds` | `300.0` | 同原因 skip 样本节流 |
| `strategy_shadow_min_seconds` | `1800` | 影子覆盖门槛 |
| `strategy_shadow_min_evals` | `20` | 影子评估次数门槛 |
| `strategy_shadow_max_signals_per_day` | `2000` | 影子信号日上限 |
| `strategy_gate_valid_days` | `30` | 门槛有效期（自然日） |
| `strategy_max_active_versions` | `200` | 全局 active 版本上限 |
| `strategy_max_versions` | `20` | 单规则版本上限 |
| `strategy_default_max_rejects_per_day` | `5` | 缺省 reject 阈值 |
| `strategy_signal_retention_days` | `90` | 保留期（仅文档与清理脚本未来用） |

## 9. API、权限与前端（最终契约）

### 9.1 REST（`/api/v1/strategy`，挂在既有 `strategy/api/routes.py` 或同前缀新模块 `strategy/api/rule_routes.py` 并在 `main.py` 注册；不新增 `/api/v1/admin/strategy/*`）

| # | 方法与路径 | 切片 | 用途 |
|---|---|---|---|
| 1 | `POST /api/v1/strategy/rules` | S1 | 建规则 + v1 `draft` |
| 2 | `GET /api/v1/strategy/rules` | S1 | 列表（`account_id`/`status`/`limit`/`offset`；按可见性过滤） |
| 3 | `GET /api/v1/strategy/rules/{rule_id}` | S1 | 详情（版本摘要、当前门槛、影子进度、`auto_stop_reason`） |
| 4 | `PUT /api/v1/strategy/rules/{rule_id}/versions/{version}` | S1 | 存草稿（仅 `draft`；spec + binding） |
| 5 | `POST /api/v1/strategy/rules/{rule_id}/versions/{version}/validate` | S1 | 两层校验 → `validated`；422 带 `errors[]` |
| 6 | `POST /api/v1/strategy/rules/{rule_id}/versions` | S1 | 新版本 `draft`（`n+1`） |
| 7 | `GET /api/v1/strategy/account-switches` | S1 | 账户开关列表（可见账户） |
| 8 | `PUT /api/v1/strategy/account-switches/{account_id}` | S1 | 设账户开关 `{enabled, reason}`（owner/admin） |
| 9 | `POST /api/v1/strategy/rules/{rule_id}/versions/{version}/replay-gate` | S2 | 跑 636 回放并记录门槛（body：`start_date/end_date`；不再接受 `config` 覆盖；允许在 validated/replay_checked/shadow/paused/standby/auto_stopped 重跑） |
| 10 | `GET /api/v1/strategy/rules/{rule_id}/versions/{version}/replay-gate` | S2 | 最新门槛记录 + 636 summary/gap |
| 11 | `POST /api/v1/strategy/rules/{rule_id}/versions/{version}/shadow` | S2 | `replay_checked → shadow` |
| 12 | `GET /api/v1/strategy/rules/{rule_id}/versions/{version}/shadow` | S2 | 影子观测与资格进度（§5.4 四项） |
| 13 | `POST /api/v1/strategy/rules/{rule_id}/versions/{version}/activate` | S2 | 启用（`shadow`/`standby`/`auto_stopped`/`paused` → `active`） |
| 14 | `POST /api/v1/strategy/rules/{rule_id}/versions/{version}/pause` | S3 | 暂停（body `cancel_open_buys?`，默认 false） |
| 15 | `POST /api/v1/strategy/rules/{rule_id}/versions/{version}/resume` | S3 | 恢复 `paused`/`standby`/`auto_stopped` → `active` |
| 16 | `POST /api/v1/strategy/rules/{rule_id}/retire` | S3 | 整规则退役（body `version?` 可单版本退役；默认全部；`confirm: true` 必填） |
| 17 | `GET /api/v1/strategy/strategy-health` | S3 | 健康与 runner 状态（§7.5） |
| 18 | `GET /api/v1/strategy/rules/{rule_id}/versions/{version}/signals` | S2 | 信号列表（`status`/`mode`/`code`/`trade_date`/`limit`/`offset`） |
| 19 | `GET /api/v1/strategy/rules/{rule_id}/versions/{version}/signals/{signal_id}` | S4 | 单条信号快照详情 |
| 20 | `GET /api/v1/strategy/rules/{rule_id}/versions/{version}/stats` | S4 | 按日统计（发单/拒单/成交/退出/影子/覆盖率） |

- 统一响应 `{fact, gap, evidence, as_of}`；列表 `fact.items` + `fact.total` + `gap`；拒绝/冲突用既有领域异常 → HTTP 映射（参数格式 422、权限 403、越权不可见 404、状态冲突 409、功能关闭 503）。
- 状态码口径（定死）：`validate` 校验失败返回 422 `{fact: {errors: [...]}, gap: [], evidence: [...]}`，状态不变；`replay-gate` 门槛未通过返回 **200**（记录已产生）+ `fact.conclusion_allowed=false` + `fact.reason_code`，版本停在 `validated`；`activate` 未达条件（门槛过期/影子不足/总闸阻断/预算非 active）返回 409 `strategy.state_conflict`（`gap` 列出具体未满足项）；未知 `rule_id` 404 `strategy.rule_not_found`。
- `_audit` 每个写接口后调用，动作见 §7.4；参数名与 `docs/standards/` 一致（`limit`/`offset`、`trade_date`、下划线 snake_case）。

### 9.2 MCP（`agent/api/mcp_server.py`，131–144 连续编号；总数 S1 135 / S2 138 / S3 142 / S4 144，含 account server 2 = 137/140/144/146）

| # | 工具名 | 切片 | 类型 | 参数 | 说明 |
|---|---|---|---|---|---|
| 131 | `strategy_rule_create` | S1 | 写 | `account_id`(uuid) `agent_id`? `name` `rule_key`? `spec`? | 建规则；agent 凭证下 `agent_id` 恒取自身 |
| 132 | `strategy_rule_save_draft` | S1 | 写 | `rule_id` `version` `spec` | 仅 `draft` |
| 133 | `strategy_rule_validate` | S1 | 写 | `rule_id` `version` | 422 时返回 errors |
| 134 | `strategy_rule_get` | S1 | 读 | `rule_id` | 详情+门槛+影子进度 |
| 135 | `strategy_rule_list` | S1 | 读 | `account_id`? `status`? `limit`? `offset`? | 列表 |
| 136 | `strategy_rule_run_gate` | S2 | 写 | `rule_id` `version` `start_date`? `end_date`? `config`? | 回放门槛 |
| 137 | `strategy_rule_shadow` | S2 | 写 | `rule_id` `version` | 进影子 |
| 138 | `strategy_rule_activate` | S2 | 写 | `rule_id` `version` | 启用 |
| 139 | `strategy_rule_pause` | S3 | 写 | `rule_id` `version` `cancel_open_buys`? | 暂停 |
| 140 | `strategy_rule_resume` | S3 | 写 | `rule_id` `version` | 恢复 |
| 141 | `strategy_rule_retire` | S3 | 写 | `rule_id` `version`? `confirm` | 退役（`confirm=true` 必填） |
| 142 | `strategy_rule_health` | S3 | 读 | — | runner/开关/超时认领/孤儿持仓 |
| 143 | `strategy_rule_signals` | S4 | 读 | `rule_id` `version`? `status`? `mode`? `code`? `trade_date`? `limit`? `offset`? | 信号列表（截断前 50 + `truncated`） |
| 144 | `strategy_rule_stats` | S4 | 读 | `rule_id` `version`? `start_date`? `end_date`? | 统计 |

- 参数归属与安全：`agent_id`、`user_id` 不接受外部传入（agent 取凭证，owner 取 JWT）；`account_id` 仅创建时可传且校验绑定。写工具全部走同一 application 用例与 REST 共用；`account-switch` 不开 MCP（owner/admin 专用）。
- 注册同步：`test_mcp_tools_inventory.py` 的 `EXPECTED_TOOL_COUNT` 随切片 130→135→138→142→144 更新；`docs/mcp-tools.md` 工具表与 §八总数、`CODE_HINT` 增 `strategy.*` 映射，按片更新。

### 9.3 权限矩阵（复用既有 `Actor` 与 `JournalViewer`，不新增权限串）

| 动作 | owner | agent（凭证） | admin（admin-v2 会话） |
|---|---|---|---|
| 创建规则/草稿/校验/回放门槛/进影子/启用/恢复/暂停/退役 | 仅自己账户（`account_owned_by_user`） | 仅绑定到其账户且规则 `agent_id == self` | **不可**（403 `strategy.admin_readonly`） |
| 编辑其它 owner/agent 的规则 | 404（不可见） | 404 | 仅读 |
| 列表/详情/信号/统计/健康 | 自己范围 | 自己可见 | 全部 |
| 紧急 `pause`/`retire` | — | — | **可以**（admin-v2 操作） |
| 账户策略开关 `PUT account-switches` | 自己账户 | 不可写（403），可读自己账户 | 全部账户 |

- **用户端会话的 actor 身份（复核修复）**：规则 REST #1–#20 统一走 `rule_routes.py` 的 `rule_actor`/`rule_viewer` 依赖（`_user_side_actor`）：admin 会话保持 admin；显式 `X-Arena-Agent` 或 agent apikey（`zt_…`）保持 agent；**纯用户 JWT 且未带 `X-Arena-Agent` → owner**（`user_id` 取 JWT 用户）。原因：`current_actor` 对未带 header 的用户 JWT 默认挑一个 active agent，普通用户名下有 agent 时用户端页面的创建者、可见范围与账户开关都会被收窄成默认 agent（名下其它 agent 绑定账户不可见/403）。该口径只作用于策略规则路由，不改 `current_actor` 共享口径（其它策略路由保持既有行为），审计按实际解析结果落 `owner`/`agent`/`admin`。

- admin 紧急 `pause`/`retire` 的鉴权结论：**不新增权限点**。理由：`strategy` 域现有路由与 admin-v2 策略页只凭 admin 会话（cookie + CSRF `_admin_principal`/`current_actor`）即可操作试验预算与打法，没有 `strategy:*` 权限串；为一致并避免部署时漏配权限导致 admin 被锁，紧急停用沿用 admin 会话 + CSRF，审计 `actor_type=admin` 留痕。若未来要求细分，仅在 `identity/domain/permissions.py` 增加 `strategy:rule:write` 再由 admin 路由校验，属后续增强（§13）。
- owner 创建时 `user_id` 推导：`actor.user_id`；agent 创建时：`actor.user_id or agent.owner_user_id`（为 null 则 `user_id=NULL`，仅 agent 自己与 admin 可见）。`created_by_type` 只能是 `owner`/`agent`；admin 创建被拒（403），因此 `created_by_type CHECK` 不含 `admin`，与 §8.2 一致。
- 详情/列表可见性：`JournalViewer`（`admin` 全部；`owner`：`user_id == viewer.user_id` 或 `account_owned_by_user`；`agent`：`agent_id == viewer.agent_id`）——与 635 `trial_budgets` 同一 `_journal_viewer` 口径；不可见一律 404。
- 归属查询复用：`journal_viewer` 上已有 `account_owned_by_user` / `account_owned_by_agent` / `agent_owned_by_user`；账户归属以 `capital_account.owner_agent_id`/主体绑定与 `agent_account_binding` 为准（635 口径），不另造表。

### 9.4 前端信息架构

**用户端（我的）**：`frontend/src/pages/StrategyRulesPage.tsx`（路由 `/me/strategy-rules`，在 `App.tsx` 路由注册、`MePage.tsx` 加入口卡片，沿用 `TrialBudgetsPage` 的列表+筛选+抽屉/弹层习惯）与 `StrategyRuleDetailPage.tsx`（`/me/strategy-rules/:ruleId`）。

- 列表列：名称/`rule_key`、状态标签（9 态 `Record<Union,string>` 映射 + 未知兜底）、当前版本、绑定账户与预算、影子进度（覆盖秒/评估数/触发数）、最近信号时间、操作。筛选：账户、状态。顶部：健康条（功能开关/流可用/账户开关/ kill switch 状态只读展示）与「新建规则」按钮。
- 详情页分区（tabs 或分区卡）：概览（状态、原因、时间线）、版本与 JSON spec（只读高亮 + 草稿可编辑，带「校验」按钮与错误定位到字段路径）、门槛（最近回放结论/`conclusion_allowed`/笔数/覆盖率/`engine_version`/指纹/有效期倒计时 + 重跑）、影子（四项资格进度与缺口原因）、信号（按时间倒序，展开看 `features`/`snapshot`/`reject_code`/订单链接）、统计（按日表：评估/触发/发单/拒单/成交）、危险区（暂停/撤在途并暂停/恢复/退役，二次确认弹窗写明影响范围）。
- 关键交互确认：`pause` 默认 drain-only，按钮文案区分「暂停（不撤在途）」与「暂停并撤未成交买单」；`retire` 需输入 `rule_key` 或 confirm 弹窗；`activate` 前显示条件清单（门槛有效/影子达标/预算 active/总闸）并禁用未满足项。
- 文案遵守 `frontend-ui-minimal-copy`：标签+数值+进度，不写说明书式小字。375px：表格在窄屏切卡片列表（复用现有 `TrialBudgetsPage` 的响应式模式），详情 tabs 可横滑。

**admin-v2**：`frontend/src/admin-v2/pages/strategy/StrategyPage.tsx` 的 `STRATEGY_TABS` 增 `rules`（`?tab=rules`，与 `journal`/`trial-budgets` 并列），新增 `AdminStrategyRulesTab.tsx` + `AdminStrategyRuleDetailSheet.tsx`；`strategy-model.ts` 提升/共享 tab 解析逻辑；`admin-v2/api/query-keys.ts` 增 `adminStrategyRules` 键与失效；列表全部规则（含 owner/agent）、状态、绑定、影子进度、最近自动停用原因、账户开关快捷开关（`PUT account-switch`）、行内紧急 `暂停`/`退役`（确认弹窗、审计 actor=admin）；只读查看 spec、门槛、信号、统计（复用同一组件或拆 `strategy-rule-parts/`）。

### 9.5 契约同步清单（实现切片时必做）

| 改什么 | 同步文档 | 校验 |
|---|---|---|
| 新表/字段 | `docs/data-model.md`（§领域表 section 增表，标迁移名） | `check_docs.py` |
| 新 REST | `docs/api-reference.md`（+ `docs/standards/api-contract.md` 参数字段） | `check_docs.py` |
| 新 MCP 工具/总数 | `docs/mcp-tools.md`（工具表、§八总数、§九字段）、`test_mcp_tools_inventory.py`、`CODE_HINT` | 单测 + `check_docs.py` |
| 术语 | `docs/glossary.md`（§0.2 条目） | `check_docs.py` |
| 配置 | `docs/config-and-decoupling.md`/`backend/.env.example` | 迁移/配置测试 |
| 事件 | 本设计不新增；若做后续 `strategy.rule.auto_stopped` 再改 `docs/event-catalog.md` | — |
| 交付 | `docs/changelog.md` 顶部分片条目 + PR 描述 | `check_changelog_monotonic.py` |

## 10. 分片实施计划（S1–S4，每片可独立合并）

通用门禁（每片都跑，均在 `backend/` 或 `frontend/` 下）：`ruff check`、`mypy app`（按仓库配置）、`pytest -m "not env_data"`（DB 测试用 `ARENA_TEST_DATABASE_URL=…ashare_arena_test`，先 `alembic upgrade head`）、`python scripts/check_docs.py`（0 error 0 warning）、`python -m scripts.check_changelog_monotonic`、`git diff --check`；涉及前端再加 `npm run typecheck && npm run lint && npm test && npm run build`。

### S1 规则模型 + 校验 + CRUD/权限（无任何下单/执行）

- **范围**：§4 模型/spec/DSL/特征目录常量/两层校验；§5.1–§5.2 的 `draft → validated`；账户开关读写；可见性权限。
- **依赖**：无（基于已有 634/635 `Actor`/`JournalViewer`/`audit_record`）。
- **变更文件**：新增 `backend/app/strategy/domain/rule_spec.py`、`rule_condition.py`、`rule_features.py`、`rule_state.py`；`backend/app/strategy/application/rules.py`、`rule_lifecycle.py`；`backend/app/strategy/infrastructure/rule_repository.py`；`backend/app/strategy/api/rule_routes.py`；`backend/app/main.py`（注册 router）；`backend/alembic/versions/20261314_strategy_rules.py`；`backend/app/strategy/api/routes.py`（复用 `_audit`/`_journal_viewer`，必要时抽公共 helper）；测试文件；`docs/mcp-tools.md`、`docs/data-model.md`、`docs/api-reference.md`、`docs/glossary.md`、`docs/changelog.md`；`backend/tests/test_mcp_tools_inventory.py`（130→135）。
- **交付接口**：REST #1–#8；MCP 131–135。
- **Done means**：owner/agent 能建规则、存草稿、校验通过/失败（422 带 path）、建新版本、读写账户开关；admin 只读 + 账户开关；越权不可见 404；`strategy_rule`/`strategy_rule_version`/`strategy_account_switch` 真实迁移可升降。
- **必须测试**：
  - 纯领域：`tests/test_strategy_rule_spec.py`（schema 版本、白名单拒未知键、范围边界、深度/叶子数/代码数上限、`no_exit`、`protect` 符号约束、`spec_hash` 稳定、Kleene 三值真值表全组合）；`tests/test_strategy_rule_state.py`（S1 转换矩阵与非法转换）。
  - DB/迁移：`tests/test_strategy_rules_db.py`（真实 PG：`alembic upgrade head`、单 head、`downgrade -1` 往返、唯一约束 `rule_key`、版本唯一、级联）。
  - API/权限：`tests/test_strategy_rule_api.py`（owner/agent/admin 三身份；agent 不能为别的 agent/账户建规则；owner 不能操作别人的；admin 创建 403；422 结构；审计动作落库）。
  - 门禁：`test_mcp_tools_inventory.py`、`test_layering_application_imports.py`、`docs` 检查。
- **回滚**：`alembic downgrade -1`（drop 三表）；无运行时副作用。

### S2 回放门槛 + 影子（含 runner 影子模式；仍不下单）

- **范围**：§5.3 门槛、§5.4 影子资格、§6.1–§6.2 的 `shadow` 评估路径；636 增加 `kind="rule"`；`RuleReplayStrategy` 与 `recent` 可见窗口；门槛/影子/信号 API。
- **依赖**：S1。
- **变更文件**：
  - `backend/app/analysis/domain/intraday_replay.py`：`DecisionContext` 增 `recent: Mapping[str, tuple[ReplayFrame, ...]]`（有界 lookback 帧窗口，默认 120 帧/代码；`ReplayStrategy` 协议与 `DeclarativeStrategy` 保持向后兼容，仅新协议 `RuleReplayStrategy` 读它）；`run_intraday_replay` 的 `strategy_kind` 分派增加 `"rule"`。
  - `backend/app/analysis/application/run_intraday_replay.py`：请求 `strategy.kind="rule"` 接受 `rule_spec`（内联 JSON）+ `spec_hash`；`RunIntradayReplay.__init__(..., rule_strategy_factory: Callable[[dict, dict], ReplayStrategy] | None = None)`，由 `strategy` 域注入工厂（`analysis` 不 import `strategy`）；响应 `input` 增 `spec_hash`、`feature_catalog_version`、`dsl_version`；`config.let_ratio`、`max_orders` 等沿用既有字段，门槛参数由 `strategy` 用例传入。
  - `backend/app/trading/domain/protection_pricing.py`（新，纯函数 `ratio_price(cost_price, ratio_pct)`）；`trading/application/protection.py` 的 `_resolve_pct` 改为调用它（行为等价，现有 protection 测试锁定）。
  - 新增 `backend/app/strategy/domain/rule_intent.py`、`rule_replay.py`（`RuleReplayStrategy`：`decision_times` 取 `entry.window` 内每帧时点 + `exit.time`；`on_time` 用 `ctx.latest`+`ctx.recent` 算特征、用 `rule_intent` 出 `OrderIntent`；止盈止损用 `ratio_price(ctx.positions[code].cost_price, ±pct)` 生成卖意图）；`strategy/application/rule_replay.py`（`RecordReplayGate` 调 `RunIntradayReplay` 并写 `strategy_replay_gate`）；`strategy/application/rule_shadow.py`（影子评估、写 signal、更新观测）；`strategy/application/rule_runner.py`（`StrategyRuleRunner` 影子路径 + advisory lock + 预算）；`strategy/infrastructure/rule_replay_adapter.py`（组装 636 市场端口 + 工厂）；`strategy/infrastructure/rule_repository.py` 扩信号/状态/观测访问；`strategy/api/rule_routes.py` 增 #9–#13、#18；`main.py` 条件注册 runner；`backend/alembic/versions/20261315_strategy_gate_shadow.py`；测试与文档（工具总数 135→138）。
- **接口**：REST #9–#13、#18；MCP 136–138。runner 在 `strategy_rules_enabled=false` 时不注册；为 true 且 `quote_stream_enabled=false` 时只跑门槛接口，不给影子评估（health gap 标明）。
- **Done means**：一个 `validated` 版本能跑 636 回放并写门槛（通过转 `replay_checked`，失败留 `validated` 并返回原 summary）；能进影子并在真实/仿真 ring 下写 `strategy_signal(mode='shadow')`、累计覆盖与评估数；达 `1800s/20 evals/0 invariant_errors` 且门槛有效时 `qualified_at` 置位；**任何路径都不调 `place_order`**（可 grep/单测断言）。
- **必须测试**：
  - 纯领域：`tests/test_strategy_rule_replay.py`（`RuleReplayStrategy` 与 636 `DeclarativeStrategy` 在等价参数下产出意图一致/差异说明；`ratio_price` 与 OCO 同值；特征窗口取 `recent` 不越界；`Unknown` 不触发；`OrderIntent` 价格夹逼）；`tests/test_strategy_rule_gate.py`（门槛三条件：`conclusion_allowed`/`engine_version`/`spec_hash`；过期 30 天；失败不转状态）。
  - 636 回归：`tests/test_intraday_replay.py`、`test_intraday_replay_service.py`、`test_intraday_replay_db.py` 全绿（`recent` 不影响旧策略，`DeclarativeStrategy` 快照不变）。
  - 影子 runner：`tests/test_strategy_rule_shadow_runner.py`（fake ring + fake session：覆盖秒累计、资格达标/不达标、信号上限 2000、skip 聚合、`feature_unknown` 计 skip 不触发；断言未调用下单接口）。
  - DB/迁移：`tests/test_strategy_gate_shadow_db.py`（真实 PG 迁移/回滚、各唯一约束、`claimed` 恢复扫描索引）。
  - API/权限：`tests/test_strategy_rule_gate_api.py`（门槛/影子接口权限、404/409 口径）。
- **回滚**：`alembic downgrade -1`（drop 本轮 6 张表：`strategy_replay_gate`、`strategy_shadow_observation`、`strategy_signal`、`strategy_code_state`、`strategy_daily_state`、`strategy_skip_stat`）；636 `kind="rule"` 新增分支不影响旧 `kind`。

### S3 执行（runner 实盘路径）+ 幂等 + 策略守卫 + 总闸与自动停用

- **范围**：§5.5–§5.8、§6.1–§6.7、§8.4、§9.1 #14–#17、§9.2 139–142。
- **依赖**：S1、S2、635（`SqlTrialBudgetGuard`/`trial_budget` 状态）。
- **变更文件**：
  - `backend/app/trading/domain/models.py`：`PlaceOrderCommand` 增 `strategy_rule_id/strategy_version_id/strategy_signal_id: int | None = None`；`Order.origin` 注释增 `strategy`。
  - `backend/app/trading/application/orders.py`：`place_order(..., strategy_guard: object | None = None)`；`_authorize_trial` 之后新增 `_authorize_strategy(cmd, strategy_guard, ...)`（BUY 校验版本 active + 归属列齐全 + 账户开关；SELL 放行）；`strategy_version_id` 非空但 `strategy_guard is None` → 拒 `strategy.guard_unavailable`。
  - `backend/app/trading/application/matching.py`：`settle_fills` 在 `allow_trial_fill` 后新增 `allow_strategy_fill = getattr(repo, "allow_strategy_fill", None)`（BUY 且 `strategy_version_id` 非空才调）；循环内 `attribute_trial_trade` 后新增 `attribute_strategy_trade = getattr(repo, "attribute_strategy_trade", None)` 调用。都不改既有顺序/语义。
  - `backend/app/trading/infrastructure/sql_repository.py`：`__init__(..., strategy_guard: object | None = None)`；新增 `allow_strategy_fill`、`attribute_strategy_trade`、`list_open_strategy_buy_orders`（先例同 `notify_trial_settled`/`attribute_trial_trade`）。
  - `backend/app/trading/infrastructure/container.py`：`_guarded_repo_scope` 构造 `SqlTradingRepository(session, trial_guard=..., strategy_guard=SqlStrategyExecutionGuard(session))`；`TriggerEngine` 的 `_fire` 透传 `strategy_guard=getattr(repo, "strategy_guard", None)`。
  - `backend/app/trading/application/trigger_engine.py`：`_fire` 从 `parent` 带出 `strategy_rule_id/strategy_version_id/strategy_signal_id` 写入子单命令。
  - 新增 `backend/app/strategy/infrastructure/strategy_execution_guard.py`（`SqlStrategyExecutionGuard(session)`：`authorize_order`、`allow_buy_settlement`、`attribute_trade`、`mark_auto_stopped`、`cancel_open_buys`（复用既有撤单用例，best-effort 记 gap））；`strategy/application/rule_runner.py` 扩 live 路径（认领/三段式/恢复/冷却/计数）；`strategy/application/rule_lifecycle.py` 增 `pause/resume/retire/auto_stop`；`strategy/application/rule_switches.py`（总闸快照与账户开关）；`strategy/api/rule_routes.py` 增 #14–#17；`backend/app/core/config.py` 增 §8.6 键；`backend/alembic/versions/20261316_strategy_execution.py`；测试与文档（工具 138→142）。
- **触发/执行契约**（必须落在本片）：`place_order` 调用参数见 §6.2；`origin="strategy"`、`priority=50`、`session_access=HELD` 常量 `"held"`、`protect=to_protect(...)`、`trial_budget_id/playbook_key/playbook_version` 取自版本行、`strategy_*` 三列、`reason` 前缀 `策略规则 `；`idempotency_key` 即 `strategy_signal.idempotency_key`。
- **Done means**：真实链路下单闭环（signal claimed → `place_order` → 冻结入队 → `matcher` 撮合成交 → `strategy_fill`/`strategy_position` 更新 → OCO 子单继承列）；自动停用先落状态、撤未成交 BUY、之后任何 BUY 成交被 `allow_strategy_fill` 拒并同事务撤单；kill switch / 账户开关 / autoexec / 角色禁交易 / 预算非 active 的行为符合 §5.5–§5.7；重启/重复 tick/多实例不重复下单。
- **必须测试**：
  - 纯领域：`tests/test_strategy_rule_intent.py`（限价/手数/夹逼、`to_protect` 符号、冷却与计数口径表）；`tests/test_strategy_rule_state.py` 扩全状态机矩阵与自动停用原因。
  - 真实下单闭环：`tests/test_strategy_rule_execution_loop.py`（真实 PG + fake market：创建→校验（stub 门槛）→active→runner tick→signal placed→matcher `settle_fills`→`strategy_fill`/`strategy_position`；OCO 触发引擎子单继承 `strategy_*` 列；`allow_strategy_fill` 拒成交路径）。
  - 守卫/总闸：`tests/test_strategy_execution_guards.py`（auto_stop 撤在途 + 撤单失败记 gap 不阻塞；fill fail-closed；版本缺失/未装配守卫 fail-closed；kill_switch/account_switch 不下单；`ensure_autoexec_allowed`；`role.trading_disabled`；预算被外部 pause → 自动停用）。
  - 并发/幂等：`tests/test_strategy_rule_concurrency.py`（同拍重复 runner、`claimed` 超时恢复查已有订单回写、`place_order` 幂等 duplicate 返回原单、唯一键冲突；并发 auto_stop 与成交竞争由 `FOR UPDATE` + 守卫兜底）；多实例 advisory lock 用两连接验证单飞。
  - 交易时段：`tests/test_strategy_rule_session_timing.py`（非连续竞价不评估、午休后 13:00 触发时间退出、T+1 `sellable=0` skip、涨停不买、跌停不卖、无行情/陈旧 skip）。
  - DB/迁移：`tests/test_strategy_execution_db.py`（`20261316` 升级/降级、`oms_order` 增列与部分索引、`strategy_fill.trade_id` 唯一幂等）。
  - API/权限：`tests/test_strategy_rule_control_api.py`（pause drain-only vs `cancel_open_buys`、retire 需 `confirm`、admin 可紧急停用且普通创建 403、health 结构）。
  - 回归：既有 `trading` 订单/撮合/protection/trial budget 测试全绿（`strategy_version_id` 为空路径零行为变化）。
- **回滚**：`strategy_rules_enabled=false` 即可让 runner 停止评估与发单（单列/单表保留无害）；`alembic downgrade -1` 删除增量列/索引与 `strategy_fill`/`strategy_position`。

### S4 可观测补齐 + 前端（用户端/admin-v2）+ 文档契约收口

- **范围**：§7 信号详情与统计、§9.4 前端、§9.5 契约同步；后端补 REST #19–#20、MCP 143–144。
- **依赖**：S1–S3。
- **变更文件**：`strategy/api/rule_routes.py`（#19/#20）；`strategy/application/rule_signals.py`（stats 聚合）；`agent/api/mcp_server.py`（143–144 + `CODE_HINT`）；`frontend/src/lib/strategy-rule-api.ts`、`strategy-rule-types.ts`、`strategy-rule-format.ts`（+vitest）；`frontend/src/pages/StrategyRulesPage.tsx`、`StrategyRuleDetailPage.tsx`、`App.tsx` 路由、`MePage.tsx` 入口；`frontend/src/admin-v2/pages/strategy/AdminStrategyRulesTab.tsx`、`AdminStrategyRuleDetailSheet.tsx`、`StrategyPage.tsx`、`strategy-model.ts`、`admin-v2/api/query-keys.ts`；文档 `docs/mcp-tools.md`（144）、`docs/api-reference.md`、`docs/data-model.md`（最终回填）、`docs/frontend-pages.md`/`docs/admin-console.md`（入口）、`docs/changelog.md`；`backend/tests/test_mcp_tools_inventory.py`（142→144）。
- **Done means**：用户端与 admin-v2 能完成列表→详情→新建→存草稿→校验→门槛→影子→启用→暂停→恢复→退役全链路；状态标签全映射（未知兜底）；375px 无横向破版；admin 只读+紧急停用+账户开关可用；stats 与 signal 详情可查 `features/snapshot/reject_code/as_of`。
- **必须测试**：
  - 后端：`tests/test_strategy_rule_observability_api.py`（signal 详情/admin 可见性/stats 聚合与日期筛选、分页、`{fact,gap,evidence,as_of}` 结构）；`tests/test_mcp_strategy_rule_tools.py`（143–144 参数校验、权限、截断）；`test_mcp_tools_inventory.py`（144 + account 2 = 146）。
  - 前端单测：`strategy-rule-format.test.ts`（标签映射、未知状态兜底、金额/百分比格式、时间格式）；`npm run typecheck && npm run lint && npm test && npm run build`。
  - 浏览器验收（真实前后端 + 无密码 JWT 注入，参考记忆 `frontend-ui-verification`）：桌面与 375px 两档，用户端走完新建→校验→详情→暂停→退役；admin-v2 `?tab=rules` 紧急暂停与账户开关；记录截图证据到 PR。
- **回滚**：纯前端/文档/只读 API，可单独 revert。

## 11. 风险与失败模式

| 风险/失败模式 | 触发条件 | 防线（本设计） | 如何发现 |
|---|---|---|---|
| 重复下单 | 崩溃重放、多实例同拍、同拍重复处理 | `strategy_signal.idempotency_key` 唯一 + `oms_order.idempotency_key` 全局唯一 + `fire_seq` 行锁 + advisory lock 单飞 + 恢复不重发（查不到订单记 `claim_unknown` 拒） | 单测 `test_strategy_rule_concurrency.py`；`oms_order` 同 key 冲突日志 |
| 停用后仍成交 | auto_stop 与 matcher 竞争；撤单失败 | 状态位先落（短事务 A）+ 成交前守卫 `allow_strategy_fill` fail-closed + 同事务撤单 + gap 记录 | `fill_rejected` gap、`auto_stop_cancel_failed` 计数、WARNING 日志 |
| 影子/实盘口径漂移 | 实盘用实时温度而回放无历史；OCO 与回放时间差 | 同源 `rule_features`/`rule_intent`/`ratio_price`；回放不可用特征记 Unknown 并在门槛 warning；§4.4 明确时间差 | `tests/test_strategy_rule_replay.py` 对拍；门槛 warnings |
| 拒单风暴 | 规则配置与闸门持续冲突 | 预检总闸/预算/角色/autoexec（不入 reject）；`rejects_autostop` 阈值自动停用；非停用类单独计数 | `auto_stopped` 原因、`strategy_daily_state` |
| runner 拖慢事件循环 | 版本/代码过多或 ring 特征计算重 | 单拍 1.0s/单版本 0.3s 软预算、版本上限 200、代码 ≤20、纯函数、无 IO 循环、超时顺延 | `duration_ms`、health、`deadline_deferred` |
| 信号表膨胀 | 影子触发高频 | 影子日上限 2000、冷却、skip 聚合、保留期 90 天 | 行数监控、health |
| 破坏既有下单/成交 | 改 `orders.py`/`matching.py` 引入回归 | 只在 `strategy_version_id` 非空时生效的窄分支；默认开关关闭；既有测试全绿 | 回归测试、灰度先 staging |
| 迁移事故 | `oms_order` 加列锁表 | 仅 nullable `ADD COLUMN` + 索引（可 `CREATE INDEX` 分片），单事务短锁；新表独立 | `alembic upgrade/downgrade` 往返测试 |
| 越权/隐私 | agent 看/操作别人规则；快照含敏感信息 | `JournalViewer` 同 635 口径；404 不泄露存在；快照只含公开行情+自产订单 id | API 权限测试、审计 |
| 配置不一致 | 开了 `strategy_rules_enabled` 未开 `quote_stream_enabled` | runner 跳过并 health 标 degraded + 启动日志 warning | health gap、日志 |
| 人工误操作 | owner 误以为 pause 会撤单；admin 误点退役 | UI 区分「暂停（不撤在途）/暂停并撤单」；退役需确认；审计 actor 留痕 | UI 验收、审计 |

## 12. 未决问题（仅需 owner 决定的高层边界）

以下不影响文档完整性与可实现性，按当前默认直接进入 S1；只有 owner 要改默认时才需要先回答：

1. **真钱与券商接入**：本设计只作用于模拟盘。任何真钱/实盘柜台接入需要独立风控评审与新设计（建议另开 item），不在 637 范围。
2. **开启线上/预发总闸**：`strategy_rules_enabled` 默认 `False`。是否先在预发开启、线上由谁、何时打开，需 owner/运维决定；打开前需要 `quote_stream_enabled` 同时为真。
3. **agent 自主启用的权限边界**：当前设计允许拥有该账户的 agent 在门槛+影子+预算都满足时自行 `activate`（与 635 允许 agent 在预算内下单同口径）。若 owner 要求「启用需 owner 审批」，需在 S2 增一个 `pending_owner_approval` 状态（本版未含）。
4. **门槛/影子默认数值**：`1800s / 20 evals / 30 天有效期 / max_rejects_per_day=5 / max_versions=20` 是保守默认（配置可调）。如果 owner 对某类打法有不同上线门槛，调整配置值即可，不改代码。
5. **admin 是否需要创建/编辑规则**：当前 admin 只读 + 紧急停用 + 账户开关；若运营需要代建规则，需明确归属 `created_by_type` 与审计口径（改表 CHECK 与权限矩阵）。
6. **owner 编写规则的方式**：当前 MVP 提供 JSON 文本编辑 + 字段错误定位；是否需要可视化条件构建器（form builder）属于前端体验取舍，可在 S4 后追加独立 item。
7. **策略代码纳入行情流 scope**：当前 runner 只读取 ring 已有代码（631 scope=持仓∪在途委托∪观察池∪活跃池，容量上限 100 代码）；如需规则代码自动进入采集，要新增 `SCOPE_STRATEGY` loader 并占用 ring 容量（需 owner 评估对 3s 采集量与 DB 落库的影响）。
8. **自动停用主动唤醒**：MVP 不新增事件中心事件，agent 在下一次唤醒得知；若 owner 要求实时通知，需要注册 `strategy.rule.auto_stopped`（P1 事件 + 通知通道），作为后续 item。
9. **多实例部署形态**：当前依赖 `pg_try_advisory_lock` 单飞（单进程下无额外成本）；若生产改为多 worker/多实例 + Redis 协调，需要再评估 runner 归属（不影响正确性，只影响效率）。

## 13. 后续 items / 扩展边界（不在 637 实现）

- **637-S1..S4** 即 §10 的四个实现 item（每个一个 PR）。
- **历史 playbook_version 回放**：636 已知缺口；补齐后规则门槛可绑定历史打法版本。
- **633 历史 as-of**：概览/板块温度的历史统一 as-of 后，`market_temperature_score`/`sector_temperature_score` 可加入 `strategy-features.v1` 的回放可用列。
- **事件中心唤醒**：`strategy.rule.auto_stopped` / `strategy.rule.signal` 高价值事件（P1，定向推送拥有者 agent），需先定去重与订阅规则。
- **规则代码采集 scope**：`SCOPE_STRATEGY` loader 接入 631 目标集（容量评估后）。
- **条件构建器 UI**：owner 端可视化规则编辑（当前 JSON 文本）。
- **策略层 stats 聚合到 635 评价**：把 `strategy_fill` 与 `trial_budget_trade` 对账展示，不改预算评价口径。
- **保留期清理 job**：按 `strategy_signal_retention_days` 清理旧信号与 skip 统计。
- **admin 规则写权限细分**：若新增 `strategy:rule:write` 权限串，再更新 admin 路由与界面。

## 14. S3 落地记录与实现口径说明（item 641）

- **已落地**：§10 S3（执行 runner、自动停用与总闸、REST #14–#17、MCP 139–142、迁移 `20261316_strategy_execution`、`strategy_fill` / `strategy_position` / `oms_order` 策略三列、守卫与生命周期控制用例）。实现文件：`strategy/application/rule_live.py`（实盘三段式 `StrategyRuleLiveExecutor`）、`strategy/application/rule_control.py`（pause/resume/retire/health 用例）、`strategy/domain/rule_execution.py`（拒单→auto_stop 映射、成交成本纯函数）、`strategy/infrastructure/strategy_execution_guard.py`（下单/成交前/归因/撤单窄守卫）。
- **口径澄清/实现偏差**：
  1. **成交前守卫放行 `active` 与 `paused`（但账户开关优先）**：§5.6 规定人工暂停是 drain-only（保留在途 BUY 可成交），因此 `allow_buy_settlement` 在版本状态 ∈ {`active`, `paused`}、规则账户归属一致**且账户开关未启用**时放行；账户开关启用时无论 `active` 还是 `paused` 一律 `account_switch` fail-closed（同事务撤单 + `fill_rejected` gap + 返回拒绝）；`auto_stopped`/`standby`/`retired`/缺失同样 fail-closed。§6.7 表格写「`active` 才放行」按此口径理解。
  2. **自动停用后的 `standby` 撤单**：#7 激活新版本将同规则旧 active 降级为 `standby` 后，路由在激活成功后 best-effort 撤销被降级版本未成交 BUY（复用 `cancel_open_buy_orders`，失败记 `gap` 不阻塞激活）。
  3. **`rule_runner.py` 保持 S2 零下单边界**：实盘执行通过可注入的 `live_executor` 委托到 `rule_live.py`；`rule_runner.py` 不 import `trading.*`、不出现 `place_order` 等下单调用名（S2 AST 守卫继续通过）。
  4. **`strategy_signal` 认领失败时回滚而非提交**：A 段 `claim_live_trigger` 受并发/幂等影响返回空时，不提交 B/C 段外的事务；仅认领成功的信号进入独立下单事务。
  5. **`x` 腿一天一次按 `(version_id, code, trade_date, leg='x')` 查重**：同代码当日已发过时间退出单即 `exit_already_sent`；条件退出 `s` 受 `exit.cooldown_seconds` 约束。
  6. **参考价分侧取盘口**：实盘入场 `ref_price` 取 frame book `best_ask`（缺失回退 `tick.price`），退出（`s`/`x`）取 `best_bid`（缺失回退 `tick.price`）；涨跌停边界判断、限价计算与 sizing 都使用同侧参考价。`market_ctx` 与影子共用 `build_market_ctx`（9 键：三温度分、`feature_catalog_version`、`dsl_version`、`frame_lookback_seconds`、`temperature_source`、`temperature_gaps`）；`strategy_signal.as_of` 取帧时间（`entry.as_of`→`tick.as_of`→`now`）而非评估时刻。
  7. **每日上限不短路退出评估；skip 完整记录**：入场 `daily_limit`/`daily_orders_limit` 只聚合 skip 该入场腿，退出腿仍按 `exit.when`/`exit.time` 评估；`exit.when` 条件 unknown 且非 time exit 时记 `feature_unknown(stage=exit)` 不发单（time exit 到期即使条件 unknown 仍发 `x` 腿）。claim 失败原因全部映射为显式 skip（`version_inactive`/`exit_already_sent`/`cooldown`/`daily_limit`/`daily_orders_limit`/`order_in_flight`，未知原因保留原值或 `claim_skipped`），逐 reason 聚合写 `strategy_skip_stat`。
  8. **`account.busy` 可重试不误停用**：`place_order` 抛 `DomainError(code="account.busy")` 时释放本次认领（`release_live_claim`：回退 `fire_seq`/`daily.orders` 并删 claimed 信号、独立事务），返回 `deferred`（`skip_reason="account_busy"`），不计 rejects、不落终态、不触发自动停用；下一拍重新认领发单。
  9. **实盘逐版本 SAVEPOINT 与 invariant 持久化**：`StrategyRuleRunner._evaluate_live` 逐 active 版本用 `session.begin_nested()` 隔离；版本异常只回滚该 savepoint 并计 `invariant_errors`，再在独立短事务里把 `strategy_shadow_observation.invariant_errors += 1` 持久化，其它版本继续评估提交。
  10. **账户开关撤单**：`SetAccountSwitch(enabled=true)` best-effort 撤销该账户下所有未成交策略 BUY（`cancel_account_open_buy_orders`，含 `paused`/`active` 各版本），在 savepoint/独立嵌套事务内执行，撤单异常只写 `gap`+WARNING+日志，不回滚开关状态落库（开关已落库，成交前守卫仍 fail-closed）；`fact.cancelled_orders` 回报撤销笔数。
  11. **守卫缺失 fail-closed**：`SqlTradingRepository.allow_strategy_fill` 在 guard 或回调缺失时记 ERROR 日志并返回 `False`；`attribute_strategy_trade` 在 guard 或回调缺失时记 ERROR 并抛 `Conflict(code="strategy.guard_unavailable")`；`_authorize_strategy` 要求策略三列要么全空要么齐全，不全抛 `strategy.guard_unavailable`。
  6. **健康快照范围**：`GetStrategyHealth` 读全量版本用于权限收敛（agent 只计自己可见规则；owner/admin 全局），`orphan_positions` 仅统计 `qty>0` 且版本状态 ∈ {`auto_stopped`, `retired`, `standby`} 的 `strategy_position`。
  7. **`oms_order.origin` 增 `strategy` 值不加 DB CHECK**（与 §4.1 一致）。

## 15. S4 落地记录与实现口径说明（item 642）

- **已落地**：§10 S4（只读可观测 REST #19–#20、MCP 143–144、用户端 `/me/strategy-rules` 列表与 `/me/strategy-rules/:ruleId` 详情、admin-v2 `?tab=rules` 策略规则只读管理 + 紧急 pause/retire + 账户开关、文档与测试同步）。实现文件：`backend/app/strategy/application/rule_signals.py`（`GetSignalDetail`、`GetRuleStats`）、`backend/app/strategy/domain/errors.py`（`SignalNotFound` → `strategy.signal_not_found`）、`backend/app/strategy/infrastructure/rule_repository.py`（`fetch_signal_for_version`、`list_signal_stats`、`list_fill_stats`、`list_daily_states`、`list_skip_stats_range`）、`backend/app/strategy/api/rule_routes.py`（#19/#20）、`backend/app/agent/api/mcp_server.py`（143 `strategy_rule_signals`、144 `strategy_rule_stats`、`CODE_HINT` 补 `strategy.signal_not_found`/`strategy.stats.invalid_filter`）。
- **口径澄清/实现偏差**：
  1. **MCP 143 `version` 可省略**：按 §9.2 参数表 `version?`，省略时工具先调 `GET /api/v1/strategy/rules/{rule_id}` 取 `fact.current_version` 再请求信号接口，并在 `fact.version` 回填实际版本；`limit` 超过 50 时按 50 取（REST 上限仍 200），`fact.truncated = limit>50 || offset+返回条数<total`。144 同样在 `version` 省略时解析当前版本。
  2. **#20 stats 聚合来源与缺失语义**：日期并集取自 `strategy_signal` / `strategy_fill` / `strategy_daily_state` / `strategy_skip_stat` 四张表命中 `(version_id, trade_date 区间)` 的行；某天某来源无行时对应字段为 `null`（`skips` 为 `[]`），**不补 0**；`signals.placed_legs` 只统计 live `placed` 的 `b/s/x` 腿（影子触发不计入发单腿）；`fills` 金额/费用/已实现盈亏按 `Decimal` 原样返回（序列化为字符串），`realized_pnl` 汇总仅当存在非空值；`exits` 仅在当日有卖出成交时出现；区间内无任何行 `day_count=0` 且 `gap` 说明；有信号但缺 `strategy_daily_state` 时 `gap` 提示覆盖率/影子为空。
  3. **#20 日期过滤**：`start_date`/`end_date` 必须 `YYYY-MM-DD`；非法、`start>end`、跨度（含端点）超过 `MAX_STATS_RANGE_DAYS=366` 天均 422 `strategy.stats.invalid_filter`（`detail.field` 指明 `start_date` 或 `end_date`）；缺省范围由数据覆盖日期决定。
  4. **#19 信号详情**：按 `(rule_id, version, signal_id)` 定位，`signal_id` 不属于该版本一律 404 `strategy.signal_not_found`；规则/版本不可见时先按 `strategy.rule_not_found` / `strategy.rule_version_not_found` 404，不泄露存在性。`fact.features`/`fact.snapshot` 直接取信号行 JSONB，`fact.as_of` 取信号帧时间。
  5. **权限与审计**：#19/#20 为只读接口，复用 `_journal_viewer` 可见性（owner 自己范围 / agent 自己可见且绑定自己账户 / admin 全部只读）；不写审计、不新增事件、不唤醒模型；admin 仍不可写规则（除既有紧急 pause/retire 与账户开关）。前端 admin-v2 `?tab=rules` 只落在读取与既有控制接口上，不新增后端写接口。
  6. **门槛 `summary`/`warnings` 是任意 JSON**：`StrategyReplayGate.summary` 为 `dict[str, Any]`、`warnings` 为 `list[Any]`，前端不假设为字符串；`gateSummaryEntries()` 把对象展开为键值对（嵌套对象 JSON 序列化、`null` 显示 `—`）、字符串按单行摘要渲染，`gateWarningText()` 容错转换（否则对象直接作为 React child 会整页崩）。有单测回归。
  7. **详情页版本 spec 只在当前版本**：#3 契约的 `version` 字段 = `current_version` 的完整 payload（含 `spec`），`versions` 是摘要列表（无 `spec`）；前端选中当前版本时用 `detail.version`，选其它历史版本只读提示「非当前版本：仅当前版本返回完整 spec」，不额外发请求。新建/存草稿后 `current_version` 指向新版本，`spec_hash` 变化时重填编辑器，保证 422 校验失败后输入保留。
  8. **账户开关 owner 身份口径（S4 修复）**：`current_actor` 对未带 `X-Arena-Agent` 的用户 JWT 会默认挑一个 active agent（普通用户名下有 agent 时 `actor_type=agent`），导致用户端页面写账户开关被 403 `strategy.account_switch_forbidden`。`PUT /account-switches/{account_id}` 路由层用 `_account_switch_actor()` 把「用户 JWT 且未显式带 `X-Arena-Agent`」的请求按登录用户（owner）处理并这样落审计（`by_type=owner`）；显式带 `X-Arena-Agent` 或 apikey 的 agent 请求仍 403。不改 `current_actor` 共享口径。
  9. **浏览器验收（隔离环境，初版交付）**：用户端走通登录→列表→新建→编辑非法 spec→校验 422（错误路径 + 输入保留）→改回合法→校验通过→暂停/恢复→退役（rule_key + 必填原因）→信号详情对话框（Esc 关闭）→账户开关开/关→375px；admin-v2 走通真实登录→`?tab=rules`→详情 Sheet（Esc 关闭）→紧急暂停（撤单）→紧急退役（rule_key + 原因）→账户开关开/关→375px；两套页面 1280/375 均无横向溢出、无 console 错误/异常，仅以隔离测试库 seed 数据验证、未写真实库。
  10. **复核修复（PR #474 评审）**：(a) 用户端详情页恢复按钮覆盖 `paused` / `standby` / `auto_stopped`（原仅 `paused`，standby/auto_stopped 无入口），危险区与确认弹窗文案按状态说明；逻辑抽到 `frontend/src/lib/strategy-rule-actions.ts` 并有 node:test 单测；(b) `standby` 加入 `GATE_RERUN_STATUSES`（重跑保持 `standby` 仅更新 `replay_gate_id`），前端 `GateTab.canRun` 同步，修复待命版本门槛过期后无法重跑/恢复的死路；(c) 规则 REST #1–#20 统一 `_user_side_actor`（纯用户 JWT 无 `X-Arena-Agent` → owner，见 §9.3 注），补 `tests/test_strategy_rule_owner_actor_api.py`；(d) 删除 admin-api 未使用的 `resumeAdminStrategyRule`（admin 不可 resume）；(e) 信号 tab 分页游标按版本归零（切版本不保留旧 offset）。
  11. **二轮复核修复（PR #474 评审追加）**：
      (a) **管理端紧急暂停定位真实 `active` 版本**：列表项新增 `active_versions`，`AdminStrategyRulesTab`/`AdminStrategyRuleDetailSheet` 只信它（不信规则镜像 `status` 或选中历史版本）；无 active 版本时按钮禁用/隐藏并说明，确认框写明将暂停的版本；混合版本（如 v1 active + v2 draft）只暂停 v1。
      (b) **用户端暂停为整条规则语义**：`canPause` 看全部版本是否存在 `active`/`standby`（暂停会连带同规则 active/standby），危险区按钮文案与确认弹窗列出受影响版本；暂停/退役结果按 `paused_versions`/`retired_versions`/`cancelled_orders`/`cancel_failures`/`gap` 展示（部分成功/撤单失败/缺回执标 warning，不谎报成功）。
      (c) **历史版本不串用当前版本的 shadow/gate**：`pickVersionForDisplay` 选当前版本用 `detail.version`（完整 spec），其它版本只取 `versions` 摘要；`currentVersionFallback` 仅当选中版本 == `current_version` 才回退 `detail.shadow`/`detail.replay_gate`（用户端详情与 admin 详情 Sheet 同口径）。
      (d) **列表可观测字段**：`GET /strategy/rules` 每项补 `active_versions`、`shadow_progress`（当前版本 `{covered_seconds, evaluations, triggers, qualified}`）、`last_signal_at`；用户端列表新增影子进度/最近信号列 + 375px 卡片列表；admin 列表新增影子进度列；`MePage` 策略卡计数改用 `limit=1` 的 `fact.total`（总数/active/shadow）。
      (e) **#20 日期校验与单边过滤**：严格 `YYYY-MM-DD`、含首尾最大 366 天（单边超长 422 指向所传一侧）；只传 `start_date` 或 `end_date` 时另一侧取该版本事实表覆盖边界（`stats_date_bounds`），空区间 200 + gap；`MCP 144` 同步描述。
      (f) **激活前条件清单**：用户端影子 tab 展示 7 项只读清单（shadow / 门槛有效 / 影子达标 / 功能开启 / Kill Switch 未熔断 / 账户开关未拦截 / 试验预算 active 且账户一致），blocked/unknown 时禁用激活并说明；后端仍重新校验。
      (g) **stale/错误可见**：用户端列表/详情轮询失败显示「非最新」+ 重试并禁用危险操作；admin 健康卡加载/错误/非最新可见，账户开关单元格加载/错误/未知不当作 `false`；分页 offset 越界自动收回最后一页。
      (h) **未保存草稿保护**：`resolveSpecOnVersionChange` 保证 dirty 时不被静默覆盖，切版本/新版本前拦截提示，版本 tab 提供「还原」；422 校验失败保留输入。
      (i) **账户开关关闭也二次确认**：用户端开关开/关都进确认弹窗（文案分别说明暂停/放行后果），错误在弹窗内显示。
