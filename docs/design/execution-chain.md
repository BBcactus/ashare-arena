---
title: 执行链设计（原生止损 / 条件单 / 改单 / 状态机 / 自成交）
aliases: [Execution Chain Design, 执行链设计, 原生止损, 条件单设计]
status: draft
updated: 2026-12-15
tags: [doc/design, domain/trading, domain/risk, domain/events]
code_anchor: [backend/app/trading/application/orders.py, backend/app/trading/application/matching.py, backend/app/trading/application/events.py, backend/app/trading/domain/matching.py, backend/app/trading/domain/models.py, backend/app/trading/domain/ports.py, backend/app/trading/infrastructure/models.py, backend/app/agent/api/mcp_server.py]
---

# 执行链设计

> 现状调研见 [`execution-chain-research.md`](execution-chain-research.md)。本文只做设计，不含实现代码；所有表名/字段/事件/工具名都是**拟新增**，实现时必须同步 `docs/data-model.md`、`docs/event-catalog.md`、`docs/mcp-tools.md`、`docs/api-reference.md`，本次不改这些契约文件。
>
> 排序原则：**保命优先**。先让「仓位在 agent 睡着时也有服务端保护」，再谈条件单、改单、拒因、熔断、自成交。

## 0. 结论先行

| 顺序 | 能力 | 为什么排这里 | 依赖 |
|---|---|---|---|
| **P0** | **S1 原生止损/止盈（OCO）** | 当前唯一「agent 不醒就没人砍仓」的断点；跳空时提醒链延迟不可控 | 无（可独立落地） |
| P1 | S2 条件单 | 与 S1 共用触发引擎，S1 落地后增量很小；没有它 agent 只能轮询 | S1 的 trigger 表/引擎/子单路径 |
| P1 | S3 改单 replace / cancel_all | 改价不再「撤+重下」留保护空窗；批量撤在极端行情保命 | 无（API 层） |
| P1 | S4 状态机补全 + `order_triggered` 事件 | S1/S2 的触发事实必须可订阅；不加状态，只补一个事件 | S1（事件在触发点产生） |
| P2 | S5 拒因结构化 | 让 agent 知道「为什么被拒、改什么」，减少原样重试 | 无（但 S1/S2 的拒因也靠它） |
| P2 | S6 breakers 完整枚举 + 解除路径 | 保护失败、自成交要有暂停落点；处理 `freeze_all` 文档漂移 | S1（保护失败）、S7（自成交） |
| P2 | S7 自成交保护 | 多账户/多 agent 同台前必须；单账户阶段可先 monitor | 无 |

**一句话架构**：新增一个 `trading` 域内的**触发引擎**，挂在 `OrderMatcher` 每轮开头；触发后**只调用现有 `place_order`** 下子单；保护单/条件单的状态存 `oms_order_trigger`，事件只新增 `trading.order_triggered`，熔断复用 `risk_breaker` + `risk.anomaly_pause`。

## 1. 目标、非目标与原则

### 1.1 目标

1. 买入成交后可绑定服务端原生止损/止盈（OCO），不依赖 agent 唤醒。
2. 支持当日有效的条件单（价格/涨幅/封单量/时刻 → 限价/对手价/本方最优/远端限价）。
3. 支持原子改单与批量撤单，消除「撤+重下」的保护空窗。
4. 触发事实可订阅；拒因结构化；熔断枚举完整；自成交有保护。
5. 每片可独立开关、独立回滚、独立验收；不改变现有撮合/账务语义。

### 1.2 非目标

- **不做**平台内订单互相撮合（本平台只吃外部盘口；自成交保护不是撮合内对敲检测）。
- **不做**移动止损/追踪止损（第一版只做固定价格/固定百分比；trailing 另开设计）。
- **不做**跨交易日条件单（条件单当日有效；OCO 例外，见 S1）。
- **不做**盘前/集合竞价触发下单（价格未定，触发引擎只在连续竞价 09:30–11:30、13:00–14:57 执行动作）。
- **不把**止损提醒改成自动砍仓：`risk.stop_loss` 提醒链保留；原生 OCO 是下单时**显式绑定**的独立能力。

### 1.3 设计原则

1. **执行归风控，不归触发引擎**：触发引擎只负责「条件是否满足 + 触发哪条动作」，真正的下单校验、冻结、风控仍在 `place_order`。引擎里不写 `oms_order`、不碰 ledger。
2. **单一执行路径**：保护单子单、条件单子单、改单后的新单，全部走 `PlaceOrderCommand` / `place_order`；不允许第二条「快速下单」捷径。
3. **复用优先**：能复用的事件/表/锁/解冻逻辑不新建。只新增 `oms_order_trigger`、`oms_order_reject` 两张表和 `order_triggered` 一个事件。
4. **失败可见**：触发失败、保护失败、子单被拒都要有事件/查询/熔断，不静默。
5. **可回滚**：每片一个开关；关掉开关后行为与现状完全一致；迁移只加不改。
6. **交易时段安全**：改撮合/风控核心的发布只在非交易时段；盘中只允许关开关，不允许上新代码（详见 §11）。

## 2. 领域归属与模块图

### 2.1 归属

| 能力 | 归属域 | 层 | 理由 |
|---|---|---|---|
| 触发单实体/状态/条件判定/动作定价 | `trading` | `domain` | 纯业务、零框架；与撮合规则同域，避免跨域依赖 |
| 触发引擎（评估/认领/下子单/对账） | `trading` | `application` | 编排用例；调用 `place_order` 和 repo |
| 触发单表/拒单表/仓储 | `trading` | `infrastructure` | 实现 `TradingRepository` 端口 |
| 交易工具（`protect`/条件单/改单/批量撤） | `agent`（MCP）+ `trading`（REST） | `api` | MCP 只做参数透传，不写业务判断 |
| `order_triggered` 事件注册/订阅 | `shared/events` | `domain` | 事件目录唯一事实源 |
| `risk.stop_loss`/`take_profit` 提醒 | `system` | `application` | 保留现状；不因原生 OCO 而删除（双保险） |
| 保护失败/自成交熔断 | `trading` | `application` + `domain` | 与现有 `risk_breaker` 同域 |

**为什么放 `trading` 而不是 `strategy`**：`strategy` 的 Plan 是「策略意图/计划」，回答「这只票为什么买、什么条件下关注」；触发单是**委托级执行指令**，有账户、数量、价格、冻结、成交流水。两者生命周期和账务语义不同。第一版不把 Plan 接进执行链，避免把「意图」和「委托」搅在一起；将来若要「Plan 触发后自动建条件单」，由 `strategy` 发事件、`agent` 决定是否调用 `order_place(trigger=...)`，而不是 `trading` 反向依赖 `strategy`。

### 2.2 模块图

```
backend/app/trading/
├── domain/
│   ├── trigger.py            # 新增：TriggerSpec / ActionSpec / TriggerStatus / evaluate()
│   ├── price_band.py         # 新增：effective_band()（涨跌停 ∩ 笼子，唯一事实源）
│   ├── models.py             # 改：Order 增 origin/parent_trigger_id/replaces_order_id/priority
│   ├── ports.py              # 改：trigger/rejection 仓储端口
│   └── rejections.py         # 改：Rejection/PriceBand/Counter + scope_of 扩展
├── application/
│   ├── trigger_engine.py     # 新增：评估/认领/触发/对账（被 OrderMatcher 调用）
│   ├── protection.py         # 新增：OCO 绑定/激活/缩减/取消
│   ├── orders.py             # 改：PlaceOrderCommand 增 origin/protect；replace/cancel_all；拒因汇聚
│   ├── matching.py           # 改：_run_once 开头调用 trigger_engine；_settle 调 protection 对账
│   ├── events.py             # 改：order_triggered；order_* payload 增 origin/parent_trigger_id/rejection
│   ├── breaker.py            # 改：protection_failed/self_trade 置位
│   └── self_trade.py         # 新增：重复/冲突委托 + principal wash
├── infrastructure/
│   ├── models.py             # 改：OmsOrderTrigger / OmsOrderReject；OmsOrder/RiskBreaker 加列
│   ├── sql_repository.py     # 改：trigger/rejection CRUD、principal 成交查询
│   └── container.py          # 改：注入 TriggerEngine/ProtectionService/SelfTradeGuard
└── api/
    └── routes.py             # 改：protect、trigger、replace、cancel-all、rejections 查询

backend/app/agent/api/mcp_server.py   # 改：order_place(protect)、order_trigger_place/order_replace/order_cancel_all、_request 保留 detail
backend/app/shared/events/domain/catalog.py  # 改（实现时）：注册 trading.order_triggered
frontend/src/lib/event-catalog.ts / labels.ts # 改（实现时）：事件标签/筛选
```

### 2.3 不新增的模块

- 不新建 `execution` 领域：执行链属于 `trading` 限界上下文，跨域拆分只会制造分布式事务。
- 不新建消息队列：触发评估与撮合同进程、同 3 秒节拍；状态全在 DB，重启可恢复。
- 不新建 `order` 表：复用 `oms_order`，只加来源/父触发/替换链字段；触发单是另一张表，不是订单的一种状态。

## 3. 统一执行模型

### 3.1 三种「执行者」

| 类型 | 产生方式 | 何时变成订单 | 生命周期 |
|---|---|---|---|
| 即时委托 | `order_place` 无 `trigger`/`protect` | 立即入队 | 当日有效，15:05 未成交转 `expired` |
| 保护单（OCO） | `order_place(protect=...)` | 买入成交后 arm；条件满足时下卖单 | 跨日直到持仓清零/人工取消 |
| 条件单 | `order_trigger_place(...)` | 条件满足时下买/卖单 | 当日有效，15:00 到期 |

三者最终都落到 `oms_order`；保护单/条件单只是「未来某时刻调用 `place_order` 的意图」。

### 3.2 触发引擎的位置

```
OrderMatcher._run_once(now)
  ├─ if not in_session: return
  ├─ roll_t1(now)
  ├─ TriggerEngine.run_once(now)      # ← 新增：先评估/触发，子单本轮可被扫到
  ├─ list_open_orders(limit=50)
  ├─ for each order: _apply(...)      # 现有撮合
  └─ summary
```

**为什么挂在 matcher 里，而不是独立 scheduler**：

- 共用 `_in_session` 守卫（交易日 + 连续竞价/开盘集合竞价），不会出现「撮合停了触发还在跑」；
- 共用 3 秒节拍，保护延迟上限可预期；
- 不需要第二个进程/第二把锁；触发状态全在 DB，重启恢复；
- 触发在撮合前执行，子单能在同一轮被扫到，减少一个周期延迟。

**代价**：matcher 单轮变长；若一轮 > 2 秒，触发评估会被拖慢。S1 先在 `summary` 里记 `trigger_scan_ms`/`trigger_fire_ms`，超过阈值再拆独立任务（见 §14 风险 R1）。

### 3.3 统一闸门矩阵（核心）

`place_order` 增加 `origin` 字段，取值：

| origin | 谁产生 | 说明 |
|---|---|---|
| `agent` | agent 直接下单 | 现状 |
| `risk_trigger` | OCO/条件单触发的保护子单 | 卖出为主；必须绕过「agent 权限类」闸门 |
| `conditional` | 条件单触发的子单 | 买/卖；仍受 agent 权限与额度约束 |
| `replace` | 改单产生的新单 | 等价于 agent 新单，但保留累计成交 |
| `admin` | 管理员/脚本 | 现状脚本路径 |
| `liquidation` | 退赛/结算 | 现状 `liquidation.py` |

**Arm-time（创建触发单时）与 fire-time（子单入队时）分开校验**：

| 闸门 | agent 即时单 | OCO arm | 条件单 arm | `risk_trigger` 子单 | `conditional` 子单 | replace | cancel / cancel_all |
|---|---|---|---|---|---|---|---|
| 角色闸门 | ✅ | ✅（买入时） | ✅ | ⛔ 跳过 | ✅ | ✅ | ⛔ |
| 比赛闸门 | ✅ | ✅（买入时） | ✅ | ⛔ 跳过（结算中允许减仓） | ✅ | ✅ | ⛔ |
| kill_switch | ✅ | ✅ | ✅ | ✅（现状全拦） | ✅ | ✅ | ⛔（撤单放行） |
| held autoexec | ✅ | ✅（买入时） | ✅ | ⛔ 跳过 | ✅ | ✅ | ⛔ |
| held 时段 | ✅ | ✅（买入时） | ✅ | ⛔ 跳过（引擎只在连续竞价跑） | ✅ | ✅ | ⛔ |
| auto_level | ✅ | ✅（买入时） | ✅ | ⛔ 跳过 | ✅ | ✅ | ⛔ |
| qty/price/申报单位 | ✅ | ✅（保护数量） | ✅ | ✅ | ✅ | ✅ | ⛔ |
| 行情新鲜度 | ✅ | ✅（算触发价） | ✅ | ✅ | ✅ | ✅ | ⛔ |
| 涨跌停/笼子 | ✅ | ✅（触发价） | ✅ | ✅ | ✅ | ✅ | ⛔ |
| 资金/持仓 | ✅ | ✅（保护总量） | ✅ | ✅（卖出可卖量） | ✅ | ✅（差额冻结） | ⛔ |
| 账户规则（板块/打法） | ✅ | ✅（买入时） | ✅ | ⛔ 跳过 | ✅ | ✅ | ⛔ |
| held 每日笔数 | ✅ | ✅（买入时） | ✅ | ⛔ 跳过 | ✅（按会话） | ✅ | ⛔ |
| anomaly_pause | ✅ | ⛔（只拦买） | ✅ | ⛔（卖出放行） | ✅ | ✅ | ⛔ |
| daily_loss | ✅ | ⛔（只拦买） | ✅ | ⛔（卖出放行） | ✅ | ✅ | ⛔ |
| mandate | ✅ | ⛔（只拦买） | ✅ | ⛔（卖出放行） | ✅ | ✅ | ⛔ |
| 重复/冲突委托 | ✅ | ⛔ | ✅ | ⛔（保护卖单允许与人工卖单并存，但会争抢持仓） | ✅ | ✅ | ⛔ |
| 自成交（principal） | ✅ | ⛔（卖出减仓） | ✅ | ⛔（卖出减仓） | ✅ | ✅ | ⛔ |

**关键决定**：

1. **OCO 的 arm 时点校验「买入」闸门**（角色/比赛/autoexec/时段/auto_level/账户规则/held 额度），因为它是买入下单的一部分；**fire 时点只校验市场/券商/风控**，不再校验 agent 权限——否则 owner 关掉 autoexec 或角色被停用会让已有保护单失效，违背「保命优先」。
2. **条件单 arm 时点校验全部 agent 闸门**（它代表 agent 的预设意图）；**fire 时点仍重跑比赛/角色/autoexec/auto_level/mandate/anomaly**，因为这些权限/额度可能在 arm 之后变化。条件单不是「免死金牌」。
3. **kill_switch 保持现状：所有新委托都拦**（包括保护子单）。解除后触发引擎恢复评估。若 owner 希望「紧急停止时只许减仓」，另开 `allow_reduce_only` 开关，不在本设计默认开启（见 §15 Q1）。
4. **撤单不受任何交易闸门限制**，只校验归属；批量撤同理。极端行情下撤单必须永远可用。
5. **保护单不冻结资金/持仓**（逻辑预留，见 §4.6）：真正的卖出冻结发生在子单 `place_order` 内。这样不改 `position.frozen_qty` 公式，也不影响 matcher；代价是人工卖出可能抢占保护持仓，由对账 + `PROTECTION_FAILED` 兜底。

### 3.4 事务与锁模型

| 步骤 | 事务 | 锁 | 失败处理 |
|---|---|---|---|
| 触发评估 | 只读行情，不开事务 | 无 | 行情缺失 → `last_block_reason`，下一轮重试 |
| 认领触发 | 短事务 | `SELECT ... FOR UPDATE` 触发行 | 已被别的进程认领 → 跳过 |
| 下子单 | `place_order` 自己的事务 | 账户 advisory lock（现有） | 拒单 → 触发置 `rejected`，兄弟腿恢复 |
| 回写子单 id | 短事务 | 触发行 FOR UPDATE | 崩溃 → 恢复时按 `child_idempotency_key` 查回 |
| 成交对账 | 与 `_settle` 同事务 | 订单/持仓/触发行 | 失败 → 整笔成交回滚（不出现「成交了保护没更新」） |
| 改单 | 单事务 | 账户 advisory + 旧订单 FOR UPDATE | 校验失败 → 旧单原样保留 |
| 批量撤 | 单事务 | 账户 advisory + 逐单 FOR UPDATE | 已成交的跳过并返回 `skipped`；DB 错误整批回滚 |

**为什么触发认领要单独提交**：`place_order` 内部会 commit；如果触发认领和子单在同一个事务里，`place_order` 的 commit 会把认领一起提交，无法回滚。所以「认领 → 下子单 → 回写」是三段，用 `fire_seq` + 幂等键保证不重复。

### 3.5 安全不变量

实现和测试必须守住：

1. `sum(protection reservation per group) + sum(single trigger reservation) <= position.qty_total`（逻辑预留，不写 `frozen_qty`）。
2. 同一 trigger 同一 `fire_seq` 最多一个子单（`child_idempotency_key` 唯一）。
3. 子单必须经过 `place_order`；触发引擎不得直接写 `oms_order`。
4. 买单冻结公式不变：`frozen_cash` 仍等于所有 open 买单 `frozen_remaining` 之和。
5. 卖单 `position.frozen_qty` 仍只由 open 卖单（含保护子单）产生，不由 trigger reservation 产生。
6. T+1 不被绕过：触发时 `sellable_qty < qty` → `blocked`，不成交、不拒单、等下一交易日。
7. 时间语义：触发判定用 `quote.as_of` / `book.ts`，不用 `now()` 冒充行情时点；`now` 只用于「是否在交易时段」和「时刻锚」。
8. 事件与状态同事务：子单成交事件由 `_settle` 发；触发事件在触发认领后、子单结果确定后发；不出现「事件说触发了但子单没建」。

## 4. 数据模型

### 4.1 `oms_order_trigger`（新表）

```text
oms_order_trigger
├─ id                    BIGSERIAL PK
├─ account_id            UUID NOT NULL  → capital_account.id
├─ agent_id              UUID NULL      -- 创建者；脚本/系统保护可为空
├─ code                  TEXT NOT NULL
├─ side                  TEXT NOT NULL  -- sell（保护）/ buy|sell（条件单）
├─ kind                  TEXT NOT NULL  -- stop_loss | take_profit | oco_stop | oco_profit | conditional
├─ status                TEXT NOT NULL  -- pending_fill | armed | paused | firing | child_live | filled | cancelled | expired | rejected
├─ qty                   INT NOT NULL   -- 计划保护/条件单数量（OCO 两腿相同）
├─ reserved_qty          INT NOT NULL DEFAULT 0  -- 当前逻辑预留（与兄弟腿共享，不叠加）
├─ trigger_spec          JSONB NOT NULL -- 条件 DSL（见 §5.1 / §4.4）
├─ action_spec           JSONB NOT NULL -- 动作 DSL（见 §5.2 / §4.5）
├─ oco_group             UUID NULL      -- 同组两腿共享
├─ oco_role              TEXT NULL      -- stop | profit
├─ parent_order_id       BIGINT NULL    -- pending_fill 的买单
├─ child_order_id        BIGINT NULL    -- 已下出的子单
├─ child_idempotency_key TEXT NULL UNIQUE  -- trigger:{id}:{fire_seq}
├─ fire_seq              INT NOT NULL DEFAULT 0
├─ last_observed_price   NUMERIC(12,2) NULL
├─ last_seal_volume      BIGINT NULL
├─ last_quote_as_of      TIMESTAMPTZ NULL
├─ armed_at              TIMESTAMPTZ NULL
├─ triggered_at          TIMESTAMPTZ NULL
├─ firing_since          TIMESTAMPTZ NULL
├─ valid_until           TIMESTAMPTZ NULL  -- 条件单=当日 15:00；OCO=NULL
├─ expires_reason        TEXT NULL
├─ last_block_reason     TEXT NULL         -- quote.stale / t1.unsellable / book.empty_bids ...
├─ last_block_at         TIMESTAMPTZ NULL
├─ retry_count           INT NOT NULL DEFAULT 0
├─ reason                TEXT NOT NULL DEFAULT ''
├─ trace_id              TEXT NULL
├─ created_at / updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
└─ 索引： (account_id, status), (status, valid_until), (code, status),
        (oco_group), (child_order_id), (parent_order_id)
```

设计说明：

- **`qty` 是计划量，`reserved_qty` 是当前有效量**。买单部分成交时 `reserved_qty = min(qty, parent.filled_qty)`；OCO 两腿的 `reserved_qty` 相同，表示「这一组共同预留多少」，**查询时按 group 去重，不把两腿相加**。
- **`status` 是触发单自己的状态**，不是 `OrderStatus`；子单状态看 `child_order_id` 指向的 `oms_order`。
- **`pending_fill`** 只用于 OCO 绑定在买单上的阶段；买单成交后才 `armed`。
- **`paused`** 只用于 OCO 兄弟腿正在触发/已下子单的窗口；避免两腿同时下单。
- **`firing`** 是认领标记；超过 `FIRE_CLAIM_TIMEOUT=30s` 未回写，恢复逻辑按 `child_idempotency_key` 查子单。
- **`rejected`** 是触发单终态（子单被拒或触发时校验失败）；与订单状态 `rejected` 无关（订单没有这个状态）。
- **`valid_until`**：条件单当日 15:00；OCO 为 `NULL`（跨日有效，直到持仓清零/人工取消）。`pending_fill` 随父买单 15:05 收盘废单而 `expired`。

### 4.2 `oms_order` 增量列（只加不改）

```text
ALTER TABLE oms_order ADD COLUMN
  origin            TEXT NULL,          -- agent|risk_trigger|conditional|replace|admin|liquidation
  parent_trigger_id BIGINT NULL,        -- 子单指回 oms_order_trigger.id
  replaces_order_id BIGINT NULL,        -- 改单：旧订单 id
  priority          INT NULL;           -- 默认 100；保护子单 10；条件子单 50
-- 回填后：
--   origin = CASE WHEN agent_id IS NULL THEN 'admin' ELSE 'agent' END
--   priority = 100
--   origin/priority SET DEFAULT
-- 索引： (status, priority, submitted_at, id) 用于 matcher 排序； (parent_trigger_id)
```

- **不加 `trigger_*` 列到 `oms_order`**：触发单是独立生命周期，塞进订单表会让「未触发的意图」和「已入队的委托」混在一起，状态机爆炸。
- **`priority`**：matcher 当前按 `submitted_at, id` 排序；保护子单应优先吃盘口（先减仓），所以排序改为 `priority ASC, submitted_at ASC, id ASC`。条件子单用 50，普通单 100。该改动只影响 `list_open_orders` 的 `ORDER BY`，不改撮合算法。
- **`origin`** 用于闸门分支、审计归因、事件 payload；不参与账务。

### 4.3 `oms_order_reject`（新表，append-only）

```text
oms_order_reject
├─ id            BIGSERIAL PK
├─ account_id    UUID NOT NULL
├─ agent_id      UUID NULL
├─ code          TEXT NOT NULL
├─ side          TEXT NOT NULL
├─ price         NUMERIC(12,2) NOT NULL
├─ qty           INT NOT NULL
├─ reason_code   TEXT NOT NULL
├─ scope         TEXT NOT NULL        -- market|broker|platform
├─ message       TEXT NOT NULL
├─ price_band    JSONB NULL           -- {limit_up,limit_down,cage_lo,cage_hi,effective_lo,effective_hi,basis,gaps,as_of}
├─ counters      JSONB NOT NULL DEFAULT '[]'  -- [{name,used,limit,unit,scope,detail}]
├─ facts         JSONB NOT NULL DEFAULT '{}'  -- {required,available,est_fee,...}
├─ resume        TEXT NULL            -- 给 agent 的下一步
├─ session_access TEXT NULL           -- full|held
├─ session_id    TEXT NULL
├─ trace_id      TEXT NULL
└─ created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
索引： (account_id, created_at DESC), (agent_id, created_at DESC), (reason_code, created_at DESC)
```

- 每次**被拒的下单尝试**一行；幂等命中返回原单时不写。
- 与 `audit_log` 的分工：`oms_order_reject` 是 agent 可查的**业务回执**；`audit_log` 是 owner 可查的**不可变审计**。两边都写，但字段用途不同。
- 保留期：先不删；后续可加 90 天清理（与 `audit` 策略一致）。

### 4.4 `risk_breaker` 增量列

```text
ALTER TABLE risk_breaker ADD COLUMN rule TEXT NULL;
-- 现有 unique(account_id, kind, day) 不变；
-- rule 记录细分原因：anomaly 的 order_amount/hourly/daily、protection_failed 的 stop_leg_failed、
-- self_trade 的 duplicate/conflict/principal_wash。
```

**为什么不新建熔断表**：现有 `risk_breaker` 已有账户×日×kind 的唯一键、`is_active(today)` 跨日失效、owner 解除路径和三处 API；新增 kind 是增量，不破坏现有查询。

### 4.5 迁移与锁策略

| 操作 | 风险 | 做法 |
|---|---|---|
| `CREATE TABLE oms_order_trigger/oms_order_reject` | 低 | 新表空表，普通 `CREATE TABLE` |
| `ALTER TABLE oms_order ADD COLUMN` | 中 | 只加 **nullable 无默认**列；回填后 `SET DEFAULT`；PG11+ 不重写表 |
| 回填 `origin/priority` | 中 | 分批 `UPDATE ... WHERE origin IS NULL LIMIT 5000`，每批 commit；避免长事务 |
| `oms_order` 新索引 | 中 | `CREATE INDEX CONCURRENTLY`（Alembic autocommit block）；不要在事务里建 |
| `risk_breaker ADD COLUMN rule` | 低 | nullable，无重写 |
| 降级 | 低 | drop 新表/新列；先确认没有代码引用（开关关闭） |

迁移文件建议：`backend/alembic/versions/202612xx_execution_chain.py`（单一迁移，便于回滚）；`alembic check` 必须无漂移；`alembic_roundtrip_smoke` 必须过。

## 5. S1 原生止损/止盈（OCO）

> 优先级最高。目标不是「保证一定卖掉」（跌停封板谁也保证不了），而是「**保证在条件满足时，服务端一定发出一张卖单**，并让 agent 知道结果」。

### 5.1 语义

1. **绑定对象**：只支持 BUY 订单。`order_place(protect=...)` 在买入委托上绑定保护；卖单不允许 `protect`（`trigger.protect_requires_buy`）。
2. **两种腿**：`stop_loss`（价格下穿/低于阈值卖出）与 `take_profit`（价格上穿/高于阈值卖出）。两者都给 → OCO 组；只给一个 → 单腿保护。
3. **价格形式**：绝对值（`stop_loss_price`/`take_profit_price`）或成本百分比（`stop_loss_pct`/`take_profit_pct`）。同一腿二选一；pct 在**买入成交激活时**按 `position.cost_price` 解析成绝对值，并存 `resolved_price`。pct 只在加仓导致成本变化时重算，**不随价格漂移**（第一版不是移动止损）。
4. **有效期**：OCO 跨日有效（`valid_until=NULL`），直到持仓清零、人工取消、或账户/比赛结算。理由：A 股 T+1，当日买入当天不能卖；如果 OCO 当日失效，第二天开盘就没有保护。
5. **T+1**：买入当日即可 arm；触发时若 `sellable_qty < qty`，记 `last_block_reason="t1.unsellable"`，**不拒单、不成交**，等 `roll_t1` 解锁后下一轮再评估。这样不会在 T+1 当天反复拒单刷事件。
6. **动作默认值**：
   - 止损腿：`action={type:"far_limit"}`（卖出价 = 当时有效价格区间下沿），追求成交确定性；
   - 止盈腿：`action={type:"opposite_best", buffer_bps:0}`（卖出价 = 买一），追求价格；
   - 两者都允许在 `protect.stop_action`/`protect.take_action` 覆盖（第一版可只开放默认值，字段预留）。
7. **不保证成交**：保护单只保证「发出卖单」；跌停封板、盘口缺失、停牌时按现有撮合规则不成交，事件/查询会显示 `child_status` 与 `last_block_reason`。

### 5.2 工具/接口

MCP `order_place` 增加可选 `protect`：

```json
{
  "code": "600000",
  "side": "buy",
  "price": 10.00,
  "qty": 1000,
  "reason": "突破买入",
  "protect": {
    "stop_loss_pct": -5,
    "take_profit_pct": 8,
    "qty": 1000,
    "stop_action": {"type": "far_limit"},
    "take_action": {"type": "opposite_best"}
  }
}
```

字段规则：

| 字段 | 必填 | 规则 |
|---|---|---|
| `stop_loss_price` / `take_profit_price` | 二选一（每条腿） | 绝对值必须在 `0.01–1000000` 之间，且必须是 `0.01` 的整数倍（三位小数不再静默四舍五入，直接 `trigger.price_invalid`，detail 带字段名与原值）；止损价 < 当前价，止盈价 > 当前价（否则 `trigger.price_invalid` + 当前价/区间）。相对比较用**量化到分后的值** |
| `stop_loss_pct` / `take_profit_pct` | 二选一（每条腿） | 止损为负（如 -5），止盈为正（如 8）；绝对值 ≤ 100；按绑定现价解析出的绝对价必须在 `0.01–1000000` 之间（激活时按成本价再解析，仍不足一分/超上限 → 该腿 `rejected` + reason `trigger.price_unresolvable`） |
| `qty` | 否 | 默认 = 买单 qty；`0 < qty <= 买单 qty`；保护总量不得超过「现有持仓 + 本单 qty」 |
| `stop_action` / `take_action` | 否 | 默认见 §5.1；`limit` 必须带 `price`，且价格在有效区间内并遵循同一价格网格（`0.01` 整数倍、`0.01–1000000`；越界/非分价 → `trigger.price_invalid`）；`opposite_best.buffer_bps` 限 `0–10000`，越界 → `trigger.invalid_action` |
| 至少一条腿 | 是 | 两条腿都没有 → `trigger.protect_empty` |

REST `POST /api/v1/order` body 增加同样的 `protect`；返回增加：

```json
{
  "order_id": 123,
  "status": "submitted",
  "protection": {
    "oco_group": "…uuid…",
    "trigger_ids": [11, 12],
    "status": "pending_fill",
    "stop_price": 9.50,
    "take_profit_price": 10.80
  }
}
```

查询：

- `position_query` 持仓项增加 `protected_qty`、`unprotected_qty`、`protection: [{trigger_id, kind, status, stop_price, take_profit_price, qty, last_block_reason}]`。
- `order_query(kind="triggers")` 返回触发单列表（见 §5.5）。
- `order_cancel(order_id=..., trigger_id=...)` 扩展为二选一；对 OCO 任一腿撤单默认撤整组（`oco=true`），`oco=false` 只撤该腿。

### 5.3 状态机

```mermaid
stateDiagram-v2
    [*] --> pending_fill: order_place(protect)
    pending_fill --> armed: 父买单成交/部分成交
    pending_fill --> expired: 父买单全撤/收盘废单且无成交
    armed --> paused: 兄弟腿 firing
    paused --> armed: 兄弟腿失败/子单终态且有余仓
    armed --> firing: 条件满足 + 认领成功
    firing --> child_live: place_order 受理
    firing --> rejected: place_order 拒单/校验失败
    firing --> armed: 崩溃恢复（同 fire_seq 重试）
    child_live --> filled: 子单全成
    child_live --> armed: 子单撤/废且有余仓（retry_count+1）
    child_live --> rejected: 子单被拒
    armed --> cancelled: 人工取消/持仓清零
    filled --> [*]
    cancelled --> [*]
    expired --> [*]
    rejected --> [*]
```

- `armed` 是唯一会被评估的状态；`paused`/`firing`/`child_live` 不评估，避免重复下单。
- `child_live` 期间不评估兄弟腿；子单终结后按剩余持仓决定「重新 arm」还是「结束」。
- `rejected` 是终态；若要重试，由 agent 重新 `order_place(protect=...)`，不自动复活（避免无限重试）。

### 5.4 触发判定

纯函数放在 `backend/app/trading/domain/trigger.py`：

```python
@dataclass(frozen=True)
class TriggerContext:
    now: datetime
    quote: QuoteView | None
    book: BookView | None
    prev_observed: Decimal | None
    prev_seal: int | None
    position_qty: int
    sellable_qty: int
    can_fire: bool          # 连续竞价 + 交易日
    quote_max_age: int

def evaluate(spec: TriggerSpec, ctx: TriggerContext) -> TriggerDecision:
    # 返回 fire / wait / block(reason) / no_data(reason)
```

规则：

1. **只用新鲜行情**：`quote.as_of` 与当前时间差 > `risk_quote_max_age_seconds`（默认 60s）→ `block("quote.stale")`；`quote.trade_date != today` → `block("quote.not_today")`；`quote`/`book` 缺失 → `no_data("quote.missing"/"book.missing")`。
2. **止损/止盈是水平条件**，不要求「前一采样在阈值之上/之下」：`price <= stop` 立即触发（跳空保护），`price >= take` 立即触发。这就是它与条件单 `cross_*` 的区别。
3. **条件单的 `cross_up/cross_down`** 需要前一采样：`prev < value <= current` / `prev > value >= current`；首次采样只建立基线，不触发（避免重启后误触发）。若重启时已经穿过，等下一次新的穿越；这是保守选择，文档要写清。
4. **`change_pct`**：`(price - prev_close) / prev_close * 100`；`prev_close<=0` → `no_data("quote.no_prev_close")`。
5. **`seal_volume`**：只在 `is_sealed(book, side, limit_up, limit_down)` 为真时评估；封单量取 `book.bid1.qty`（涨停）或 `book.ask1.qty`（跌停）；读不到 → `no_data("book.seal_missing")`；`seal_broken` 条件 = 上一轮 sealed 且本轮不 sealed（或封单量 ≤0）。
6. **`time`**：`now >= at` 且当日交易时段；不需要行情；动作定价时若行情缺失 → `block("quote.missing")`，等到有行情再下（但不能晚于 14:57）。
7. **T+1**：卖出触发时 `sellable_qty < qty` → `block("t1.unsellable")`，不触发；下一交易日 `roll_t1` 后自动恢复。
8. **can_fire**：只在 `09:30–11:30`、`13:00–14:57` 为真；`09:15–09:25`、`14:57–15:00`、午休、非交易日一律 `block("session.closed")`。
9. **同一轮最多触发一次**：`armed → firing` 认领成功才继续；认领失败（已被处理）直接跳过。

### 5.5 动作与价格

`ActionSpec` 类型：

| 类型 | 买入价 | 卖出价 | 用途 |
|---|---|---|---|
| `limit` | 指定价 | 指定价 | 用户明确价格；越界 → 子单拒单，不 clamp |
| `opposite_best` | `ask1` | `bid1` | 对手价，追成交 |
| `own_best` | `bid1` | `ask1` | 本方价，挂被动 |
| `far_limit` | 有效区间上沿 | 有效区间下沿 | 远端限价，追求成交 |

**有效价格区间**由 `backend/app/trading/domain/price_band.py::effective_band()` 统一计算（与 `check_price` 共用，禁止两套）：

```
limit_lo = limit_down or None
limit_hi = limit_up or None
cage_lo  = (仅科创/创业，卖出基准 × 0.98) or None
cage_hi  = (仅科创/创业，买入基准 × 1.02) or None
effective_lo = max(非空 limit_lo, 非空 cage_lo)
effective_hi = min(非空 limit_hi, 非空 cage_hi)
```

- 基准选择沿用 `domain/matching.py::price_cage`：买 `ask1 → bid1 → last → prev_close`，卖 `bid1 → ask1 → last → prev_close`。
- **远端限价不能用 `limit_down` 直接当卖价**：科创/创业的价格笼子下沿通常高于跌停价。例：昨收 10.00、创业板跌停 8.00、买一 9.00 → 笼子下沿 `9.00×0.98=8.82`，有效卖出下沿是 **8.82 而不是 8.00**；报 8.00 会被 `risk.price_out_of_cage` 拒掉，保护单直接失效。这是 S1 最容易写错的地方，必须用 `effective_band()`。
- `opposite_best`/`own_best`/`far_limit` 计算出价格后 clamp 到 `[effective_lo, effective_hi]`，并记录 `requested_price/clamped`；`limit` 不 clamp，直接让 `place_order` 拒。
- 价格按 0.01 `ROUND_HALF_UP`；`effective_lo<=0` 或无法计算 → `block("price_band.unavailable")`，不报 0 价。

### 5.6 OCO 联动与「按剩余持仓重算」

经典 OCO 是「一腿成交，另一腿整单取消」。A 股 T+1 + 部分成交场景下，整单取消会让剩余仓位裸奔。本设计采用**按剩余持仓重算**：

1. 一组 OCO 两腿共享 `reserved_qty`（组预留），不是各留一份。
2. 任一腿 `firing` 时，兄弟腿 `paused`。
3. 子单成交 `filled_qty` 后：
   - 组预留 `-= filled_qty`；持仓 `qty_total` 同步减少；
   - 若组预留 > 0 且持仓 > 0：两腿 `reserved_qty = 组预留`，状态回到 `armed`（止盈腿继续生效）；
   - 若组预留 == 0 或持仓 == 0：两腿 `cancelled`（`expires_reason="position_closed"`）。
4. 子单被拒/撤/废且持仓仍 > 0：
   - `retry_count += 1`；
   - 若 `retry_count <= MAX_PROTECTION_RETRY`（默认 3）：两腿回 `armed`，下一轮重新评估；
   - 若超过：该腿 `rejected`，兄弟腿回 `armed`；若失败的是止损腿 → 触发 `PROTECTION_FAILED` 熔断（见 S6）。
5. 人工卖出（非触发子单）成交：`reconcile_position()` 按 `armed_at` 从旧到新缩减组预留；组预留降到 0 → 取消整组。这样保护不会和人工卖单重复占用同一批股票。
6. 人工撤单：
   - 撤 OCO 任一腿 → 默认整组取消（`oco=true`）；
   - 撤买单（父单）→ 只取消 `pending_fill` 保护；已 `armed` 的保护继续覆盖已成交部分。

### 5.7 与买入成交/撤单/对账的接线

| 事件 | 钩子 | 动作 |
|---|---|---|
| 买单部分/全部成交 | `OrderMatcher._settle` 内、`save_position` 之后 | `protection.on_buy_fill(order, position, filled_qty, now)`：`pending_fill → armed`，`reserved_qty=min(qty, order.filled_qty)`，解析 pct 价格，记录 `armed_at` |
| 买单撤单/废单 | `cancel_order` / `expire_open_orders` | `protection.on_parent_terminal(order)`：取消 `pending_fill`；已 armed 的不动 |
| 卖单成交（保护子单或人工） | `_settle` 内 | `protection.reconcile_position(account_id, code, position, now)`：缩减/取消组预留；子单成交则 `child_live → filled` |
| 卖单撤单/废单 | `cancel_order` / `expire_open_orders` | 若该单是 trigger 子单：`child_live → armed`（余仓）或 `rejected`；`retry_count+1` |
| 收盘 | `expire_open_orders`（15:05） | 条件单 `expired`；OCO 不动；`pending_fill` 随父单 `expired` |
| 退赛/结算 | `liquidation.py` | 先撤全部 trigger（含 OCO），再撤订单/平仓，避免平仓后保护单又下卖单 |

**事务边界**：`on_buy_fill`/`reconcile_position` 必须在 `_settle` 的同一事务内（它们只改 `oms_order_trigger`，不调用 `place_order`）。子单的 `place_order` 是另一个事务，由触发引擎在撮合前完成。

### 5.8 保护预留为什么不写 `position.frozen_qty`

如果 trigger 预留也加进 `position.frozen_qty`，会带来：

- OCO 两腿共享预留，写两遍会双冻结；写一遍又要指定「哪条腿持有」，兄弟腿切换时还要转移；
- matcher 卖出时 `qty_for_order=min(remaining, frozen_qty, qty_available)` 会把保护预留算进「可卖」，可能让普通卖单吃掉保护量；
- 撤单/改单/成交三条解冻路径都要区分「订单冻结」和「保护冻结」，容易破坏现有不变量。

因此第一版选择**逻辑预留**：`oms_order_trigger.reserved_qty` 只用于「不超卖」的账本校验和查询展示；真正的卖出冻结发生在触发子单 `place_order` 内。代价是人工卖出可以抢占保护持仓，由 `reconcile_position` + `PROTECTION_FAILED` 兜底。这个取舍要在 `docs/account-ledger.md` 写清，避免后来者以为 `position.frozen_qty` 含保护量。

### 5.9 改动点

| 文件/模块 | 改动 |
|---|---|
| `backend/app/trading/domain/trigger.py` | 新增 `TriggerSpec/ActionSpec/TriggerStatus/TriggerContext/evaluate()` |
| `backend/app/trading/domain/price_band.py` | 新增 `effective_band()`；重构 `domain/matching.py::check_price` 复用它 |
| `backend/app/trading/domain/models.py` | `Order` 增 `origin/parent_trigger_id/replaces_order_id/priority`；`Position` 不加冻结字段 |
| `backend/app/trading/domain/ports.py` | 增 trigger CRUD、按账户/代码查 active trigger、`add_rejection`、`list_principal_trades` |
| `backend/app/trading/infrastructure/models.py` | 新表 `OmsOrderTrigger/OmsOrderReject`；`OmsOrder`/`RiskBreaker` 加列 |
| `backend/app/trading/infrastructure/sql_repository.py` | 实现端口；`list_open_orders` 改 `ORDER BY priority, submitted_at, id` |
| `backend/app/trading/application/protection.py` | 新增 OCO 绑定/激活/缩减/取消/父单终结 |
| `backend/app/trading/application/trigger_engine.py` | 新增评估/认领/触发/恢复；被 matcher 调用 |
| `backend/app/trading/application/orders.py` | `PlaceOrderCommand.origin/protect`；创建 trigger；`cancel_order` 级联；拒因汇聚 |
| `backend/app/trading/application/matching.py` | `_run_once` 调 trigger engine；`_settle` 调 protection；`summary` 加触发指标 |
| `backend/app/trading/application/events.py` | `order_*` payload 增 `origin/parent_trigger_id`；新增 `order_triggered` |
| `backend/app/trading/api/routes.py` | `PlaceOrderBody.protect`；trigger 查询/撤单；返回 `protection` |
| `backend/app/agent/api/mcp_server.py` | `order_place(protect=...)`；`order_cancel(trigger_id=...)`；`order_query(kind="triggers")` |
| `backend/app/trading/infrastructure/container.py` | 注入 `ProtectionService/TriggerEngine`；matcher 构造 |
| `backend/app/trading/infrastructure/selfcheck/matching.py` | 健康检查加 trigger 心跳/armed 数/最近错误 |
| `backend/alembic/versions/…` | 建表/加列/索引 |
| `docs/*` | trading-engine/account-ledger/risk-control/data-model/event-catalog/mcp-tools/api-reference/glossary |

### 5.10 依赖

- 无前置片；可以先于 S2/S3/S5 落地。
- 需要 S4 的 `order_triggered` 事件才能让 agent 订阅触发结果；若 S1 先上线，可先只写 `order_query(kind="triggers")`，事件紧随其后（建议同一 PR 或下一 PR）。
- 需要 S5 的 `price_band` 结构化拒因来调试保护单被拒；S1 可先返回简化 detail，S5 再补全。

### 5.11 验收

**单元（domain，无 DB）**：

- `evaluate()`：止损 `price<=stop` 触发；止盈 `price>=take` 触发；`price>stop` 不触发；`quote.stale/missing` block；`t1.unsellable` block；非连续竞价 block。
- `effective_band()`：主板只受涨跌停；科创/创业取交集；创业板示例（昨收 10、跌停 8、bid1 9 → 有效下沿 8.82）；买卖基准选择；缺数据返回 gaps 不返回 0。
- `action_price()`：`far_limit` 卖出取 `effective_lo`；`opposite_best` 取 bid1；clamp 记录；`limit` 越界不 clamp。
- OCO 重算：子单全成 → 兄弟取消；部分成交 → 余仓重新 arm；子单拒 → 重试 ≤3；人工卖出 → 组预留缩减/取消。

**集成（真库 + fake market）**：

1. 买 1000@10 成交，`protect={stop_loss:9.5, take_profit:11}` → 两条 trigger `armed`，`reserved_qty=1000`；`position_query.protected_qty=1000`。
2. 行情 9.49 → 子卖单价格 = `effective_lo`；下一轮 matcher 成交；持仓 0；OCO 兄弟 `cancelled`；事件顺序：`order_triggered`（stop）→ `order_filled`（子单）。
3. 行情 9.49 但 `sellable_qty=0`（T+1）→ trigger `armed` + `last_block_reason="t1.unsellable"`；次日 `roll_t1` 后触发。
4. 子单被 `risk.insufficient_position` 拒 → trigger `rejected` + `PROTECTION_FAILED` 熔断；`order_rejected` 与 `order_triggered` 都有。
5. 进程在 `firing` 后 kill → 重启 → 按 `child_idempotency_key` 查回子单，不重复下单。
6. 人工卖出 400 → trigger `reserved_qty=600`；再卖 600 → OCO `cancelled`。
7. 撤买单（未成交）→ `pending_fill` 取消；撤买单（已成交 400）→ 已 armed 的保护不变。

**门禁**：`ruff check app tests`、`pytest tests/test_trigger_domain.py tests/test_protection.py tests/test_matcher*.py -q`、全量 `pytest -q`、`alembic upgrade head && python -m alembic check && python -m scripts.alembic_roundtrip_smoke`、`python scripts/check_docs.py`。

### 5.12 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 触发引擎挂了，保护静默失效 | 高 | `TriggerEngine.health()`；盘中 stale > 2 个周期 → 拒绝新 BUY `risk.protection_unavailable`；`risk_get` 展示；告警 |
| 跌停封板发卖单也成交不了 | 高 | 设计只承诺「发出卖单」；事件/查询显示 `child_live`/`blocked`；不虚假承诺成交 |
| 触发价算错（尤其创业板笼子） | 高 | 唯一 `effective_band()`；单测覆盖创业板/科创板；拒绝 `price=0`/越界 |
| 部分成交导致重复卖 | 中 | 组预留 + `reserved_qty` 递减 + 子单幂等键；对账不变量测试 |
| 人工卖出抢保护持仓 | 中 | `reconcile_position` 缩减/取消 + `PROTECTION_FAILED`；`position_query` 展示 `protected/unprotected` |
| 重启后 `firing` 卡死 | 中 | 30s 超时恢复 + 幂等键查回；启动时扫 `firing` |
| 多 worker 重复触发 | 中 | 当前单 worker；`SELECT FOR UPDATE` 认领；将来多 worker 需 leader 选举 |
| pct 价格在除权后失真 | 中 | 检测 `prev_close` 跳变 → 暂停保护并事件；要求 agent 重新 arm（另开） |
| 保护单造成订单风暴 | 中 | 每 trigger 每 `fire_seq` 只一单；`retry_count<=3`；拒单后不自动复活 |

## 6. S2 条件单

### 6.1 触发 DSL

条件单是「当日有效的 if-then」：`trigger` 全部 AND，最多 3 条；`action` 决定子单价格。

```json
{
  "code": "600000",
  "side": "sell",
  "qty": 1000,
  "reason": "跌破 9.8 减仓",
  "trigger": {
    "all": [
      {"type": "price", "op": "<=", "value": 9.80},
      {"type": "seal_volume", "op": "<=", "value": 5000000}
    ]
  },
  "action": {"type": "opposite_best", "buffer_bps": 10},
  "valid": "day"
}
```

支持的触发器：

| `type` | 参数 | 语义 | 备注 |
|---|---|---|---|
| `price` | `op: >=｜<=｜cross_up｜cross_down`, `value` | 最新价比较/穿越 | `cross_*` 需要上一采样；首采样不触发 |
| `change_pct` | `op: >=｜<=`, `value`（百分点，如 5.0） | 相对昨收涨跌幅 | `prev_close<=0` → no_data |
| `seal_volume` | `op: <=｜>=`, `value`（股） | 涨停封单/跌停封单量 | 只在 sealed 时评估；读不到 → no_data |
| `seal_broken` | 无 | 从封板到开板 | 需要上一轮 sealed 状态 |
| `time` | `at: "14:55"` | 到点触发 | 只在交易日；动作仍需行情 |

约束：

- 同一条件单里 `time` 最多一个；`time` 不能与其他条件混用（避免「到点且价格满足」的歧义；若要组合，用两个条件单）。
- `price`/`change_pct` 不能同时出现（同一维度）。
- `seal_volume`/`seal_broken` 不能同时出现。
- `cross_up/cross_down` 的值必须在合理范围（>0；涨跌幅 ±100 内）。
- 所有价格/数量用 `Decimal`，不用 float 比较。

### 6.2 动作 DSL

复用 §5.5 的 `ActionSpec`：`limit`/`opposite_best`/`own_best`/`far_limit`；默认 `opposite_best`（条件单是 agent 的预设，优先能成交）。`buffer_bps` 只对 `opposite_best`/`own_best` 生效，范围 0–100。

### 6.3 有效期与时段

- 条件单**当日有效**：创建时 `valid_until = 当日 15:00`；15:05 `trigger-expiry` 置 `expired`；不跨日。
- 创建时校验：非交易日/15:00 后 → `trigger.session_closed`；`valid` 只接受 `"day"`（第一版不支持 GTC 条件单；OCO 是唯一跨日类型）。
- 触发执行只在连续竞价；集合竞价/收盘竞价只评估不动作（`block("session.closed")`），到 15:00 直接过期。
- 条件单不预留资金/持仓（见 §3.3）：触发时按当时 `available_cash`/`sellable_qty` 决定子单能否成交；不够 → 子单被拒，条件单 `rejected`，事件可见。
- 条件单创建时做 arm-time 校验（角色/比赛/autoexec/时段/auto_level/数量/价格/证券/行情/持仓上限）；不冻结资金。

### 6.4 状态机与幂等

与 OCO 共用 `oms_order_trigger`，`kind="conditional"`，无 `oco_group`：

```
armed → firing → child_live → filled | rejected
armed → cancelled/expired
firing → armed（崩溃恢复/子单未建）
```

- `fire_seq` 在「新的触发决策」时 +1；崩溃恢复复用同一 `fire_seq` + `child_idempotency_key`。
- `child_live` 期间不重复评估；子单终结后：
  - `filled` → 条件单 `filled`（终态）；
  - `rejected/cancelled/expired` 且当日未结束 → `retry_count+1`，≤1 次重试回 `armed`；超过 → `rejected`（条件单不无限重试，避免收盘前刷单）；
  - 盘中子单被撤 → 回 `armed` 等下一次条件满足（同一条件可能再次触发；如果需要「只触发一次」，用 `fire_once=true`，默认 false）。
- 条件单子单的 `origin="conditional"`，`parent_trigger_id` 指向条件单；子单事件让 agent 知道结果。

### 6.5 工具/接口

新增 MCP 工具 `order_trigger_place`（计数 +1）：

```python
order_trigger_place(
    code: str, side: str, qty: int,
    trigger: dict, action: dict,
    reason: str,
    account_id: str | None = None,
    idempotency_key: str | None = None,
) -> {"trigger_id": int, "status": "armed", "valid_until": "...", "reserved_qty": 0}
```

- `order_query(kind="triggers", status=None, code=None, limit=20)` 返回触发单列表；`kind="rejections"` 见 S5。
- `order_cancel(trigger_id=...)` 取消触发单；OCO 默认整组。
- REST 对应 `POST /api/v1/order/trigger`、`GET /api/v1/portfolio/trigger`、`POST /api/v1/order/trigger/{id}/cancel`。
- 不新增 `order_trigger_query` 工具，复用 `order_query`（减少工具数量与技能包同步成本）。

### 6.6 与 OCO 的边界

| 维度 | OCO | 条件单 |
|---|---|---|
| 绑定对象 | 买入订单/持仓 | 独立创建 |
| 有效期 | 跨日，直到持仓清零 | 当日 15:00 |
| 预留 | 逻辑预留（组） | 不预留 |
| fire-time 权限 | 绕过 agent 权限（保命） | 重跑 agent 权限/额度（预设意图） |
| 默认动作 | 止损 far_limit / 止盈 opposite_best | opposite_best |
| 目的 | 保护已有仓位 | 表达未来入场/离场条件 |

### 6.7 改动点

| 文件/模块 | 改动 |
|---|---|
| `backend/app/trading/domain/trigger.py` | 条件 DSL、`evaluate_all()`、`seal_broken` 状态 |
| `backend/app/trading/application/trigger_engine.py` | 条件单评估复用；`valid_until` 过期；重试上限 |
| `backend/app/trading/application/orders.py` | `PlaceOrderCommand.origin="conditional"`；`parent_trigger_id` |
| `backend/app/trading/api/routes.py` | `POST/GET /order/trigger`、撤单 |
| `backend/app/agent/api/mcp_server.py` | `order_trigger_place`、`order_query(kind=triggers)`、`order_cancel(trigger_id)` |
| `backend/app/trading/application/events.py` | 子单 payload 带 `parent_trigger_id` |
| `docs/mcp-tools.md` | 工具总数 78 → 79（仅 `order_trigger_place`；后续 S3 再 +2） |
| `docs/data-model.md` | `oms_order_trigger` 表 |
| `docs/trading-engine.md` | 条件单节、触发时段、有效期 |

### 6.8 依赖

- S1 的 `oms_order_trigger`、`TriggerEngine`、`PlaceOrderCommand.origin`、子单路径。
- S4 的 `order_triggered` 事件（同一事件覆盖条件单触发）。
- S5 的结构化拒因（条件单子单被拒时 agent 需要知道原因）。

### 6.9 验收

- DSL：AND 组合、`cross_up` 首采样不触发、第二次穿越触发、`time` 到点触发、`seal_volume` 只在封板时评估、`seal_broken` 开板触发。
- 有效期：15:00 后创建拒；15:05 未触发 → `expired`；触发后子单未成交 → 子单 15:05 `expired`，条件单不复活。
- 闸门：条件单 arm 时角色/比赛/autoexec 拒；fire 时现金不足 → 子单 `risk.insufficient_cash`，条件单 `rejected`，`order_triggered` + `order_rejected`。
- 幂等：同一 `idempotency_key` 创建两次 → 返回同一 trigger；崩溃恢复不重复下单。
- 不抢占：条件单不冻结资金；同时两个条件单触发，第一个子单成功、第二个因现金不足被拒（可见）。
- 门禁同 S1。

### 6.10 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 条件单变成「无人值守自动交易」 | 中 | arm/fire 都重跑权限/额度；held 会话仍受每日笔数；owner 可关 `CONDITIONAL_ORDERS_ENABLED` |
| `cross_*` 重启后误判 | 中 | 首采样只建基线；持久化 `last_observed_price/last_quote_as_of` |
| 封单量口径与贴板排队不一致 | 中 | 复用 `is_sealed`/`seal_volume`；单测对拍；读不到不猜 0 |
| 多条件 AND 的时序歧义 | 低 | 同一轮快照评估；文档写清「同一快照上的 AND」 |
| 条件单不预留资金，触发时买不到 | 中 | 产品预期写明；事件/查询显示 `risk.insufficient_cash`；agent 可改用即时单 |

## 7. S3 改单 replace / cancel_all

### 7.1 replace 语义：原子「撤旧 + 建新」

`replace_order` **不是**「先撤再下」两次调用，而是**一个事务里**：

1. 账户 advisory lock；
2. 旧订单 `FOR UPDATE`，校验：`submitted|partial`；不是 trigger 子单（`parent_trigger_id IS NULL`，否则 `order.trigger_child_immutable`）；
3. 校验新价格/数量：`new_qty >= old.filled_qty`；`new_qty>0`；`side/code/account` 不可变；新价格走 `check_price`/`effective_band`；行情新鲜；
4. 计算新订单：
   - `id` 新；`filled_qty/filled_amount` **继承旧单**（累计成交不丢）；
   - `price=new_price`，`qty=new_qty`，`est_fee=estimate(new_price, new_qty)`；
   - `origin="replace"`，`replaces_order_id=old.id`；
   - 冻结差额：
     - 买：`delta = new.frozen_remaining - old.frozen_remaining`；`account.frozen_cash += delta`；`delta>0` 时校验 `available_cash >= delta`，否则 `risk.insufficient_cash`；`delta<0` 解冻；
     - 卖：`new_remaining = new_qty - old.filled_qty`；`old_remaining = old.qty - old.filled_qty`；`position.frozen_qty += (new_remaining - old_remaining)`；新剩余不能超过 `sellable_qty + old_remaining`；不能为负；
   - 旧单 `status=CANCELLED`、`cancelled_at=now`、`reason="replace"`、`replaced_by_order_id=new.id`；
   - 旧单的 `pending_fill` 保护 re-parent 到新单（`parent_order_id=new.id`）；若新 `qty` 小于保护 qty，按新 qty 缩减；
5. 写新单、旧单、账户/持仓、审计；commit。

**为什么继承 `filled_qty`**：改单是同一经济委托的延续，不是新委托；继承后 `remaining_qty`、`avg_fill_price`、累计费用正确，`fee_delta` 的最低佣金不会重复收。代价是 `order_query(kind=trades)` 里的成交仍挂在旧 `order_id`，新单只承载累计值；文档要写清。

**时间优先**：改价/改量视为新委托，失去原排队位置；新单 `submitted_at=now`，`queue_*` 为空。若只改数量且价格不变，也失去时间优先（与多数券商一致；如要保留，另开参数）。

**事件**：旧单发 `trading.order_cancelled`（`reason="replace"`，payload 增 `replaced_by_order_id`）；新单不发 `submitted` 事件。不新增 `order_replaced`：撤单事件 + 审计已经表达「旧单没了、新单 id 在 payload」，再加一个同义事件只会让订阅者重复处理。

### 7.2 cancel_all 语义

```python
order_cancel_all(
    account_id: str | None = None,
    code: str | None = None,
    side: str | None = None,
    include_triggers: bool = False,
) -> {
    "cancelled": [{"order_id": 1, "code": "...", "remaining_qty": 100}],
    "skipped": [{"order_id": 2, "code": "...", "reason": "order.already_filled"}],
    "triggers_cancelled": [{"trigger_id": 3, "kind": "oco_stop"}],
    "total": 2
}
```

- 单事务、账户 advisory lock；先取消 triggers（若 `include_triggers`），再取消 orders，避免「撤了子单保护又立刻 re-arm」。
- 只撤 `submitted|partial`；`filled/cancelled/expired` 进 `skipped`，不报错。
- 上限 `CANCEL_ALL_MAX=200`；超过返回 `next_cursor`/`partial=true`，要求再次调用（避免长事务锁账户）。
- `include_triggers` 默认 `false`：agent 说「撤所有单」通常指委托，不应顺手删掉止损保护；要撤保护必须显式 `true`。OCO 整组取消。
- 不新增 `cancel_all` 事件；逐单发 `order_cancelled`（与单笔撤单一致），批量本身落审计 `action="cancel_all"`。

### 7.3 工具/接口

- 新增 MCP `order_replace`、`order_cancel_all`（计数 +2；S2 后 79 → 81）。
- REST：`PUT /api/v1/order/{order_id}`、`POST /api/v1/order/cancel-all`；静态路径注册在动态路径之前，避免 `cancel-all` 被 `{order_id}` 吞掉。
- 返回：replace 返回 `{old_order_id, new_order_id, price, qty, filled_qty, frozen_delta, cancelled_reason}`；cancel_all 返回上面的结构。
- 审计：`replace_order`/`cancel_all` 各一条，detail 含旧/新 id、价格、数量、冻结差额、跳过原因。

### 7.4 改动点

| 文件/模块 | 改动 |
|---|---|
| `backend/app/trading/application/orders.py` | `replace_order`、`cancel_orders`（批量）；从 `liquidation.py` 提取公共撤单 helper |
| `backend/app/trading/domain/models.py` | `Order` 增 `replaces_order_id/replaced_by_order_id`（后者可只存旧单） |
| `backend/app/trading/domain/ports.py` | `list_orders(account_id, statuses, code, side, limit)`、`get_order_for_update` 复用 |
| `backend/app/trading/api/routes.py` | `PUT /order/{id}`、`POST /order/cancel-all` |
| `backend/app/agent/api/mcp_server.py` | `order_replace`、`order_cancel_all` |
| `backend/app/trading/application/liquidation.py` | 改用公共 `cancel_orders`，删除重复循环 |
| `docs/mcp-tools.md` | 总数 79 → 81；交易工具 7 → 9 |
| `docs/api-reference.md` | 新路由/参数/返回/拒码 |
| `docs/trading-engine.md` | 改单/批量撤语义、时间优先、冻结差额 |
| `docs/account-ledger.md` | 改单冻结差额公式 |

### 7.5 依赖

- 无前置片；但若 S1 已落地，replace 必须处理 `pending_fill` 保护的 re-parent（见 §7.1）。
- 与 S5 的拒因结构共用 `place_order` 校验函数；建议先抽 `validate_price/qty` 纯函数，避免两套。

### 7.6 验收

- 未成交买单 10.00×1000 → 改 10.20×800：旧单 `cancelled`（reason=replace），新单 `submitted`，`frozen_cash` 差额正确；`available_cash` 不为负。
- 部分成交 400 → 改价改量：新单 `filled_qty=400`、`remaining_qty=400`；旧单事件 `filled_qty=400`；成交明细仍挂旧 id。
- 改到 `new_qty < filled_qty` → `order.qty_below_filled`，旧单原样保留。
- 改已被撤/全成单 → `order.state_changed`/`order.already_filled`。
- 改单行情过期 → `quote.stale`，旧单不变（原子性）。
- 改单行情/价格越界 → `risk.price_out_of_cage` + 结构化 band（S5）。
- `cancel_all`：3 单中 1 单已被撮合成交 → 2 撤 1 skipped；`include_triggers=true` 时 OCO 整组取消；>200 单返回 partial。
- 并发：matcher 正在撮合旧单时 replace → 账户锁保证串行；旧单要么成交要么被改，不会双成交。
- 门禁同 S1。

### 7.7 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 冻结差额算错 | 高 | 纯函数 `replace_delta()` + 单测；不变量 `frozen_cash == Σ open buy frozen_remaining` |
| 旧单已部分成交，新单继承导致统计重复 | 中 | 文档写明「新单是累计视图，成交明细挂旧 id」；对账脚本按 `oms_trade` 汇总，不按新单 `filled_qty` 重复加 |
| 改单丢失时间优先 | 低 | 产品预期；文档写清；如需保留另开参数 |
| 改单与撮合并发 | 中 | 账户 advisory lock + 订单 FOR UPDATE；matcher `get_order_for_update` 复检 |
| 批量撤锁账户时间长 | 中 | 200 单上限 + partial；只拿一次账户锁；极端情况分批 |
| 保护单 re-parent 丢保护 | 中 | replace 事务内迁移 `pending_fill`；单测覆盖「部分成交后改单」 |

### 7.8 落地记录与偏差（2026-12-15，S3）

已实现：`orders.replace_order`（单事务原子撤旧+建新、继承累计成交、差额冻结、旧单
`replaced_by_order_id`、保护腿 re-parent/缩减、事件与审计同事务、全路径回滚）、
`orders.cancel_orders`（过滤、200/cursor 分页、`include_triggers`、逐单事件、批量审计）、
公共撤单 helper `orders.cancel_order_locked`（单笔撤单 / 批量撤 / 清算收口共用）、
REST `PUT /api/v1/order/{order_id}` 与 `POST /api/v1/order/cancel-all`（静态路径在动态前）、
MCP `order_replace` / `order_cancel_all`、迁移 `20261292_order_replaced_by`。

与上文设计的偏差/补充：

1. **没有 `pending_fill` 表/列**：保护腿在绑定期就是 `oms_order_trigger.status=pending_fill`
   （`parent_order_id` 指向买单），部分成交后同批腿转 `armed`。因此 re-parent 覆盖旧买单上
   全部未终结触发腿（`pending_fill` + `armed/paused/child_live`）：新量更小时按
   `min(原 qty, 新 qty)` 缩减；新量更大且该腿原本覆盖整张买单（`trigger.qty >= old_order.qty`）
   时随新单放大到 `new_order.qty`，显式更小的部分保护不放大。`reserved_qty` 始终夹在
   `qty` 以内；否则后续 `on_buy_fill` 按新单 id 查不到已激活的腿。
2. **replace 闸门范围（评审 P1 修复后）**：行情/涨跌停/价格笼子/申报单位、角色、比赛、
   kill_switch、held autoexec/时段、账户归属、资金/持仓之外，改单在**锁内**按新单口径重跑
   `place_order` 同一套平台/风控闸门（共用 `_buy_risk_gates`）：mandate 仓位/总仓/日亏损/笔数、
   异常暂停与 anomaly 判定、日亏损熔断、账户板块/打法规则、agent 自设规则。输入是**新增敞口**
   `price × (qty − filled_qty)`；笔数把本次改单当新增 1 笔（`count_orders_since` 的当前值 +1）。
   **买单一律过闸**，减量/降价也不豁免——与 `place_order` 同口径，避免「先小单占位再改大」绕过。
   拒单不新增 `order_rejected` 事件（设计只要求旧单取消事件），但会落
   `replace_order result=rejected` 审计；异常暂停/日亏损熔断的置位与该拒单审计同事务提交。
   自成交/重复委托不在本片范围（design §3.3 其余列），保持缺口。
3. **新单 `qty == filled_qty` 边界**：允许改到恰好等于已成交数量，新单直接落
   `filled`（`filled_at` 落库），不额外发事件；旧单仍发 `order_cancelled(reason=replace)`。
4. **`cancel_all` 分页与 skipped**：查询窗口只取 `submitted/partial`（历史终态不占 200 名额），
   按 id 升序；`cancelled` 只含本次撤成的在途单；窗口内并发转终态的行进 `skipped` 并带
   `order.already_filled` / `order.expired` / `order.state_changed`。`total = len(cancelled) +
   len(skipped)`（不含 triggers）。游标是上一批最后一单的 id 字符串（`order.bad_cursor` 校验）。
   撤单窗口闸与单笔撤单共用（`order.cancel_closed` / 两个竞价锁码）。
   `include_triggers=false`（默认）不碰保护单：保护子单（`parent_trigger_id` 非空）进
   `skipped`（`order.trigger_child`），保护腿与 `retry_count` 原样；`true` 先撤匹配触发腿
   （OCO 整组）再撤委托（含保护子单），子单终态回调看到已 cancelled 的腿，不消耗重试预算。
5. **幂等键随单迁移**：改单时旧单先清空 `idempotency_key` 并 flush，新单继承同一个 key；
   重放原 key 命中新单（连续改单命中最新的那张），不再返回已撤旧单。
6. **归档账户拒绝**：`replace_order` / `cancel_orders` 在预检与锁内重读都拒绝归档账户，
   统一 404 `account.not_found`（与下单同口径，不泄露存在性），不产生任何账务/订单副作用。
7. **`frozen_delta` 单位**：买单差额是元、卖单差额是股；REST/MCP 回执与审计均按此口径，
   文档与工具描述已写明，避免把卖单的 200 当成 200 元。
8. **清算复用 helper 而非 `cancel_orders`**：`LiquidateAccountAtMarket` 已持 advisory、
   已先撤保护腿、且在同一事务里把多张卖单的累计解冻扣在同一个账户对象上，因此复用
   `cancel_order_locked(protection_enabled=False, save_account_row=False)`，不再走批量撤的
   取锁/审计/保护联动路径。
9. **MCP/文档计数**：S1/S2 及其他切片后工具总数已是 96，本次 +2 = **98**（交易类 7 → 9）。
10. **共管账户 `trade_rule` 边界（P3 遗留，本轮不改代码）**：改单网关里 `agent` 自设
    `trade_rule` 按**原单 `agent_id`** 判——新单仍归属原 agent，不能因为改单调用方不同而
    换一套额度；角色闸门（`agent_role_gate`）按**调用方**判，owner/principal 直接改单时
    不因原 agent 角色被限。账户级 `rules`（板块/打法/mandate）与行情/资金/持仓仍按账户
    与改单后口径判。该差异已登记到 `docs/roadmap.md` 行 3 与 changelog 集成段。

## 8. S4 委托状态机补全 + 事件

### 8.1 状态机：不新增状态

| 需求词 | 现有映射 | 结论 |
|---|---|---|
| 已接受 | `submitted` | 已有；不发事件（入队不是新事实） |
| 部分成交 | `partial` | 已有；`order_partial` |
| 全部成交 | `filled` | 已有；`order_filled` |
| 已撤 | `cancelled` | 已有；`order_cancelled` |
| 已拒 | 无状态，`trading.order_rejected` 事件 | 已有；拒单不入队，所以没有 order_id |
| 已过期 | `expired` | 已有；`order_expired` |
| 已触发 | 无 | **新增 `trading.order_triggered`** |

**不新增 `accepted` 状态**：`submitted` 就是已接受；再加一个状态会让现有 5 态查询、前端标签、事件映射全部要改，收益为零。
**不新增 `rejected` 状态**：前置拒单没有订单行；如果硬加状态，要么先建订单再拒（污染订单表/冻结），要么建空订单（无意义）。事件 + `oms_order_reject` 已经够。

### 8.2 新事件 `trading.order_triggered`

触发单（OCO/条件单）在**子单结果确定后**发一条：

```json
{
  "type": "trading.order_triggered",
  "subject_type": "stock",
  "subject_id": "600000",
  "severity": 0,
  "origin": "trading",
  "dedupe_key": "trigger:11:1",
  "payload": {
    "trigger_id": 11,
    "account_id": "…",
    "agent_id": "…",
    "code": "600000",
    "side": "sell",
    "kind": "oco_stop",
    "oco_group": "…",
    "oco_role": "stop",
    "trigger_spec": {"type": "price", "op": "<=", "value": "9.50"},
    "trigger_snapshot": {
      "price": "9.49", "prev_close": "10.00", "change_pct": "-5.10",
      "seal_volume": null, "sealed": false, "as_of": "2026-12-02T10:31:02+08:00"
    },
    "action": {"type": "far_limit", "price": "9.31", "requested_price": "9.31", "clamped": false},
    "qty": 1000,
    "child_order_id": 456,
    "child_status": "submitted",
    "rejection": null,
    "sibling_trigger_id": 12,
    "position_qty": 1000,
    "sellable_qty": 1000,
    "gaps": []
  }
}
```

- **severity**：`oco_stop`/`stop_loss` 用 0（P0，保命）；其余 1（P1）。目录默认 P1，发事件时按 kind 覆盖。
- **subject**：`subject_type="stock"`、`subject_id=code`，与 `order_rejected` 一致；账户受众仍按 payload `account_id` 路由。**不用 `subject_type="trigger"`**：新 subject type 要改前端标签、可见性规则、受众解析，收益低；触发单 id 放 payload 即可。
- **dedupe**：`trigger:{trigger_id}:{fire_seq}`，一次触发尝试一条；崩溃重试同 `fire_seq` 不会重复。
- **子单被拒**：`child_status="rejected"`，`rejection` 带 S5 的结构化对象；同时 `place_order` 已发 `trading.order_rejected`。两条事件语义不同（「你的条件触发了」vs「子单被拒」），都保留。
- **不发事件的情况**：arm/cancel/expire 不发（查询可见 + 审计）；`PROTECTION_FAILED` 用 S6 的 `risk.anomaly_pause`，不新增 `trigger_failed` 事件。

### 8.3 复用与事件 payload 增量

| 事件 | 改动 |
|---|---|
| `trading.order_filled` | payload 增 `origin`、`parent_trigger_id`（子单成交时 agent 能关联） |
| `trading.order_partial` | 同上 |
| `trading.order_cancelled` | payload 增 `origin`、`parent_trigger_id`、`replaced_by_order_id`；改单旧单 reason="replace" |
| `trading.order_expired` | payload 增 `origin`、`parent_trigger_id` |
| `trading.order_rejected` | payload 增 `origin`、`trigger_id`、`reject_id`、`rejection` |
| `trading.order_triggered` | 新增 |

**不新增 `order_accepted`/`order_replaced`/`trigger_cancelled`/`trigger_expired`**：分别由 `submitted`（无事件）、`order_cancelled + reason/replaced_by`、查询 + 审计、查询 + `expired` 表达；新增同义事件会让订阅者重复处理并扩大 catalog。

### 8.4 订阅默认值与前端

- `backend/app/shared/events/domain/catalog.py`：`EVENT_SEVERITY["trading.order_triggered"] = 1`（默认），实际发事件按 kind 覆盖 0。
- `defaults.py`：`DEFAULT_SUBSCRIPTIONS` 增加 `trading.order_triggered`（与 filled/rejected/cancelled 同级），否则新 agent 默认收不到自己的触发结果。
- 前端 `frontend/src/lib/event-catalog.ts` + `labels.ts`：事件类型、中文标签「条件触发」、severity 颜色、筛选；`order_query(kind=triggers)` 的触发单状态标签。
- 事件渲染：`render.py` 增加 `order_triggered` 文案（条件/动作/子单 id/拒因），不能只显示 JSON。

### 8.5 改动点

| 文件/模块 | 改动 |
|---|---|
| `backend/app/trading/application/events.py` | `triggered_event()`；`order_event/rejected_event` payload 增量 |
| `backend/app/shared/events/domain/catalog.py` | 注册 `trading.order_triggered` |
| `backend/app/shared/events/domain/defaults.py` | 默认订阅 |
| `backend/app/shared/events/domain/render.py` | 文案 |
| `frontend/src/lib/event-catalog.ts` / `labels.ts` | 类型/标签/筛选 |
| `docs/event-catalog.md` | P0/P1、payload、dedupe、订阅者 |
| `docs/mcp-tools.md` | `order_query(kind=triggers)` 返回值 |
| `backend/app/agent/api/mcp_server.py` | 工具描述/`order_query` 分支 |

### 8.6 依赖

- S1/S2 的触发点；没有触发单就没有事件来源。
- S5 的 `rejection` 结构（`order_triggered.payload.rejection`）。

### 8.7 验收

- `catalog.py` 注册后 `check_docs.py` 通过；`docs/event-catalog.md` 的事件名能被注册表解析。
- 发一条 OCO 止损触发 → `trading.order_triggered` severity 0，dedupe `trigger:{id}:{seq}`，payload 子单 id/状态正确。
- 同一 trigger 同 `fire_seq` 重放 → 事件只投一次。
- 子单被拒 → `order_triggered.child_status="rejected"` + `order_rejected` 两条都收到，payload 可关联。
- 默认订阅的新 agent 能收到 `order_triggered`；老 agent 不订阅也仍能用 `order_query`。
- 前端事件列表显示「条件触发」中文标签，不出现裸 `trading.order_triggered`。
- `pytest tests/test_event_catalog*.py tests/test_mcp*.py -q`；`check_docs.py` 0 error。

### 8.8 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 事件与子单不同事务，出现「触发了但子单没建」 | 中 | 触发事件在子单结果确定后发；`child_status` 明确；崩溃恢复按幂等键补 |
| P0 触发事件吵醒无关 agent | 中 | 账户受众 + `target_agent_id`（有 agent 时）；默认只投账户绑定者 |
| 前端漏标签导致事件不可读 | 低 | S4 验收包含前端类型/标签；`check_docs` 不查前端，需单测/构建 |
| 事件 payload 过大 | 低 | `trigger_snapshot`/`rejection` 限字段；不塞完整盘口 |

## 9. S5 拒因结构化

> **落地进度（2026-12-15）**：**MCP 透传 detail 已落地**（含 PR #327 复审修复）。
>
> **接口**：`ArenaError.detail` 接 REST 的 `data.detail`（仅 dict，非 dict 当没有）；`_gap` 在有
> detail 且清洗后非空时，在 `gap` 末尾追加 `｜细节：{…}`——**紧凑 JSON**（`separators=(",",":")`，
> `ensure_ascii=False`），机器直接 `json.loads` 即可，不再有 `k=v, k=v` 的分隔符歧义。
> `｜细节：` 前缀保留，细节段永远是 `gap` 的**最后一段**（message 里碰巧含同名前缀时用 `rsplit` 切）。
>
> **键序**：`expected`、`suggest` 排最前（键名匹配**不区分大小写**，输出保留原始拼写），其余键名升序。
> 键名不归一化改写（`Expected` 与 `expected` 并存时都算优先级键，按原键名排序）。
>
> **值**：MCP 层不改写数值口径——标量原样（非 JSON 原生类型 `Decimal`/`date`/`UUID`/`datetime`
> 转 `str`），容器原样成 JSON 树（`list`/`tuple` 都成数组）。
>
> **过滤（键名 + 值双重）**：
> - 敏感键：键名转小写去 `_`/`-` 后含 `token`/`password`/`passwd`/`pwd`/`secret`/`apikey`/`accesskey`/
>   `privatekey`/`authorization`/`authorisation`/`cookie`/`credential`/`sessionid` 的**整条不输出**；
> - 敏感值：字符串标量（含嵌套容器里的每个标量）命中
>   `(?i)(?<![A-Za-z0-9])(bearer\s+\S+|authorization\s*:|token\s*=|api[_-]?key\s*[=:]|secret\s*[=:]|pass(?:word|wd)?\s*[=:]|pwd\s*[=:]|access\s*token\s*[=:]|refresh\s*token\s*[=:])`
>   或 DSN 内嵌口令 `://[^/@\s]+:[^/@\s]+@` 的**整条不输出**（顶层条目整个丢弃；嵌套 dict 丢该键、
>   list 丢该元素；容器里的条目全被丢掉时该容器本身也不输出）。前导用 `(?<![A-Za-z0-9])` 而不是
>   `\b`：`_` 在 `\b` 里算词字符，`x_token=…` 会漏；驼峰 `accessToken`/`refreshToken` 由
>   `access\s*token` 一类模式覆盖（大小写不敏感）。判据是**赋值/头部/D SN 形态**，普通自然语言
>   （「token 是凭证名」）与不带口令的 URL 不误杀。
> - **严格 JSON**：非有限浮点（`NaN`/`Infinity`/`-Infinity`，严格 JSON 非法）在清洗阶段转成字符串；
>   `json.dumps(..., allow_nan=False)` 再兜一层，万一漏网就走 `_gap` 的兜底降级旧文本。
> - 不回显请求体/用户输入；不把 REST 之外的任何东西塞进 detail。
>
> **遍历与深度**：清洗是**迭代**遍历（显式栈，不递归）。容器嵌套超过 `_MAX_DETAIL_DEPTH=20` 层或
> 出现循环引用 → 折叠成 `"…"`（`_gap` 永不 `RecursionError`）。`_gap` 外层另有
> `try/except Exception` 兜底：渲染环节任何意外都降级为不带细节段的旧文本（错误渲染是最后一环，不能再抛）。
>
> **长度上界**：细节段 `_DETAIL_MAX_CHARS=600` 字符、整条 gap `_GAP_MAX_CHARS=1200` 字符。
> 装不下时按条丢弃低优先级的尾部条目，JSON 末尾补 `…`（解析前去掉尾部 `…` 再 `json.loads`）；
> 只剩最高优先级一条且是字符串值时把字符串截短；是容器时整条放弃（不输出半截 JSON）。
> 整条 gap 上界只在追加细节段时生效——**无 detail 时文本与旧版逐字一致**。
>
> **契约落点**：`docs/mcp-tools.md` §一 只留一行指针 + 截断解析规则（技能包 zip 不含
> `design/execution-chain.md`，agent 看不到 design，所以「截断后去掉尾部 `…` 再 `json.loads`」
> 必须内联；那一节被切进技能包 `references/tools-index.md`，单文件预算 10240 字节，
> 2026-12-15 实测 10066、余量 174 字节）；完整规则就是本节。
> 用例 `backend/tests/test_mcp_error_detail.py`（35 条）。
>
> 本节**其余部分未做**：统一的 `rejection` 对象（`price_band`/`counters`/`facts`/`resume`）、
> `domain/price_band.py` 单一区间事实源、`oms_order_reject` 落库与 `order_query(kind=rejections)`
> 查询、`_gap` 返回结构化 `rejection` 字段。
> 即：agent 现在能**看到**后端已有的 detail，但还没有跨拒码统一的拒因结构。

### 9.1 目标结构

所有前置拒单返回统一 `rejection`：

```json
{
  "code": "risk.mandate.trades",
  "scope": "platform",
  "message": "今日自主下单笔数已达上限 5/5",
  "price_band": {
    "limit_up": "11.00", "limit_down": "9.00",
    "cage_lo": null, "cage_hi": null,
    "effective_lo": "9.00", "effective_hi": "11.00",
    "basis": "limit", "as_of": "2026-12-02T10:31:00+08:00",
    "gaps": []
  },
  "counters": [
    {"name": "trades_today", "used": 5, "limit": 5, "unit": "笔", "scope": "agent"}
  ],
  "facts": {"required": null, "available": null},
  "resume": "今日不再开新仓；等下一交易日或让 owner 调整 mandate",
  "reject_id": 789
}
```

- **`price_band`**：当时有效价格区间（涨跌停 ∩ 笼子）；缺数据用 `null` + `gaps`，不填 0。
- **`counters`**：额度类，`used/limit`；最多 5 条。
- **`facts`**：资金/持仓等非额度数值，`required/available`；字段随拒码。
- **`resume`**：给 agent 的下一步；与 MCP `CODE_HINT` 不重复造两套——REST 只对新增码写，老码留空，MCP 继续用 `CODE_HINT`。

### 9.2 单一价格区间事实源

新增 `backend/app/trading/domain/price_band.py`：

```python
@dataclass(frozen=True)
class PriceBand:
    limit_up: Decimal | None
    limit_down: Decimal | None
    cage_lo: Decimal | None
    cage_hi: Decimal | None
    effective_lo: Decimal | None
    effective_hi: Decimal | None
    basis: str
    as_of: datetime | None
    gaps: tuple[str, ...]

def effective_band(code, side, quote, book) -> PriceBand: ...
def check_price(code, side, price, quote, book) -> list[str]:
    band = effective_band(...)
    # 只在这里判断越界，返回 risk.price_out_of_cage / quote.no_prev_close
```

`domain/matching.py::price_cage/check_price` 改为调用 `price_band`，**禁止两套区间计算**。拒绝时把 `PriceBand` 序列化进 `rejection.price_band`；保护单动作定价也用同一个函数（见 §5.5）。

### 9.3 各拒码的 counters/facts

| 拒码 | price_band | counters | facts |
|---|---|---|---|
| `risk.price_out_of_cage` | ✅ | — | `price` |
| `risk.bad_qty` / `risk.bad_price` | ✅（若行情可取） | — | `price/qty` |
| `risk.insufficient_cash` | ✅ | — | `required/available/est_fee` |
| `risk.insufficient_position` | ✅ | — | `required_qty/sellable_qty` |
| `risk.mandate.position` | ✅ | `position_pct used/limit` | 当前市值/净值 |
| `risk.mandate.gross` | ✅ | `gross_pct used/limit` | 总市值/净值 |
| `risk.mandate.daily_loss` | ✅ | `daily_loss_pct used/limit` | day_start_equity/equity |
| `risk.mandate.trades` | ✅ | `trades_today used/limit` | — |
| `risk.mandate.board/playbook/forbidden` | ✅ | — | `board/playbook` |
| `risk.held_order_quota_exceeded` | ✅ | `held_orders_today used/limit` | — |
| `risk.breaker.daily_loss` | ✅ | `daily_loss_pct used/limit` | breaker id/day |
| `risk.breaker.anomaly_pause` | ✅ | `order_amount/orders_last_hour/orders_today` | rule |
| `risk.breaker.self_trade` | ✅ | `wash_count/amount` | window/counterparty |
| `risk.protection_unavailable` | ✅ | `engine_age_seconds` | last_run_at |
| `quote.missing/stale/no_prev_close` | ✅（可能空） | — | quote as_of/age |
| `role.trading_disabled` / `contest.*` | ✅（best effort） | — | contest status |

### 9.4 采集方式：`RejectionContext`

在 `place_order` 开头 best-effort 取 `quote/book`（异常只记 gap，不抛），之后按闸门顺序填充：

```python
ctx = RejectionContext(code, side, price, qty, account_id, agent_id, access, session_id)
ctx.quote, ctx.book = await _safe_market(...)   # 失败只记 ctx.gaps，不改变闸门顺序
...
ctx.add_counter("trades_today", used, limit, unit="笔", scope="agent")
...
except DomainError as exc:
    rejection = ctx.build(exc)                  # 统一结构
    reject_id = await repo.add_rejection(rejection)
    await repo.emit(rejected_event(..., rejection=rejection, reject_id=reject_id))
    await _audit(..., detail={**exc.detail, "rejection": rejection.to_dict()})
    await repo.commit()
    raise exc.with_rejection(rejection)          # 让 REST/MCP 拿到同一个结构
```

要点：

- **不改变闸门顺序**：提前取行情只是为了填 `price_band`，行情闸门仍在原位置抛 `quote.*`；角色/比赛/kill switch 仍先拒。
- **`RejectionContext` 不查 DB**：mandate/held/anomaly 的 used/limit 在各自检查处已有变量，直接 `add_counter`；避免重复查询。
- **`DomainError` 不塞 trading 结构**：用 `detail["rejection"]` 承载，保持 shared kernel 纯净；REST 的 `api_error` 原样透出 detail。
- **唯一汇聚点**：`place_order` 的 `except DomainError` 已经是唯一出口（现状就是先 emit + 审计再 raise），在这里统一构建/落库/透传，避免每个拒码手写。

### 9.5 存储与查询

- 每次拒单写 `oms_order_reject`（见 §4.3）；`reject_id` 返回给 agent。
- `order_query(kind="rejections", since=None, code=None, limit=20)`：默认当日、按时间倒序；字段含 `rejection`。
- REST `GET /api/v1/portfolio/rejections`（agent 身份；只能看自己账户）。
- 审计 detail 同步写 `rejection`，owner 可在审计页查。

### 9.6 REST/MCP 透出

REST（`api_error` 已有 `data.detail`）：

```json
{
  "code": 403,
  "message": "今日自主下单笔数已达上限 5/5",
  "data": {
    "code": "risk.mandate.trades",
    "message": "…",
    "detail": {"rejection": {…}}
  }
}
```

MCP（必须改 `_request`）：

```python
class ArenaError(Exception):
    def __init__(self, message, *, code=None, detail=None):
        ...
        self.detail = detail
        self.rejection = (detail or {}).get("rejection")

# _request
raise ArenaError(f"HTTP {status}: {message}", code=code, detail=data.get("detail"))

# _gap
return {
    "fact": None,
    "gap": "[code] message｜有效价格 9.00~11.00｜trades 5/5｜下一步：…",
    "evidence": "MCP → REST",
    "as_of": rejection.get("price_band", {}).get("as_of"),
    "rejection": rejection,          # 新增结构化字段，旧 agent 忽略即可
}
```

- `gap` 仍保留人类可读字符串（兼容现有 agent/prompt）；新增 `rejection` 是**追加字段**，不破坏 `{fact,gap,evidence,as_of}` 契约。
  **已落地的只是「detail 进 gap 文本」**（见本节开头的落地进度），`rejection` 结构化字段本身还没做。
- `CODE_HINT` 增加新码：`trigger.*`、`order.trigger_child_immutable`、`order.bad_target`、`risk.self_trade`、`risk.protection_unavailable`。
- 工具描述里写明「拒单看 `rejection`，不要原样重试」。

### 9.7 改动点

| 文件/模块 | 改动 |
|---|---|
| `backend/app/trading/domain/rejections.py` | `PriceBand/Counter/Rejection/RejectionContext`；`scope_of` 扩展新码 |
| `backend/app/trading/domain/price_band.py` | 新增 `effective_band` |
| `backend/app/trading/domain/matching.py` | `check_price` 复用 `effective_band` |
| `backend/app/trading/application/orders.py` | 开头 `_safe_market`；各闸门 `add_counter`；`except` 构建/落库/透传 |
| `backend/app/trading/infrastructure/models.py` | `OmsOrderReject` |
| `backend/app/trading/infrastructure/sql_repository.py` | `add_rejection/list_rejections` |
| `backend/app/trading/api/routes.py` | rejections 查询；错误处理不变（`api_error` 透 detail） |
| `backend/app/agent/api/mcp_server.py` | ✅ 已落：`ArenaError.detail`；`_request` 保留 detail；`_gap` 追加 `｜细节：…`。未落：`_gap` 返回 `rejection` 结构化字段；`CODE_HINT` 新码 |
| `docs/api-reference.md` | 错误体 `rejection` 契约、拒码表 |
| `docs/mcp-tools.md` | 工具返回/错误说明 |
| `docs/data-model.md` | `oms_order_reject` |

### 9.8 依赖

- 无前置片；S1/S2/S3 的拒因都走这里。
- 与 S1 的 `effective_band` 是同一个纯函数；建议 S5 先抽 `price_band`，S1 直接复用，避免 S1 先写一套再改。

### 9.9 验收

- 每条拒码的集成测试断言 `rejection.price_band/counters/facts/resume` 至少一个非空；`risk.insufficient_cash` 的 `required/available/est_fee` 精确。
- 创业板保护单被拒（若动作价越界）→ `price_band.effective_lo=8.82` 示例正确。
- `order_query(kind=rejections)` 能查到刚被拒的尝试，`reject_id` 与 MCP `rejection.reject_id` 一致。
- MCP `_gap` 返回 `rejection` 对象；旧 agent 只读 `gap` 仍工作。
- 审计 detail 含完整 rejection；append-only。
- 不变量：`rejection` 不含密码/apikey/内部堆栈。
- 门禁同 S1。

### 9.10 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 提前取行情改变闸门顺序 | 中 | 只取不抛；行情闸门仍在原位置抛；角色/比赛仍先拒 |
| `rejection` 过大导致事件/响应膨胀 | 低 | 限 counters 5、facts 10、gaps 5；不塞盘口全量 |
| 旧 agent 解析 `gap` 字符串失败 | 低 | 保留原字符串格式；`rejection` 仅追加 |
| 拒单表写入放大 | 中 | 只写被拒尝试；保留期/索引；必要时异步（第一版同步，量小） |
| 两套价格区间漂移 | 高 | `effective_band` 唯一实现；`check_price`/动作定价/拒因都用它；单测对拍 |

## 10. S6 breakers 完整枚举 + 解除路径

### 10.1 枚举

| kind | scope | 触发 | 拦什么 | 自动失效 | 解除 | 事件 |
|---|---|---|---|---|---|---|
| `kill_switch` | 全局 | owner 手动 | 所有新委托（买卖都拦） | 否 | owner `POST /risk/kill-switch {enabled:false}` | `system.kill_switch`（已有） |
| `daily_loss` | 账户×日 | 当日亏损 ≥ mandate `max_daily_loss_pct` | 只拦 BUY | 跨日 | 账户 owner / owner / admin；`POST .../breaker/clear` | `risk.daily_loss_limit`（已有） |
| `anomaly_pause` | 账户×日 | 单笔>20万 / 近1小时≥20笔 / 当日≥100笔 | 只拦 BUY | 跨日 | 同上 | `risk.anomaly_pause`（已有） |
| `self_trade` | 账户×日 | S7 的重复/冲突/principal wash | 只拦 BUY | 跨日 | owner / admin；需备注 | 复用 `risk.anomaly_pause`，`rule="self_trade"` |
| `protection_failed` | 账户×日 | S1 止损腿子单拒/重试超限/余仓失去保护 | 只拦 BUY | 跨日 | owner / admin；需备注 | 复用 `risk.anomaly_pause`，`rule="stop_leg_failed"` |
| `data_stale`（可选） | 全局/会话 | 行情源 >5 分钟无更新 | 暂停触发 + 新 BUY | 行情恢复自动 | 自动/owner 强制 | 复用 `system.data_gap`？见 §10.4 |

**为什么复用 `risk.anomaly_pause` 而不是新增 `risk.protection_failed`/`risk.self_trade`**：

- 现有 agent 默认订阅 `risk.anomaly_pause`（P0），语义是「账户被暂停、需要人处理」；
- 新事件要改 catalog、默认订阅、前端标签、技能包，收益只是换一个名字；
- 用 `payload.rule` 区分细分原因，`risk_get` 同时返回 `rule`，足够定位。
- 如果 owner 认为合规事件必须独立类型，再在 S6 实现时升级（设计不阻塞）。

### 10.2 `protection_failed` 置位规则

在 `TriggerEngine`/`ProtectionService` 中，满足任一条件：

1. 止损腿子单被 `place_order` 拒（非用户主动撤）：`risk.*`/`order.*`；
2. 止损腿子单撤/废且 `retry_count > MAX_PROTECTION_RETRY`，持仓仍 >0；
3. 连续 N 轮（默认 3）评估 `block("t1.unsellable")` 且已跨过下一个交易日（说明 T+1 解锁后仍卖不出，通常是数据/持仓异常）；
4. 人工卖出导致组预留降到 0，但 `position.qty_total > 0` 且该组是唯一保护（说明保护被人工操作吃掉；仅记录，不一定要熔断）。

置位：`risk_breaker(kind="protection_failed", day=today, rule="stop_leg_failed", note=trigger_ids)`；发 `risk.anomaly_pause`（`rule="protection_failed"`，P0，定向 agent）；审计 `breaker.trip`。**只拦 BUY**，卖出/撤单放行。

### 10.3 解除路径

| 场景 | 路径 | 权限 | 必填 |
|---|---|---|---|
| 账户级熔断（daily_loss/anomaly/self_trade/protection_failed） | `POST /api/v1/my/accounts/{id}/breaker/clear` | 账户 owner | `reason` |
| 同上 | `POST /api/v1/risk/breakers/{id}/clear` | owner（X-ZT-Key） | `reason` |
| 同上 | `POST /api/v1/admin/risk/breakers/{id}/clear` | admin | `reason` |
| kill_switch | `POST /api/v1/risk/kill-switch {enabled:false, reason}` | owner | `reason` |
| 自动 | 跨交易日 `is_active(today)` 为 false | 系统 | — |

- 解除必须写审计（`breaker.clear`），detail 含 breaker id/kind/rule/note/reason/actor。
- **不提供盘中自动解除**（价格回升、时间过去都不解除）；保护失败/自成交必须人工确认。
- `risk_get(view="breakers", status="active")` 返回 `kind/rule/day/note/clear_path/resume`；agent 能看懂「为什么被暂停、找谁解」。

### 10.4 文档漂移：`freeze_all` / `deleverage` / `flatten`

`backend/CLAUDE.md:73` 声称有全局级 `freeze_all/deleverage/flatten`，代码没有。处理建议（需 owner 拍板，见 §15 Q6）：

- **方案 A（推荐）**：只实现 `freeze_all`（owner 一键禁止某比赛/账户组新开仓，复用 `kill_switch` 的拦截点，但作用域是组而不是全局）；`deleverage`/`flatten` 不新造，直接复用 `liquidation.py` 的管理员平仓动作，并在文档里改名为「管理员强制平仓」。
- **方案 B**：从 `backend/CLAUDE.md` 删除这三个词，只保留 `kill_switch` + `risk_breaker` 现状；等有需求再设计。
- **不做**：保留文档承诺但不实现——这是最差选项，会让 owner/agent 以为有降杠杆开关。

`data_stale` 也先不落 `risk_breaker`：它是「数据健康」不是「账户风控」，建议放 `system` 健康检查 + `risk_get` 只读展示；若要拦单，用 `kill_switch` 或 `risk.protection_unavailable`，不新增 kind。这样避免把「数据故障」和「交易违规」混在一张表。

### 10.5 改动点

| 文件/模块 | 改动 |
|---|---|
| `backend/app/trading/domain/breaker.py` | `BreakerKind` 增 `SELF_TRADE/PROTECTION_FAILED`；`rule` 字段；`is_active` 不变 |
| `backend/app/trading/application/breaker.py` | 通用 `trip_breaker(kind, rule, note)`；`protection_failed` 置位；事件复用 `risk.anomaly_pause` |
| `backend/app/trading/application/anomaly.py` | payload 增 `rule`；`active_anomaly` 按 kind/rule 查 |
| `backend/app/trading/application/orders.py` | 熔断检查覆盖新 kind（只拦 BUY）；`risk_get` 展示 |
| `backend/app/trading/application/trigger_engine.py` | 保护失败置位/解除后的恢复 |
| `backend/app/trading/api/routes.py` / `admin_risk_routes.py` | 列表/解除返回 `rule/resume`；reason 必填 |
| `backend/app/trading/infrastructure/models.py` | `RiskBreaker.rule` |
| `docs/risk-control.md` | 枚举表、解除路径、保护失败语义、`freeze_all` 处理 |
| `docs/api-reference.md` | 拒码/解除接口 |
| `docs/event-catalog.md` | `risk.anomaly_pause` payload 增 `rule`（不新增类型） |

### 10.6 依赖

- `protection_failed` 依赖 S1；`self_trade` 依赖 S7；`daily_loss/anomaly/kill_switch` 已存在。
- 解除 API 已有三处，复用，不新建路由。

### 10.7 验收

- `risk_get(view=breakers)` 返回新 kind/rule/clear_path；agent 能按路径解除（有权限时）。
- `protection_failed`：止损子单被拒 → 熔断置位 + `risk.anomaly_pause`（rule=protection_failed）+ 只拦 BUY；owner 解除后恢复。
- `self_trade`：S7 触发 → 熔断 + 事件；解除审计。
- 跨日自动失效：`day` 为昨天 → `is_active(today)=false`；不误拦。
- kill_switch 解除：owner 路由；非 owner 403；审计。
- 解除必须带 reason；空 reason 422。
- 不改变现有 daily_loss/anomaly 行为（回归测试）。
- 门禁同 S1。

### 10.8 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 新 kind 被旧查询漏掉 | 中 | `list_breakers` 不过滤 kind；前端标签补；回归测试 |
| `protection_failed` 误报（T+1/停牌） | 中 | 只在「子单被拒/重试超限」置位；T+1 只 block 不置位；停牌记 gap |
| 解除权限过宽 | 高 | 账户 owner/owner/admin 三档；reason + 审计；比赛账户仅 owner/admin |
| 复用 `risk.anomaly_pause` 语义混淆 | 低 | payload `rule` + `risk_get.resume` 区分；文档写清 |
| `freeze_all` 方案未定 | 中 | §15 Q6 让 owner 拍板；未定前不改 `backend/CLAUDE.md` 承诺（避免两头不一致） |

## 11. S7 自成交保护

### 11.1 先澄清：不是撮合内对敲

`plan_fills` 只从外部 `book.bids/asks` 取量，两个平台订单不会互相成交。所以本设计不建「订单交叉检测器」，而是两层：

1. **执行层（同账户）**：重复委托、反向冲突委托，防止 agent 自己制造对手盘/重复暴露。
2. **合规层（同 principal 多账户）**：时间窗口内反向下单，模拟券商 wash-trade 监控；比赛账户默认阻断，个人账户默认只监控。

### 11.2 执行层规则

| 码 | 条件 | 动作 | 说明 |
|---|---|---|---|
| `risk.duplicate_order` | 同账户、同代码、同方向、同价格、同数量，已有 open 单，且窗口 `DUPLICATE_WINDOW_SECONDS=60` | 拒新单 | 如果带了相同 `idempotency_key`，走幂等返回原单，不拒 |
| `risk.conflicting_order` | 同账户、同代码、反方向，已有 open 单 | 拒 BUY；SELL 放行 | 卖出可能是减仓/纠错，不应被拦；买入同时有卖单是典型「左手倒右手」 |
| `risk.self_trade` | 同 principal、不同账户、同代码、反方向，窗口 `SELF_TRADE_WINDOW_SECONDS=60`，金额 ≥ `SELF_TRADE_MIN_AMOUNT=10000` | `monitor` 只审计；`block` 拒新单 + 置 `SELF_TRADE` 熔断 | 只对「新单」拦；已成交的对手方无法撤销，审计+通知 |

- 重复/冲突检查在 `place_order` 的「资金/持仓」之前（拿到账户锁后），只查 `oms_order` 的 open 单；不查历史成交。
- `idempotency_key` 优先：同 key 命中返回原单，不触发重复拒单。
- 错误 detail 带 `existing_order_id/code/side/price/qty`，让 agent 知道撞了哪张单。

### 11.3 Principal wash 监控

- principal 解析：`capital_account.principal_id`（owner）；同一 owner 下多个 agent/账户视为同一 principal。
- 查询：`oms_trade` join `capital_account`，`principal_id`、`code`、`side` 反方向、`traded_at >= now - window`、`amount >= min_amount`；排除同一 `account_id`（同账户的反向是调仓，不是跨账户 wash）。
- 命中：
  - `monitor`：写审计 `self_trade.detected`，detail 含两个 account/agent/trade ids；可发 `risk.anomaly_pause`（P1，不置熔断）或只审计（建议第一版只审计，避免噪音）。
  - `block`（比赛账户默认）：拒新单 `risk.self_trade`，置 `SELF_TRADE` 熔断（账户×日），发 `risk.anomaly_pause` rule=`self_trade`（P0）；审计对手方。
- 窗口/金额可配：`SELF_TRADE_WINDOW_SECONDS`、`SELF_TRADE_MIN_AMOUNT`、`SELF_TRADE_MODE=off|monitor|block`；比赛覆盖为 `block`。
- 误报：同一 owner 的不同策略有意对冲；提供 `capital_account.rules.allow_self_trade`（默认 false，比赛不可开）让 owner 显式放行；放行也仍审计。
- 不阻断卖出：wash 拦截只拦「新开仓方向」（BUY）；卖出减仓放行，避免风险无法释放。

### 11.4 改动点

| 文件/模块 | 改动 |
|---|---|
| `backend/app/trading/domain/self_trade.py` | 新增 `SelfTradeDecision`、重复/冲突判定纯函数 |
| `backend/app/trading/application/self_trade.py` | 新增 `SelfTradeGuard.check_place()`/`check_principal()` |
| `backend/app/trading/application/orders.py` | 在资金/持仓前调用 guard；拒因结构化 |
| `backend/app/trading/domain/ports.py` | `list_open_orders_by_code_side`、`list_principal_trades` |
| `backend/app/trading/infrastructure/sql_repository.py` | 实现查询（投影，不 import 其他域 ORM） |
| `backend/app/trading/application/breaker.py` | `SELF_TRADE` 置位/事件复用 |
| `backend/app/core/config.py` | `SELF_TRADE_*` 配置 |
| `docs/risk-control.md` | 自成交两层、窗口、模式、误报处理 |
| `docs/api-reference.md` | 新拒码/结构化字段 |
| `docs/glossary.md` | 自成交/重复委托/冲突委托术语 |

### 11.5 依赖

- 无前置片；但建议在 S1/S3 之后做，避免与下单主路径改动冲突。
- `SELF_TRADE` 熔断依赖 S6 的枚举/解除路径。

### 11.6 验收

- 同账户同代码同方向同价同量 60 秒内第二次下单 → `risk.duplicate_order`；同 `idempotency_key` → 返回原单。
- 同账户同代码 BUY open + 新 SELL → 放行；SELL open + 新 BUY → `risk.conflicting_order`。
- 同 principal 两账户 60 秒内一买一卖、金额 ≥1万 → `monitor` 只审计；`block` 拒新单 + `SELF_TRADE` 熔断 + 事件。
- 不同 principal → 不拦；同账户反向 → 不算 principal wash。
- 窗口边界（59s/61s）、金额边界（9999/10000）正确。
- 比赛账户默认 block；个人默认 monitor；`allow_self_trade=true` 放行但仍审计。
- 不拦卖出减仓。
- 门禁同 S1。

### 11.7 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 误报阻断正常调仓 | 高 | 只拦 BUY；同账户反向不算 wash；`allow_self_trade` 白名单；先 monitor 后 block |
| principal 解析错（agent 多用户） | 高 | 用 `capital_account.principal_id`，不猜 agent 归属；单测覆盖 |
| 查询慢（oms_trade 大表） | 中 | 索引 `(code, traded_at)`、`(account_id, traded_at)`；窗口 60s；limit |
| 自成交事件风暴 | 中 | dedupe `self_trade:{principal}:{code}:{day}`；一次/日 |
| 拦截后风险无法释放 | 高 | 卖出永远放行；只拦新开仓 |

## 12. 交易时段改动的安全边界

> 这一节是「条件单/原生止损改撮合与风控核心」的发布纪律，不是建议。对照 `docs/time-semantics.md` 的时间轴与 `docs/deployment.md` 的环境隔离。

### 12.1 改动分级

| 级别 | 改动 | 允许发布窗口 | 盘中可否热更 |
|---|---|---|---|
| **A 类·账务/撮合核心** | `_settle`、冻结/解冻、`plan_fills`、`price_band` 重构、`list_open_orders` 排序 | **仅非交易日或收盘后 15:30–次日 09:00** | ❌ 禁止 |
| B 类·新能力（默认关闭） | `oms_order_trigger` 表、触发引擎、OCO/条件单、新事件、新工具 | 收盘后；开关默认 `false` | ❌ 代码不热更；只允许改开关 |
| C 类·只读/展示 | `position_query.protected_qty`、拒因查询、前端标签 | 任意，但前端需回归 | ✅ |
| D 类·纯文档 | 本设计、research、README/roadmap/changelog | 任意 | ✅ |

**判定口径**：只要改了「已有订单会走到的分支」就是 A/B 类；只加新表、新工具、新事件且默认关闭是 B 类。A/B 类发布前必须在**非交易时段**完成迁移 + 冒烟；盘中只允许「关开关」降级，不允许「上代码」。

### 12.2 发布窗口（按项目交易日历）

```
周五 15:30 ── 周六/周日（非交易日）── 周一 09:00 前
   ↑ 最佳窗口：有 2 天可回滚、可跑全量回放
节假日同理：节前收盘后 → 节后开盘前
禁止：交易日 09:15–15:30（含集合竞价/连续竞价/收盘竞价）
禁止：交易日 15:00–15:30（order-expiry 15:05 正在跑）
```

- 用 `backend/app/marketdata/domain/trading_days.py::is_trading_day()` 判断，不用 `weekday()` 猜（调休/节假日）。
- 发布前记录 `git rev-parse HEAD`、迁移版本、开关初值；发布后 09:25 前完成健康检查。
- 若必须盘中修 A 类 bug：只允许**回滚到上一版本**（`git revert`/重新部署旧镜像），不允许现场改代码；回滚也走 12.4 的迁移降级检查。

### 12.3 开关与降级

| 开关 | 默认 | 作用 | 关闭后 |
|---|---|---|---|
| `EXECUTION_TRIGGERS_ENABLED` | `false` | 触发引擎总开关 | 不评估/不触发；已有 trigger 保持状态；`order_place(protect=...)` 返回 `trigger.disabled`（或忽略 protect？**设计选择：拒单**，避免 agent 以为有保护） |
| `PROTECTIVE_OCO_ENABLED` | `false` | OCO 创建 | `order_place(protect=...)` 拒 `trigger.protect_disabled` |
| `CONDITIONAL_ORDERS_ENABLED` | `false` | 条件单创建/触发 | 创建拒；已 armed 的 `cancelled`（`reason="feature_disabled"`） |
| `SELF_TRADE_MODE` | `monitor`（个人）/`block`（比赛） | 自成交 | `off` 只保留审计 |
| `TRIGGER_MAX_RETRY` | `3` | 保护子单重试 | 调 0 = 不重试，直接 `PROTECTION_FAILED` |
| `TRIGGER_FIRE_TIMEOUT_SECONDS` | `30` | `firing` 认领超时 | 调大只影响恢复速度 |

**降级顺序（盘中出事）**：

1. 关 `EXECUTION_TRIGGERS_ENABLED` → 停止新触发；**已下出的子单仍由 matcher 正常撮合**（保护仓位的卖单不能撤）。
2. 若触发引擎本身异常 → 关开关 + `risk_get` 显示 `protection_unavailable`；新 BUY 被拒（`risk.protection_unavailable`）。
3. 若账务/撮合异常 → `kill_switch`（全拦新单，撤单放行），再按事故流程回滚。
4. 已 armed 的 OCO 在关开关后**不自动取消**：它们是持仓保护，取消等于裸奔；恢复开关后继续评估。若必须取消，用 `cancel_all(include_triggers=true)` 并审计。

### 12.4 迁移安全

| 步骤 | 检查 | 失败处理 |
|---|---|---|
| 迁移前备份 | `pg_dump` 关键表（oms_order/oms_position/oms_ledger/capital_account/risk_breaker） | 中止 |
| `alembic upgrade head` | 只加表/列/索引；无 `DROP`/`ALTER TYPE` | 回滚 `alembic downgrade -1` |
| `alembic check` | 无漂移 | 中止 |
| 单头 | `alembic heads` 只有一个 | 中止 |
| roundtrip | `python -m scripts.alembic_roundtrip_smoke` | 中止 |
| 回填 | 分批 5000，监控锁等待 | 暂停回填，保留 nullable |
| 旧代码兼容 | 新列 nullable/有默认；旧代码不读新列 | 无需处理 |

- 迁移与代码**同一发布窗口**，但不要求同一 commit：先上迁移（向后兼容），再上代码（开关关闭），最后开开关。
- `oms_order_trigger` 外键指向账户/订单时用 `ON DELETE RESTRICT`，不级联删（审计要求）。

### 12.5 冒烟与观察

**发布后 09:25 前（盘前）**：

1. `python -m app.trading.selfcheck` 或 `GET /api/v1/health` 全绿；
2. 触发引擎 `health()`：`last_run_at` 为今日、`armed_count` 可查、`firing_stale=0`；
3. 用测试账户创建一条 OCO（不成交）→ `order_query(kind=triggers)` 可见 → 撤掉；审计有记录；
4. 创建一条条件单（远离现价）→ 可见 → 撤掉；
5. `cancel_all` 测试账户 → 只撤测试单，不碰真实账户。

**盘中观察（09:30–10:00）**：

| 指标 | 阈值 | 动作 |
|---|---|---|
| 触发扫描耗时 `trigger_scan_ms` | p95 > 500ms | 记录；>2s 考虑拆任务 |
| `firing` 超时数 | >0 | 查恢复日志；>3 次关开关 |
| 保护子单拒单率 | >10% | 查 `rejection`；常见价格区间/行情 |
| `PROTECTION_FAILED` | >0 | 立即通知 owner；人工确认 |
| `order_triggered` 事件量 | >50/分钟 | 查是否条件单风暴；限流/关条件单 |
| matcher 轮次间隔 | >10s | 查 DB 锁/慢查询 |

### 12.6 事故处置（触发相关）

```
发现保护未触发/重复触发
  → 关 EXECUTION_TRIGGERS_ENABLED（停止新增风险）
  → risk_get 看 armed/firing/child_live
  → 对受影响账户人工撤 trigger / 补卖单（owner 决策）
  → 保留日志/审计/事件，不删数据
  → 非交易时段复现：用同一 quote/book 快照重放
  → 修复后先跑单元+回放，再按 12.2 窗口发布
```

**禁止**：盘中 `UPDATE oms_order_trigger SET status=...` 手改状态（会与引擎认领竞争）；必须通过 API/审计路径。

### 12.7 发布检查清单

- [ ] 改动分级已确认（A/B/C/D），A/B 类在非交易时段
- [ ] 迁移可 downgrade，`alembic check` 无漂移，roundtrip 过
- [ ] 新开关默认关闭；关闭后行为与现状一致（回归测试）
- [ ] 旧 agent/旧前端在开关关闭时不受影响
- [ ] 单元/集成/回放全绿；不变量测试过
- [ ] 盘前冒烟 5 项过；盘中观察指标已配置
- [ ] 事故处置人/回滚命令/备份路径已写在发布记录
- [ ] `python scripts/check_docs.py` 0 error；契约文档已同步

## 13. 依赖顺序与实现排期

### 13.1 依赖图

```
S5 价格区间/拒因基础（可先做纯函数 price_band）
        │
        ├── S1 原生 OCO ──┬── S4 order_triggered 事件
        │                  ├── S2 条件单
        │                  └── S6 protection_failed
        │
S3 replace / cancel_all ──（若 S1 已上，需处理 pending_fill re-parent）
        │
S7 自成交 ── S6 self_trade 枚举/解除
```

- **S5 的 `price_band` 纯函数可以先落地**（无表、无开关），S1 直接复用；`oms_order_reject`/MCP 透出可以后做。
- **S4 事件建议与 S1 同 PR 或紧随其后**：没有事件，agent 只能轮询 `order_query`，保护触发不可感知。
- **S3 与 S1 无强依赖**，但两者都改 `orders.py`，建议串行，避免冲突。
- **S7 最后**：它依赖 S5 的拒因结构和 S6 的熔断枚举；且单账户阶段优先级最低。

### 13.2 推荐排期（按 PR 切片）

| Wave | PR | 内容 | 预估 | 风险 | 可并行 |
|---|---|---|---|---|---|
| 0 | PR-0 | 本设计 + research + README/roadmap/changelog/glossary 登记（**本次**） | 0.5d | 低 | — |
| 1 | PR-1 | `price_band.py` 纯函数 + `check_price` 重构 + 单测（无行为变化） | 1d | 中（账务核心） | 可与 PR-2 并行设计 |
| 2 | PR-2 | 迁移：`oms_order_trigger`/`oms_order_reject`/`oms_order` 列/`risk_breaker.rule` + 端口/仓储空实现 | 1.5d | 中 | 否 |
| 3 | PR-3 | **S1 核心**：trigger domain + protection service + trigger engine 接入 matcher + OCO 创建/撤单/对账 + 开关 | 3–4d | **高** | 否 |
| 4 | PR-4 | **S4**：`order_triggered` 事件 + payload 增量 + catalog/defaults/frontend 标签 | 1d | 低 | 可与 PR-5 并行 |
| 5 | PR-5 | **S2**：条件单 DSL/创建/过期/状态机 + `order_trigger_place` | 2–3d | 中 | 可与 PR-4 并行 |
| 6 | PR-6 | **S3**：replace + cancel_all + 公共撤单 helper + 工具/REST | 2d | 中 | 否（与 S1 同文件） |
| 7 | PR-7 | **S5**：RejectionContext + `oms_order_reject` + 查询 + MCP detail/`rejection` | 2d | 中 | 可与 PR-6 并行 |
| 8 | PR-8 | **S6**：protection_failed/self_trade 枚举 + 解除路径 + `freeze_all` 决策落地 | 1.5d | 中 | 否 |
| 9 | PR-9 | **S7**：self_trade guard + principal wash + 配置 | 2d | 中 | 可与 PR-8 串行 |

**总计约 16–20 人日**（不含前端页面与文档深化）。若只做「保命最小集」：PR-1 + PR-2 + PR-3 + PR-4 ≈ 7–8 人日。

### 13.3 为什么不先做条件单

条件单听起来更「通用」，但它不解决「agent 睡着时仓位没人管」；而且条件单会放大 agent 的自主交易能力，在没有 OCO 保护、没有自成交保护、没有结构化拒因之前上线，风险大于收益。**先保命，再自动化**。

### 13.4 每片四要素自检

| 片 | 改动点 | 依赖 | 验收 | 风险 |
|---|---|---|---|---|
| S1 | §5.9 | §5.10 | §5.11 | §5.12 |
| S2 | §6.7 | §6.8 | §6.9 | §6.10 |
| S3 | §7.4 | §7.5 | §7.6 | §7.7 |
| S4 | §8.5 | §8.6 | §8.7 | §8.8 |
| S5 | §9.7 | §9.8 | §9.9 | §9.10 |
| S6 | §10.5 | §10.6 | §10.7 | §10.8 |
| S7 | §11.4 | §11.5 | §11.6 | §11.7 |

## 14. 全局验收矩阵

### 14.1 不变量（每片都要跑）

| # | 不变量 | 测试方式 |
|---|---|---|
| I1 | `frozen_cash == Σ open 买单 frozen_remaining` | 集成：随机下单/撤单/改单/成交后断言 |
| I2 | `position.frozen_qty == Σ open 卖单 remaining` | 同上 |
| I3 | `Σ reserved_qty(group) + Σ reserved_qty(single) <= position.qty_total` | 随机 OCO/人工卖出/部分成交 |
| I4 | 同一 trigger 同一 `fire_seq` 最多一个子单 | 并发触发 + 崩溃恢复 |
| I5 | `available_cash == cash - frozen_cash >= 0` | 每笔操作后断言 |
| I6 | 成交四表同事务（trade/position/ledger/cash） | 注入失败回滚测试 |
| I7 | 事件与状态同事务（成交事件/订单状态） | 注入 emit 失败 |
| I8 | 非交易时段/集合竞价不触发 | 参数化时间测试 |
| I9 | 旧开关关闭时行为与基线一致 | 关开关跑现有全量测试 |

### 14.2 测试分层

| 层 | 内容 | 命令 |
|---|---|---|
| domain 单元 | trigger 判定、price_band、action_price、OCO 重算、replace delta、self_trade 判定 | `pytest tests/test_trigger_domain.py tests/test_price_band.py tests/test_self_trade_domain.py -q` |
| application 集成 | 真库 + fake MarketReadPort；place/cancel/replace/cancel_all/触发/对账/熔断 | `pytest tests/test_execution_chain*.py -q` |
| 并发 | 两 trigger 同仓、matcher vs replace、cancel_all vs 触发 | 线程/事务测试 |
| 崩溃恢复 | `firing` 卡死、子单已建未回写、幂等重放 | 手动置状态 + 重启引擎 |
| 回放 | 历史 quote_book 快照逐笔喂入，断言决策与 `as_of` 对齐（无未来函数） | `pytest tests/test_trigger_replay.py` |
| 契约 | event catalog、MCP 工具数、REST 错误体 | `pytest tests/test_event_catalog*.py tests/test_mcp*.py`、`check_docs.py` |
| 迁移 | upgrade/downgrade/roundtrip | `alembic upgrade head && python -m alembic check && python -m scripts.alembic_roundtrip_smoke` |

### 14.3 每片最小验收命令

```bash
cd backend
ruff check app tests
pytest tests -q -rs
python -m alembic check
python -m scripts.alembic_roundtrip_smoke
cd ..
python scripts/check_docs.py
```

前端（若动事件标签/查询）：

```bash
cd frontend
npx tsc -b --noEmit
npm run lint
npm run build
```

### 14.4 性能与容量

| 指标 | 目标 | 说明 |
|---|---|---|
| 触发评估延迟 | < 200ms / 100 条 trigger | 纯内存 + 一次行情批量读 |
| `_run_once` 总时长 | < 2s（现有 matcher 周期 3s） | 超时记 summary；>2s 拆独立任务 |
| `oms_order_trigger` 行数 | 单账户日均 < 100 | 过期清理；不长期保留 `cancelled/expired`（90 天） |
| 事件量 | 触发事件 < 50/分钟 | 每 trigger 每 fire_seq 一条；条件单重试上限 |
| 拒单表 | 单账户日均 < 500 | 索引 + 90 天清理 |

## 15. 待 owner 决策

| # | 问题 | 推荐 | 备选 | 影响 |
|---|---|---|---|---|
| Q1 | `kill_switch` 是否允许保护子单「只减仓」？ | **保持现状全拦**（简单、可预期）；解除后恢复 | 加 `allow_reduce_only` 开关，紧急停止时只许卖 | 决定 §3.3 闸门矩阵；影响事故处置 |
| Q2 | OCO 默认跨日有效还是当日有效？ | **跨日**（T+1 下否则第二天开盘裸奔） | 当日有效，agent 每日重建 | 决定 `valid_until` 与过期作业 |
| Q3 | 止损默认动作用 `far_limit` 还是 `opposite_best`？ | **`far_limit`**（成交确定性） | `opposite_best`（价格更好但可能不成交） | 决定保护单默认成交率/滑点 |
| Q4 | 保护预留是否写 `position.frozen_qty`？ | **逻辑预留**（不改现有不变量，人工卖出可抢占，靠对账兜底） | 物理冻结（更严格，但改 matcher/解冻/OCO 共享逻辑） | 决定 §5.8；影响账务复杂度 |
| Q5 | 条件单 fire 时是否重跑 agent 权限/额度？ | **重跑**（预设意图不是免死金牌） | 只 arm 时校验（更像券商条件单） | 决定 §3.3；影响条件单可用性 |
| Q6 | `freeze_all/deleverage/flatten` 文档漂移怎么处理？ | **方案 A**：实现 `freeze_all`（组级禁开仓），`deleverage/flatten` 改名为管理员强制平仓并复用 `liquidation.py` | 方案 B：从 `backend/CLAUDE.md` 删除三词 | 决定 S6 范围与文档一致性 |
| Q7 | 自成交默认模式？ | **比赛 block / 个人 monitor** | 全部 monitor / 全部 block | 决定 S7 默认风险与误报 |
| Q8 | 是否新增 `trading.order_triggered` 事件？ | **新增**（触发是独立事实，复用 `order_filled` 会丢失「条件」语义） | 复用 `order_filled` + payload `trigger_id` | 决定 S4；影响 catalog/前端/默认订阅 |
| Q9 | 条件单是否允许买？ | **允许**，但 arm/fire 都受全部 agent 闸门与自成交保护 | 第一版只允许卖（减仓） | 决定 S2 范围与风险 |
| Q10 | OCO 是否支持加仓后自动扩展保护？ | **第一版不自动扩展**；加仓后由 agent 重新 `order_place(protect=...)` 或手动调整 | 自动按持仓比例扩展 | 决定保护覆盖完整性 |

> 建议 owner 先拍 Q1/Q2/Q3/Q4（S1 立刻要用），Q5–Q10 可在对应片开工前定。

## 16. 附录

### 16.1 订单/触发单状态总览

```
oms_order.status:     submitted ──> partial ──> filled
                         │            │
                         ├────────────┴──> cancelled（撤单/改单/结算）
                         └───────────────> expired（15:05 收盘废单）

oms_order_trigger.status:
  pending_fill ──> armed ──> firing ──> child_live ──> filled
       │             │          │            │
       │             │          │            ├──> armed（子单撤/废，余仓）
       │             │          │            └──> rejected（子单被拒/重试超限）
       │             │          └──> rejected（place_order 拒）
       │             └──> paused（兄弟腿 firing）──> armed
       └──> expired（父单无成交废单）
  armed ──> cancelled（人工/持仓清零/功能关闭）
  armed ──> expired（条件单 15:00）
```

### 16.2 `order_triggered` 事件 JSON（完整）

见 §8.2；字段补充：

```json
{
  "type": "trading.order_triggered",
  "severity": 0,
  "subject_type": "stock",
  "subject_id": "600000",
  "dedupe_key": "trigger:11:1",
  "origin": "trading",
  "as_of": "2026-12-02T10:31:02+08:00",
  "payload": {
    "trigger_id": 11,
    "account_id": "0f3a…",
    "agent_id": "9c1b…",
    "code": "600000",
    "side": "sell",
    "kind": "oco_stop",
    "oco_group": "7d2e…",
    "oco_role": "stop",
    "trigger_spec": {"type": "price", "op": "<=", "value": "9.50"},
    "trigger_snapshot": {"price": "9.49", "prev_close": "10.00", "change_pct": "-5.10", "sealed": false, "as_of": "2026-12-02T10:31:00+08:00"},
    "action": {"type": "far_limit", "price": "9.31", "requested_price": "9.31", "clamped": false},
    "qty": 1000,
    "child_order_id": 456,
    "child_status": "submitted",
    "rejection": null,
    "sibling_trigger_id": 12,
    "position_qty": 1000,
    "sellable_qty": 1000,
    "gaps": []
  }
}
```

### 16.3 结构化拒因示例

**价格越界（创业板）**：

```json
{
  "code": "risk.price_out_of_cage",
  "scope": "market",
  "message": "卖出价 8.00 低于价格笼子下沿 8.82",
  "price_band": {
    "limit_up": "12.00", "limit_down": "8.00",
    "cage_lo": "8.82", "cage_hi": "10.20",
    "effective_lo": "8.82", "effective_hi": "10.20",
    "basis": "bid1=9.00×0.98", "as_of": "2026-12-02T10:31:00+08:00", "gaps": []
  },
  "counters": [],
  "facts": {"price": "8.00"},
  "resume": "把卖出价改到 8.82–10.20 之间；止损可用 order_place(protect=...)，服务端会自动取有效下沿",
  "reject_id": 789
}
```

**额度用尽**：

```json
{
  "code": "risk.mandate.trades",
  "scope": "platform",
  "message": "今日自主下单笔数已达上限 5/5",
  "price_band": {"limit_up": "11.00", "limit_down": "9.00", "effective_lo": "9.00", "effective_hi": "11.00", "basis": "limit", "as_of": "…", "gaps": []},
  "counters": [{"name": "trades_today", "used": 5, "limit": 5, "unit": "笔", "scope": "agent"}],
  "facts": {},
  "resume": "今日不再开新仓；等下一交易日或让 owner 调整 mandate",
  "reject_id": 790
}
```

### 16.4 有效价格区间计算示例

| 场景 | 昨收 | 涨跌停 | 买一/卖一 | 方向 | 有效区间 | 说明 |
|---|---|---|---|---|---|---|
| 主板 | 10.00 | 9.00/11.00 | 9.98/10.00 | 卖 | [9.00, 11.00] | 只受涨跌停 |
| 创业板 | 10.00 | 8.00/12.00 | bid1=9.00 | 卖 | [8.82, 12.00] | 笼子下沿 9.00×0.98=8.82 > 跌停 8.00 |
| 科创板 | 10.00 | 8.00/12.00 | ask1=11.00 | 买 | [8.00, 11.22] | 笼子上沿 11.00×1.02=11.22 |
| 创业板 | 10.00 | 8.00/12.00 | bid1=8.00 | 卖 | [7.84, 12.00] | 基准取 bid1；若 bid1 已跌停，笼子下沿 7.84 < 跌停 8.00，取 max=8.00 → 实际 [8.00,12.00]（以 `effective_band` 取交集为准） |
| 无昨收 | — | None/None | 10.00 | 买 | [None, None] | `gaps=["quote.no_prev_close"]`，不猜 |

> 最后一行说明：`effective_band` 的规则是「非空约束取交集」；当笼子边界越过涨跌停时，取更严格的一侧。实现时用 `max(lo)`/`min(hi)`，并在 `basis` 里记录实际生效的约束。

### 16.5 术语（拟入 `docs/glossary.md`，实现时同步）

| 术语 | 定义 | 别称（禁止） |
|---|---|---|
| 保护单（OCO） | 买入时绑定的服务端止损/止盈二选一触发单；一腿触发后另一腿按剩余持仓重算 | 自动止损单、原生止损（口语可用，正式用「保护单」） |
| 触发单 | 未成为订单的条件意图，存 `oms_order_trigger`；含保护单与条件单 | 条件委托、预埋单 |
| 条件单 | 当日有效、由 trigger DSL 触发的独立委托意图 | 智能单、算法单 |
| 改单 | 同一经济委托的原子替换：撤旧建新、继承累计成交、只结算冻结差额 | 改价、重下 |
| 批量撤单 | 按账户/代码/方向撤销多笔在途委托；可选含触发单 | 一键撤单、全部撤单 |
| 自成交 | 同一 principal 下不同账户在时间窗口内反向下单/成交；本平台不是撮合内对敲 | 洗售、wash trade（合规语境可用） |
| 保护预留 | `oms_order_trigger.reserved_qty` 的逻辑预留，不写 `position.frozen_qty` | 冻结保护量、影子冻结 |
| 有效价格区间 | 涨跌停 ∩ 价格笼子的可申报区间；`effective_band()` 唯一计算 | 笼子、涨跌停区间（笼子只是其中一部分） |

### 16.6 实现文件清单（按 PR）

**PR-1（price_band）**：`domain/price_band.py`（新）、`domain/matching.py`（check_price 复用）、`tests/test_price_band.py`（新）。

**PR-2（迁移/端口）**：`infrastructure/models.py`、`domain/ports.py`、`infrastructure/sql_repository.py`、`alembic/versions/…`、`docs/data-model.md`。

**PR-3（S1）**：`domain/trigger.py`、`application/protection.py`、`application/trigger_engine.py`、`application/orders.py`、`application/matching.py`、`application/events.py`、`infrastructure/container.py`、`api/routes.py`、`agent/api/mcp_server.py`、`tests/test_trigger_domain.py`、`tests/test_protection.py`、`tests/test_execution_chain_s1.py`、`docs/trading-engine.md`、`docs/account-ledger.md`、`docs/risk-control.md`、`docs/api-reference.md`、`docs/mcp-tools.md`、`docs/glossary.md`。

**PR-4（S4）**：`shared/events/domain/catalog.py`、`defaults.py`、`render.py`、`trading/application/events.py`、`frontend/src/lib/event-catalog.ts`、`labels.ts`、`docs/event-catalog.md`。

**PR-5（S2）**：`domain/trigger.py`（DSL 扩展）、`application/trigger_engine.py`、`orders.py`、`api/routes.py`、`mcp_server.py`、`docs/mcp-tools.md`（79）、`docs/trading-engine.md`。

**PR-6（S3）**：`application/orders.py`、`application/liquidation.py`（提取 helper）、`api/routes.py`、`mcp_server.py`、`docs/mcp-tools.md`（81）、`docs/api-reference.md`、`docs/account-ledger.md`。

**PR-7（S5）**：`domain/rejections.py`、`application/orders.py`、`infrastructure/models.py`、`sql_repository.py`、`api/routes.py`、`mcp_server.py`、`docs/*`。

**PR-8（S6）**：`domain/breaker.py`、`application/breaker.py`、`application/anomaly.py`、`application/orders.py`、`api/routes.py`、`admin_risk_routes.py`、`docs/risk-control.md`、`docs/event-catalog.md`。

**PR-9（S7）**：`domain/self_trade.py`、`application/self_trade.py`、`orders.py`、`ports.py`、`sql_repository.py`、`core/config.py`、`docs/risk-control.md`、`docs/glossary.md`。

### 16.7 剩余未决/未验证

- 本文未做真实盘中回放：触发价、创业板笼子、封单量口径需要 PR-3 用历史 `quote_book` 快照验证。
- 多 worker 部署下的触发认领未做压测；当前假设单 worker（`run.py` 单进程）。
- `freeze_all` 的作用域（比赛/账户组/全局）未定（Q6）。
- 条件单是否允许买未定（Q9）；允许买会显著增加自成交风险，建议第一版只开卖或默认关闭买入条件单。
- 前端页面（持仓保护展示、触发单列表、拒因面板）只定义了字段，未做交互设计；由 `arena-frontend` 另开。
- 通知通道（`docs/notification.md`）是否要推「保护失败」站内信未定；当前走 `risk.anomaly_pause` 事件订阅。
