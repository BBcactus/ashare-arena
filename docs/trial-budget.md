---
title: 策略试验预算与打法晋级/退役
aliases: [Trial Budget, 策略试验预算, 试验预算, 打法晋级, 打法退役]
status: living
updated: 2026-12-25
tags: [doc/spec, domain/strategy, domain/trading]
code_anchor: [backend/app/strategy/domain/trial_budget.py, backend/app/strategy/domain/trial_evaluation.py, backend/app/strategy/application/trial_budgets.py, backend/app/strategy/infrastructure/trial_budget_guard.py, backend/alembic/versions/20261312_trial_budget.py]
---

# 策略试验预算与打法晋级/退役（item 635）

> 允许预判错误、允许小仓试错亏掉有界的一笔钱，但不让 agent 因为怕亏而长期空仓、不敢博弈。
> 用**风险预算**承担学习成本：**小仓试错、亏损有界、赢了再放大**；不惩罚、不强制交易、不写死每天必须交易。
> 边界：仅模拟盘；**不新建资金池、不改本金池/账户分配/资金模型、不接真实资金**；**不削弱/绕过任何既有风控、熔断、账户规则、交易规则、T+1、板块限制**；不自动下单。

## 1. 三个概念

| 概念 | 含义 | 落地 |
|---|---|---|
| 策略试验预算（trial budget） | 挂在「账户 + 打法版本」上的一组小额风险上限与状态机；是对既有账户资金/风控额度的**额外约束** | `trial_budget` / `trial_budget_event` |
| 试验归属（trial attribution） | 订单/成交携带 `trial_budget_id`（冗余 `playbook_key`/`playbook_version`）；成交后按归属聚合消耗 | `oms_order` / `oms_trade` 新增列 |
| 评价与晋级/退役 | 按样本数、风险调整后指标、交易日志事后复盘、盘中回放（可用时）给 `continue / scale_up / pause / retire` **建议** | `trial_evaluation.py`、评价用例 |

**默认不自动创建**：Agent 在自身权限内为归属自己的账户显式创建/调整/暂停/退役；用户/管理员可为其管理；所有写操作留事件与审计；创建支持幂等键。

## 2. 数据模型

### 2.1 `trial_budget`

| 字段 | 类型 | 说明 |
|---|---|---|
| id | bigint PK | 试验预算 id |
| account_id / agent_id / user_id | uuid / uuid / uuid? | 归属账户与 agent；`user_id` 为账户归属用户（用户范围权限用） |
| playbook_key / playbook_version | text / int? | 所试验的打法与版本（缺省=创建时当前版本；须真实存在过） |
| name | text | ≤80 字 |
| status | text | `active / paused / exhausted / expired / retired` |
| baseline_equity / baseline_as_of | numeric(18,2) / timestamptz | 创建时按账户实时快照落的基线权益与时点（缺价持仓会拒建 `account_unpriced`，不拿 0 顶） |
| max_loss_per_trade | numeric(18,2)? | 单次最大亏损（元，含费用）：买单最坏亏损 `amount + est_fee` 超此数拒单 |
| max_daily_loss | numeric(18,2)? | 单日最大亏损（元） |
| max_cumulative_loss | numeric(18,2)? | 累计最大亏损（元） |
| max_drawdown_pct | numeric(7,4)? | 相对基线的最大回撤比例（0,1] |
| max_position_pct | numeric(7,4)? | 该试验最大仓位比例（0,1]，相对基线权益；买入后暴露超此数拒单 |
| max_trades_total / max_trades_per_day | int? | 累计/单日最大成交笔数（≥1；按 `oms_trade` 笔数） |
| deadline_at | timestamptz? | 试验期限（须带时区、晚于创建时刻） |
| status_reason / trigger_evidence | text? / jsonb | 最近一次状态变更原因与计算依据（限值/观测/指标/as_of） |
| status_changed_at | timestamptz | 最近状态迁移时刻 |
| idempotency_key | text? | `(account_id, idempotency_key)` 唯一；重放返回同一预算（`replayed=true`） |
| created_by_type / created_by_id | text | 创建者（agent / owner / admin） |
| created_at / updated_at | timestamptz | 时间戳 |

约束：至少一个上限（`no_limits`）；金额 > 0、比例 (0,1]、次数 ≥ 1；`UNIQUE (account_id, idempotency_key)`。

### 2.2 `trial_budget_event`（append-only）

`id, budget_id FK→trial_budget.id ON DELETE CASCADE, event_type ∈ created/updated/paused/resumed/retired/exhausted/expired, from_status, to_status, reason_code, reason, evidence jsonb, as_of, actor_type, actor_id, trace_id, created_at`。

- 每次创建/调整/状态迁移追加一行；自动停用由守卫在同一事务写入 `exhausted/expired`，`actor_type=system`。
- 部分唯一索引 `uq_trial_budget_terminal_event (budget_id, to_status) WHERE event_type IN ('exhausted','expired','retired')` 兜底重复停用/重复退役事件。
- 预算状态更新用行锁/条件更新（仅 `active` 迁移），重放/重复事件不重复扣预算、不重复停用。

### 2.3 订单/成交归属列

- `oms_order` 新增 `trial_budget_id bigint NULL`、`playbook_key text NULL`、`playbook_version int NULL` + 索引 `ix_oms_order_trial_budget_id`、`ix_oms_order_account_trial_status(account_id, trial_budget_id, status)`；归属在首次落库写入后不可变（`save_order` 不覆盖归属列）。改单新单继承旧单归属；保护触发子单继承父单归属。
- `oms_trade` 新增 `realized_pnl numeric(18,2) NOT NULL DEFAULT 0`：卖出成交实现盈亏（`(成交价 − 持仓成本价)×数量 − 费用`），买入为 0；预算消耗以 `oms_trade` 为唯一事实重算，部分成交按实际成交逐笔计入，不按订单预估。
- 迁移：`backend/alembic/versions/20261312_trial_budget.py`（`down_revision=20261311_trade_journal`，单 head）。

## 3. 执行边界（只约束，不替代风控）

- **顺序**：买单先走完既有全部风控（账户规则/白名单 → 异常暂停/异常检测 → 熔断 → 开盘权益 → agent 规则 → mandate → 买入准备检查），**之后**才校验试验预算；试验预算不通过即拒单（走既有拒单事件 `oms_order_reject` 与审计），既有风控一条不削弱。卖出/保护止损不因试验暂停/停用被拒（校验归属，不约束平仓）。
- **拒单码**（均 `strategy.trial_budget.*`）：`per_trade_limit`（最坏亏损超单次上限）、`position_limit`（买入后仓位比例超限）、`trades_total_limit` / `trades_per_day_limit`、`daily_loss_limit` / `cumulative_loss_limit` / `drawdown_limit`、`paused`、`exhausted`、`not_active`（expired/retired）、`metrics_unavailable`（持仓缺价算不出仓位，显式拒）、以及 `not_found / account_mismatch / agent_mismatch / playbook_mismatch / playbook_version_mismatch`。
- **自动停用只影响该试验**：`on_order_settled` 在撮合结算同一事务内按成交重算指标；命中 `check_limits` 且状态仍为 `active` 时迁移到 `exhausted`（金额/次数/回撤）或 `expired`（期限），写 `reason_code`/依据/`as_of` 并追加事件。账户其它未挂该预算的交易完全不受影响。
- **幂等**：指标完全由 `oms_trade`（按 `trial_budget_id`）重算，不维护可漂移的计数余额；部分成交/手续费/撤单/重复事件/重启/重放不会重复扣预算或重复停用（条件更新 + 部分唯一索引）。缺价/缺数据进 `metrics.gaps`，不伪造 0。
- **期限**：`deadline_at` 到期在下单校验、成交结算及查询/评价时触发到期停用（幂等）；到期后不可再买入，卖出不受限。

## 4. 评价、晋级/退役（只给建议）

`POST /api/v1/strategy/trial-budgets/{id}/evaluate` / MCP `trial_budget_evaluate`：返回 `recommendation ∈ continue / scale_up / pause / retire` 与 `suggested_adjustment`（如放大仓位建议 2× 供人工/agent 显式调整，**不自动改预算**）、`reasons[]`、`metrics`（基线权益、实现收益/期望/胜率/盈亏比/最大回撤）、`journal`（交易日志事后复盘口径与版本回退说明）、`replay`（现有盘中回放，可用时取 summary）、`cash_and_idle`、`gaps[]`。

- **默认门槛**（可由 `policy` 覆盖，见 `EvaluationPolicy`）：`min_sample=10`（样本不足只给 `continue(sample_insufficient)`，不因单笔盈亏下结论）、`scale_min_sample=20`、`min_win_rate=0.40`、`min_expectancy_pct=0.0`、`min_profit_factor=1.2`、`max_drawdown_pct=0.15`、`retire_max_drawdown_pct=0.25`、`retire_expectancy_pct=0.0`、`retire_profit_factor=1.0`、`replay_retire_return=0.0`。
- **放大仓位**：样本 ≥ `scale_min_sample` 且胜率/期望/盈亏比达标、回撤不超门槛、回放不差 → `scale_up`（建议调整预算，不自动）。
- **退役**：回撤 ≥ `retire_max_drawdown_pct`，或期望为负且盈亏比低于 `retire_profit_factor`，或回放可用且总收益为负且期望为负；预算已 `retired` 也返回 `retire`。**暂停/用尽/过期** → `pause`（数据结论是 `retire` 时保留 `retire`）。
- **空仓/现金拖累/错过机会**：由 `account_equity_daily` 权益曲线与 `trade_journal` 事后复盘推导 `cash_weight / idle_day_ratio / watch_decisions / missed_opportunity_count` 等；曲线不足 2 日或日志不可用/无样本时显式 `gaps`，不造数。`no_forced_trading=true`，不要求每天交易。
- **回放**：调用现有盘中回放（item 636）`RunIntradayReplay`，按试验成交代码集与试验窗口（近 27 天/≤20 代码）发起；回放不可用/失败/无 summary 时显式 `gaps`（`intraday_replay_unavailable` 等）并回退到交易日志/成交口径，不伪造数字。

## 5. 权限与可见性

| 身份 | 范围 |
|---|---|
| agent（MCP apikey） | 只能为**归属自己的账户**创建/调整/暂停/恢复/退役/评价/查询；`agent_id` 取凭证不信任 body；越权 403 `account_forbidden`/`agent_mismatch`，不可见统一 404 `strategy.trial_budget.not_found` |
| owner（用户 JWT） | 自己名下账户或自己 agent 的预算；可代指定 `agent_id` 创建；越权拒绝 |
| admin（管理台） | 全部预算可读/管理（沿用现有管理员权限）；管理台展示只读 + 管理入口 |

所有写操作（create/update/pause/resume/retire）记录审计 `strategy.trial_budget.*`（含 changed_fields/reason/status），读操作带 `as_of`。

## 6. 接口

REST（前缀 `/api/v1/strategy`，口径同 `docs/api-reference.md`）：

- `POST /trial-budgets`（创建，幂等键）
- `GET /trial-budgets`（列表：account_id/agent_id/playbook_key/status/limit/offset）
- `GET /trial-budgets/{id}`（详情：预算 + 实时 metrics + events）
- `PUT /trial-budgets/{id}`（仅 active/paused 可改；只改显式传入字段）
- `POST /trial-budgets/{id}/pause` / `resume` / `retire`
- `POST /trial-budgets/{id}/evaluate`

MCP：`trial_budget_create / list / get / update / pause / resume / retire / evaluate`（编号 120–127，见 `docs/mcp-tools.md` §五之五）；`order_place` / `order_replace` 可带 `trial_budget_id`（可选 `playbook_key/playbook_version`）。

## 7. 不做什么

- 不新建资金池、不改本金池/账户分配/资金模型、不接真实资金。
- 不自动创建预算、不自动下单、不自动改预算（放大仓位只是建议）。
- 不惩罚亏损、不强制交易、不写死每天必须交易；不削弱任何既有风控/熔断/账户规则/T+1/板块限制。
- 不改 M0/M1 采集服务；不引入新外部服务。
