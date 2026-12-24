---
title: 盘中策略执行层设计（声明式规则：影子验证到模拟盘小预算执行）
aliases: [intraday-strategy-execution, 声明式盘中策略执行层, 策略执行层设计, 盘中策略规则]
status: draft
updated: 2026-12-25
tags: [doc/design, domain/strategy, domain/trading, domain/marketdata, domain/agent]
code_anchor: [backend/app/strategy/domain/trial_budget.py, backend/app/strategy/infrastructure/trial_budget_guard.py, backend/app/strategy/infrastructure/trial_replay_adapter.py, backend/app/strategy/infrastructure/models.py, backend/app/strategy/api/routes.py, backend/app/trading/application/orders.py, backend/app/trading/application/trigger_engine.py, backend/app/trading/application/protection.py, backend/app/trading/application/kill_switch.py, backend/app/trading/application/autoexec_gate.py, backend/app/trading/application/session_window.py, backend/app/trading/domain/models.py, backend/app/marketdata/domain/quote_stream.py, backend/app/marketdata/domain/quote_stream_signals.py, backend/app/marketdata/domain/quote_stream_subscription.py, backend/app/marketdata/domain/market_temperature.py, backend/app/marketdata/infrastructure/snapshot_scope.py, backend/app/analysis/domain/intraday_replay.py, backend/app/analysis/application/run_intraday_replay.py, backend/app/agent/application/watch_evaluator.py, backend/app/main.py]
---

# 盘中策略执行层设计（item 637，2026-12-25）

> **范围与性质**：只交设计文档，不改业务代码/迁移/前端/配置。所有表名、字段、路由、MCP 工具号、事件名、配置项都是**拟新增**；实现时按切片同步 `docs/data-model.md`、`docs/mcp-tools.md`、`docs/api-reference.md`、`docs/glossary.md`、`docs/event-catalog.md`、`docs/changelog.md`（本次只改本文件、`docs/README.md`、`docs/changelog.md`）。
>
> **基线**：`origin/develop` @ `0b3b2fde`（含 item 633 市场温度/微观结构、634 交易日志/打法账本、635 试验预算与打法晋级、636 盘中回放、631/629 3 秒行情流与 watch 信号），迁移单 head `20261313_trial_fills`，MCP agent 工具 130 个（+account server 2 = 132）。
>
> **一句话结论**：新增 `strategy` 域的**盘中策略规则**：盘前把已验证打法写成**版本化、不可变、白名单 JSON 规则**；服务端用一个 3 秒节拍的 `strategy-rule-runner` 读 3 秒行情流 ring、跑纯函数评估、**过回放门槛 → 影子观察（只记信号不下单）→ 模拟盘 `active`（下真实 OMS 单，走既有风控/试验预算/撮合/账本/审计）**；每 tick 零模型调用，条件、闸门、拒单、快照全部可查可审计。

## 0. 结论先行

| 决策点 | 推荐方案 | 为什么 | 代价 / 边界 |
|---|---|---|---|
| **规则形态** | 版本化不可变 JSON（`spec`）+ 白名单字段/算子/具名特征；无脚本、无 SQL、无表达式求值、无外部调用 | 可审计、可回放、可穷举测试；agent 写错不会变成代码执行 | 不能表达任意指标组合；需走目录扩展 |
| **在哪里执行** | `strategy` 域新 `strategy-rule-runner` interval job（3s），读 `marketdata` 3s ring，纯函数判定，下单只调 `trading.place_order`（新 `origin="strategy"`、`priority=50`） | 与撮合同节拍；不下沉到 `marketdata`/`trading`；单一执行路径 | 多一个常驻任务；由 `strategy_rules_enabled` 默认关 |
| **回放门槛** | 复用 636 `RunIntradayReplay` 新增 `kind="rule"` 策略分支；通过判据 = 回放完成 + 636 `conclusion_allowed` 为真；结果 append-only 存 `strategy_replay_gate`，有效期 `strategy_gate_valid_days=30` | 不另造回测引擎；回放与实盘共用同一纯评估内核 | 回放最长 20 交易日、同步请求受 `replay.timeout` 限制 |
| **影子态** | `shadow` 版本被评估、记 `strategy_signal(outcome='shadow')` 与观察进度，**不进 `place_order`**；满足覆盖 ≥30 分钟且评估 ≥20 次且 0 不变量错误才能 `activate` | 先看真实行情里会触发多少次、条件是否合理，再决定放钱 | 影子不模拟成交/持仓，只给信号意向 |
| **状态机** | 版本态：`draft → validated → replay_checked → shadow → active ⇄ paused → auto_stopped/failed → retired`，外加 `standby`（回退槽）；规则持有 `current_version_id` / `shadow_version_id` 两个槽 | 槽位唯一约束让「同一时刻一个生效版本」成为数据库事实 | 已通过验证的版本可直接成为 `standby` 回退目标 |
| **幂等 / 并发** | 实盘触发先短事务认领：`attempt_seq += 1` 写 `strategy_signal(claimed)` + 稳定 `idempotency_key`；之后 `place_order`；崩溃按幂等键回查补链；生命周期转换同锁版本行 | 复用 636 幂等键、796 触发引擎三段式事务与恢复先例 | 极端竞态下已认领尝试可能在暂停后落地（1 tick 窗口，见 §6.3） |
| **风险控制** | 规则只做「额外收紧」：`max_entries`/`max_orders`/`max_rejects`/`max_position_pct` + 冷却 + 每规则 `trial_budget_id` 必填；`protect` 单向映射到原生 OCO；全部既有闸门照走 | 数字归工具、执行归风控；规则不能绕开 mandate/熔断/预算/T+1 | 跨规则共享账户现金，靠既有拒单与每日限额兜底 |
| **总闸** | 四层：部署级 `strategy_rules_enabled`（默认 `False`）→ 账户级 `strategy_account_switch`（owner/admin 拨）→ 全局既有 `kill_switch`（admin）→ 635 试验预算状态 | 任何一层都能让人/系统一键「只停新开仓」 | 账户开关需新表；不冒充既有 kill_switch |
| **自动停用** | 拒单达 `max_rejects_per_day`、预算非 active、账户归档、`risk.autoexec_disabled`、`role.trading_disabled`、连续下单调用异常 → `auto_stopped`（原因必查）；恢复需人工 `resume` | 失败必须可见并停止继续打无效单 | 自动停用不撤已有 OCO/在途卖单 |
| **暂停 / 退役语义** | `pause` 只停新开仓（退出条件与时间退出继续，不撤在途单）；`retire` 终止并撤该规则版本未成交买单，OCO/卖单保留 | 暂停留出口；退役防遗留买单 | 撤单失败只记 gap，不阻塞退役 |
| **与唤醒/模型关系** | runner 每 tick 不调模型、不建事件、不消耗唤醒预算；MVP 不加事件总线新事件（状态通过工具拉取） | 条件反射不刷模型调用，与 635 先例一致 | 自动停用不会主动唤醒 agent（后续可选事件） |
| **前端** | 用户端「我的 → 策略规则」列表/详情；规范写死：状态管线、门槛卡、信号与原因、JSON 文本编辑（不做可视化条件构建器）；admin-v2 策略页加「盘中规则」tab（只读 + 紧急暂停/退役 + 健康） | 复用现有 shadcn/表单/确认弹窗模式；MVP 不造重编辑器 | JSON 编辑器对非技术用户不友好，由 agent 作者为主 |
| **落地节奏** | 4 片：S1 模型+校验+生命周期 CRUD → S2 回放门槛+影子 → S3 实盘执行/幂等/风控/开关 → S4 可观测+前端+admin+文档 | 每片可独立合并、独立回滚、独立测试 | S2 前无真实下单面 |

**一句话架构**：`strategy.domain`（`rule_spec` 校验 + `rule_eval` 纯评估 + `intents` 同源意图）← `strategy.application`（规则生命周期、`RunReplayGate`、`EvaluateShadow`、`RunStrategyRule`、自动停用、成交归属）← `strategy.infrastructure`（仓储、ring 适配、回放适配、下单/预算/账户端口）。执行只经过 `trading.place_order`；状态只改 `strategy_rule_version` 一行；证据只追加 `strategy_replay_gate` / `strategy_signal` / `strategy_rule_event` / `audit_log`。

```text
3s 行情流 ring ──(读)──► strategy.infrastructure.rule_market_adapter
                                  │  RuleFrame 序列（最近 ≤300s）
                                  ▼
strategy.domain.rule_eval ◄── strategy_rule_version.spec（不可变）
   │ 条件三值判定 / 冷却 / 限额 / 意图（sizing·price·protect）
   ▼
strategy.application.RunStrategyRule（3s，strategy-rule-runner）
   ├─ shadow  → strategy_signal(outcome=shadow) + observation
   ├─ active  → 短事务认领 → trading.place_order(origin=strategy)
   │                              └─ 既有风控 → 635 试验预算 → 入队 → matcher
   └─ 结果/拒因/自动停用 → strategy_signal / strategy_eval_stat / auto_stop + audit
```

### 0.1 切片总览

| 切片 | 主题 | 迁移 | 新增 MCP 工具 | 交付后能做 |
|---|---|---|---|---|
| **S1** | 规则模型、校验、版本/生命周期 CRUD、权限、审计 | `20261314_strategy_rule` | 131–136 | 建规则、存草稿、校验、列出/查看、版本事件；**不评估不出单** |
| **S2** | 回放门槛（636 `kind=rule`）+ 影子 runner + 信号/状态/统计 | `20261315_strategy_gate_shadow` | 137–140 | 跑回放门槛、进影子、看影子信号与统计；**不下单** |
| **S3** | 实盘执行：启用/热更/回退、下单、幂等与恢复、风控/自动停用、账户开关、成交归属、OCO 继承 | `20261316_strategy_execution` | 141–144 | 影子合格后进入模拟盘 active 下单、暂停/恢复/退役、kill switch |
| **S4** | 可观测完善（health/分页/筛选）、用户端与 admin-v2 前端、契约文档同步、性能与验收 | 无 | 无（沿用 131–144） | 用户/管理员完整页面；README/data-model/mcp-tools/api-reference 同步 |

MCP 工具总数演进：S1 → 136（+2=138），S2 → 140（+2=142），S3 → 144（+2=146），S4 不变。

## 1. 目标、非目标与设计原则

### 1.1 目标

1. **盘中条件反射不走每 3 秒调模型**：模型盘前把已验证打法写成规则；服务端按 3 秒流/特征确定性检查；模型只做计划、异常处理、复盘（owner 2026-12-24 方向）。
2. **规则可审计、可回放、可验证**：任何一次触发/未触发都能回答「哪条规则哪个版本、看的是什么输入、`as_of` 是什么、走到了哪道闸、为什么下单/被拒/被跳」。
3. **先小后大**：回放门槛不通过不能进影子；影子不达标不能启用到模拟盘；启用后受 635 试验预算约束；失败自动停用可见。
4. **复用不重造**：撮合/风控/预算/账本/审计/回放/行情流/特征/调度/权限/前端组件全部复用现有能力，不新建第二套。
5. **MVP 可交付**：最小白名单条件子集 + 单账户小预算模拟盘；不做巨无霸 DSL、不做可视化条件构建器、不做真钱。

### 1.2 非目标（MVP 明确不做）

- **不做真钱 / 实盘券商**；不新增资金池；不绕过既有账户与风控。
- **不做任意脚本 / 表达式求值 / SQL / 外部 HTTP / 自定义插件 / 黑盒调用**；规则只能引用 §4.3 目录里的具名特征与算子。
- **不做策略自创订单类型**：仍只有 `place_order` 买/卖 + 既有原生 `protect` OCO；不支持盘中改单、条件单嵌套、分批金字塔、网格。
- **不自动做组合优化 / 仓位协调**：多条规则共享同一账户资金，不预分配资金；靠 `sizing_pct` + `max_position_pct` + 既有资金/风控/试验预算把关。
- **不在 MVP 做规则触发唤醒 agent / 事件总线新事件**：状态与信号通过 REST/MCP 拉取（后续 item 可加 `strategy.rule_auto_stopped` 等事件，见 §13）。
- **不把 633 概览/板块温度纳入首版特征目录**：它们目前只有实时快照、历史 as-of 不可回放（§13 后续边界）。
- **不做回放历史版本**（636 已知缺口：`kind=playbook` 只读当前 active 最新版本）；策略规则的门槛回放直接吃规则自己的不可变 `spec`，不依赖该缺口。
- **不做独立前端规则编辑器**（可视化拼条件、拖拽节点、代码补全）；MVP 为 JSON 文本 + 服务端校验错误定位。
- **不改 `watch` 的既有语义**：`market.watch_hit` 仍是观察池信号定向唤醒，不因策略规则改变；策略规则不订阅 `watch` 行、不消费订阅租约。

### 1.3 设计原则

1. **执行归风控**：规则只产出「意图」（方向/价格/数量/`protect` 映射），一切最终检查在 `trading.place_order` 内既有闸门完成；规则域不得自行判断资金/持仓可行。
2. **单一执行路径**：实盘规则单必须经过 `PlaceOrderCommand(origin="strategy")` → `place_order`；影子/回放绝不下单。
3. **纯领域内核**：条件判定、特征计算、意图计算、状态转换判定全部是 `strategy.domain` 纯函数（零框架/零 IO/时间注入），实盘、影子、回放共用同一内核，差异只在输入帧来源与执行端。
4. **三值逻辑、缺数据不当 0**：特征拿不到 = `unknown`，布尔组合按 Kleene 三值（§4.3.3）；缺数据导致不下单是正确行为，并必须留下可查记录。
5. **失败可见、可回滚**：feature flag 默认关（`strategy_rules_enabled=False`）；账户开关默认未启用；任何停用都写原因 + 事件 + 审计；迁移可逐步回滚。
6. **幂等优先于协调**：每个外部动作（下单）都有稳定幂等键与唯一约束；重启/重放/多实例不重复下单；锁只用于短事务。
7. **不阻塞事件循环**：runner 几乎全内存读 ring + 短 DB 事务；评估有每 tick 时间预算，超预算跳过并计数（§6.7），不拖慢 matcher/SSE。
8. **交易时段安全**：只在连续竞价评估；窗口边界写死并测试；不赌收盘集合竞价；不持有跨日规则仓位风险之外的意外状态。

## 2. 基线、可复用能力与不重复造轮子

### 2.1 现有能力 → 本设计怎么用

| 现有能力（来源） | 位置 | 本设计复用方式 |
|---|---|---|
| 3 秒行情流 ring | `marketdata/domain/quote_stream.py`：`QuoteStreamRing.series(code, limit=)` / `frames_between` / `latest` / `RingEntry(seq, ts, tick, book)`；`StreamTick`/`StreamBook`；容量 600 拍≈30 分钟；仅连续竞价 09:30–11:30 / 13:00–14:57 采；默认 50 票、硬顶 100 票 | runner 只读 ring 取「最近 ≤300s 可见帧」，**不新增采集**、不新增第二份行情缓存；规则目标代码进 `CompositeSnapshotScope`（新 `strategy` loader），避免默认 50 票挤占 |
| 流信号纯函数 | `marketdata/domain/quote_stream_signals.py`：`STREAM_SIGNAL_VERSION="stream_signals.v1"`、`evaluate_stream_signals`、`apply_signal_cooldown`、`METRIC_SIGNAL_KINDS`；指标 ret_30s/ret_60s/window_return/volume_delta/volume_surge_ratio/book_imbalance/spread_bps；冷却 60s、stale 15s | **同一口径**：§4.4 特征目录里的 `ret_30s/ret_60s/volume_delta_60s/volume_surge_ratio/book_imbalance/spread_bps` 与 631 同名同公式；S2 把 631 内部的特征值计算抽成纯函数 `stream_metrics(entries, now, config)`（行为不变），watch 与策略共用；单测对拍 |
| watch 评估模式 | `agent/infrastructure/watch_stream.py`（`MarketWatchStreamAdapter` 只读 ring+租约）+ `agent/application/watch_evaluator.py`（`watch-evaluate` 30s） | 复用「只读 ring、纯函数、缺数据显式 gap」的模式；**不复用**其 watch 订阅/事件/唤醒：策略规则不写 watch、不发 `market.watch_hit`、不唤醒 agent |
| 盘中回放引擎 | `analysis/domain/intraday_replay.py` + `analysis/application/run_intraday_replay.py`（`RunIntradayReplay(market, screen_market=None)`，`order_window`、`max_quote_age_seconds=60`、`_submit` 的限价/整手/费用/规则纯函数复用、`conclusion_allowed` 围栏、`input.data_fingerprint`、`input.engine_version="intraday-replay/1"`） | S2 新增 `strategy.kind="rule"` 分支：用 `strategy.domain.rule_eval` 内核逐决策时点评估；不写第二套回测；门槛直接消费 636 的 `conclusion_allowed`、`closed_trades`、`gaps`、warnings |
| 策略试验预算 | `strategy/infrastructure/trial_budget_guard.py`（`SqlTrialBudgetGuard.authorize_order(...)`，拒因 `strategy.trial_budget.<reason>`；自动停用同事务撤买单）；`trial_budget` 绑定 账户+打法版本+agent | 规则必填 `trial_budget_id`（规则级绑定）；规则单带 `trial_budget_id/playbook_key/playbook_version` 透传；预算非 active → runner 预检跳过并自动停用规则版本，不靠每单拒单 |
| 打法版本账本 | `playbook`/`playbook_version`（`strategy/infrastructure/models.py`：`PlaybookRow`/`PlaybookVersionRow`，版本只追加） | 规则版本绑定 `playbook_key + playbook_version`（仅血缘/展示/权限/预算匹配；不改 playbook 表）；规则 `spec` 独立不可变 |
| 原生 OCO 保护 | `trading/application/protection.py`：`ProtectSpec`、`stop_loss_pct` 为负百分数、`round_price(cost_price × (1 + ratio/100))`、`validate_protect(protect, side=BUY, qty, current_price)`、`on_buy_fill`/`reconcile_position`/≤3 次重试 | 规则 `protect.stop_loss_pct`（正数幅度 0.5–50）在 `strategy.domain.intents` 映射成 `protect={"stop_loss_pct": "-<mag>", "take_profit_pct": "<mag>", "qty": qty}`（符号转换单测钉死）；入场 BUY 带 `protect`，OCO 子单由既有触发引擎走 `origin="risk_trigger"`；成交归属随父单继承 |
| 触发器三段式事务 | `trading/application/trigger_engine.py`：claim 短事务 `FOR UPDATE` + `fire_seq+=1` + `child_idempotency_key` 唯一 → `place_order` 另一事务 → 回写；崩溃恢复 `FIRE_CLAIM_TIMEOUT_SECONDS=30`、`find_order_by_idempotency` 回查 | 实盘规则同模式（§6.3）：`strategy_signal` 认领 + 稳定幂等键 `strategy:{rule_id}:{version_id}:{code}:{side}:{trade_date}:{seq}`；先写认领再下单、崩溃回查补链 |
| 下单链路与闸门 | `trading/application/orders.py:place_order(repo, market, settings, cmd, *, principal_id=None, now=None, protection_health=None, limit_up_history=None, scene_memory=None, trial_guard=None)`；`origin="risk_trigger"` 才跳权限类闸门；kill_switch/autoexec/held/窗口/角色/比赛/行情/资金/mandate/笼子/账户规则/`_authorize_trial` 全量闸门 | 新 `origin="strategy"` **不跳任何闸门**；`priority=STRATEGY_ORDER_PRIORITY=50`；`PlaceOrderCommand` 增 `strategy_rule_id/strategy_version_id/strategy_signal_id` 透传落 `oms_order`；`settle_fills` 注入成交归属 hook（同 635 `notify_trial_settled` 模式） |
| 试验预算与评审 | `strategy/application/trial_budgets.py`、`playbooks.py`、`journal.py`；REST `/api/v1/strategy/*` actor 模式（admin cookie+CSRF / owner JWT / agent apikey） | 新路由同前缀、同 `_current_actor` 模式、同所有权 404 口径、同审计 |
| 总闸与熔断 | `trading/application/kill_switch.py`（`kill_switch` 存 `config` key `risk.kill_switch`；`ensure_not_killed` 拒一切新委托；撤单照常）；`autoexec_gate.ensure_autoexec_allowed`；`breaker` | 全局 kill switch 自动生效（runner 预检跳过）；发射器 `origin="strategy"` 受 `ensure_autoexec_allowed`（agent `autoexec_enabled=false` 且 held → 拒）；新增本地 `strategy_account_switch`（§5.7） |
| 调度 | `DataScheduler.add_interval_job(name, interval_seconds, fn)`（冷却/防重入/task_run 留痕/异常兜底）+ `task_switch` + `collection_lease`/`pg_try_advisory_lock` 先例 | 新 job `strategy-rule-runner` 3s，`task_switch` 名 `STRATEGY_RULE_TASK_NAME="strategy-rule-runner"`；run_record 留痕；多实例用 `pg_try_advisory_lock` 单飞（§6.1） |
| 审计与事件 | `shared/audit.record()`（append-only）；`shared/events` 事件中枢（`oms_order_reject` 拒单不发事件？见下） | 生命周期每次写操作落审计；拒单沿用 635 `trial_budget` 做法：本地 append 行 + 审计 + 结构化日志，MVP 不注册事件总线新类型 |
| MCP | `agent/api/mcp_server.py` 130 个工具（`@server.tool`），`CODE_HINT` 错误码→下一步；全部工具 agent 默认可⻅，边界靠角色闸门+账户归属 | 131–144 共 14 个工具，归属/状态检查在 REST/application 层；`CODE_HINT` 加新拒因；总数 144（+account server 2=146） |
| 前端 | 用户页 `frontend/src/pages/TrialBudgetsPage.tsx` 模式、`frontend/src/lib/trial-budget-*.ts`（标签 `Record<Union, string>`+未知兜底、表单校验、vitest）；admin-v2 `StrategyPage.tsx`（`AdminTrialBudgetTab.tsx`、`use-admin-mutation/use-live-query/use-url-list-state`、`query-keys.ts`） | 新用户页 `StrategyRulesPage.tsx` + `lib/strategy-rule-*.ts`；admin 新 `AdminStrategyRuleTab.tsx`；只用 shadcn/ui、无说明书式小字 |

### 2.2 明确不重复造的东西

- **不**新建行情采集/缓存/特征服务：读现有 ring + 纯函数。
- **不**新建撮合/费用/涨跌停/整手/窗口/账户规则校验：`strategy.domain.intents` 直接复用 `trading.domain`（`matching`/`fee`/`limits`/`session`/`account_rules`/`price_band` 纯函数；先例：`analysis.domain.intraday_replay` 已 import `app.trading.domain.*` 且门禁允许纯领域复用）。
- **不**新建回测引擎：636 增一个策略 kind + 决策时点可见帧窗口扩展。
- **不**新建预算/资金冻结/审计/事件系统：复用 635 与既有 OMS。
- **不**新建唤醒/订阅机制：策略评估在服务端 runner 内，不占 agent 订阅配额、不唤醒模型。
- **不**新建 admin 路由/权限体系：沿用 `/api/v1/strategy` 与既有 admin 登录态。

## 3. 领域归属与模块图

### 3.1 能力归属

| 能力 | 归属领域 | 为什么放这里 | 依赖方向 |
|---|---|---|---|
| 规则 spec 校验、状态机、条件评估、特征、意图计算、冷却/限额 | `strategy.domain` | 策略资产与生命周期是 `strategy` 域的既有职责（playbook/trial_budget/journal 均在此） | 纯 Python；可 import `trading.domain`/`marketdata.domain` 纯函数（域→域先例） |
| 规则 CRUD/生命周期、回放门槛用例、影子评估、实盘评估 runner、自动停用、成交归属 | `strategy.application` | 用例编排；不 import 别的域 `infrastructure` | 通过 port 依赖 `trading`/`marketdata`/`analysis` 能力 |
| 仓储、ring 适配、回放适配、下单/预算/账户端口实现、成交 hook | `strategy.infrastructure` | adapter 实现 domain/application port | 可 import `analysis.application`（先例 `trial_replay_adapter.py`）、`marketdata.domain`/`analysis.domain` |
| REST `/api/v1/strategy/rules*`、account switch | `strategy.api` | 与 trial-budgets 同一条路由前缀、同一 actor 解析 | → application |
| 映射到 `oms_order` 新列、`PlaceOrderCommand` 透传、`settle_fills` hook、`strategy` scope loader | `trading`（最小改动）+ `marketdata.infrastructure.snapshot_scope` + `main.py` 装配 | 跨域写/投影规则：OMS 字段属 `trading`；scope 目标集合由组合根注入 | `main.py` 注入，不新增跨域 import |
| 迁移 | `backend/alembic/versions/` 或 `strategy` 迁移目录（沿用现有迁移链） | 跟随现有迁移组织 | 单 head |
| 回放 `kind="rule"` | `analysis.domain`/`analysis.application` | 636 引擎在此；调用 `strategy.domain` 纯函数 | 域→域纯函数；`RunIntradayReplay` 在 application 内 import `strategy.domain` 纯模块（检查 layering 门禁后落地） |
| 前端 | `frontend/src/pages/` + `frontend/src/lib/`；`frontend/src/admin-v2/pages/strategy/` | 现有页面放置习惯 | 只调 REST |

**备选与取舍**：
- 方案 A（推荐）：放 `strategy` 域。已有 playbook/budget/journal 与 actor/归属口径，风险最集中、审计一致。
- 方案 B：新领域 `strategy_execution`。会导致规则-预算-打法跨域且四层模板重复，MVP 不需要，否决。
- 方案 C：放 `trading` 域。会把「策略资产/版本/门槛」塞进交易引擎，违反领域边界，否决。

### 3.2 模块图

```text
strategy/
├── domain/
│   ├── rule_spec.py        # 白名单 schema、validate_spec()（纯）、canonicalize()、spec_hash()
│   ├── rule_lifecycle.py   # RuleStatus/VersionStatus 枚举、can_transition()、auto_stop reason 枚举
│   ├── rule_features.py    # 特征目录 v1 元数据（单位/是否可回放/算子兼容） + 从 RuleFrame 序列纯算特征
│   ├── rule_eval.py        # evaluate_rule(EvalInput) -> RuleDecision（三值条件/冷却/限额/exit/protect判定）
│   ├── rule_intents.py     # build_entry_intent/build_exit_intent（sizing/price/offset/clamp/qty/protect 符号映射）
│   └── rule_ports.py       # ports：RuleRepositoryPort/RuleMarketPort/RuleOrderPort/RuleBudgetPort/RuleReplayPort/...
├── application/
│   ├── strategy_rules.py   # 规则/版本 CRUD、validate、shadow（S2）、activate/pause/resume/retire（S3）
│   ├── run_replay_gate.py  # RunReplayGate（S2）：调 RuleReplayPort 跑 636 kind=rule，评定并落 gate 行
│   ├── run_strategy_rule.py# RunStrategyRule（S2 shadow；S3 active/paused）：认领→下单→回写→自动停用
│   ├── strategy_account_switch.py # 账户级策略开关（S3）
│   └── strategy_fills.py   # 成交归属 hook（S3）
├── infrastructure/
│   ├── models.py           # 新 ORM（同文件或子模块，沿用 strategy/infrastructure/models.py）
│   ├── rule_repository.py  # SQL 仓储（含 FOR UPDATE 认领/状态转换）
│   ├── rule_market_adapter.py   # 读 QuoteStreamRing → RuleFrame 序列（只读，不写库）
│   ├── rule_order_adapter.py    # 调 PlaceOrderCommand/place_order；撤单；资金快照只读
│   ├── rule_budget_adapter.py   # 预算状态/绑定/允许 playbook 校验（读 635 表）
│   ├── strategy_replay_adapter.py # 调 RunIntradayReplay(kind="rule")
│   └── strategy_scope_loader.py? # 或直接放 main.py 装配的 loader 函数（读 strategy_rule_version）
└── api/
    └── routes.py           # /api/v1/strategy/rules*（与现有同 router，追加路由）
```

**跨域集成点（实现时改动的现有文件，均属 S3）**：
- `microtrade`→`trading/application/orders.py`：`PlaceOrderCommand` 增 3 个可选字段；`place_order` 透传；不改变任何既有闸门分支（`risk_trigger` 判定不变，`origin="strategy"` 落入「全部闸门」）。
- `trading/infrastructure/models.py`：`oms_order` 增 3 列 + 索引。
- `trading/application/matching.py`：`settle_fills`（或调用点）注入可选 `strategy_fill_hook`（同 635 预算 hook 模式），`main.py` 装配。
- `trading/application/trigger_engine.py`：生成 `oms_order_trigger` 子单/保护子单时从父单继承 `strategy_rule_id/strategy_version_id/strategy_signal_id`。
- `marketdata/infrastructure/snapshot_scope.py` 无需改：`main.py` 注册 `("strategy", scope_loader)` 到 `CompositeSnapshotScope([... , ("strategy", loader)])`。
- `main.py`：条件装配 `strategy-rule-runner`（`settings.strategy_rules_enabled`）；`app.state.strategy_runner_stats`。
- `agent/api/mcp_server.py`：14 个 `@server.tool` + `CODE_HINT`。

## 4. 可审计声明式策略模型

### 4.1 版本化与不可变

- **规则（`strategy_rule`）**：长期资产，挂归属（`account_id`、`agent_id`、`user_id?`）与 `trial_budget_id`；有名字、状态镜像、两个槽位 `current_version_id`（active/paused/auto_stopped/failed 的唯一版本）与 `shadow_version_id`（唯一影子版本）。
- **版本（`strategy_rule_version`）**：每次语义修改生成新 `version_no`（规则内单调 +1，不复用）。字段：`spec`（jsonb）、`spec_hash`（sha256 规范化 JSON 的 64 位 hex）、`schema_version=1`、`playbook_key/playbook_version`、状态与时间戳。
- **不可变边界**：`draft` 可反复覆盖编辑；一旦 `validate` 通过进入 `validated`，`spec`、`spec_hash`、`playbook_key`、`playbook_version` **冻结**（DB 层以应用写入守卫 + 事件审计；后续修改只能 `POST /versions` 建新草稿复制上一版 spec）。`validated` 之后任何状态迁移只改状态列与元数据列，不改定义。
- **单版本等价**：同一 `spec_hash` 在同规则下重复存成新版本允许但无意义（validate 返回 warning `same_spec_hash_as_previous`）；回放门槛/影子资格按版本 ID 记录，不按 hash 复用（门槛结果绑定具体版本，防「换个版本号复用旧门槛」）。
- **草稿并发**：编辑请求可带 `expected_revision`（整数，每次保存 +1），不匹配返回 409 `strategy.draft_conflict`；不带则最后写入胜。
- **规范化**：`canonical_spec = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`；`spec_hash = sha256(canonical_spec)`。数值用 JSON number（最多 2 位小数，校验时拒绝超额精度，避免浮点歧义）。
- **绑定**：`trial_budget_id` 在规则级（budget 本身绑账户+打法+agent），可在非 `active` 时修改（审计）；`playbook_key/version` 在**版本**上（冻结于 validated）。这保证「同版本的回放与实盘引用同一打法血缘」。

### 4.2 `spec` 结构（Schema v1）

完整示例（所有必填键均显式写出，不设隐式默认；`exit` 与 `protect.take_profit_pct` 可选）：

```json
{
  "schema_version": 1,
  "codes": ["600000", "000001"],
  "entry": {
    "window": ["09:35:00", "10:30:00"],
    "when": {
      "and": [
        {"field": "ret_60s", "op": "gte", "value": 1.0},
        {"field": "volume_surge_ratio", "op": "gte", "value": 2.0},
        {"or": [
          {"field": "book_imbalance", "op": "gte", "value": 0.3},
          {"field": "pct_chg", "op": "between", "value": [1.0, 6.0]}
        ]}
      ]
    },
    "sizing_pct": 10.0,
    "price_offset_bps": 20,
    "cooldown_seconds": 300,
    "max_entries_per_day": 2,
    "max_entries_per_code_per_day": 1
  },
  "exit": {
    "when": {"field": "ret_60s", "op": "lte", "value": -1.0},
    "time": "14:50:00",
    "price_offset_bps": 30,
    "cooldown_seconds": 120
  },
  "protect": {
    "stop_loss_pct": 3.0,
    "take_profit_pct": 8.0
  },
  "limits": {
    "max_position_pct": 20.0,
    "max_orders_per_day": 6,
    "max_rejects_per_day": 3
  }
}
```

| 路径 | 类型/范围 | 含义与校验 |
|---|---|---|
| `schema_version` | 整数，`=1` | 拒绝未知版本（`spec_schema_version`） |
| `codes` | 数组 1–20，6 位数字字符串，唯一 | 规则作用代码；不含市场前缀，规范化为 6 位；是否在 `securities` 存在由应用层「绑定校验」报告 warning `code_not_found`（不阻塞校验，但回放/实盘都拿不到行情→无触发） |
| `entry.window` | `[start, end]`，`HH:MM:SS`，`09:30:00 ≤ start < end ≤ 14:55:00` | 入场只在该闭区间（`start ≤ t < end`）内考虑；窗口外入场条件不评估 |
| `entry.when` | 条件树（§4.3），必填 | 入场条件 |
| `entry.sizing_pct` | 数值 `0.5–50`（2 位小数） | 单笔买入名义 `money(equity × sizing_pct/100)`；与 636 一致 |
| `entry.price_offset_bps` | 整数 `0–500` | 买限价 = `round_price(price × (1 + bps/10000))`，clamp 到涨跌停 |
| `entry.cooldown_seconds` | 整数 `30–3600` | 入场同一规则（跨代码统一冷却？否：**按代码冷却**，见 §6.4） |
| `entry.max_entries_per_day` | 整数 `1–20` | 规则级每日**成交/下单**入场笔数上限（placed 计数） |
| `entry.max_entries_per_code_per_day` | 整数 `1–5` | 单代码每日入场上限 |
| `exit` | 可选对象；存在则至少一个退出触发器 | 退出：`when`（条件）和/或 `time`（当日定时）；两者都有则先到先触发，触发后规则对该代码当日只退出一次（由持仓/可卖数量自然归零） |
| `exit.when` | 条件树 | 退出条件（在持仓且可卖时评估） |
| `exit.time` | `HH:MM:SS`，`09:30:00 ≤ time ≤ 14:55:00` | 时间退出；到点且规则可卖数量 >0 → 卖出意图（只尝试一次/天/代码，失败计拒单不重试至停机，见 §6.4） |
| `exit.price_offset_bps` | 整数 `0–500` | 卖限价 = `round_price(price × (1 − bps/10000))`，clamp 到跌停 |
| `exit.cooldown_seconds` | 整数 `30–1800` | 按代码退出冷却（含拒单） |
| `protect` | 可选；存在则 `stop_loss_pct` 必填 | 买入单挂原生 OCO；`stop_loss_pct` 数值 `0.5–50`（**正数幅度**，映射时转负，§4.6）；`take_profit_pct` 可选 `0.5–100` |
| `limits.max_position_pct` | 数值 `5–100` | 该规则在该代码上的持仓上限 = `equity × max_position_pct/100`（用最新可见价估值；**仅规则自有的 `strategy_position`**，不限制账户其他来源持仓，其他持仓由既有账户风控管） |
| `limits.max_orders_per_day` | 整数 `1–40` | 规则级每日**下单**上限（entry+exit placed 计数） |
| `limits.max_rejects_per_day` | 整数 `1–10` | 当日拒绝/调用异常计数达此值 → 自动停用（自动停用后不再发射，故实际最多再 +1 笔在飞认领） |

**风控必备**：`exit` 与 `protect` 至少存在其一（`risk_control_required`）——不允许只买不管的规则。

### 4.3 条件 DSL（白名单最小子集）

#### 4.3.1 语法

- **组合节点**：`{"and": [子节点, ...]}` 或 `{"or": [子节点, ...]}`，1–4 个子节点；**不支持 `not`**（用反向算子/反义特征表达），不支持嵌套算术，不支持字符串匹配、正则、函数调用、引用其他规则。总深度（根=1）≤3，叶子总数 ≤8。
- **叶子节点**：
  - 特征叶子：`{"field": "<特征名>", "op": "<算子>", "value": <标量或 [lo, hi]>}`
  - 时间叶子：`{"type": "time", "between": ["HH:MM:SS", "HH:MM:SS"]}`（含左闭右开 `t0 ≤ now < t1`，两值在 `09:30:00–14:55:00` 内且 `t0 < t1`）。
- **算子白名单**（按特征类型）：
  - 数值特征：`gt`、`gte`、`lt`、`lte`、`between`（含端点 `[lo, hi]`，`lo ≤ hi`）。
  - 布尔特征：`equals`，`value` 为 `true|false`。
- **禁止**：除 `and`/`or`/`field`/`op`/`value`/`type`/`between` 外的任何键（`unknown_key`）；任意 `eval`/`formula`/`expr`/`script`/`code`/字符串字段；未知特征、未知算子、类型不匹配（`feature_not_allowed` / `op_not_allowed` / `value_type`）。
- **求值**：特征按需（仅计算被引用且在短路中需要的字段），三值逻辑；时间叶子只依赖评估时点 `now`（不依赖行情，不会 unknown）。

#### 4.3.2 特征目录 v1（`feature_catalog_v1`）

所有特征由 `RuleFrame` 序列纯计算；长度单位为涨跌幅度时，**百分数**（如 `1.5` 表示 1.5%），与 631 `quote_stream_signals`/633 温度特征的既有单位口径一致（文档与工具描述必须写明「%」）。ring 冷启动/运行不足窗口 → 特征 `unknown`（**不补 0**）。

| 特征名 | 单位 | 定义/公式 | 数据来源 | 回放可复现 |
|---|---|---|---|---|
| `price` | 元 | 最新可见帧 `tick.price` | ring `StreamTick.price` | 是 |
| `pct_chg` | % | 最新帧 `tick.change_pct`（交易所/源口径涨跌幅） | `StreamTick.change_pct` | 是（帧带 `change_pct`） |
| `high` / `low` | 元 | 当日最高/最低（`StreamTick.high/low`） | tick | 是（帧带） |
| `ret_30s` | % | `(price / 窗口前最早可见价 − 1) × 100`，回看 30s | ring `series` | 是 |
| `ret_60s` | % | 同上，回看 60s | ring | 是 |
| `ret_180s` | % | 同上，回看 180s | ring | 是 |
| `volume` | 股 | 当日累计成交量（`StreamTick.volume`） | tick | 是（帧带） |
| `volume_delta_60s` | 股 | 最新 `volume` − 60s 前可见帧 `volume`（需至少 60s 跨度的两帧） | ring | 是 |
| `volume_surge_ratio` | 倍 | 近 60s 成交量 / 前 60s 成交量（前 60s 缺失或为 0 → unknown） | ring | 是 |
| `book_imbalance` | 比例 `[-1,1]` | `(买一量 − 卖一量) / (买一量 + 卖一量)`；无五档/买卖一缺失 → unknown | `StreamBook.bids/asks[0]` | 是（帧带 book） |
| `spread_bps` | bps | `(卖一价 − 买一价) / 中间价 × 10000`；无盘口 → unknown | `StreamBook` | 是 |
| `bid1` / `ask1` | 元 | 买一/卖一价 | `StreamBook` | 是 |
| `limit_up` / `limit_down` | 元 | 最新帧涨跌停价 | `StreamTick.limit_up/limit_down` | 是（帧带） |
| `at_limit_up` | 布尔 | `price ≥ limit_up`（按分比较）；缺 `limit_up` → unknown | tick | 是 |
| `at_limit_down` | 布尔 | `price ≤ limit_down`；缺 → unknown | tick | 是 |

- 631 同口径的特征（`ret_30s/ret_60s/volume_delta_60s/volume_surge_ratio/book_imbalance/spread_bps`）在 S2 从 `marketdata/domain/quote_stream_signals.py` 抽纯函数共用并对拍；**不复制公式**。
- **降级**：`StreamBook` 缺失（东财不返回五档时 631 走腾讯/新浪；若仍缺）只让依赖盘口的特征为 unknown，不阻塞仅依赖 tick 条件的规则。
- **后续扩展点**（不在 v1）：633 市场温度/情绪/微观结构（概览/板块仅实时快照、历史统一 as-of 未做）；竞价/盘后快照；日线静态字段（如换手率）。
- `strategy.domain.rule_features` 声明每个特征的 `value_type`（number/bool）、`unit`、`replay_reproducible`（v1 全部 true，便于文档自动标注）；`validate_spec` 只认目录内名称。

#### 4.3.3 三值求值（Kleene）

- 叶子：特征缺失/数据陈旧 → `UNKNOWN`；否则 `TRUE`/`FALSE`。
- `and`：任一 `FALSE` → `FALSE`；否则任一 `UNKNOWN` → `UNKNOWN`；否则 `TRUE`。
- `or`：任一 `TRUE` → `TRUE`；否则任一 `UNKNOWN` → `UNKNOWN`；否则 `FALSE`。
- **动作只认 `TRUE`**；`UNKNOWN` 与 `FALSE` 一样不触发，但 `UNKNOWN` 在快照里记录 `evaluation.entry = {"state":"unknown","missing":["book_imbalance"]}`，统计里单独计 `skip.no_data`（与「条件不满足」区分可查）。短路评估按从左到右，记录实际求值的叶子。

### 4.4 校验（两层）

**层 1：纯结构/语义校验** `strategy.domain.rule_spec.validate_spec(spec) -> SpecValidation`（零 IO，可单测穷举）：

- 返回 `{"ok": bool, "errors": [{"path": "entry.when.and[1].field", "code": "...", "message": "..."}], "warnings": [...]}`；错误路径用 JSON Pointer 风格点路径（前端直接高亮）。
- 错误码集合：`spec_schema_version`、`unknown_key`、`required_key`、`type`、`range`、`precision`、`enum`、`codes_count`、`codes_duplicate`、`codes_format`、`window_format`、`window_range`、`window_order`、`condition_depth`、`condition_leaves`、`condition_empty`、`feature_not_allowed`、`op_not_allowed`、`value_type`、`between_order`、`risk_control_required`、`spec_too_large`（>16KB canonical JSON）、`same_spec_hash_as_previous`（warning）。
- 全部错误一次性返回（不在首个错误停止），上限报 50 条。

**层 2：绑定校验** `strategy.application.strategy_rules` 在 validate/activate/runner 预检执行（需要 DB 只读）：

- 代码存在于 `securities`（warning `code_not_found`，不阻塞保存/校验，防数据未同步时无法建规则；但回放/实盘无数据会被门槛/评估如实反映）。
- `playbook_key` 存在且 `playbook_version` 存在（`binding.playbook_not_found` / `binding.playbook_version_not_found`，阻塞 validate 通过？**validate 状态要求绑定合法**，推荐：是）。
- `trial_budget_id` 存在、归属同 `account_id`/`agent_id`、其 `playbook_key` 与版本绑定一致（`binding.trial_budget_not_found` / `binding.trial_budget_mismatch`）；预算当时状态非 active 只给 warning `binding.trial_budget_inactive`（允许校验，阻止 activate）。
- `account_id` 存在且未归档、归属 `agent_id`/`user_id`（`binding.account_not_found` / `binding.account_archived`，阻塞创建/更新）。

### 4.5 意图计算（与 636/635 同源）

`strategy.domain.rule_intents` 纯函数，输入 `EvalInput` 与规则 `spec`，输出意图或跳过原因：

- **买入意图**：`side="buy"`；`price = clamp(round_price(latest_price × (1 + entry.price_offset_bps/10000)), limit_down, limit_up)`；`qty = int(floor(money(equity × sizing_pct/100) / price / lot) × lot)`（整手对齐，对应 636 `_align_lot`；科创 200 起 1 股递增等沿用既有 `trading.domain` 申报单位规则）；`amount = qty × price`（费用估算走既有 `estimate_fee` 纯函数，仅用于 `max_position_pct` 粗检；最终资金校验在下单闸门）。
- **卖出意图**：`side="sell"`；`qty = rule_sellable_qty`（策略自有持仓中 T 日可卖部分，含 T+1 与既有冻结/在途卖单扣减；零股按既有 `validate_sell_qty` 规则——可卖不足 100 且为全部余股可一次卖出，否则整手向下取整，取整为 0 → `skip.qty_too_small`）；`price = clamp(round_price(latest_price × (1 − exit.price_offset_bps/10000)), limit_down, limit_up)`。
- **价格上限保护**：`limit_up/limit_down` 缺失 → `skip.missing_limit`（fail-closed，不猜价）；`ask1/bid1` 不进定价（限价基于最新价 ± offset，与 636 一致）。
- **`protect` 映射**：`spec.protect` → `{"stop_loss_pct": format_neg(protect.stop_loss_pct), "take_profit_pct": optional format_pos(...), "qty": qty}`；映射函数单测钉住符号（spec `3.0` → `"-3"`；`8.0` → `"8"`），未知/越界直接在校验层拦。回放 `kind="rule"` 的止盈止损按同阈值、同 `round_price(cost_price × (1 + ratio/100))` 口径模拟（与 635 `_resolve_pct` 一致；`cost_price` 为含费摊薄成本），差异仅触发时点粒度（实盘 OCO 触发引擎每 tick；回放按可见帧决策时点），文档如实标注。
- **与 636 同源**：优先把 636 `_submit` 内的取整/对齐/价格计算抽成 `analysis.domain.intraday_replay` 可导出纯函数，`strategy.domain.rule_intents` 直接调用（域→域）；若抽离影响 636 回归面过大，则复刻 + 双向对拍测试钉住同一组样例。**推荐直接调用**。

### 4.6 规则 spec ↔ 演练/预算契约

- `playbook_version`：只读血缘；规则不引用 playbook template 的字段（规则自包含 `spec`），避免 636 已知「模板键不支持/忽略」问题在策略执行layer重现。校验时仅检查存在性与预算匹配。
- 预算：规则订单的 `trial_budget_id = rule.trial_budget_id`，`playbook_key/version = version.playbook_key/playbook_version`；635 `TrialBudgetGuard.authorize_order` 按既有逻辑再校验账户/agent/打法/版本/限额（`strategy.trial_budget.*` 拒因原样落 signal 与 `oms_order_reject`）。
- 规则执行**不读取** playbook active 状态（版本已冻结 playbook_version）；playbook 改名/退役不影响已发布规则（血缘仅审计追溯）。是否允许 `playbook` 退役时冻结规则：MVP 不联动，记入 §13。

## 5. 状态机与工作流

### 5.1 状态定义

**版本态（`strategy_rule_version.status`，唯一事实来源）**

| 状态 | 含义 | 可评估/可下单 | 进入条件 | 备注 |
|---|---|---|---|---|
| `draft` | 草稿，可改 | 否 | 创建规则/新建版本 | 可反复 `PUT` 覆盖 |
| `validated` | 已通过两层校验，定义冻结 | 否 | `validate` 通过 | `validated_at`、`spec_hash` 固化 |
| `replay_checked` | 回放门槛通过 | 否 | `POST /replay-gate` 结论 pass | 门槛结论带 `expires_at` |
| `shadow` | 影子观察中（只记信号） | 影子评估，不下单 | 进入 shadow | 唯一 `shadow_version_id` 槽；进度存 `strategy_shadow_observation` |
| `active` | 正式启用（模拟盘小预算） | **是**（入场+退出） | `activate`（影子合格或 standby 回退） | 唯一 `current_version_id` 槽 |
| `paused` | 人工或系统暂停，只许退出 | 仅退出（`exit`/时间退出），不开新仓 | `pause` 或 auto-stop 恢复前状态？**否：暂停与自动停用分开** | 在途委托不撤（drain-only） |
| `standby` | 上一生效版本的回退目标 | 否 | 被新 active 顶替时（来自 active/paused/auto_stopped/failed） | 可被 `activate` 重新启用（需门槛 fresh + 预算有效） |
| `auto_stopped` | 系统自动停用，原因可见 | 否 | 自动停用触发（§5.7 表） | 需人工 `resume` 重新启用 |
| `failed` | 门槛/激活预检失败（如回放请求异常/门槛过期无法再跑） | 否 | 门槛 fail 的占位？**不进状态**：门槛失败停留在 `validated`/`replay_checked`；“failed” 仅用于**执行期不可恢复失败**（如连续策略调用异常耗尽） | 现实中主要由 `auto_stopped` 表达；保留 `failed` 供未来不可恢复错误，MVP 不产生 |
| `retired` | 已退役，终态不可逆 | 否 | 版本退役 / 规则退役 | 历史保留可读 |

**规则级镜像状态（`strategy_rule.status`，供列表筛选与展示；单事务内与版本状态同步维护）**：

- `retired_at IS NOT NULL` → `retired`；
- 否则若 `current_version_id` 非空 → 该版本状态（`active/paused/auto_stopped/failed`）；
- 否则若 `shadow_version_id` 非空 → `shadow`；
- 否则按未退役版本的最高阶段：任一 `replay_checked` → `replay_checked`；任一 `validated` → `validated`；否则 `draft`。

**规则级字段**：`id`、`name`、`account_id`、`agent_id`、`user_id?`、`trial_budget_id`、`current_version_id?`、`shadow_version_id?`、`retired_at?`、`retire_reason?`、`status`、`created_by_type/id`、`revision`、`created_at`、`updated_at`。`account_id`/`agent_id` 创建后不可改（换账户/换 agent = 新规则，避免归属与预算血缘漂移）。

### 5.2 迁移表、条件与副作用

| 动作（接口） | 源态 | 目标态 | 前置条件（不满足的 code） | 副作用（同事务/顺序） |
|---|---|---|---|---|
| 创建规则（`POST /rules`） | — | 新规则 + 版本 v1 `draft` | 账户/归属有效；预算归属匹配；`revision=0` | 审计 `strategy.rule.create`；事件 `created`；可带 `spec` 一并保存（经层 1 校验，失败不建或建空草稿？**失败不建**） |
| 保存草稿（`POST /rules/{id}/versions` 或 `PUT .../versions/{v}`） | — / `draft` | `draft` | 规则未退役；版本为 `draft`（`strategy.version_frozen`）；规则未损坏 | 校验层 1（失败 422 `strategy.spec_invalid` + errors[] 不落库）；rule.revision+1；审计 `strategy.version.save_draft`（detail 记 spec_hash，不落旧全文由事件表/行留） |
| 校验（`POST .../versions/{v}/validate`） | `draft` | `validated`（通过）/ 留 `draft`（失败） | 层 1 + 层 2 绑定校验 | 通过：固化 `validated_at`、`spec_hash`、`canonical_spec` 落库（或 `spec` 重写为规范化形式），审计 `strategy.version.validate`；失败：返回 errors/warnings（HTTP 200 `{"ok":false,...}` 或 422？**推荐 200 + ok:false** 与表单预览一致，写接口仍 422）；非 draft 调用幂等返回当前结果 |
| 回放门槛（`POST .../versions/{v}/replay-gate`） | `validated` / `replay_checked` / `standby`（重跑） | 通过且当前 `validated` → `replay_checked`；否则状态不变，仅追加 gate 行 | 规则未退役；版本已 validated（或 standby 重跑失效门槛）；`strategy_rules_enabled`（回放本身可允许在 flag 关时跑？**推荐允许**，回放是只读）；请求参数合规 | 调 636 `kind="rule"`（同步，受 `replay.timeout` 约束）；追加 `strategy_replay_gate`（verdict=pass/fail/error + reasons + summary 摘要 + `input.data_fingerprint` + `expires_at`）；通过时更新版本 `replay_checked_at`；审计 `strategy.version.replay_gate`；事件 `replay_gate` |
| 进入影子（`POST .../versions/{v}/shadow`） | `replay_checked`（或 `standby`? **仅 replay_checked**） | `shadow`（`shadow_version_id=v`） | flag 开；gate fresh（最新 verdict=pass 且 `now ≤ expires_at`）且覆盖本版本 spec_hash；规则未退役；`shadow_version_id` 为空或指向已退役版本（否则 `strategy.shadow_exists`）；版本不是 `current_version_id` | 创建 `strategy_shadow_observation` 行（unique version_id）；审计 `strategy.version.shadow_start`；事件 `shadow_started` |
| 启用（`POST .../rules/{id}/versions/{v}/activate`） | `shadow`（qualified）或 `standby` | `active`（`current_version_id=v`，清 `shadow_version_id`） | flag 开；规则未退役未损坏；gate fresh 且 spec_hash 匹配；`shadow_qualified_at` 非空（影子达标或历史已达标）；预算 active 且绑定匹配；`strategy_account_switch` 未启；`limits` 容量：同时 active+paused 版本总数 ≤ `strategy_rules_max_active_versions=200`；预算 **fail-closed** 校验 | 先撤销/切换：若 `current_version_id` 存在且 ≠ v：旧版本 `→ standby`（若旧版本 active，**撤其未成交入场买单**，记 gap/事件若失败）；v → active（`activated_at` 首启、`last_activated_at` 每次）；清 `shadow_version_id`（若 v 正 shadow）；规则 status 镜像更新；审计 `strategy.version.activate`（detail：from/to、旧版本、撤单结果）；事件 `activated` |
| 暂停（`POST /rules/{id}/pause`） | `active` | `paused` | 归属/权限；`reason` 非空 1–200 字；flag 关也可暂停（收敛动作） | 只改状态（drain-only）；不撤在途；审计 `strategy.rule.pause`；事件 `paused` |
| 恢复（`POST /rules/{id}/resume`） | `paused` / `auto_stopped` / `failed` | `active` | flag 开；gate fresh（同版本重跑）；`shadow_qualified_at` 非空（auto_stopped 常见路径：版本曾达标）；预算 active；账户开关未启；`reason?` | 清 `auto_stop_reason`、`paused_reason`、`last_error`；重置 `failed` 状态；保留冷却/计数（`trade_date` 同日不重置）；审计 `strategy.rule.resume`；事件 `resumed` |
| 版本退役（`POST .../versions/{v}/retire`） | 任一非终态 `draft/validated/replay_checked/shadow/standby`（**不能是 current** → `strategy.invalid_transition`） | `retired` | 归属/权限；`reason`；若 v=`shadow_version_id` 清槽；若是 `standby` 直接终态 | 审计 `strategy.version.retire`；事件 `version_retired` |
| 规则退役（`POST /rules/{id}/retire`） | 未退役规则任意状态 | `retired`（所有非 retired 版本 → `retired`，清两槽） | 归属/权限；`reason` 必填 | 撤当前版本未成交入场买单（委托 `RuleOrderPort.cancel_open_entry_orders`，尽力而为；失败记 gap 事件 + 告警日志，不阻塞退役）；OCO/保护子单与卖单**保留**；审计 `strategy.rule.retire`；事件 `retired` |
| 自动停用（runner） | `active` | `auto_stopped` | 触发条件见 §5.7；同版本条件更新 `WHERE status='active'`（并发只成功一次） | 写 `auto_stop_reason`、`auto_stop_at`；审计 `strategy.rule.auto_stop`（actor=system）；事件 `auto_stopped`；不撤在途单、不发唤醒事件 |
| 预算修改（`PUT /rules/{id}`） | 任意非 retired；**`active` 时禁止**（`strategy.rule_active`） | 同 | 新预算归属匹配；审计 `strategy.rule.update` | 修改 `trial_budget_id` 仅对下一次 activate/resume/预检生效；若改时 `paused`/`auto_stopped` 则 resume 会用新预算 |

**不可跳过的约束**：`validated` 必须由校验通过；`replay_checked` 只由 gate pass；`shadow` 只由 replay_checked + fresh gate；`active` 只由 shadow-qualified 或 standby → 不可从 `draft`/`validated` 直接激活；预算校验失败 → 409 `strategy.trial_budget_invalid`（detail：状态/不匹配原因）；账户开关开启 → 409 `strategy.account_switch_on`；flag 关 → 409 `strategy.feature_disabled`（pause/retire 永远允许）。

### 5.3 回放门槛（复用 636）

- **怎么跑**：`RunReplayGate.execute(rule_id, version_no, start_date, end_date)` → `RuleReplayPort.run_rule_replay(account_id, spec, start_date, end_date)` → `strategy/infrastructure/strategy_replay_adapter.py` 调 `RunIntradayReplay(SqlIntradayReplayMarket(session), screen_market=SqlScreenBacktestMarket(session)).execute({...})`，`strategy={"kind":"rule","spec":<version.spec>,"codes":<spec.codes>}`（S2 在 636 增加该 kind）。服务端自动填入：
  - `account_rules`：从目标账户读取 `mandate`/`allowed_boards`/`allowed_playbooks`（回放与实盘同风控）；
  - 回放 `config` 用 636 既有默认（滑点、`max_book_age_seconds=10`、`max_quote_age_seconds=60`、排队撮合默认）；请求 `codes` = `spec.codes`；不暴露任意配置覆盖（门槛要可复现，记录实际生效 config 摘要）。
  - `block` 策略在 636 内部由 `RuleReplayStrategy`（`analysis.domain.intraday_replay` 的薄适配器，调用 `strategy.domain.rule_eval`）实现：决策时点 = 636 引擎既有「策略决策时点 ∪ 帧时间戳」；可见帧窗口作为 `RuleFrame` 序列传入（S2 扩展 `DecisionContext` 增加有界 `recent_frames` 或扩展 `ReplayStrategy` 协议参数；不改变既有 `declarative/screen/playbook` 行为）。
  - 退出模拟：`exit.when`/`exit.time` 用规则内核判定；`protect` 止盈止损在 636 内按同阈值模拟（等价 OCO 的 `round_price(cost_price × (1±pct/100))`，触发后卖限价按 `exit.price_offset_bps` 或默认 30bps 下浮并 clamp）。
- **通过判据（全部满足，否则 fail 并写 reasons）**：
  1. 回放请求完成（无 `replay.too_large` / `replay.timeout` / 服务错误；否则 verdict=`error`，reasons 带 636 错误码）；
  2. 636 `summary.conclusion_allowed == true`（其内部已含：非合成、平仓交易 ≥30 笔、数据覆盖缺失 ≤50%、回放交易日 ≥2、无阻断告警）；
  3. `input.engine_version == "intraday-replay/1"`（引擎版本变更后旧 gate 自动不 fresh）；`input.data_fingerprint` 记录在 gate 行。
  4. 规则特定：回放中 `summary.rejections` 里规则级跳过不单独阻断（由 636 conclusion 已覆盖）；**不**额外收紧门槛数值（用 636 一套口径，避免阈值漂移；门槛配置来自既有 636 `min_samples` 等）。
- **有效期**：`expires_at = ran_at + strategy_gate_valid_days`（默认 30 天，按自然日）. 影子 → 启用、standby 回退、resume 都要 **fresh gate**（最新 verdict=pass 的 gate 行未过期且 `spec_hash` 等于当前版本）；过期可按同版本重跑（`validated/replay_checked/standby` 可跑；`shadow/active` 不重跑，过期在激活/恢复时被拒）。
- **为什么门槛这么设**：回放不是收益承诺，而是「规则语义可运行 + 撮合/费用/约束下可成交 + 足够样本」的冒烟门槛；真正统计晋级仍看 635 试验预算评审（未来可把 `strategy_replay_gate` 与 `trial_budget` 评价打通）。
- **已知边界**：回放最多 90 自然日/20 交易日（636 限制）；`start_date/end_date` 需已回补日线/分钟/快照；数据不足会以 gaps 体现并由 `conclusion_allowed` 拒绝——文档写明「门槛失败先看 gaps，不是改门槛」。
- **门槛结果摘要落库字段**：`verdict`、`reasons jsonb`、`conclusion_allowed`、`closed_trades`、`rejections`、`gaps_count`、`trading_days`、`missing_data_ratio`、`total_return_pct`、`max_drawdown_pct`、`data_fingerprint`、`engine_version`、`request`（start/end/codes）、`expires_at`。详细回放结果不落大 JSON（由 `data_fingerprint` + 请求可重跑）；需要排查时重跑相同请求。

### 5.4 影子（shadow）

- **定义**：对 `shadow` 版本按 3s runner 真实行情评估入场/退出意图，但**绝不调用 `place_order`**；每条触发的入场/退出（含被冷却/限额/缺数据挡住）写 `strategy_signal(outcome='shadow')`，价格/数量用与实盘相同的 `rule_intents` 计算，`idempotency_key`/`order_id` 为空。
- **进度（`strategy_shadow_observation`，唯一 version_id）**：`started_at`、`last_tick_at`、`eval_count`（有新鲜行情覆盖的评估 tick 数）、`covered_seconds`（成功评估且行情新鲜的连续会话秒数累计，tick 间差值 ≤ 2×runner 间隔才累加）、`shadow_signals`、`invariant_errors`（同一 tick 内违反不变量次数，如 shadow 触发调用下单=0）、`qualified_at`、`qualified_reason`。**达标条件**：`covered_seconds ≥ strategy_shadow_min_seconds(1800)` 且 `eval_count ≥ strategy_shadow_min_evals(20)` 且 `invariant_errors=0` 且 runner 健康（`last_tick_at` 新鲜）。达标时写 `qualified_at`（版本 `shadow_qualified_at` 同步），仅一次。
- **影子不下单的含义**：没有模拟成交/持仓/资金变化——逐笔模拟成交属于 636 回放职责；影子给的是「真实当前行情下会出多少信号、什么价位量级、被什么规则挡住」。文档和 UI 都明确说明，不让用户误以为影子有盈亏。
- **影子目标代码覆盖**：shadow 版本的 `spec.codes` 必须被 ring 采集。`main.py` 注册 `strategy` scope loader（只读 `strategy_rule_version JOIN strategy_rule` 投影出 shadow/active/paused 版本的 codes，按规则版本上限截断），使 ring 目标集 = 持仓∪在途委托∪watch∪活跃池∪**策略规则代码**。超出 ring 总上限 `quote_stream_max_symbols` 的代码会被 631 已有机制 `target_dropped` gap 丢出——影子观察会 `covered` 不足、门槛无法达标，UI 明示「行情覆盖不足」原因并要求缩减代码数。**不**改 631 的硬顶（100/默认 50）。
- **影子退出**：`POST .../versions/{v}/retire`（非 current）或规则退役；影子期间不能改 spec；要改 → 新草稿版本，旧 shadow 退役。
- **影子转正式**：`activate` 见 §5.2；`shadow_version_id` 清空后 `current_version_id` 指向同一版本（状态 `shadow → active`）。影子进度保留在 observation 供展示（`shadow_qualified_at`）。

### 5.5 启用、热更与回退语义

- **首次启用**：`shadow → active`，`activated_at` 记录首启；`current_version_id=v`。
- **热更（换版本）**：对另一已合格版本 `activate`（通常 v2 已走完 shadow；也可对 `standby` 旧版本回滚）。同一事务：旧 current → `standby`；v → `active`；随后（同应用调用、非 DB 事务内）撤旧 active 版本的未成交入场买单（`cancel_open_entry_orders(account_id, old_version_id)`，仅 `origin="strategy"` 且 `side=buy` 且 `status='submitted'` 的委托；通过既有撤单用例，避免裸写 `oms_order`）。旧版本挂着的 OCO/保护子单、未成交卖单、已成交持仓：**保留**（止盈止损仍有效；旧策略的退出规则不再评估，必须由 OCO/已有条件保护承接——文档与激活确认框提示「切换后旧版本持仓仅由 OCO 保护，不再按旧规则退出，请提前确认 OCO 已挂」）。新版本不接管旧版本持仓（`strategy_position` 按版本隔离）。**取舍**：不迁移持仓，避免版本间成本/止损口径冲突；代价是切换要等旧持仓清完或依赖 OCO。
- **在途/竞态语义**：runner 每 tick 为各版本独立评估；切入瞬间可能有一笔旧 active 的已认领尝试尚未完成 `place_order`（最坏 1 个 tick ≤ 3s + 下单耗时）。该尝试是旧版本合法卖出/买入单，完成时按旧版本记录归属；若旧版本撤单发生在它入队之前，则订单照常存在（仍有效）。文档如实声明：**热更不是硬实时切换，生效点 = 下一 tick 起的评估；已认领尝试至多 1 笔可在切换后落地**。若要硬边界，先 `pause` 再 `activate`（pause 与 activate 都需等待一个 tick 静默，UI 提示）。
- **回退（standby 再启用）**：旧 active 被顶替时 → `standby`；`activate(standby_version)` 需 fresh gate（过期重跑）+ 预算有效 + flag/开关正常；语义同热更。`paused` 版本被顶替后也成 `standby`，回退时按 active 行为（不会恢复 paused）。
- **暂停/恢复**：`pause` 不清队列、不撤单；因 runner 冻结入场评估，已入队委托仍可成交（由 matcher 成交）→ 形成持仓，退出条件在 paused 下仍评估（drain-only）。`resume` 需 fresh gate 等条件（§5.2）。
- **交易时段发布边界**：
  - 状态类操作（pause/resume/retire/activate/版本退役/账户开关）**盘中也允许**（透明可审计），但生效点都是「下一 tick」；`activate` 在 14:54:30 后不推荐（窗口将过；服务端不阻止，但可校验：若 `entry.window` 已过 → 返回 warning，不阻塞）。
  - 校验/回放/影子可全天候（非交易时段 runner 不跑，影子进度按交易时段累计；非交易时段调用 shadow 直接进入 shadow 态等待开盘）。
  - **不**修改任何交易规则/配置项；策略规则只是既有下单能力的调用方。上线切片时 `strategy_rules_enabled` 默认 `False`；开启需部署配置变更（env），不在 API 里热改。

### 5.6 全局与账户级总闸

| 层 | 载体 | 谁能操作 | 语义 | runner 行为 |
|---|---|---|---|---|
| 部署开关 | `Settings.strategy_rules_enabled`（默认 `False`，env 只读） | 部署/运维 | 总功能开关；关闭时不注册 runner job（或 job no-op），生命周期非收敛操作 409 `strategy.feature_disabled`；读接口仍可看历史 | `disabled`：整 tick 跳过，state 写 `runner.status='disabled'` 健康可见 |
| 账户策略开关 | 新表 `strategy_account_switch`（`account_id` 唯一） | **owner（本人账户）+ admin**；agent 不可调用（403 `strategy.forbidden`） | 账户级策略停止：开启 → 该账户所有规则（active/paused）不入场也不退出（只停策略执行；既有 OCO/在途委托/人工交易不受影响）；未开启 = 默认放行 | 预检 `skip.account_switch`（写 active 跳过行？**不写信号行**，仅统计 `skip.account_switch`；原因在 UI 横幅与规则健康值可见）；activa/resume 409 |
| 全局 kill_switch | 既有 `trading/application/kill_switch.py`（`config.risk.kill_switch`） | admin（`risk:killswitch:write`） | 既有语义：拒一切新委托（含策略单；保护子单也拒）；撤单照常；已有挂单仍可成交 | 预检 `skip.kill_switch`（计数+状态原因；不写信号行避免噪声；`strategy_rule_event` 不新增）；runner 继续 tick 以便恢复后自动继续（kill_switch 是平台级暂停，不是规则故障） |
| 试验预算 | 635 `trial_budget` 状态 | 规则创建者/owner/admin（既有接口） | 预算是硬上限：非 active 时 runner 对 `active` 版本预检即停；下单时再由 635 guard 二道校验 | 预检发现 budget 非 active/不匹配 → 自动停用 `trial_budget_inactive` / `trial_budget_mismatch` 并写事件/审计 |
| 自动执行总开关 | 既有 `agent.autoexec_enabled`（`ensure_autoexec_allowed`） | owner/admin（既有接口） | 平台触发 `held` 下单且 agent 关 autoexec → 拒 `risk.autoexec_disabled`。策略单是平台规则触发的被动下单（owner 已授权预算），应受该开关约束 | 预检若 `actor`/账户归属 agent `autoexec_enabled=false` → **自动停用 `autoexec_disabled`**（避免每次 3s 被拒）；恢复需 owner 打开 autoexec 后 `resume` |

**为什么不把账户开关塞进 `kill_switch`**：kill_switch 是平台事故级、全局、撤单也受影响面不同的紧急开关，账户级开关是产品内用户/管理员对「策略自动化」的细粒度收敛；混用会让平台事件语义和审计混乱，且把账户开关放在 `trading` 会倒灌策略域知识。故 `strategy_account_switch` 在 `strategy` 域自持，被 runner 与生命周期读取；既有 kill_switch 原样生效。

### 5.7 自动停用（`auto_stopped`）原因表

| 触发 | `auto_stop_reason`（枚举） | 发生点 | 条件 | 备注 |
|---|---|---|---|---|
| 拒单/调用异常达日限额 | `rejects_limit` | 结果回写（下单被拒/调用异常计数后） | `rejects_today + 1 ≥ limits.max_rejects_per_day` | 计入拒单的原因含 `risk.*`/`strategy.trial_budget.*`/`order.*`/`strategy.*`；`skip.*` 不计 |
| 订单调用异常 | `order_call_error` | 认领后调用 place_order 抛未预期异常 | 记拒单 + 计数，达 `max_rejects_per_day` 停止（或连续 3 次单独触发 `order_call_error_streak`？**推荐统一计 reject，不另设 streak，简化且可解释**） | 崩溃/超时由恢复逻辑处理并计 rejected |
| 预算非 active/不匹配/绑定失效 | `trial_budget_inactive` / `trial_budget_mismatch` | 每 tick 预检（active 版本） | 读取 635 预算状态 ≠ active 或归属/打法不匹配 | 不写信号行（避免每 tick 刷行），写事件 + audit + 计数 `auto_stop_precheck` |
| 预算 guard 拒单 `strategy.trial_budget.*` | `trial_budget_rejected:<reason_code>`（可截断存 code 于 `last_error_code`；reason 枚举为 `trial_budget_rejected`，具体码另存） | 下单返回拒单 | 风险：预检与下单间预算变化 | 写 signal 行（`rejected`） |
| 子账号/角色被禁交易 | `role_trading_disabled` | 预检（若可查角色 `trading_enabled=false`）或拒单码 `risk.role_disabled`? | 复用 `role.trading_disabled` 拒单码或预检 | 预检能查到账户 owner agent 的角色禁用 → 自动停用，避免刷拒单 |
| 自动执行关闭 | `autoexec_disabled` | 预检 / 拒单 `risk.autoexec_disabled` | 见 §5.6 | 恢复需先开 autoexec |
| 账户归档/失效 | `account_archived` | 预检 | `capital_account.archived_at` 非空或不存在 | |
| 规则状态冲突 | `concurrent_state_change`? 不 | 条件更新 `WHERE status='active'` 失败 → 不自动停用，忽略 | | |
| **不触发自动停用** | `kill_switch`、`account_switch`、`breaker`（日亏/异常）、`stale/no_data`、`missing_limit`、`session_closed`? | | kill_switch/账户开关/无数据是外部暂停/环境；熔断拒单计入 rejects 达额停用（不单独立即停） | 见 §6.5 场景表 |

**自动停用写入**：条件更新版本（`WHERE id=? AND status='active'`）成功才写；同时更新 `strategy_rule.status`；写 `strategy_rule_event(type='auto_stopped', reason_code, reason_text)`；审计；结构化日志 warning；`strategy_eval_stat` 计数 `auto_stopped=1`。**不**撤在途买单（如需清理由 owner 用暂停/退役或人工撤单；自动停用已经阻止新开仓；在途买单若成交仍有 OCO/退出不再评估——注意：auto_stopped 下不入场也不退出，持仓只由 OCO 保护；文档与 UI 明示）。**取舍**：自动停用若撤在途，会与 635 预算停用撤单类似但增加并发复杂度；MVP 选择不撤、把清理权交人工，风险是残留买单可能成交（但买单已过全部闸门且受预算约束）。

## 6. 执行机制

### 6.1 与 3 秒 runner / 事件循环 / 调度 / 队列的关系

- **新增 1 个 interval job**：`strategy-rule-runner`，间隔 `strategy_rule_runner_interval_seconds=3.0`，通过既有 `DataScheduler.add_interval_job`（单飞、防重入、`task_run` 留痕、异常兜底）在 `main.py` 装配；`task_switch` 名 `strategy-rule-runner`（定时任务管理页可见可关）。**不新增无界轮询/额外线程/Redis 队列**（Redis/arq 目标态未接）。
- **读行情流不阻塞**：ring 是进程内数据结构，`series(code, limit=…)` 是内存切片；无 IO。每 tick 只做一次小集合 DB 读（活跃/暂停/影子版本 + 账户/预算/开关状态摘要）与有限次短事务写。
- **不每 tick 调模型、不建事件、不唤醒**：runner 是纯服务端确定性评估；不写 `events`、不建 `human.*`/`agent.*` 通知、不触碰 `agent` 唤醒队列；不消耗 listener 配额/订阅租约。模型只在规则编写/校验/启用决策/复盘时介入（经 REST/MCP 工具）。
- **多实例单飞**：job 入口尝试 `pg_try_advisory_lock(hashtext('strategy-rule-runner'))`（事务级连接锁）；拿不到锁的实例整 tick 跳过并记 `leader=false`（健康页可见）；拿到锁的实例执行。单实例部署即自然成为 leader。锁不跨 tick 长持。
- **每 tick 时间预算**：`strategy_rule_eval_budget_seconds=1.0`；评估循环累计耗时超预算即停止处理剩余规则，`deferred` 计数 + 健康页标黄；下 tick 优先从上次未处理处继续（按 `rule_id` 排序轮转游标，内存态即可，重启归零）。绝不阻塞到影响 matcher/SSE。
- **与 matcher 的关系**：matcher 每 3s 扫队列独立运行；策略 runner 只负责「产生新委托」，成交/账务全部由既有 matcher + 635 hook 完成；两者无共享事务锁（都先锁账户行或各自条件更新）。策略 runner 只按 `trading/application/orders.py:place_order` 的锁序（账户行）下单，避免与 matcher 死锁；若 runner 的 `place_order` 拿不到账户锁超时，按「拒单/延迟」计（§6.4）。

### 6.2 每 tick 流程（伪步骤）

1. 检查：`settings.strategy_rules_enabled`；`now` 为北京时间；若不在连续竞价窗口 `[09:30:00, 14:55:00)`（交易日由交易日历/日历工具判定，先例 631 采集只在 09:30–11:30 / 13:00–14:57）→ 记 `session_closed` 状态，跳过。非交易日同理。
2. 读 ring 元信息：`last_frame()` 是否新鲜（`now − frame.ts ≤ strategy_rule_quote_max_age_seconds=15s`）且 `frame.trade_date == 今日交易日`；不新鲜 → 记 `runner.status='no_data'`，活跃版本 `covered` 不增加、不评估动作（不写每 tick skip 行；状态原因可见）。
3. 读 DB（一次短查询或缓存 1–3s 可接受？**直接每次读 DB 短查询**，规则量小；表索引走 `status IN (...)`）：所有 `shadow` + `active` + `paused` 版本（含规则归属、spec、budget_id、account 状态、account switch、budget 状态摘要）。
4. 初始化 tick 汇总：`tick_started_at`、每版本处理耗时；创建 `trace_id`（`TraceContext`）用于本 tick 结构化日志/审计。
5. 按 `(rule_id, version_no)` 排序遍历可评估版本（含游标/预算控制）：
   - **全局预检**：kill_switch 生效 → 记 `skip.kill_switch` 统计，跳过全部动作（但仍可做只读计数？跳过）；`account_switch` 开启 → `skip.account_switch` 统计跳过该账户版本；版本为 `paused` → 仅退出路径；为 `active` → 入场+退出；为 `shadow` → 影子路径。
   - **按代码评估**（`spec.codes`）：读 ring `series(code, limit=…)` 得到最近 ≤300s 的 `RingEntry`；无条目/最新 `ts` 过旧（>15s）/`trade_date` 不符 → `skip.no_data`（节流记录）并继续。取该代码策略状态 `strategy_code_state`（每版本×代码一行：冷却、当日计数、最近触发、最近失败）。构造 `EvalInput{spec, now, trade_date, frames(有界序列), account_snapshot(equity/cash 只读摘要), strategy_position(该版本该代码持仓), code_state, rule_counters, shadow?}`。
   - **纯评估** `strategy.domain.rule_eval.evaluate_rule(input)` → `RuleDecision`（含：entry 条件三值结果/缺失项、exit 判定、要不要发射哪些意图、被哪道规则闸拦住、冷却/限额状态）。
   - **入口发射**（act/signal）：
     - `shadow`：直接写 `strategy_signal(outcome='shadow')`（含意图摘要、快照），更新 shadow observation（`shadow_signals += 1`），不占 order 计数；不调用下单。
     - `active` + 有买入意图 + 全部规则闸通过：走 §6.3 认领与下单流程。
     - `active` + 被规则闸拦（冷却/限额/`max_position_pct`/`no_data`/`missing_limit`/`qty_too_small`/预算预检失败）：按 §7.3 写节流 skip 行或事件；预算预检失败则自动停用。
   - **退出发射**（active 或 paused，仅当该版本该代码有可卖持仓）：`exit.when` 三值 TRUE 或 `exit.time` 到点（且当日未尝试过该代码时间退出）→ 构造卖出意图（§4.5），走同一认领/下单流程；`paused` 仅此路径。冷却/限额同样适用（`max_orders_per_day` 对退出也计数）；退出发射不受 `max_entries_per_day` 限制（有 `exit` 时须能止损离场：**退出不受 `max_entries_per_day`/`max_entries_per_code` 限制，但受 `max_orders_per_day` 与冷却**；若 `max_orders_per_day` 耗尽导致无法退出 → 这是配置风险，validate 必检查 `max_orders_per_day ≥ max_entries_per_day + 1` 当存在 exit/protect？`protect` 走 OCO 不占规则下单额度；`exit` 存在时校验 `max_orders_per_day ≥ max_entries_per_day × 2`? 复杂化：改为 `max_orders_per_day` 只计**买入**下单，退出下单不受此上限（退出必须永远允许）——采纳，文档写明 `max_orders_per_day` 语义为「每日入场上限（下单口径，含被拒买入）」）。**修正**：`max_orders_per_day` = 规则每日**新开仓下单尝试**上限（placed+rejected 的买入）；`entry.max_entries_per_day` = 每日买入 placed 上限。`max_rejects_per_day` 计所有拒单（买卖）。
   - 更新 `strategy_code_state`（cooldown `last_fire_at`、counters、last_signal_at、last_skip_code、last_error）；原子 `UPDATE` 或与认领同事务。
6. 写 `strategy_eval_stat`（按版本×交易日累计）：`ticks`、`eval_ok`、`signals_entry`、`placed_entry`、`rejected_entry`、`signals_exit`、`placed_exit`、`rejected_exit`、`shadow_signals`、`skips`（按 code 的 TopN？字段固定几个常用：`skip_no_data`、`skip_cooldown`、`skip_limit`（max_position/entries/orders）、`skip_missing_limit`、`skip_qty_too_small`、`skip_account_switch`、`skip_kill_switch`、`skip_other`）、`signals_dropped`（节流/封顶丢弃）、`auto_stopped`、`deferred`、`duration_ms`。
7. 更新 `app.state.strategy_runner_stats`（内存指标：last_tick_at、duration_ms、leader、deferred、versions_evaluated）；结构化日志 info 每 tick（debug 级细节，tick 汇总 info 可由 `strategy_runner_log_info_interval_seconds=60` 节流）。

### 6.3 幂等键、唯一约束与崩溃恢复

- **认领事务（短）**：`SELECT … FROM strategy_rule_version WHERE id=:vid FOR UPDATE`（或 `strategy_code_state` 行 `FOR UPDATE` 串行同版本×代码），校验版本仍 `active` 且非暂停；`strategy_signal` 插入认领行：
  - `attempt_seq = nextval`？用 `strategy_code_state.last_attempt_seq += 1`（每版本×代码单调；或规则×交易日×代码）——推荐 `strategy_code_state.fire_seq += 1`；`idempotency_key = "strategy:{rule_id}:{version_no}:{code}:{side}:{trade_date}:{seq}"`（≤64 字符？rule_id UUID 太长 → 用 `rule_id` 短？幂等键上限要查 `oms_order.idempotency_key` 长度；建议用 `strategy:{rule_id_hex12}:{version_no}:{code}:{side}:{trade_date}:{seq}` 或直接在 signal 行存 `attempt_key` 并 `idempotency_key` 用完整唯一串；实现时对齐列长，设计不硬编码）。唯一约束：`uq_strategy_signal_attempt (version_id, trade_date, code, side, fire_seq)` + `oms_order.idempotency_key` 全局唯一双保险。
  - 认领行 `status='claimed'`（`outcome NULL`）、`snapshot_json`、`evaluated_at`、冷却更新不在此事务（成功/被拒后再更新冷却；认领失败不动）。提交。
- **执行**：调用 `RuleOrderPort.place_order(account_id, agent_id, side, price, qty, idempotency_key, reason, trial_budget_id, playbook_key, playbook_version, protect?, strategy_rule_id, strategy_version_id, strategy_signal_id, trace_id, now)` → `PlaceOrderCommand(origin="strategy", priority=STRATEGY_ORDER_PRIORITY=50, session_access=HELD? )`。**`session_access` 传什么**：策略单是平台替 agent 下单，与既有 agent 下单同口径 `FULL_ACCESS`？查 `orders.place_order`：`ensure_autoexec_allowed(session_access=...)` 对 `held` 才会拦 autoexec；策略 runner 是服务端触发不来自 listener 会话，应显式 `session_access=HELD`（平台触发语义，受 autoexec 开关约束）；文档在此写明为 `HELD`，实现时按 `ensure_autoexec_allowed` 语义验证并测试。
- **结果回写事务（短）**：条件更新 signal `claimed → placed`（填 `order_id`、`oms_order` 状态快照）、或 `claimed → rejected`（填 `reject_code`、`message`）；更新 `strategy_code_state`（cooldown 起点：发射即设，无论 placed/rejected；`fire_seq` 已在认领递增）、当日计数（placed 成功才计入 entries；rejected 计入 rejects）；`strategy_position` 只在成交流水处更新（不是下单处，§6.6）。
- **崩溃恢复**：runner 启动/每 tick 开头扫描 `strategy_signal` 中 `status='claimed'` 且 `claimed_at < now − strategy_rule_claim_timeout_seconds=15s` 的行：用 `repo.find_order_by_idempotency(idempotency_key)` 查 → 找到则回写 `placed + order_id`；找不到则标 `rejected`（`reject_code='strategy.claim_timeout'`，计入 rejects，达上限自动停用）。同 796 触发引擎 `FIRE_CLAIM_TIMEOUT_SECONDS` 先例。**绝不**在恢复时重新下单（找不到就按失败，避免重复）。
- **重启/重放/多实例不重复下单**：`(version, trade_date, code, side, fire_seq)` 唯一 + 认领行存在则跳过；`oms_order.idempotency_key` 唯一兜底（即使 runner 因 bug 重复调用 `place_order`，同幂等键返回原单/409 冲突不新建）；多实例由 advisory lock 单飞，即使锁失效，唯一约束仍保证不重复下单（至多重复评估 → 认领冲突被唯一约束挡下）。
- **冷却与闸门持久化**：`strategy_code_state` 存 `last_entry_fire_at`、`last_exit_fire_at`、`entries_trade_date`、`entry_1`/`entry_2`？不需要数组：存 `entries_today`、`entry_code_today`、`orders_today`（买入尝试）、`rejects_today`、`exit_time_fired_today`（bool）、`last_entry_at`、`last_exit_at`、`last_signal_at`、`last_skip_code`、`last_skip_at`、`last_error_code`、`last_eval_at`；跨日按 `state_trade_date ≠ trade_date` 惰性重置（同事务写新日期并清零计数）。`strategy_rule_daily` 不需要独立表：规则级计数（`entries_today`、`orders_today`、`rejects_today`）放 `strategy_code_state` 的规则级行？更清晰：**两张计数表**（或 `strategy_code_state` 用 `code=''` 特殊行？丑）。选择：`strategy_eval_stat` 兼每日规则级计数？并发更新单行会有竞争。推荐 `strategy_daily_state(rule_id, version_id, trade_date)` 唯一行存规则级计数（entries/orders/rejects + lock 版本行同事务），`strategy_code_state(version_id, code)` 存代码级（cooldown、entry_code_today、exit_time_fired、last_*）。两表都持久化，重启不丢冷却/计数。

### 6.4 冷却与闸门语义

- **冷却**：按规则×代码×方向分别计（`last_entry_fire_at`/`last_exit_fire_at`）；**发射尝试**即置冷却（placed 与 rejected 都置），skip 不置；冷却判定 `now − last_entry_fire_at < cooldown_seconds` → `skip.cooldown`。跨日不重置冷却（连续竞价隔夜时间 >> 最大冷却 3600s，自然过期）。
- **每日计数**（`strategy_daily_state`，trade_date=今日）：`entries_placed`（买入成单请求成功入队计数，包括随后被拒？placed=已入队/委托被接受）/`orders_attempted`（买入发射尝试含拒）/`rejects`（买卖拒单+异常，达 `max_rejects_per_day` → 自动停用）。**口径明示**：`max_entries_per_day` 与 `max_entries_per_code_per_day` 计**发射并被 OMS 接受的买入**（placed），`max_orders_per_day` 计**买入发射尝试**（placed+rejected），`max_rejects_per_day` 计**所有拒单**（买卖）。`exit` 的卖出不占入场额度，仅受退出冷却与 `max_rejects`（退出发射失败也算拒单）。
- **规则闸门顺序**（纯评估内，便宜且无副作用）：session/no_data → account_switch/kill_switch（runner 预检） → 入场窗口（entry.window）/退出条件 → 条件三值 → `max_position_pct` 检查（规则持仓市值 + 拟买金额 ≤ equity×pct）→ 冷却 → `max_entries_*`/`max_orders_per_day`（买入）→ 可卖数量（退出）→ 价格/整手/`missing_limit` → 构造意图。**不在此判断资金充足/佣金/涨跌停/mandate**——全部交 `place_order` 既有闸门与 635 guard；规则只做「额外的策略层限额与防抖」。
- **`max_position_pct` 计算**：`rule_holding_value = strategy_position.qty_total × latest_price`（缺失价则跳过）；`projected = rule_holding_value + qty × price`；`projected > equity × max_position_pct/100 + 1 分` → `skip.max_position_pct`（节流记录）。若 equity 不可得（资金快照失败）→ `skip.no_equity`（fail-closed）。`equity` 口径：`cash + frozen_cash + 持仓市值`（按既有账户净值口径只读 `capital_account`+`oms_position`，与 635 的 `equity_snapshot` 同口径；文档写清取数函数来源）。
- **skip 记录节流**：同一 `(version, code, skip_code)` 在 `strategy_rule_skip_log_interval_seconds=300` 内只写一行 `strategy_signal`（`outcome='skipped'`），其余只增 `strategy_eval_stat.skips` 与 `signals_dropped` 计数；这样「每次未触发可查原因」由「节流行 + 统计计数」共同保证，同时避免 3s × 20 代码 × 5h 的行爆炸。**语义声明**：`skipped` 行不是每次评估的完整流水（完整每 tick 流水不做持久化，由统计计数 + 采样行 + 规则当前状态覆盖）；触发/拒单/影子信号/自动停用/状态变更全部不抽样。

### 6.5 时间/场景矩阵

| 场景 | 行为 | 记录 |
|---|---|---|
| 非交易日 / 非连续竞价（含午休、09:25–09:30 竞价、14:55 后、14:57 后） | runner 不评估 | `runner.status='session_closed'`；统计不增；不写 skip 行 |
| 开盘后 ring 尚无数据 / 服务刚重启 ring 为空 | 无动作 | `skip.no_data` 节流 + 状态；影子 `covered` 不增 |
| 某代码停牌/无行情 | 无帧/过期 → `skip.no_data` | 节流行；`strategy_code_state.last_skip_code='skip.no_data'` |
| 帧 `ts` 过旧（>15s） | `skip.no_data`（`reason=stale`） | 同上；不拿旧价下单 |
| tick 有价、五档缺（book None） | 非盘口条件可评估/可下单；依赖 `book_imbalance/spread_bps/bid1/ask1` 的叶子 `unknown` | 快照 `missing` 列出；不补 0 |
| 涨跌停 | 买/卖限价 clamp 到 `limit_up/limit_down`；`at_limit_up/down` 可作为条件；不特殊拦单（交给既有风控/撮合） | 快照含 `limit_up/down`、`at_limit_*` |
| `limit_up/limit_down` 缺 | `skip.missing_limit`（不猜测） | 节流行（`reject` 级别原因） |
| T+1：当日买入的规则持仓不可卖 | `exit` 只卖 `rule_sellable_qty`（`strategy_position.qty_total − qty_bought_today` 且扣在途卖单冻结）；为 0 → 不发射（不记 skip 行，状态里 `last_skip_code='skip.t1_unsellable'` 可选统计） | `strategy_position` 记录（按 fill 归属） |
| 账户其他来源卖出/人工交易导致账户持仓减少 | 规则可卖量取 `min(rule_sellable, account_position.sellable_qty)`；更低时以账户为准；若为 0 → 不下卖单 | `skip.qty_too_small` 或 `skip.no_position` |
| 可卖零股（<100） | 若等于该代码全部可卖余股 → 整笔卖出；否则 `skip.qty_too_small` | 节流行 |
| 停牌复牌/缺口（ring `StreamGap` / 数据断档） | 特征按可见帧算；窗口不足 → 对应特征 `unknown`；`snapshot` 记录 `frames_seen` 与 `series_from_ts` | 快照 |
| 盘口年龄 >10s（撮合层） | 策略照常发射；撮合按既有「>10s 不撮」挂起 | matcher 行为不变 |
| 账户被归档/删除 | 预检 → 自动停用 `account_archived` | 事件 + audit |
| kill_switch 开启 | 跳过动作、不自动停用；撤单路径不受影响 | 统计 `skip.kill_switch`；健康页显示 |
| 账户策略开关开启 | 跳过动作、不自动停用 | 统计 `skip.account_switch`；规则详情/列表显示「账户已停止策略执行」 |
| 14:55–15:00 收尾 | runner 不再评估（窗口硬顶 14:55）；未成交挂单仍由 matcher 处理 | 收盘后 `strategy_position` 由成交归属维护 |
| 交易时段配置/参数热更 | 仅通过新版本 + activate；无运行时改 spec | 版本事件/审计 |

### 6.6 成交归属与规则持仓（S3）

- **`strategy_fill`**：每条与策略归属订单相关的成交一条（`unique(trade_id)`），字段：`id`、`version_id`、`rule_id`、`account_id`、`code`、`side`、`qty`、`price`、`amount`、`trade_id`、`order_id`、`signal_id?`、`trade_date`、`created_at`。由 `settle_fills` 注入的 `strategy_fill_hook(trades, orders_by_id, now)` 在**既有成交结算事务内**（或同事务同连接）写入，保证成交与归属同成同败（参考 635 `attribute_trial_trade`）。归属判定：`oms_order.strategy_version_id IS NOT NULL`（含 OCO 子单，由触发引擎创建子单时从父单继承；卖出保护子单的成交归属到同一 version，`side='sell'`）。
- **`strategy_position`**（`unique(version_id, code)`）：`qty_total`、`qty_bought_today`、`trade_date`、`avg_cost_price`（含费摊薄，用于展示与对拍；OCO 真止损价由 `trading` 按账户 `position.cost_price` 计算，可能有跨来源摊薄差异，见风险）、`realized_pnl_cents`、`updated_at`。维护：买入 fill → `qty_total += qty`、`qty_bought_today += qty`（跨日惰性清零 `trade_date`）；卖出 fill → `qty_total -= qty`、`realized_pnl += …`、`qty_bought_today` 不减（当日卖出优先减昨仓）；`qty_total < 0` 属不变量违例 → 记 `invariant_error` 并钳 0。规则可卖量 `rule_sellable = max(0, qty_total − qty_bought_today − frozen_by_rule_sell_orders)`（在途卖单数量按 `oms_order` 查或维护 `frozen_qty`；**推荐维护 `strategy_position.frozen_qty`**，下单卖出发射时冻结、拒单/撤单/成交释放）。**并发安全**：hook 与 runner 认领都以锁账户行/版本行序更新；简单实现：买单成功后在结果回写事务 `qty_bought_today` 不增（成交才增，由 hook 在 matcher 事务写）。runner 读持仓与冻结量只做预检估算，不追求强一致（下单闸门会二次校验）。
- **OCO 与规则退出并存风险**：规则买入带 `protect` 后，OCO 的止损/止盈子单由 `trading` 触发引擎管理；规则 `exit` 卖单与 OCO 都卖同一持仓，可能同时挂卖导致超卖？`validate_sell_qty`/既有 `frozen_qty`/保护预留 `reserved_qty` 会拦住第二笔超过可卖量的卖单 → 被拒并计入 `rejects`。**文档与校验提示**：同时配置 `protect` 与 `exit.when/time` 会增加互相拒单概率；推荐「要么 OCO 保护 + 规则时间退出不设，要么规则条件退出 + 不设 protect 或仅 stop_loss」。**不做**规则层自动协调 OCO 与 exit（MVP 不引入跨系统锁）；在 `strategy_signal` 的拒单原因里能直接看到 `risk.insufficient_position`/`validate_sell` 拒因，可排查。

### 6.7 性能、数据量与边界

- **每 tick 成本**：N 个启用/影子版本 × M 代码（≤20）内存评估；每版本每代码 O(可见帧≤100)（`series(code, limit=…)` 限制在需要的最长窗口 300s = 100 帧）；单次评估目标 <1ms；200 版本 × 5 代码典型 <1s 预算内。
- **DB 写**：活跃发射才写（受限额/冷却约束）；skip 节流最多 每 300s×代码×原因 一行；评估统计一次 tick 批量 upsert（按版本聚合，最多 N 行/tick？改为**仅当有变化或有发射时才 upsert 统计**：每 tick 合并内存累计，每 `strategy_stats_flush_interval_seconds=10` 或结束时写一次，降低写放大）。
- **容量上限**：`strategy_rules_max_active_versions=200`（超出 activate 409 `strategy.capacity_exceeded`）；单规则非退役版本 ≤20（`strategy_rule_max_versions`）；`codes ≤20`；ring 总代码上限既有 `quote_stream_max_symbols`（默认 50/硬顶 100）需容纳规则代码（超出被 631 `target_dropped` 丢弃，健康页提示减代码或提配置）。
- **数据量**：单规则日最坏：入场 placed ≤20 × 影子无需；退出不封顶但受冷却 ≥30s 与持仓约束；拒单 ≤10（自动停用）；skip 节流 ≤ 20 代码 × 8 原因 × 120 次(5h/300s) ≈ 19k 行/日/规则最坏（实际远低，因为原因不会全并发）；影子信号受 `cooldown_seconds ≥30` → 20 代码 × 600 次/日 = 12k 最坏；加影子封顶 `strategy_shadow_max_signals_per_day=2000`（超出仅计数 `signals_dropped` 不再写 signal 行，observation 标志 `signal_cap_reached`，**不影响影子达标**，但 UI 提示观察信号被截断）。保留：不自动清理（与其它运行表一致）；后续可加归档/分区（§13）。
- **失败模式**：评估抛异常（不应发生，纯函数）→ 捕获记 `strategy_eval_stat.eval_errors += 1`、该版本该代码 `last_error_code='strategy.eval_error'`、跳过；连续 3 个 tick 同版本抛异常 → `auto_stop` reason `eval_error`。

## 7. 可观测与审计

### 7.1 记录分层与取舍

| 层 | 载体 | 记录什么 | 粒度 |
|---|---|---|---|
| 触发/拒单/影子 | `strategy_signal` | 每次实际发射尝试（placed/rejected/shadow）与节流后的 skip 样本 | 行 = 一次发射尝试或一次（节流窗口内首个）skip |
| 规则当前状态 | `strategy_code_state` + `strategy_daily_state` | 冷却、当日计数、最近跳过/错误原因、时间戳 | 每版本×代码一行 + 每版本×日一行 |
| 聚合统计 | `strategy_eval_stat` | 每版本×交易日累计计数与耗时 | 每版本×日一行 |
| 影子进度 | `strategy_shadow_observation` | covered_seconds、eval_count、qualified | 每版本一行 |
| 门槛证据 | `strategy_replay_gate` | 回放请求/摘要/指纹/有效期 | 每次 run 一行 append-only |
| 生命周期事件 | `strategy_rule_event` | 状态迁移、自动停用、撤单失败 gap、创建/修改摘要 | append-only，每变更一行 |
| 审计 | `audit_log`（`shared/audit.record`） | 所有写操作（创建/修改/校验/门槛/影子/启停/恢复/退役/账户开关） | append-only |
| 结构化日志/指标 | structlog + prometheus-client | tick 汇总、恢复、异常、自动停用、指标计数 | 运行态 |

**为什么不做「每 tick 每条件全量流水」**：3s×20 代码×5h = 12,000 行/规则/日，95% 是「条件不满足」的重复事实；用「冷却/限额/拒单/影子/触发全量 + skip 节流样本 + 状态与聚合计数」可回答实际审计问题（有没有触发、为什么没触发、最近状态），同时把写放大压两个数量级。文档如实声明这一边界，不把采样说成全量。

### 7.2 表字段（草案，详见 §8）

- `strategy_signal`：`id bigserial`、`rule_id`、`version_id`、`account_id`、`agent_id`、`trade_date date`、`code char(6)`、`side text`（buy/sell）、`kind text`（entry/exit/time_exit/shadow_entry/shadow_exit）、`outcome text`（claimed/placed/rejected/skipped/shadow）、`status_seq`（=fire_seq int）、`idempotency_key text`、`order_id bigint NULL`、`order_status text NULL`、`price numeric(12,2) NULL`、`qty int NULL`、`sizing_pct numeric(5,2) NULL`、`offset_bps int NULL`、`protect jsonb NULL`、`reject_code text NULL`、`reject_message text NULL`、`skip_code text NULL`（outcome=skipped 时）、`snapshot jsonb`、`evaluated_at timestamptz`、`as_of timestamptz`（行情帧时间）、`claimed_at timestamptz NULL`、`resolved_at timestamptz NULL`、`trace_id text NULL`、`created_at timestamptz`；唯一约束：`uq_strategy_signal_claim (version_id, trade_date, code, side, kind, fire_seq)`（fire_seq 只在发射时分配；skip/shadow 行 fire_seq 由 `skip_seq`？skip 不需要唯一——改为 **唯一索引部分**：`UNIQUE (idempotency_key) WHERE idempotency_key IS NOT NULL`；skip 行 `idempotency_key NULL`、`fire_seq NULL`；另加 `(version_id, trade_date, code, skip_code)` 用于节流查询索引）。索引：`(rule_id, trade_date, evaluated_at DESC)`、`(version_id, trade_date)`、`(code, trade_date)`、`(outcome)`。**`snapshot` ≤4KB**（见 §7.3），超出截断并置 `snapshot_truncated=true`。
- `strategy_code_state`：`version_id`、`code`、`trade_date`（最近评估日）、`last_entry_fire_at`、`last_exit_fire_at`、`last_eval_at`、`last_signal_at`、`last_skip_code`、`last_skip_at`、`last_error_code`、`last_error_at`、`entry_code_today int`、`exit_time_fired_today bool`、`frozen_qty int`、`updated_at`；PK `(version_id, code)`。
- `strategy_daily_state`：`version_id`、`trade_date`、`rule_id`、`entry_placed int`、`entry_attempts int`、`rejects int`、`last_reset_at`、`updated_at`；PK `(version_id, trade_date)`。
- `strategy_eval_stat`：`version_id`、`trade_date`、`rule_id`、`ticks`、`eval_ok`、`signals_entry`、`placed_entry`、`rejected_entry`、`signals_exit`、`placed_exit`、`rejected_exit`、`shadow_signals`、`signals_dropped`、`skip_no_data`、`skip_cooldown`、`skip_limit`、`skip_missing_limit`、`skip_qty_too_small`、`skip_account_switch`、`skip_kill_switch`、`skip_other`、`eval_errors`、`auto_stopped bool`、`deferred int`、`duration_ms int`、`updated_at`；PK `(version_id, trade_date)`。
- `strategy_shadow_observation`：`version_id PK`、`started_at`、`last_tick_at`、`eval_count`、`covered_seconds`、`shadow_signals`、`invariant_errors`、`signal_cap_reached bool`、`qualified_at NULL`、`qualified_reason NULL`、`updated_at`。

### 7.3 快照与原因码

- **`snapshot` 内容**：`{"condition_version":"rule_cond.v1","features":{...实际求值的叶子特征值，含 null 表示 unknown...},"inputs":{"price":..,"prev_close":..,"limit_up":..,"limit_down":..,"frame_seq":..,"frame_ts":..,"frames_seen":n,"series_from_ts":..,"trade_date":".."},"evaluation":{"entry":{"state":"true|false|unknown","missing":[".."],"tree_eval":"<可选摘要>"},"exit":{...}},"intent":{...},"gates":{"cooldown_remaining_s":..,"entries_today":..,"rejects_today":..,"equity":..,"rule_position_qty":..},"shadow":true?}`；用于复盘「当时看到了什么」；`as_of` 独立列 = 帧 `ts`（时刻口径），`evaluated_at` = 服务端评估时间；`ingested_at` 隐含于帧来源不在快照重复。
- **`strategy_signal` 结果码**：
  - `outcome`：`claimed`（在飞，最终必有 resolved/超时）→ `placed` | `rejected`；`skipped`（节流样本）；`shadow`（影子，不再转）。
  - `skip_code`：`skip.no_data`（含 stale）、`skip.cooldown`、`skip.entry_window`、`skip.max_position_pct`、`skip.max_entries`、`skip.max_entries_code`、`skip.max_orders`、`skip.missing_limit`、`skip.qty_too_small`、`skip.no_equity`、`skip.no_position`、`skip.t1_unsellable`、`skip.not_ready`、`skip.other`。
  - `reject_code`：原样保留 `place_order` / 635 拒因（如 `risk.insufficient_cash`、`risk.insufficient_position`、`risk.bad_price`、`risk.price_band`、`risk.mandate_violation`、`risk.account_rule`、`risk.autoexec_disabled`、`risk.daily_loss_limit`、`risk.anomaly_pause`、`risk.breaker.kill_switch`、`order.idempotency_conflict`、`order.session_closed`、`role.trading_disabled`、`strategy.trial_budget.*`、`quote.missing`、`stock.not_found`、`strategy.invalid_argument`、`strategy.claim_timeout`、`strategy.order_error`）；示例以既有 `orders.py`/`trial_budget_guard.py` 实际码为准（实现时列全集并由测试覆盖）。
  - 健康状态码（不进 signal）：`runner.status ∈ {disabled, session_closed, no_data, ok, degraded}`。
- **事件/审计**：生命周期 `strategy_rule_event`（`rule_id, version_id?, event_type, from_status, to_status, reason_code, reason_text, actor_type, actor_id, detail jsonb, created_at`）；`event_type ∈ {rule_created, version_draft_saved, version_validated, replay_gate, shadow_started, shadow_qualified, activated, swapped, paused, resumed, auto_stopped, retired, version_retired, budget_updated, account_switch_changed, cancel_failed_gap}`。`shared/audit.record` 对所有写操作（action `strategy.rule.*` / `strategy.version.*` / `strategy.account_switch.*`）带 `trace_id`。
- **结构化日志**：tick 汇总（interval 60s 一条 info：versions、eval_ok、signals、deferred、duration_ms）；warning：auto_stop、recover claimed 超时、cancel failure、invariant_error、shadow cap reached、target_dropped(631 现有)；error：runner 连续异常、DB 写失败。
- **指标（prometheus，沿用既有命名风格）**：`strategy_rule_eval_total{outcome}`、`strategy_rule_signal_total{kind,outcome}`、`strategy_rule_orders_total{result}`、`strategy_rule_skip_total{code_bucket}`（低基数桶：no_data/cooldown/limit/other，避免 code 标签高基数）、`strategy_rule_auto_stop_total{reason}`、`strategy_rule_tick_duration_seconds`、`strategy_rule_deferred_total`、`strategy_rule_enabled_versions`、`strategy_rule_shadow_versions`。不在指标里放 rule_id/version_id 高基数标签。
- **健康接口**（S4 `GET /api/v1/strategy/rules/health`，admin）：feature_enabled、runner（status/leader/last_tick_at/last_duration_ms/deferred/lease）、active/shadow/paused 版本数、active 账户开关数、ring 状态（last_seq、last_ts、targets、dropped）、预算非 active 的 active 规则数、最近 5 条 auto_stop、最近 5 条 recover/cancel gap。

## 8. 数据模型与迁移草案

> 以下为拟新增表/列；实现时同步 `docs/data-model.md` 并跑迁移门禁（单 head、`alembic_roundtrip_smoke`）。所有时间列 `timestamptz`，交易日 `date`，金额分值/`numeric` 与既有表一致（先例 `numeric(14,2)`；金额计算器走既有 `money()`/分口径）。

### 8.1 表清单与迁移拆分

| 迁移 | revision（拟） | down_revision | 新增 | 用途切片 |
|---|---|---|---|---|
| M-A | `20261314_strategy_rule` | `20261313_trial_fills` | `strategy_rule`、`strategy_rule_version`、`strategy_rule_event` | S1 |
| M-B | `20261315_strategy_gate_shadow` | `20261314_strategy_rule` | `strategy_replay_gate`、`strategy_signal`、`strategy_code_state`、`strategy_daily_state`、`strategy_eval_stat`、`strategy_shadow_observation` | S2 |
| M-C | `20261316_strategy_execution` | `20261315_strategy_gate_shadow` | `strategy_position`、`strategy_fill`、`strategy_account_switch`、`oms_order` 增列 + 索引 | S3 |
| — | S4 | — | 无 | — |

迁移顺序由依赖决定（版本→门槛/信号/状态→执行/归属/账户开关）；每迁移独立 `upgrade/downgrade`（drop 本片表/列），但**生产回滚策略**：先关 `strategy_rules_enabled` + 账户开关，再选择性 downgrade（`downgrade` M-C 只删新列/表，不影响既有 `oms_order` 其它列）；保留数据优先不 downgrade。

### 8.2 核心表字段（草案）

**`strategy_rule`**（M-A）

| 列 | 类型 | 约束/索引 | 说明 |
|---|---|---|---|
| `id` | `bigserial PK` | | |
| `name` | `text` | NOT NULL, len 1–80（应用校验）；`ix_strategy_rule_name_trgm`? 不要求，列表搜索 `ILIKE` 可接受 | |
| `account_id` | `uuid` | NOT NULL, FK 逻辑（不建跨域 FK 引用 `capital_account`? 既有策略表用 uuid 无跨域 FK，沿用；索引） | `ix_strategy_rule_account` |
| `agent_id` | `uuid` | NOT NULL, 索引 | `ix_strategy_rule_agent` |
| `user_id` | `uuid` | NULL（agent 创建时可为空/按账户 owner 回填？沿用 635 口径：trial_budget 有 `user_id NULL`；创建时若 actor 为 owner 则 `actor_id`，agent 创建则查账户归属） | 索引 `ix_strategy_rule_user` |
| `trial_budget_id` | `bigint` | NOT NULL, 索引 | 绑定 635 预算（无跨域 FK，沿用 635 风格） |
| `current_version_id` | `bigint` | NULL, 交叉引用（同域不建 FK 或用 `DEFERRABLE`；推荐逻辑引用 + 唯一部分索引防两规则同版本） | active/paused/auto_stopped/failed 槽 |
| `shadow_version_id` | `bigint` | NULL | shadow 槽 |
| `status` | `text` | NOT NULL, CHECK in (`draft,validated,replay_checked,shadow,active,paused,auto_stopped,failed,retired`), 索引 | 镜像；与版本状态同事务维护 |
| `revision` | `int` | NOT NULL DEFAULT 0 | 草稿乐观锁 |
| `retired_at` | `timestamptz` | NULL | |
| `retire_reason` | `text` | NULL | |
| `paused_reason` | `text` | NULL（镜像当前版本的 `paused_reason`；`resume` 清） | |
| `auto_stop_reason` | `text` | NULL | 镜像 |
| `created_by_type` / `created_by_id` | `text` / `uuid` | NOT NULL | `owner/agent/admin` + id（admin 不可创建） |
| `created_at` / `updated_at` | `timestamptz` | NOT NULL | |

约束/索引：`ix_strategy_rule_status(status)`、`ix_strategy_rule_account_status(account_id, status)`、`uq_strategy_rule_current_version` 部分唯一 `(current_version_id) WHERE current_version_id IS NOT NULL`（防同一版本被两个规则持槽；版本本身归属规则）、`uq_strategy_rule_shadow_version` 同理。

**`strategy_rule_version`**（M-A）

| 列 | 类型 | 约束/索引 | 说明 |
|---|---|---|---|
| `id` | `bigserial PK` | | |
| `rule_id` | `bigint` | NOT NULL, `ix_strategy_rule_version_rule (rule_id, version_no)` | |
| `version_no` | `int` | NOT NULL, `UNIQUE(rule_id, version_no)` | 1 起单调 |
| `status` | `text` | NOT NULL, CHECK in (`draft,validated,replay_checked,shadow,active,paused,standby,auto_stopped,failed,retired`), `ix_strategy_rule_version_status(status)` | 唯一真相 |
| `schema_version` | `int` | NOT NULL DEFAULT 1 | |
| `spec` | `jsonb` | NOT NULL | 规范化后存放 |
| `spec_hash` | `text` | NOT NULL（固定 64 hex；draft 可空？**建议 NOT NULL**，草稿保存即算 hash） | |
| `playbook_key` | `text` | NOT NULL | 血缘（冻结于 validated） |
| `playbook_version` | `int` | NOT NULL | |
| `revision` | `int` | NOT NULL DEFAULT 0 | 草稿乐观锁 |
| `validation_errors` | `jsonb` | NULL | 最近一次校验失败摘要（可选） |
| `validated_at` | `timestamptz` | NULL | 冻结点 |
| `replay_checked_at` | `timestamptz` | NULL | 首次通过门槛 |
| `shadow_started_at` | `timestamptz` | NULL | |
| `shadow_qualified_at` | `timestamptz` | NULL | 达标时间（不可清） |
| `activated_at` | `timestamptz` | NULL | 首次启用 |
| `last_activated_at` | `timestamptz` | NULL | |
| `paused_at` / `paused_reason` / `paused_by` | `timestamptz/null` / `text` / `text` | NULL | |
| `auto_stopped_at` / `auto_stop_reason` / `auto_stop_text` | ... | NULL | `auto_stop_reason` 枚举见 §5.7，`auto_stop_text` 含具体码 |
| `failed_at` / `last_error_code` | ... | NULL | |
| `retired_at` / `retire_reason` | ... | NULL | |
| `created_at` / `updated_at` | `timestamptz` | NOT NULL | |

**`strategy_rule_event`**（M-A，append-only）：`id bigserial PK`、`rule_id`、`version_id NULL`、`trade_date date NULL`、`event_type text`、`from_status text NULL`、`to_status text NULL`、`reason_code text NULL`、`reason_text text NULL`、`actor_type text`、`actor_id text NULL`、`detail jsonb`（默认 `{}`；gate_id、old/new budget、cancel_result、error detail 等）、`trace_id text NULL`、`created_at timestamptz`；索引 `(rule_id, created_at DESC)`、`(version_id, created_at DESC)`。

**`strategy_replay_gate`**（M-B，append-only）：`id bigserial PK`、`rule_id`、`version_id`、`spec_hash`、`verdict text CHECK in (pass,fail,error)`、`reasons jsonb`（数组 `{code,message}`）、`conclusion_allowed bool`、`closed_trades int NULL`、`rejections int NULL`、`gaps_count int NULL`、`trading_days int NULL`、`missing_data_ratio numeric(6,4) NULL`、`total_return_pct numeric(10,4) NULL`、`max_drawdown_pct numeric(10,4) NULL`、`data_fingerprint text NULL`、`engine_version text NULL`、`request jsonb`（start/end/codes/config 摘要）、`summary jsonb NULL`（裁剪后的 summary 摘要 ≤8KB）、`ran_at timestamptz`、`expires_at timestamptz NULL`（pass 时 = ran_at+valid_days）、`actor_type text`、`actor_id text`、`trace_id text NULL`、`created_at timestamptz`；索引 `(version_id, ran_at DESC)`；**fresh gate 查询**：`WHERE version_id=? AND verdict='pass' AND spec_hash=? AND expires_at >= now ORDER BY ran_at DESC LIMIT 1`。有效期只存行，不存「当前 gate 指针」（避免额外状态）；可由索引覆盖。

**`strategy_signal`**（M-B）：见 §7.2 字段表；补充约束：`uq_strategy_signal_idempotency (idempotency_key) WHERE idempotency_key IS NOT NULL`；`ix_strategy_signal_rule_date (rule_id, trade_date, created_at DESC)`、`ix_strategy_signal_version (version_id, trade_date)`、`ix_strategy_signal_outcome (outcome, trade_date)`；`claimed` 行必须有 `idempotency_key`，`skipped/shadow` 行必须为空（应用不变量 + 测试）。`outcome` CHECK in (`claimed,placed,rejected,skipped,shadow`)；`status_seq int`（=fire_seq，唯一性靠 `idempotency_key`）；`skip_code/reject_code` CHECK 应用层枚举（DB 不做长 CHECK，便于扩展）。
**容量**：S3 新增 `strategy_signal` 到 `oms_order` 的软引用 `strategy_signal_id`；`oms_order.strategy_*` 见下。

**`strategy_code_state`**（M-B）：PK `(version_id, code)`（version_id 逻辑引用版本；`rule_id` 冗余便于查询），列见 §7.2；索引 `(rule_id)`。**行数** = 非退役版本×代码，随版本退役不删（保留历史状态；查询按版本过滤）——或 S4 清理策略留作后续。**`strategy_daily_state`**（M-B）：PK `(version_id, trade_date)`，`rule_id`、`entry_placed`、`entry_attempts`、`rejects`、`updated_at`；用于规则级每日限额（原子 `UPDATE ... SET x=x+1 RETURNING` 或认领事务内 `FOR UPDATE`）。

**`strategy_shadow_observation`**（M-B）：`version_id bigint PK`、`started_at`、`last_tick_at`、`eval_count`、`covered_seconds int`、`shadow_signals int`、`invariant_errors int`、`signal_cap_reached bool`、`qualified_at NULL`、`qualified_reason text NULL`、`updated_at`。

**`strategy_eval_stat`**（M-B）：PK `(version_id, trade_date)`；列见 §7.2；`rule_id` 冗余；索引 `(rule_id, trade_date DESC)`。

**`strategy_position`**（M-C）：PK `(version_id, code)`；`rule_id`、`account_id`、`qty_total int NOT NULL DEFAULT 0`、`qty_bought_today int NOT NULL DEFAULT 0`、`frozen_qty int NOT NULL DEFAULT 0`、`trade_date date`（`qty_bought_today` 所属交易日）、`avg_cost_price numeric(14,4) NULL`（含费摊薄展示/对拍）、`realized_pnl numeric(14,2) NOT NULL DEFAULT 0`、`updated_at`。CHECK `qty_total ≥ 0`、`qty_bought_today ≥ 0`、`frozen_qty ≥ 0`、`qty_bought_today ≤ qty_total`（跨日惰性重置时 `qty_bought_today=0`、`trade_date=新日`）。

**`strategy_fill`**（M-C）：`id bigserial PK`、`rule_id`、`version_id`、`account_id`、`trade_id bigint NOT NULL UNIQUE`（防重复归属）、`order_id bigint`、`signal_id bigint NULL`、`code char(6)`、`side text`、`qty int`、`price numeric(12,2)`、`amount numeric(14,2)`、`fee numeric(14,2) NULL`、`trade_date date`、`created_at`；索引 `(version_id, trade_date)`、`(rule_id, created_at DESC)`。

**`strategy_account_switch`**（M-C）：`account_id uuid PK`、`blocked bool NOT NULL DEFAULT false`、`reason text NULL`、`updated_by_type text`、`updated_by_id text`、`updated_at timestamptz`、`created_at`。无行 = 未开启（默认放行）。不建 FK 到 `capital_account`（跨域，沿用策略表惯例）。

**`oms_order` 增量列**（M-C）：`strategy_rule_id bigint NULL`、`strategy_version_id bigint NULL`、`strategy_signal_id bigint NULL`；索引 `ix_oms_order_strategy_version (strategy_version_id, side, status)`（支持撤该版本未成交买单与按版本统计）；不设 FK（与 `trial_budget_id` 增列风格一致：M-A 635 也是加可空列 + 索引）。`oms_order` 现有 `trial_budget_id/playbook_key/playbook_version` 已可复用。

### 8.3 与现有表/代码的关系

- **不改 `playbook`/`playbook_version`/`trial_budget*`/`trade_journal*` 表结构**；规则只读它们的归属/状态；635 guard 拒单保持原样。
- **不改 `oms_order` 既有语义**；新列纯附加、可空、仅 `origin="strategy"` 单（及继承自它们的 OCO 子单）填充；不影响既有查询/索引（新索引只覆盖非空）。
- **不改 `events` 事件目录**（MVP 不发事件总线事件；`strategy_rule_event` 是领域 append 表，不是事件中枢）；文档明确说明如果后续要事件驱动唤醒/通知，再注册 `strategy.rule_auto_stopped` 等（§13）。
- **不改 631 表/ring**；`strategy` scope loader 只读 `strategy_rule_version/rule` 投影出 codes，注入 `CompositeSnapshotScope`。
- **配置项**（`backend/app/core/config.py`，拟新增；全部 env 可配、有上下界、默认最小面）：

| 配置键 | 默认 | 范围 | 说明 |
|---|---|---|---|
| `strategy_rules_enabled` | `False` | bool | 总功能开关（不接 runner） |
| `strategy_rule_runner_interval_seconds` | `3.0` | `3.0–30.0` | runner 节拍（与 ring/matcher 对齐 3s） |
| `strategy_rule_eval_budget_seconds` | `1.0` | `0.2–5.0` | 每 tick 评估时间预算（超即 deferred） |
| `strategy_rule_quote_max_age_seconds` | `15.0` | `3.0–60.0` | 帧陈旧阈值（与 631 signal stale 15s 一致） |
| `strategy_rule_frame_lookback_seconds` | `300` | `60–580` | 特征回看窗口上限（ring 600 帧=30min） |
| `strategy_rule_claim_timeout_seconds` | `15.0` | `5.0–60.0` | 在飞认领超时（对账/恢复） |
| `strategy_rule_skip_log_interval_seconds` | `300` | `60–3600` | skip 样本节流 |
| `strategy_rule_shadow_max_signals_per_day` | `2000` | `100–10000` | 影子信号日封顶（超出仅计数） |
| `strategy_shadow_min_seconds` | `1800` | `300–14400` | 影子达标覆盖秒数 |
| `strategy_shadow_min_evals` | `20` | `5–500` | 影子达标最少评估 tick 数 |
| `strategy_gate_valid_days` | `30` | `1–180` | 回放门槛有效期（自然日） |
| `strategy_rules_max_active_versions` | `200` | `1–1000` | active+paused 版本总数上限（容量保护） |
| `strategy_rule_max_versions` | `20` | `3–100` | 单规则非退役版本上限 |
| `strategy_stats_flush_interval_seconds` | `10.0` | `3.0–60.0` | 评估统计批量落库间隔（内存累计） |

（S1 只需 `strategy_rules_enabled`、`strategy_gate_valid_days`、`strategy_rule_max_versions`；其余随切片加入并写 `docs/config-and-decoupling.md`/`.env.example` 说明，若项目有该文档则同步。）

### 8.4 迁移/锁/并发

- **迁移顺序**：M-A→M-B→M-C 单链单 head；不修改历史迁移；每迁移在测试库 `upgrade head → downgrade -1 → upgrade head` 冒烟。
- **锁序**：规则生命周期事务：`SELECT … FOR UPDATE` 锁 `strategy_rule` 行 → 版本行 → 写事件/审计（同连接事务）。runner 认领事务：锁 `strategy_daily_state`（版本×日）行 → `strategy_code_state`（版本×代码）行 → 插 `strategy_signal`（claimed）；之后**离开事务**调用 `place_order`（其内部自己按 `trading` 既有锁序锁账户；不与我们持有的锁嵌套，避免死锁）；结果回写新事务锁 signal 行（条件 `outcome='claimed'`）+ daily/code state 行。锁持有时间毫秒级。
- **竞态**：
  - 两个 tick/两实例同时发射：daily_state 行锁串行 + `idempotency_key` 唯一 + `claimed` 条件更新；后到者冲突被唯一约束拒（吞并为 skip/忽略，计 `invariant_errors`? 正常并发下不应发生，因 advisory lock 单飞；若发生说明锁失效 → 记 error 日志 + 计 `eval_errors`，不重复下单）。
  - 认领后进程崩溃：recovery 扫描 `claimed OR (outcome='placed' AND order_id IS NULL AND claimed_at < timeout)`？设计为：`claimed` 超时 → 查 `find_order_by_idempotency` → 有则回填 `placed + order_id`（并同步当日计数 `entry_placed` 若尚未计：以「回填时若计数未含此条则补」——简化：**认领时即计 `entry_attempts`，下单结果回写时 `placed` 计 `entry_placed`；恢复回填同样计**，用信号行 `outcome` 转移条件保证只计一次）。
  - 生命周期并发：pause/retire/activate 用 `Rule FOR UPDATE`；runner 认领先锁 `RuleVersion FOR SHARE`? 为简单：认领事务锁 `strategy_rule_version` 行（`FOR UPDATE`），生命周期也锁同一版本/规则行 → 严格串行「认领 vs 暂停/退役/切换」：若 pause 先提交，认领复查 `status='active'` 失败放弃；若认领先提交，pause 后最多在飞 1 笔完成（§5.5 声明）。
  - 自动停用 vs resume：`UPDATE version SET status='auto_stopped' WHERE id=? AND status='active'` 条件更新；resume 持规则锁后写 `active`；无交错丢失。
- **性能**：热点行 `strategy_daily_state/strategy_code_state` 每版本×代码每 tick 至多 1 次更新（有发射/skip 时）；索引覆盖列表/详情/信号筛选（见 §9.1 分页）；`strategy_replay_gate` 写只在手动门槛（分钟级、同步耗时可控）；回放查询本身是 636 既有（≤20 交易日、≤200 代码）。

## 9. API、权限、MCP 与前端

### 9.1 REST 清单（沿用 `/api/v1/strategy` 前缀与 `_current_actor`）

| # | 方法 & 路径 | 用途 | 角色 | 切片 |
|---|---|---|---|---|
| 1 | `POST /api/v1/strategy/rules` | 创建规则 + v1 草稿 | agent（自己）/owner | S1 |
| 2 | `GET /api/v1/strategy/rules` | 列表（筛选 `account_id/agent_id/status/q`，分页 `limit 1–100/offset`） | 按可见性过滤 | S1 |
| 3 | `GET /api/v1/strategy/rules/{id}` | 详情（规则+当前/影子版本摘要+最新 gate+预算状态+账户开关+runner 摘要+最近 shadow observation） | 可见性 | S1（字段随切片增补） |
| 4 | `PUT /api/v1/strategy/rules/{id}` | 改 `name`/`trial_budget_id`（active 禁改预算）；可带 `expected_revision` | agent/owner | S1 |
| 5 | `POST /api/v1/strategy/rules/{id}/versions` | 新草稿（复制指定版本/最新版本，`from_version_no?`） | agent/owner | S1 |
| 6 | `PUT /api/v1/strategy/rules/{id}/versions/{v}` | 覆盖草稿 spec（仅 draft；`expected_revision?`） | agent/owner | S1 |
| 7 | `POST /api/v1/strategy/rules/{id}/versions/{v}/validate` | 两层校验；通过 → validated | agent/owner | S1 |
| 8 | `POST /api/v1/strategy/rules/{id}/versions/{v}/replay-gate` | 跑 636 回放门槛（body `start_date, end_date`） | agent/owner | S2 |
| 9 | `GET /api/v1/strategy/rules/{id}/versions/{v}/gates` | 门槛历史（分页） | 可见性 | S2 |
| 10 | `POST /api/v1/strategy/rules/{id}/versions/{v}/shadow` | 进入影子 | agent/owner | S1（状态位；S2 生效）→ 归 S1 或 S2？**置于 S2**（依赖 gate fresh；无 gate 无意义） | S2 |
| 11 | `GET /api/v1/strategy/rules/{id}/signals` | 信号（`trade_date?（默认今天）、code?、side?、outcome?、version_no?、limit 1–100、offset`） | 可见性 | S2（最小）→ S4 完善筛选/详情 |
| 12 | `GET /api/v1/strategy/rules/{id}/stats` | 统计（`trade_date?、days 1–14`）+ 当前 code state + shadow observation + gate 状态 | 可见性 | S2 / S4 |
| 13 | `POST /api/v1/strategy/rules/{id}/versions/{v}/activate` | 启用/热更/回退 | agent/owner | S3 |
| 14 | `POST /api/v1/strategy/rules/{id}/pause` | 暂停（`reason`） | agent/owner | S3 |
| 15 | `POST /api/v1/strategy/rules/{id}/resume` | 恢复（`reason?`） | agent/owner | S3 |
| 16 | `POST /api/v1/strategy/rules/{id}/versions/{v}/retire` | 版本退役（`reason`） | agent/owner | S3 |
| 17 | `POST /api/v1/strategy/rules/{id}/retire` | 规则退役（`reason`） | agent/owner；admin 紧急退役同端点 | S3 |
| 18 | `GET /api/v1/strategy/rules/{id}/events` | 生命周期事件（分页） | 可见性 | S1（基础） |
| 19 | `GET /api/v1/strategy/accounts/{account_id}/strategy-switch` | 读账户开关（blocked/reason/updated_by/at） | owner/admin | S3 |
| 20 | `PUT /api/v1/strategy/accounts/{account_id}/strategy-switch` | 拨账户开关（`blocked, reason`）；agent 403 | owner/admin | S3 |
| 21 | `GET /api/v1/strategy/rules/health` | runner/容量/健康 | admin | S4 |

- **路径注意**：`/rules/health` 与 `/rules/{id}` 路由顺序先注册 health（或 `{id}` 用 int 校验/路径不同层级）——实现时把 health 放固定子路径 `/api/v1/strategy/strategy-health` 更省冲突且语义清楚。**采纳：`GET /api/v1/strategy/strategy-health`**。
- **错误响应**：沿用 FastAPI/现有 `DomainError` 映射（4xx + `{"detail": {"code": "...", "message": "..."}}` 或仓库现状；实现时与同 router 的 trial-budgets 对齐）；新码：`strategy.rule_not_found`(404)、`strategy.version_not_found`(404)、`strategy.forbidden`(403)、`strategy.spec_invalid`(422 + errors)、`strategy.invalid_transition`(409)、`strategy.version_frozen`(409)、`strategy.draft_conflict`(409)、`strategy.rule_active`(409)、`strategy.rule_retired`(409)、`strategy.feature_disabled`(409)、`strategy.gate_missing`/`strategy.gate_expired`/`strategy.gate_failed`(409, detail 含 gate_id/reasons)、`strategy.shadow_not_qualified`(409, detail 含进度)、`strategy.shadow_exists`(409)、`strategy.trial_budget_invalid`(409)、`strategy.account_switch_on`(409)、`strategy.too_many_versions`(409)、`strategy.capacity_exceeded`(409)、`strategy.admin_readonly`(403，admin 试图创建/编辑/启用/恢复/拨开关? admin 可拨开关与紧急退役，其余 403)、`strategy.reason_required`(422)。**所有权越权**：不可见资源统一 404（不是 403）；可见但该角色禁止的动作（如 agent 调账户开关、admin 调 activate）= 403 `strategy.forbidden`/`strategy.admin_readonly`。
- **validate 返回**（200）：`{"ok":bool,"spec_hash":"...","errors":[{path,code,message}],"warnings":[...],"version_no":n,"status":"validated|draft"}`；失败不 409。
- **replay-gate 返回**（200）：`{"gate_id":..,"verdict":"pass|fail|error","reasons":[...],"expires_at":..,"summary":{conclusion_allowed,closed_trades,rejections,gaps_count,trading_days,missing_data_ratio,total_return_pct,max_drawdown_pct,data_fingerprint,engine_version},"version_status":"replay_checked|validated"}`；回放请求被 636 拒（参数/数据错误）也作为 verdict=fail/error 的 gate 行记录并返回 200 吗？——**推荐 200 + verdict**，便于审计「跑过但没过」；仅参数格式非法（422）/服务异常（5xx）不写行或写 error 行。
- **signals 返回项**：`{id, trade_date, code, side, kind, outcome, skip_code?, reject_code?, reject_message?, price, qty, sizing_pct?, offset_bps?, protect?, order_id?, order_status?, version_no, idempotency_key?, evaluated_at, as_of, created_at}` + 详情端点或行内 `snapshot`（列表不带 snapshot 减负，`GET /signals/{signal_id}`？加 **22. `GET /api/v1/strategy/rules/{id}/signals/{signal_id}`** 返回完整 snapshot；列表不膨胀）。

### 9.2 MCP 工具清单（131–144，新增 14 个）

全部 agent 默认可见；参数透传 REST/用例，**不信任 body 里的 agent_id**（取凭证 actor）；归属/状态校验在 application 层；返回统一 `{fact, gap, evidence, as_of}` 四段（`fact` 里放结构化结果，`gap` 列不可用原因/缺失数据，如 gate fail reasons/无权限 404 不可见）。写工具需记审计。

| 编号 | 名称 | 类型 | 参数（必填 *） | 返回 `fact` 摘要 | 切片 |
|---|---|---|---|---|---|
| 131 | `strategy_rule_create` | write | `name*`, `account_id*`, `trial_budget_id*`, `playbook_key*`, `playbook_version*`, `spec?` | rule_id, version_no=1, status, spec_hash | S1 |
| 132 | `strategy_rule_list` | read | `account_id?`, `status?`, `q?`, `limit? 1–50`, `offset?` | items[{id,name,account_id,status,current_version_no,shadow_version_no,shadow_qualified,trial_budget_id,updated_at}], total | S1 |
| 133 | `strategy_rule_get` | read | `rule_id*` | 规则详情 + versions 摘要 + 最新 gate 摘要 + shadow outline + signals 最近 5 条? 否（列表另查）；可带 `include_versions=true` | S1 |
| 134 | `strategy_rule_update` | write | `rule_id*`, `name?`, `trial_budget_id?`, `expected_revision?` | 更新后摘要 | S1 |
| 135 | `strategy_rule_draft_save` | write | `rule_id*`, `spec*`, `version_no?`（省略=新建草稿复制最新；给=覆盖该 draft） | version_no, status, spec_hash, revision | S1 |
| 136 | `strategy_rule_validate` | write | `rule_id*`, `version_no*` | ok, errors[], warnings[], status | S1 |
| 137 | `strategy_rule_replay_gate` | write | `rule_id*`, `version_no*`, `start_date*`, `end_date*`（YYYY-MM-DD） | gate_id, verdict, reasons[], summary 摘要, expires_at, version_status | S2 |
| 138 | `strategy_rule_shadow_start` | write | `rule_id*`, `version_no*` | status=shadow, shadow 门槛配置（min_seconds/min_evals） | S2 |
| 139 | `strategy_rule_signals` | read | `rule_id*`, `trade_date?`, `code?`, `side?`, `outcome?`, `limit? 1–100`, `offset?` | items（不含 snapshot）, total, note: skipped 行按 300s 节流 | S2 |
| 140 | `strategy_rule_stats` | read | `rule_id*`, `trade_date?`, `days? 1–14` | daily stats, code_states, shadow observation(若有), latest gate + fresh 布尔 | S2 |
| 141 | `strategy_rule_activate` | write | `rule_id*`, `version_no*` | status=active, current_version_no, 被替换版本与新 standby, cancel 结果 | S3 |
| 142 | `strategy_rule_pause` | write | `rule_id*`, `reason*`（1–200 字） | status=paused | S3 |
| 143 | `strategy_rule_resume` | write | `rule_id*`, `reason?` | status=active 或剩余阻塞条件（不应：阻塞会 409） | S3 |
| 144 | `strategy_rule_retire` | write | `rule_id*`, `reason*`, `version_no?`（省略=规则退役；给=版本退役） | status=retired / version retired, cancel 结果（规则退役时） | S3 |

- 写入后的状态流转/门槛/owner 交互不另设 MCP 工具；账户开关 MCP 不做（human-only 安全原则）；`strategy_rule_get` 返回需列出 `blockers`（为什么当前不能激活/恢复：feature off / gate expired / shadow not qualified / budget inactive / account switch on），供 agent 自我诊断。
- `docs/mcp-tools.md` 同步：§七/§八 工具总数 130→144（+account server 2 = 146），新增工具章节表与字段级契约；`agent/api/mcp_server.py` `CODE_HINT` 加新错误码提示（如 `strategy.shadow_not_qualified` → 先跑 shadow 覆盖 30 分钟）；`docs/tool-descriptions.md` 若从代码生成则随实现更新。
- 注意 `mcp-tools.md` 有「章节是技能包契约」的隐性检查（`check_docs.py` 校验工具名/总数与 `@server.tool` 一致）；每切片同步，不攒到 S4。

### 9.3 权限与归属矩阵

| 动作 | Agent（凭证） | Owner（用户 JWT） | Admin（cookie+CSRF） |
|---|---|---|---|
| 创建规则 | ✓ 仅自己 `agent_id` 的账户（账户须绑定该 agent 且未归档）；`user_id` 从账户归属推导或 null | ✓ 自己的账户与自建 agent；需显式 `agent_id`（owner 的 agent） | ✗ `strategy.admin_readonly` |
| 读列表/详情/信号/统计/门槛 | 仅 `agent_id=自己`；不可见资源 404 | 仅 `user_id=自己`（及其账户归属；口径复用 635 trial-budget owner 过滤） | 全部 |
| 改规则/存草稿/校验/门槛/进影子/退役版本 | ✓ 自己的规则 | ✓ 自己的规则 | ✗（只读；紧急动作见下） |
| 启用/暂停/恢复 | ✓ 自己的规则（受 budget / gate / 开关约束） | ✓ 自己的规则 | ✗ activate/resume（`strategy.admin_readonly`）；**✓ 紧急 pause/retire** 任意规则（带 reason，审计 actor=admin） |
| 账户策略开关 读/写 | 读 ✓（自己账户，用于诊断）；写 ✗ 403（防自激：agent 不能解除人类设的停止，也不允许自停？**允许 agent 置 `blocked=true` 自停吗**：自停是收敛动作，可选允许；MVP **只读 + 禁止写**最简单且安全，按此实现；后续可放开自停） | ✓ 自己账户 | ✓ 任意账户 |
| kill_switch | ✗ | ✗（既有：仅 admin） | ✓ 既有 `risk:killswitch:write`（不改） |
| health | ✗（读不到；诊断经 rule_get/stats） | ✗ | ✓ |

**归属判定**：创建时 `agent_id` 必须等于凭证 agent（agent 调用传别的 → 403 `strategy.forbidden`；create body 不强求 `agent_id`，server 取凭证）；owner 创建时必须 `agent_id` 是其拥有的 agent（既有 `agent` 归属表口径复用 635）。**不把「账户归属」与「owner」混为一谈**：账户可能属于某个 principal/user，规则归属随 `user_id`（仅用于可见性）而非账户主；实现时对齐 635 `strategy/application/trial_budgets.py` 的既有归属查询（不另造口径）。**验证**：S1 用表驱动测试穷举 3 角色 × 19 端点/工具 × 自己/他人资源。

### 9.4 前端信息架构与交互（用户端 + admin-v2）

**设计原则**：只用 shadcn/ui（`Button/Card/Table/Badge/Dialog/Sheet/Select/Input/Textarea/Alert/Switch/Tabs/Skeleton` 等）；**不写说明书式小字/教学段落**，靠布局、标签、状态色、空态、按钮文案与错误提示引导（遵循 `frontend/CLAUDE.md`、`docs/standards/` 与 `frontend-ui-minimal-copy` 约定）；标签映射 `Record<Union,string>` + 未知值兜底「未知」；时间走 `time.ts`（带 `as_of` 展示）；金额/比例走 `lib/format`（百分数如 `1.50%`、bps 原值、金额两位）；禁止裸写样式/内联 style。

**用户端（`/me` 体系，5 栏不变）**：

- 入口：`MePage.tsx` 增加卡片/入口「策略规则」（与「试验预算」并列）→ 路由 `/me/strategy-rules`（列表）与 `/me/strategy-rules/:ruleId`（详情，挂 `App.tsx` 与现有 `/me/trial-budgets` 同层）。
- 列表页 `StrategyRulesPage.tsx`：
  - 页头：标题「策略规则」+ 主按钮「新建规则」；筛选条（账户 Select、状态 Select、搜索 Input、刷新）；分页（沿用 TrialBudgetsPage 分页模式）。
  - 表格列：名称、账户·Agent、打法 `playbook_key@v`、当前版本（`v3 · active` 或 `v3 · shadow`；无 current 显示最新阶段）、状态 Badge（`draft` 草稿/`validated` 已校验/`replay_checked` 回放通过/`shadow` 影子/`active` 启用/`paused` 暂停/`auto_stopped` 自动停用/`failed` 失败/`retired` 已退役，各自 tone）、预算（状态点 + 名称）、近 24h 信号（`放/拒/跳` 小计数，来自 stats 摘要或列表 summary? 列表接口可返回 `signal_counts_24h` 可选——**为减负：列表不带，仅详情展示**；列表改显示「影子进度」或「最近信号时间」由列表查询 `latest_signal_at`），更新时间、操作（查看）。空态：「还没有策略规则」+ 新建按钮；错误态：Alert + 重试；加载 skeleton。
  - 375px：表格收起为卡片列表（名称+状态+关键两行），筛选折叠为「筛选」Sheet；操作按钮不溢出。
- 新建/编辑规则 Sheet（`RuleFormSheet`）：字段：名称、账户（仅本人可管理的活跃账户）、Agent、打法（`playbook_key` Select → `playbook_version` Select，或允许手填 key/version 验证）、试验预算（按 账户+Agent+打法 过滤 active 预算；无预算时提示去创建并禁提交）、`spec` 编辑（Textarea 等宽字体 + 「插入模板」「校验」「格式化/规范化」小按钮；校验错误列表：路径 + 中文提示，点击定位？MVP 高亮列表即可）。无大段说明文字；必填星号与 placeholder 即可。
- 详情页 `StrategyRuleDetailPage.tsx`（单列主区 + 侧栏卡，窄屏堆叠）：
  - **头部卡**：名称、状态 Badge、归属 chips（账户/Agent/打法 vN/预算状态）、版本切换？无；主操作按钮组按状态显隐（§5.2）：`编辑草稿`（draft）→ `校验`（draft）→ `回放门槛`（validated/replay_checked/standby）→ `进入影子`（replay_checked+gate fresh）→ `启用/回退启用`（shadow qualified/standby）→ `暂停`（active）→ `恢复`（paused/auto_stopped/failed）→ `退役`（Dropdown/次操作）；`版本退役`（版本行内）；hub 级的「新建草稿版本」按钮（非 draft 时）。禁用按钮不隐藏但置灰并 Tooltip/旁边 blocker 文本（如「门槛已于 12-01 过期」「影子进度 12/30 分钟」「预算已暂停」「账户策略已停止」「功能未开启」）。
  - **状态与门槛卡**：管线步骤条（草稿 → 已校验 → 回放通过 → 影子 → 已启用）显示当前/失败；回放门槛卡（verdict badge、运行时间、过期时间 `expires_at`、结论、平仓笔数、拒单数、缺口数、交易日、缺失率、总收益/最大回撤、data_fingerprint 缩短展示 + 重跑按钮）；影子进度卡（覆盖分钟 `12/30`、评估次数 `8/20`、达标时间；无则说明未进入）。
  - **规则定义卡**：选择版本 Tab/Select（当前版本默认）展示只读定义：入场窗口、条件树渲染为人类可读行（如「`ret_60s ≥ 1.00%` 且（`book_imbalance ≥ 0.30` 或 `pct_chg ∈ [1.00%, 6.00%]`）」）、仓位 `sizing_pct` / 买限价偏移 bps / 冷却 / 每日入场限额、退出（条件/时间/偏移/冷却）、OCO 保护（止损/止盈幅度 %，注明映射为负的 `stop_loss_pct`）、仓位与拒单限额；`spec_hash` 复制；draft 可编辑跳 Sheet。
  - **信号卡**：筛选（日期默认今天、代码、方向、outcome Select、版本）；表格列：时间、代码、方向/类型、结果 Badge（已下单/被拒/已跳过/影子/标注「在飞」）、原因（skip/reject code 的中文标签 + 原始 code 可复制）、价格/数量、订单 id（复制；链接到订单页若存在则链到既有订单详情路由，若无跳转则复制）、版本；行点击开 `Sheet` 详情：快照字段网格（特征值、缺项、entry/exit 三值状态、闸门数值、价格/涨跌停、frame_ts/as_of、evaluated_at、trace_id、原始 JSON 折叠）。空态「今天暂无信号」；对 skipped 列表显示提示「同原因 5 分钟内不重复记录」（这也是设计的一部分，不是说明书，而是数据口径提示，放在表头 Tooltip）。
  - **统计卡**：日/近 N 日（Select 1/3/5/10/14）小指标卡（评估 tick、条件成立、已下单、被拒、跳过按原因 Top、影子信号、自动停用事件）；code state 表（代码、最新价/评时点、规则持仓/可卖、冷却至、今日入场、最近跳过/错误原因）。
  - **版本与事件 Tab**：版本表（版本号、状态、spec_hash 短、门槛、影子达标时间、启用时间、创建时间、操作：进入影子/启用/回退/退役）；事件时间线（时间、事件中文标签、从→到、原因、操作者、trace_id）。
  - **确认与防误操作**：所有状态变更弹按现有 `TrialBudgetsPage` 确认 Dialog 风格（原因必填 for pause/retire/账户开关；启用/回退/切换展示影响清单：将替换当前版本 vX、旧版本未成交买单将被撤销、旧版本持仓仅由 OCO 保护；退役不可恢复；账户开关影响本账户全部规则）；按钮 destructive 变体；提交中禁用防双击；失败展示后端 `detail.code` 中文映射（`strategy` 错误码表放 `lib/strategy-rule-labels.ts`）。
  - **账户策略开关 Banner**：详情页与列表页顶部若账户开关开启 → 琥珀色 Alert「该账户已停止执行策略（原因/操作者/时间）」；owner 可在详情页开关（Switch + 确认 Dialog 需填原因）。
- 文件：`frontend/src/pages/StrategyRulesPage.tsx`、`StrategyRuleDetailPage.tsx`、`frontend/src/components/strategy-rules/*`（`RuleFormSheet`、`ConditionTreeView`、`SignalSnapshotSheet`、`GateSummaryCard`、`ShadowProgressCard`、`AccountStrategySwitchCard` 等）、`frontend/src/lib/strategy-rule-api.ts`、`strategy-rule-types.ts`、`strategy-rule-labels.ts`（状态/原因/outcome 标签映射 + 未知兜底）、`strategy-rule-spec-text.ts`（条件渲染为文本 + 模板生成；含 vitest 单测）、`strategy-rule-form.ts`（校验/默认 spec 模板/字段映射，vitest）。
- **取舍**：不引入 Monaco/CodeMirror 等重型编辑器（MVP Textarea + 等宽字体 + 校验列表）；不做条件拖拽构建器；若用户反馈 JSON 门槛高，后续 item 再做结构化条件表单。

**admin-v2**：

- `StrategyPage.tsx` 新增 tab「盘中规则」→ `AdminStrategyRuleTab.tsx`（现有 tabs：试验预算/交易日志/角色/打法…按实际结构加，保持 Tabs 模式）。
- 顶部健康区（`GET /strategy-health`）：功能开关状态（开/关，关时琥珀 Alert）、runner 状态（leader/status/last_tick_at/duration_ms/deferred）、活跃/影子/暂停版本数、账户开关数、行情 ring 摘要、预算异常规则数、最近自动停用/恢复 gap 列表（紧凑 Alert/表格）。无新权限点：沿用 admin strategy 页访问控制。
- 列表：复用 `use-url-list-state`（q/status/account/user/agent/page）；列：规则、归属（用户/Agent/账户）、当前版本、状态 Badge、预算状态、影子/门槛状态摘要、最近信号 at、更新 at、操作（查看）。服务端搜索/分页走 REST 分页参数。
- 详情 Sheet（宽）/展开页：只读概览（同用户端卡片的 admin 版本：归属、版本、门槛、影子、最近信号表只读、事件、统计）+ 允许的 admin 操作：**紧急暂停**（active）、**紧急退役**（任意未退役，需 reason，不可逆确认）、**账户策略开关**（读 + 切换需 reason，可任意账户）。无创建/编辑/启用/恢复/校验/门槛按钮（显示「管理台只读」标签/说明 tooltip）。
- 前端规范：query key 命名空间 `adminStrategyRules`、`use-admin-mutation` 成功后 invalidate 列表/详情/health；组件只用 `admin-v2/ui` 既有 table/sheet/badge/dialog；labels 复用 `strategy-rule-labels.ts`（admin 与用户端共享映射，避免文案两套）。
- 验收：375px 用户端列表/详情不横向溢出（`frontend-ui-verification` 同脚本 CDP 设置视口 + JWT 注入）；admin 页面用 admin 会话（不绕过）；`typecheck/lint/test/build` 全绿。

<!-- PART7 -->
