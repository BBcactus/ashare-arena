---
title: 策略试验预算与打法晋级/退役
aliases: [Trial Budget, 策略试验预算, 试验预算, 打法晋级, 打法退役]
status: living
updated: 2026-12-26
tags: [doc/spec, domain/strategy, domain/trading]
code_anchor: [backend/app/strategy/domain/trial_budget.py, backend/app/strategy/domain/trial_evaluation.py, backend/app/strategy/application/trial_budgets.py, backend/app/strategy/infrastructure/trial_budget_guard.py, backend/alembic/versions/20261312_trial_budget.py, backend/alembic/versions/20261313_trial_fills.py]
---

# 策略试验预算与打法晋级/退役（item 635）

> 允许预判错误、允许小仓试错亏掉有界的一笔钱，但不让 agent 因为怕亏而长期空仓、不敢博弈。
> 用**风险预算**承担学习成本：**小仓试错、亏损有界、赢了再放大**；不惩罚、不强制交易、不写死每天必须交易。
> 边界：仅模拟盘；**不新建资金池、不改本金池/账户分配/资金模型、不接真实资金**；**不削弱/绕过任何既有风控、熔断、账户规则、交易规则、T+1、板块限制**；不自动下单。

## 1. 三个概念

| 概念 | 含义 | 落地 |
|---|---|---|
| 策略试验预算（trial budget） | 挂在「账户 + 打法版本」上的一组小额风险上限与状态机；是对既有账户资金/风控额度的**额外约束** | `trial_budget` / `trial_budget_event` |
| 试验归属（trial attribution） | 订单携带 `trial_budget_id`（冗余 `playbook_key`/`playbook_version`）；成交后每笔成交按归属分片落 `trial_budget_trade`（含试验自身成本与已实现盈亏），多笔试验同代码持仓互不串账 | `oms_order` / `oms_trade` 新增列、`trial_budget_trade` 分片表 |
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

`id, budget_id FK→trial_budget.id ON DELETE CASCADE, event_type ∈ created/updated/paused/resumed/retired/exhausted/expired, from_status NULL, to_status NOT NULL, reason_code NULL, reason NULL, evidence jsonb, as_of, actor_type, actor_id, trace_id, created_at`（`reason_code` 可空即非限额类事件可不带限额码；`to_status` 必填，每次事件都有目标状态）。

- 每次创建/调整/状态迁移追加一行；自动停用由守卫在同一事务写入 `exhausted/expired`，`actor_type=system`。
- 部分唯一索引 `uq_trial_budget_terminal_event (budget_id, to_status) WHERE event_type IN ('exhausted','expired','retired')` 兜底重复停用/重复退役事件。
- 预算状态更新用行锁/条件更新（仅 `active` 迁移），重放/重复事件不重复扣预算、不重复停用。

### 2.3 订单/成交归属与成交分片

- `oms_order` 新增 `trial_budget_id bigint NULL`、`playbook_key text NULL`、`playbook_version int NULL` + 索引 `ix_oms_order_trial_budget_id`、`ix_oms_order_account_trial_status(account_id, trial_budget_id, status)`；归属在首次落库写入后不可变（`save_order` 不覆盖归属列）。改单新单继承旧单归属；保护触发子单继承父单归属。
- `oms_trade` 新增 `realized_pnl numeric(18,2) NOT NULL DEFAULT 0`：**归属于该试验的已实现盈亏合计**（无归属=0）；账户总账的成交金额/费用/资金不变。
- `trial_budget_trade`（迁移 `20261313_trial_fills`）是试验归属分片表：`id, budget_id FK→trial_budget.id ON DELETE CASCADE, account_id, trade_id, order_id, code, side(buy/sell), qty(>0), price, amount, fee, cost_basis_removed, realized_pnl, traded_at, created_at`；唯一 `(trade_id, budget_id)`（同一成交对同一预算只记一次），索引 `(budget_id,traded_at,id)`、`(account_id,code,traded_at)`、`trade_id`。
- **成本与盈亏口径**：试验自己的持仓成本 = 试验买入 `amount + fee`（含买入费）；买入分片记全量。卖出：
  - 带 `trial_budget_id` 的卖单只能归属该预算；
  - 普通无归属卖单在账户+代码上按「各预算最早买入时间 FIFO」把卖出分给有试验未平仓数量的预算（一单可跨多个预算，数量不超各预算剩余；试验无持仓时全归普通账务）；
  - 每个分片按该预算自身剩余成本比例扣减 `cost_basis_removed = 剩余成本 × 分片数量 / 原数量`，`realized_pnl = 分片金额 − 分片费用 − cost_basis_removed`；买入分片 `realized_pnl=0`。绝不使用账户全仓 `position.cost_price`（会把非试验老仓成本混入）。
  - `oms_trade.realized_pnl` 写该成交所有归属分片 `realized_pnl` 之和；预算指标只读 `trial_budget_trade`，不依赖账户全仓均价。
- 迁移：`20261312_trial_budget`（`down_revision=20261311_trade_journal`，建预算/事件与订单归属列）→ `20261313_trial_fills`（建 `trial_budget_trade`，单 head）。两条均为本分支新增、可沿链回滚。

## 3. 执行边界（只约束，不替代风控）

- **顺序**：买单先走完既有全部风控（账户规则/白名单 → 异常暂停/异常检测 → 熔断 → 开盘权益 → agent 规则 → mandate → 买入准备检查），**之后**才校验试验预算；试验预算不通过即拒单（走既有拒单事件 `oms_order_reject` 与审计），既有风控一条不削弱。卖出/保护止损不因试验暂停/停用被拒（校验归属，不约束平仓）。
- **指标口径（缺价 fail-closed）**：已实现权益路径 = `baseline + realized_total`，未平仓按现价估值；`equity_estimate = baseline + realized + 未实现盈亏`，回撤取「已实现权益路径最差回撤」与「`peak_equity − equity_estimate`」的较大值（实现+未实现亏损都进回撤）。已配 `max_drawdown_pct` 但持仓缺现价（`drawdown_pct is None`）或已配 `max_position_pct` 但暴露不可算时，买单显式拒 `metrics_unavailable`，不跳过、不按 0 放行。
- **在途买单敞口**：指标/买入校验计入同预算未成交买单剩余数量×限价（`pending_buy_exposure` / `committed_exposure = open_exposure + pending_buy_exposure`）；`max_position_pct` 按 `open_exposure + pending_buy_exposure + amount` 判，连续挂单不叠加突破上限。`max_loss_per_trade` 按最坏 `amount + est_fee` 判。
- **拒单码**：
  - 状态/限额具体码：`strategy.trial_budget.<reason_code>`（`deadline_reached` / `daily_loss_limit` / `cumulative_loss_limit` / `drawdown_limit` / `trades_total_limit` / `trades_per_day_limit`）或 `strategy.trial_budget.paused` / `exhausted` / `expired` / `retired`；
  - 试算码：`per_trade_limit`、`position_limit`、`metrics_unavailable`；
  - 请求/归属码：`not_found`、`account_mismatch`、`agent_mismatch`、`playbook_mismatch`、`playbook_version_mismatch`。
- **自动停用只影响该试验**：`on_order_settled` / `on_trades_settled` 在撮合结算同一事务内按归属成交重算；命中 `check_limits` 或状态非 active 时条件迁移（仅 `active` → `exhausted`/`expired`），写 `reason_code`/依据/`as_of` 并追加事件；**同一事务撤销该试验全部未成交买单并正确释放冻结资金**（复用既有 `cancel_order_locked` 账务，不绕过）。账户其它未挂该预算的交易完全不受影响；停用后再来的买单拒单、在途残留买单在成交结算前 `allow_buy_settlement` fail-closed 并撤单，不会成交。
- **幂等**：指标完全由不可变成交分片 `trial_budget_trade` 重算，不维护可漂移的计数余额；部分成交/手续费/撤单/重复事件/重启/重放不会重复扣预算或重复停用（`(trade_id,budget_id)` 唯一、条件更新 + 终态事件部分唯一索引）。缺价/缺数据进 `metrics.gaps`，不伪造 0。
- **期限**：`deadline_at` 到期在下单/结算校验及查询/评价/更新/状态迁移入口惰性生效（GET/List/Evaluate/Pause/Resume/Retire/Update 均先过期再读写并提交事件）；到期后不可再改预算或复活，仍可卖出。
- **人工暂停/退役/恢复**：`pause`/`retire` 必填原因（空白返回 `strategy.trial_budget.reason_required`），同一事务撤销该试验未成交买单并释放冻结；`resume` 不重置已消耗亏损/次数（仍受原上限约束）。重复同状态幂等不重复追加事件。
- **被拒请求不产生跨单撤单（A1 第 4 轮 P2-A）**：`authorize_order` 的状态非 active 分支只撤「本次请求对应的那条在途买单」——改单经 `current_order` 传入被改的原单（该单被撤、冻结释放），下单路径尚无订单故一条都不撤；**不再按 `trial_budget_id` 批量撤同预算其它在途买单**（此前一次被拒的改单会把兄弟单一起撤掉，并随 `replace_order rejected` 审计提交）。预算整体撤单的责任始终在状态迁移入口：手动 `pause`/`retire`、自动停用 `_stop_budget`、到期 `expire_if_due`、成交前 fail-closed `allow_buy_settlement`。另：改量到已成交量的**零剩余收口**（`new_remaining=0`，只取消剩余敞口、零新增买入）不进本闸的暂停/耗尽/限额判定，试验归属随单透传（口径与策略闸一致，见 `docs/trading-engine.md` §9.4）。用例 `backend/tests/test_trading_replace_trial_close_db.py`。
- **归属的来源分两路（A1 第 6 轮 P3-3）**：新单与 `new_remaining > 0` 的改单按预算行**现值**取试验归属——`SqlTrialBudgetGuard.authorize_order` 组装 `attribution`（非买单在校验归属后也从同一处返回，`trial_budget_guard.py:540-547`）；改量的**零剩余收口**（`new_remaining == 0`）不调守卫，透传**挂单时的订单快照**（`orders.py` `replace_order` 零剩余分支）。差异是有意的：收口不涉及资金与敞口，成交归属应锚定下单那一刻所属的试验轮次，若回填预算行现值、而预算在挂单后已暂停/耗尽/停用，反而篡改历史归属。代价：挂单后预算行的打法版本若推进，收口新单的 `playbook_version` 会滞后于预算行现值——评价聚合仍以订单快照为准，两种来源都可经审计与 `trial_budget_trade` 分片回查。
- **创建幂等优先**：权限通过后先按 `(account_id, idempotency_key)` 查重放（原 key 重试不因环境变化失败），再做动态校验；并发同 key 触发唯一约束冲突时回滚重查返回同一预算（`replayed=true`，`baseline.source="account_snapshot"`）。

## 4. 评价、晋级/退役（只给建议）

`POST /api/v1/strategy/trial-budgets/{id}/evaluate` / MCP `trial_budget_evaluate`：返回 `recommendation ∈ continue / scale_up / pause / retire` 与 `suggested_adjustment`（如放大仓位建议 2× 供人工/agent 显式调整，**不自动改预算**）、`reasons[]`、`metrics`（基线权益、实现收益/期望/胜率/盈亏比/最大回撤）、`journal`（交易日志事后复盘口径与版本回退说明）、`replay`（现有盘中回放，可用时取 summary）、`cash_and_idle`、`gaps[]`。

- **默认门槛**（可由 `policy` 覆盖，见 `EvaluationPolicy`）：`min_sample=10`（范围须在 1..100，与 `journal_stats` 上限一致；超界报 `invalid_policy`；样本不足只给 `continue(sample_insufficient)`，不因单笔盈亏下结论）、`scale_min_sample=20`、`min_win_rate=0.40`、`min_expectancy_pct=0.0`、`min_profit_factor=1.2`、`max_drawdown_pct=0.15`、`retire_max_drawdown_pct=0.25`、`retire_expectancy_pct=0.0`、`retire_profit_factor=1.0`、`replay_retire_return=0.0`。`metrics` 中 `win_rate`/`drawdown_pct` 为比例（0–1），`expectancy_pct`/`realized_return_pct`/`total_return_pct` 为百分点（前端按百分点格式化，勿再 ×100）。
- **到期与评价**：评价/读详情/列表都先惰性迁移到期预算为 `expired`，评价输出 `effective_status` 反映该状态；评价本身仍只读（不改预算状态，迁移仅为到期自动动作）。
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

- `POST /trial-budgets`（创建，幂等键；先重放再动态校验）
- `GET /trial-budgets`（列表：account_id/agent_id/playbook_key/status/limit/offset；owner 传 `agent_id` 会校验归属并按其过滤，不清空过滤）
- `GET /trial-budgets/{id}`（详情：预算 + 实时 metrics + events；先惰性迁移到期）
- `PUT /trial-budgets/{id}`（仅 active/paused 可改；只改显式传入字段；`clear_fields` 显式清空可选上限/期限，不能与同字段设值并存，至少留一条上限；终态含到期 409 `not_editable`；更新+审计单事务提交）
- `POST /trial-budgets/{id}/pause` / `resume` / `retire`（pause/retire `reason` 必填且非空白；paused/retired 同事务撤销未成交试验买单，返回 `cancelled_order_ids`）
- `POST /trial-budgets/{id}/evaluate`（`policy.min_sample ≤ 100`；日志/回放只捕获领域错误进显式 gap）

MCP：`trial_budget_create / list / get / update / pause / resume / retire / evaluate`（编号 123–130，见 `docs/mcp-tools.md` §五之五）。`order_place` 可带可选 `trial_budget_id / playbook_key / playbook_version`（仅非 None 入 REST body）；`order_replace` 不接受归属参数——改单只继承原单归属，不能更换试验预算或打法（要换请撤旧单重下）。`trial_budget_update` 用显式 `clear_fields` 清空可选上限/期限（传 null 不区分省略，不以此清空）。

## 7. 不做什么

- 不新建资金池、不改本金池/账户分配/资金模型、不接真实资金。
- 不自动创建预算、不自动下单、不自动改预算（放大仓位只是建议）。
- 不惩罚亏损、不强制交易、不写死每天必须交易；不削弱任何既有风控/熔断/账户规则/T+1/板块限制。
- 不改 M0/M1 采集服务；不引入新外部服务。

## 8. 关键设计取舍

- **卖出归属为什么允许普通无归属卖单 FIFO 分给试验，而不是拒单或只认显式归属**：试验中的仓位可能被用户/agent 的普通卖出（或保护止损）卖掉；若只认显式归属，试验会留幽灵持仓、漏记已实现亏损直到 +∞ 崩掉。选择「显式归属优先；无归属卖单按账户+代码跨预算最早买入 FIFO 分配、不超过各预算未平仓数量」，既记账不漏，也不阻止风控平仓（fail-safe）。代价：同一代码多预算并存时，单笔卖出的归属由 FIFO 决定而非用户直觉；文档与 `trial_budget_trade` 分片可审计追溯。
- **成本为什么记在试验分片而不是用账户 `position.cost_price`**：账户全仓均价混入非试验老仓成本会严重错报试验盈亏（混合持仓测试里会把 −16 元亏报成 +2400 元）。代价：多一张分片表、需比例成本扣减（部分卖出按剩余数量比例，清仓才移除）与买入费进成本；但 `oms_trade`/账户账务完全不变，兼容既有对账。
- **停用为什么撤在途买单而不只是拒新单**：若不撤，停用前挂出的买单随后仍能成交、突破上限造成失控（且冻结资金被占）。在同事务调用既有 `cancel_order_locked` 释放冻结，成交结算前再以 `allow_buy_settlement` fail-closed。代价：手动 pause/retire 与自动停用都会触发订单状态变更/保护联动/事件，需要锁序与幂等测试；卖出与保护止损不受影响。**边界（A1 第 4 轮 P2-A）**：这条「撤全部」只挂在状态迁移入口；一次被拒的新单/改单请求不做预算级批量撤单（改单只撤本次那张、下单一条都不撤），否则客户端重试或收口请求会造成用户没要求的跨单撤销。
- **峰值/回撤为什么用「已实现权益路径 + 当前估值（含未实现）」且缺价 fail-closed**：只用已实现会漏掉浮亏拖累；只用当前会丢历史峰值。代价：缺 mark 时无法求值，明确拒单 `metrics_unavailable` 而不是按 0 放行（可能暂时阻塞新试验买单，但不会伪造风控通过）。
- **创建幂等为什么先查 key 再动态校验**：同一 key 首次成功后环境（账户缺价、版本、期限）可能变化；先重放保证客户端重试稳定拿到同一预算。并发同 key 唯一约束冲突时回滚重查返回 replay，避免 500。
- **评价为什么只给建议、不自动改预算/不强制交易**：试验预算的目的是让「不博弈」的代价可见而不是惩罚；放大仓位（suggested_adjustment）需显式人工/agent 操作，避免单笔波动或评价噪声直接放大风险。
