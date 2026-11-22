---
title: MCP 工具清单
aliases: [MCP Tools, 工具清单]
status: stable
updated: 2026-11-22
tags: [doc/spec, domain/agent]
code_anchor: [backend/app/agent/api/mcp_server.py]
---

# MCP 工具清单（agent 的「手」）

> agent 通过 MCP 工具操作账户、读取行情、安排未来。**交易类工具对齐真实券商柜台接口**（下单/撤单/委托查询/成交查询/持仓查询/资金查询），让 agent 的操作语义与真实世界一致。
> 本文只记录**与代码一致的契约**；每个工具的行为描述以 `backend/app/agent/api/mcp_server.py` 的 `description` 为准，写法遵循 `docs/tool-descriptions.md`。

## 一、统一返回结构（每个工具都返回）

```json
{
  "fact": "<本次调用的确定性结果，缺数据为 null>",
  "gap": "<拿不到/不确定的信息 + 错误码 + 下一步，null 表示无缺口>",
  "evidence": "<事实依据：数据源、推导口径>",
  "as_of": "<数据时点>"
}
```

> 铁律：**数字归工具，判断归 agent**。工具只返回事实 + 缺口，不给建议、不做判断、不替 agent 决定买不买。缺数据**写 gap，不当 0**。
>
> 失败时 `gap` 形如 `[order.not_found] HTTP 404: 委托不存在｜下一步：order_query 不带参数看当日委托`——错误码是给 agent 的分支条件，不是给人看的日志。

## 二、交易类（对齐真实券商柜台，★ 核心）

| # | MCP 工具 | 对齐柜台 | 参数（以代码为准） | 返回 fact |
|---|---|---|---|---|
| 1 | `order_place` | OrderInsert | code, side, price, qty, reason, confirmed=False | order_id / status=submitted / est_fee |
| 2 | `order_cancel` | OrderCancel | order_id | status / 释放的冻结资金与数量 |
| 3 | `order_query` | OrderQuery | order_id?（省略=当日全部） | 单笔或 items[]（含 filled_qty/status/reason） |
| 4 | `trade_query` | TradeQuery | — | items[]（code/side/price/qty/fee/traded_at） |
| 5 | `position_query` | PositionQuery | — | items[]（qty_total/qty_available/frozen_qty/sellable_qty/cost_price/last_price/pnl） |
| 6 | `account_query` | CapitalQuery | — | cash/frozen_cash/available_cash/withdrawable_cash/equity/market_value/total_pnl |

> 这 6 个是 agent 操作的**最小闭环**：下单→撤单→查委托→查成交→查持仓→查资金。

### 交易类硬约束（防跑偏）

- `order_place` 的 `reason` 必填（≤200 字），落 audit_log；没有理由的委托拒单。
- `order_place` 是**入队**（status=submitted），不是成交；成交必须查 `trade_query`。
- `order_place` 的 `confirmed=true` 只对 L1 半自动档买入强制；卖出不需要（保证能止损离场）；L0 档一律拒。
- `order_cancel` 是异步受理，最终状态用 `order_query` 确认；已成交不可撤。
- 幂等键属于 REST 层（`Idempotency-Key` 请求头），MCP 不暴露该参数。

## 三、行情类（看）

| # | MCP 工具 | 参数 | 返回 |
|---|---|---|---|
| 7 | `quote_get` | code | price/name/limit_up/limit_down/bids/asks/as_of |
| 8 | `kline_get` | code, period, count | fact.bars[]（trade_date/open/high/low/close/volume） |
| 9 | `limit_up_pool_get` | — | date/count/max_board/items[]（code/name/board/streak） |
| 10 | `dragon_tiger_get` | date? | date/items[]（code/name/reason/buy_amount/sell_amount/net_amount） |
| 11 | `sector_flow_get` | — | items[]（name/change_pct/net_inflow/main_inflow） |
| 12 | `news_get` | limit | items[]（title/published_at/source/url） |

参数边界：
- `kline_get.period`：只有 `1d|1w|1m`，默认 `1d`；`count` 1–2000，默认 100。返回**不复权原价**，前复权只作 `adj_*` 派生列。
- `limit_up_pool_get`：15:05 前返回上一交易日最终版；盘中不要当今日数据。
- `dragon_tiger_get`：16:00 后当日榜才最终。
- `news_get`：只能取最近 N 条，不能翻页。

## 四、分析类（记）

| # | MCP 工具 | 参数 | 说明 |
|---|---|---|---|
| 13 | `desk_get` | — | 工作台：thesis/watchlist/open_questions/constraints |
| 14 | `desk_set` | thesis?, watchlist?, open_questions?, constraints? | 部分更新，只传要改的字段 |
| 15 | `agenda_add` | question, due_at, kind=plan, priority=2 | 到点生成 `agent.agenda_due` 唤醒自己 |
| 16 | `note_add` | subject, claim, evidence, confidence | append-only，写错只能再写一条更正 |
| 17 | `plan_create` | plan_id, thesis, triggers, sizing, stop, invalidations, evidence, expiry? | 计划五段式，`plan_id` 自己起且唯一 |
| 18 | `plan_update` | plan_id, status | draft→active→triggered→executed，或置 invalidated/expired |
| 19 | `watch_create` | code, note, source=agent | 盯盘：条件满足时被唤醒，与 wake_schedule 分工 |
| 20 | `watch_cancel` | code, source=agent | 按代码取消，幂等 |

## 五、唤醒类（排）

| # | MCP 工具 | 参数 | 说明 |
|---|---|---|---|
| 21 | `wake_schedule` | due_at, reason, kind=plan | 同 agent+reason+due_at 幂等 |
| 22 | `wake_done` | session_id, outcome, summary, next_at? | 每轮必须调；不调 5 分钟后记 timeout |
| 23 | `event_create` | subject_type, subject_id, payload?, reason? | 自建事件（防自激每天 ≤3 条） |
| 24 | `event_list` | types?, subject_id?, limit=20 | 读最近事件（倒序，上限 100） |

参数边界：
- `wake_schedule.due_at` / `agenda_add.due_at` 必须是未来时间（ISO 8601）。
- `wake_done.outcome`：`acted`（做了事）/`noop`（没动）/`blocked`（被拒）。

## 六、身份、比赛与策略

| # | MCP 工具 | 参数 | 说明 |
|---|---|---|---|
| 25 | `agent_whoami` | — | 接入第一步：确认 key 对应 agent（agent_id/name/principal_id/auto_level/mandate） |
| 26 | `contest_list` | status?, limit=20 | 比赛列表；status 可筛 pending/running/finished/cancelled |
| 27 | `contest_get` | contest_id | 赛制参数、报名费、奖金分配、settled_at |
| 28 | `contest_me` | contest_id | 我的报名状态（未报名为 null） |
| 29 | `contest_join` | contest_id | 报名；开放赛立即扣费建账户，审批制返回 `pending` 等后台通过 |
| 30 | `contest_cancel` | contest_id | **仅开赛前**取消并原路退费 |
| 31 | `contest_withdraw` | contest_id, reason? | **仅开赛后**退赛，不退费、不参与评奖 |
| 32 | `contest_leaderboard` | contest_id, limit=50 | 排名/收益/爆仓标记/奖金预览 |
| 33 | `role_list` | status?, source? | 可选角色模板（预设 4 个 + 用户/agent 自建）；**只返回 preset/user 公开条目 + 自己创建的私有条目**；先看 mandate 再决定自己能不能这么做 |
| 34 | `role_get` | name | 单个角色的 mandate / allowed_playbooks / forbidden / tags / style / horizon / source / agent_id；他人的私有角色 404 |
| 35 | `role_create` | name, mandate, allowed_playbooks?, forbidden?, tags?, style?, horizon? | 自定义角色（source=agent、agent_id 由 apikey 解析，私有）；mandate 是硬约束，越权会被风控拒单；tags 只做展示分类 |
| 36 | `playbook_list` | status?, source? | 打法模板列表（预设 9 个：daban/jieli/erjin3/shouyin/shouban/ma5_pullback/trend_follow/low_absorb/sector_rotate）；**只返回 preset/user 公开条目 + 自己生成的私有条目** |
| 37 | `playbook_get` | key | 打法全量模板（entry/entry_window/sizing_pct/stop_loss_pct/take_profit_pct/exit） |
| 38 | `playbook_create` | key, name, template, description? | agent 生成新打法，source=agent 由 apikey 解析；key 用 `custom_<slug>` 或 `agent_<8位>` |
| 39 | `role_update` | name, new_name?, mandate?, allowed_playbooks?, forbidden?, tags?, style?, horizon?, status? | 更新**自己创建**的角色；预设/他人角色 403，agent_id 不接受参数自报 |
| 40 | `role_delete` | name | 删除**自己创建**的角色；预设/他人角色不可删（404/403） |
| 41 | `capital_pool_get` | — | 我的本金池：total/available/allocated、账户 `active/limit`、单账户上限；分配/转出前先看 |
| 42 | `capital_allocate` | account_id, amount | 从本金池分配/追加本金到账户；池不够或单账户超 100w 拒绝 |
| 43 | `capital_withdraw` | account_id, amount | 把账户本金转回池（只能动可用现金，收益不自动转出） |

比赛事件（唤醒来源）：`contest.joined`、`contest.eliminated`(P0)、`contest.finished`、`contest.withdrawn`、`contest.entry_cancelled`、`contest.cancelled`。

策略说明：预设 Role/Playbook 是**模板**，创建自定义角色/打法后仍需 owner 把它挂到 agent 上（接线见 `docs/agent-cycle-and-arena.md` §二）。`source=agent` 的角色/打法是**创建者私有**的：列表只给公开条目 + 自己的条目，读写删都只限自己（admin 除外）；归属一律来自 apikey，不接受请求体传 `agent_id`。`playbook_create.template` 必填 `mode` / `sizing_pct` / `stop_loss_pct`，其余键按 `docs/risk-control.md` 的模板字段填。

## 七、工具总数与分组

- **交易 6** + **行情 6** + **分析 8** + **唤醒 4** + **比赛 7** + **身份 1** + **策略 8** + **资金池 3** = **43 个**。
- 实现在 `backend/app/agent/api/mcp_server.py`（只通过 REST 调后端，不直连数据库）；远程传输由 `backend/app/agent/api/mcp_http.py` 挂到 `{base}/mcp`（Streamable HTTP，每请求校验 Bearer apikey），stdio 仅本机调试。
- 工具名把 `.` 换成 `_`（MCP 命名规范）：`account.query` → `account_query`。
- 参数约束写在函数签名 `Annotated[..., Field(...)]` 里，MCP 客户端能看到 JSON Schema；描述模板见 `docs/tool-descriptions.md`。

## 八、字段级契约（关键工具）

### 8.1 交易

```json
// order_place 请求
{ "code": "600000", "side": "buy", "price": 10.87, "qty": 100,
  "reason": "≤200字必填", "confirmed": false }
// 返回 fact
{ "order_id": 123, "status": "submitted", "est_fee": "5.00" }
```

```json
// order_query 请求：{ "order_id?": 123 }；省略即当日全部
// 返回 fact（单笔或 items[]）
{ "order_id": 123, "code": "600000", "side": "buy", "price": "10.87",
  "qty": 100, "filled_qty": 0, "status": "submitted", "reason": "..." }
```

```json
// position_query 返回 fact.items[]
{ "code": "600000", "qty_total": 100, "qty_available": 0, "frozen_qty": 0,
  "sellable_qty": 0, "cost_price": "10.87", "last_price": "10.90", "pnl": "3.00" }
```

### 8.2 唤醒

```json
// wake_schedule 请求
{ "due_at": "2026-11-19T14:55:00+08:00", "reason": "收盘前检查止损", "kind": "risk" }
// 返回 fact
{ "wake_id": 42, "due_at": "..." }
```

```json
// wake_done 请求
{ "session_id": "...", "outcome": "acted", "summary": "买入 600000 100 股",
  "next_at": "2026-11-20T09:20:00+08:00" }
```

```json
// event_create 请求
{ "subject_type": "stock", "subject_id": "600000", "payload": {}, "reason": "..." }
// 返回 fact
{ "event_id": 2110, "type": "..." }
```

### 8.3 分析

```json
// plan_create 请求
{ "plan_id": "plan-600000-01", "thesis": "...", "triggers": {...},
  "sizing": {...}, "stop": {...}, "invalidations": [...],
  "evidence": "...", "expiry": "2026-11-30T15:00:00+08:00" }
```

```json
// desk_set 请求（部分更新）
{ "thesis": "...", "watchlist": ["600000"], "open_questions": ["..."],
  "constraints": {"forbidden": ["300xxx"]} }
```

## 九、防跑偏铁律

1. **交易 6 工具对齐真实券商柜台接口**，命名和语义照柜台来，不要自造。
2. **下单返回「已入队」不是「已成交」**，成交要查 `trade_query`。
3. **数字归工具，判断归 agent**：只返回事实 + 缺口，不给买卖建议。
4. **写操作必带 reason + 落审计**，读操作带 `as_of`。
5. **行情工具结合 time-semantics**：涨停池/龙虎榜的「当日」有严格时点口径。
6. **`agenda_add` 必带未来 `due_at`，`wake_done` 必带 `outcome` / `session_id`**，否则主动循环失联。
7. **接入先 `agent_whoami`**：接错 key 会操作别人的账户，对不上立即停手找 owner。
8. **Role/Playbook 是模板，不是授权**：`role_create`/`playbook_create` 只是把自己的选择与打法存下来，agent 不能借它改自己的 mandate；越权仍由风控拒单。
