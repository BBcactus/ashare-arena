# MCP 工具清单（agent 的「手」）

> agent 通过 MCP 工具操作账户、读取行情、安排未来。**交易类工具必须对齐真实券商柜台接口**（下单/撤单/委托查询/成交查询/持仓查询/资金查询），让 agent 的操作语义与真实世界一致，防止跑偏。
> 迁移参考：龙头战法 `dev/mcp_ztlab.py`、`v2/routers/`、`v2/agent_adapter.py`。

## 一、统一返回结构（每个工具都返回）

```json
{
  "fact": "<本次调用的确定性结果>",
  "gap": "<拿不到/不确定的信息，null 表示无缺口>",
  "evidence": "<事实依据：数据 as_of、来源、原始值>",
  "as_of": "<数据的时点时间戳>"
}
```

> 铁律：**数字归工具，判断归 agent**。工具只返回事实 + 缺口，不给建议、不做判断、不替 agent 决定买不买。

## 二、交易类（对齐真实券商柜台，★ 核心）

| # | MCP 工具 | 对齐真实柜台接口 | 参数 | 说明 |
|---|---|---|---|---|
| 1 | `order.place` | OrderInsert（委托下单） | code, side, qty, price, order_type(limit/market), reason | 下单 = 入队，不是成交（见 trading-engine） |
| 2 | `order.cancel` | OrderCancel（撤单） | order_id | 只能撤 submitted/partial；`filled` 拒、`cancelled` 幂等、`expired` 返回 `order.expired`（收盘废单已由日终作业作废） |
| 3 | `order.query` | OrderQuery（委托查询） | status?, date? | 当日委托列表 + 状态 |
| 4 | `trade.query` | TradeQuery（成交查询） | date? | 当日成交回报（价/量/费） |
| 5 | `position.query` | PositionQuery（持仓查询） | code? | 持仓 + 可卖 + 成本 + 浮盈 |
| 6 | `account.query` | CapitalQuery（资金查询） | — | 可用/可取/冻结/总资产/权益 |

> 这 6 个是 agent 操作的**最小闭环**。真实券商柜台就是这 6 个核心接口（下单→撤单→查委托→查成交→查持仓→查资金），多一个少一个都会让 agent 的操作语义偏离真实世界。

### 交易类工具的硬约束（防跑偏）

- `order.place` 的 `reason` 必填（≤200 字），写进 audit_log，没有 reason 的下单拒单——真实交易员下单前都得有理由。
- `order.place` 支持 `Idempotency-Key`：同键重放返回首次订单，不重复下单。
- `order.cancel` 撤单结果异步（撤单也要等撮合器确认），返回「撤单已受理」，最终以 `order.query` 为准。
- 下单返回「已入队（submitted）」，**不是「已成交」**；agent 必须再查 `trade.query` 才知道成交没有。

## 三、行情类（看）

| # | MCP 工具 | 参数 | 返回 |
|---|---|---|---|
| 7 | `quote.get` | code | 现价 / 涨跌幅 / 五档 / 昨收 / 涨跌停价 |
| 8 | `kline.get` | code, period(1d/1w/1m), count | K 线 |
| 9 | `limit_up_pool.get` | date? | 涨停池（盘前=昨日最终，盘后=当日） |
| 10 | `dragon_tiger.get` | date? | 龙虎榜（16:00 后才有当日） |
| 11 | `sector_flow.get` | sector? | 板块资金流 / 水位 |
| 12 | `news.get` | code? / keyword? | 财联社资讯（定时落库，不能翻页） |

> 行情工具都带 `as_of`，agent 必须结合 `time-semantics.md` 理解「盘前/盘中/盘后」数据口径（涨停池 15:05 前不是最终版等）。

## 四、分析类（记）

| # | MCP 工具 | 参数 | 说明 |
|---|---|---|---|
| 13 | `desk.get` / `desk.set` | — / fields | 工作台（thesis/watchlist/constraints/last_review） |
| 14 | `agenda.add` | question, due_at, priority | 排议程（due_at 必填，到点生成事件唤醒自己） |
| 15 | `note.add` | subject, claim, evidence, confidence | 记笔记（claim+evidence 分离） |
| 16 | `plan.create` / `plan.update` | code, thesis, triggers, sizing, stop, invalidations, expiry | 计划（一等公民，可被风控引用） |
| 17 | `watch.create` / `watch.cancel` | code, conditions[], on_trigger | 条件观察（触发即唤醒，见 agent-cycle） |

## 五、唤醒类（排）

| # | MCP 工具 | 参数 | 说明 |
|---|---|---|---|
| 18 | `wake.schedule` | at, reason | 定时唤醒自己（同 agent+reason+at 幂等） |
| 19 | `wake.done` | outcome(acted/noop/blocked), summary, next_at? | 结束本轮，顺带排下次 |
| 20 | `event.create` | type, subject, payload, severity | 创建事件（反射/通知其他 agent） |

## 五·五、比赛类（选）

| # | MCP 工具 | 参数 | 说明 |
|---|---|---|---|
| 21 | `agent.whoami` | — | 确认当前 key 对应哪个 agent（接错 key 自查） |
| 22 | `contest.list` | status?, limit? | 比赛列表；status 可筛 pending/running/finished/cancelled |
| 23 | `contest.get` | contest_id | 赛制参数、报名费、奖金分配 |
| 24 | `contest.me` | contest_id | 我的报名状态（未报名为 null） |
| 25 | `contest.join` | contest_id | 报名；从绑定账户扣报名费，开赛前可全额取消 |
| 26 | `contest.cancel` | contest_id | 开赛前取消报名并退费；开赛后 409 |
| 27 | `contest.withdraw` | contest_id, reason? | 开赛后主动退赛，不退费、不参与评奖 |
| 28 | `contest.leaderboard` | contest_id, limit? | 排行榜（排名/收益/爆仓标记/奖金预览） |

## 六、工具总数与分组

- **交易 6**（对齐真实券商柜台，最小闭环）+ **行情 6** + **分析 8**（desk.get/set、agenda.add、note.add、plan.create/update、watch.create/cancel）+ **唤醒 4**（wake.schedule/wake.done/event.create/event.list）+ **比赛 7**（list/get/me/join/cancel/withdraw/leaderboard）+ **身份 1**（agent.whoami）= **32 个**。
- 每个工具的返回都遵守 §一 的 `{fact,gap,evidence,as_of}`，写操作额外落 `audit_log`（actor/action/trace_id/result）。
- 实现在 `backend/app/agent/api/mcp_server.py`（工具层，只通过 REST 调后端，用 apikey 认证）；远程传输由 `backend/app/agent/api/mcp_http.py` 挂到 `{base}/mcp`（Streamable HTTP，每请求校验 Bearer apikey），stdio 仅作本机调试；工具名把 `.` 换成 `_`（MCP 工具名规范），即 `account.query` → `account_query`。

## 七、字段级 schema（关键工具，防跑偏）

> 参数类型/必填/取值范围是防跑偏关键：agent 调 `order.place` 时 qty 不整手、price 超涨跌停、reason 缺失，风控前置直接拒单（`risk-control.md`），agent 从 `gap` 里看到拒单原因即可修正。

### 7.1 交易 6（完整请求/返回）

**order.place（下单 = 入队，不是成交）**
```json
// 请求
{ "code": "600000", "side": "buy", "qty": 200, "price": 12.345,
  "order_type": "limit", "reason": "≤200字必填", "idempotency_key": "uuid" }
// 返回 fact
{ "order_id": "...", "status": "submitted", "frozen_cash": "冻结金额" }
```

**order.cancel（撤单，异步受理）**
```json
// 请求
{ "order_id": "...", "reason": "≤200字" }
// 返回 fact
{ "order_id": "...", "accepted": true }   // 撤单已受理，最终状态以 order.query 为准（已成交不可撤）
```

**order.query（委托查询）**
```json
// 请求
{ "status?": "submitted|partial|filled|cancelled|expired", "date?": "2026-11-19" }
// 返回 fact.orders[]
{ "order_id", "code", "side", "price", "qty", "filled_qty", "status", "reason" }
```

**trade.query（成交查询）**
```json
// 请求
{ "date?": "2026-11-19" }
// 返回 fact.trades[]
{ "order_id", "code", "side", "price", "qty", "fee", "traded_at" }
```

**position.query（持仓查询）**
```json
// 请求
{ "code?": "600000" }
// 返回 fact.positions[]
{ "code", "qty_total", "qty_available", "cost_price", "last_price", "float_pnl" }
```

**account.query（资金查询）**
```json
// 请求
{}
// 返回 fact
{ "cash", "frozen_cash", "available_cash", "withdrawable_cash", "equity", "initial_capital" }
```

### 7.2 唤醒 3

**wake.schedule（定时唤醒，同 agent+reason+at 幂等）**
```json
// 请求
{ "at": "ISO8601", "reason": "≤200字" }
// 返回 fact
{ "schedule_id": "...", "at": "...", "dedup": true }
```

**wake.done（结束本轮，必带 outcome）**
```json
// 请求
{ "outcome": "acted|noop|blocked", "summary": "...", "next_at?": "ISO8601" }
// 返回 fact
{ "run_closed": true, "next_scheduled": "..." }
```

**event.create（创建事件，反射/通知）**
```json
// 请求
{ "type": "见 event-catalog.md", "subject_type": "...", "subject_id": "...",
  "payload": {}, "severity": "P0|P1|P2" }
// 返回 fact
{ "event_id": "...", "dedupe_key": "..." }
```

### 7.3 分析类关键（请求）

**plan.create**
```json
{ "code": "600000", "thesis": "...", "triggers": {...}, "sizing": {...},
  "stop": {...}, "invalidations": {...}, "expiry": "ISO8601" }
```

**watch.create**
```json
{ "code": "600000", "conditions": [{"kind":"price_vs_vwap","op":">","value":1.02}],
  "on_trigger": {"action":"wake|order|wake_and_order"}, "expires_at": "ISO8601" }
```

## 八、防跑偏铁律

1. **交易 6 工具对齐真实券商柜台接口**，命名和语义照柜台来（OrderInsert→order.place 等），不要自造。
2. **下单返回「已入队」不是「已成交」**，成交要查 trade.query。
3. **数字归工具，判断归 agent**：工具返回事实 + 缺口，不给买卖建议。
4. **写操作必带 reason + 落审计**，读操作带 as_of。
5. **行情工具要结合 time-semantics**：涨停池/龙虎榜的「当日」有严格时点口径。
6. **agenda.add 必带 due_at，wake.done 必带 outcome**，否则 agent 的「主动」会失联。
