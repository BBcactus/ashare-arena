---
title: 撮合引擎
aliases: [Trading Engine, 撮合]
status: stable
updated: 2026-11-20
tags: [doc/reference, domain/trading]
code_anchor: [backend/app/trading]
---

# 撮合引擎与委托单生命周期（Trading Engine）

> 这是「执行归风控」的落地。迁移自龙头战法 `server/app/v2/matcher.py`、`oms.py`、`risk.py`、`ingest/depth.py`、`routers/orders.py`。
> 涉及真金白银，规则必须精确到「什么条件、什么顺序、什么价格」——本文档就是防大模型跑偏的锚点。
> **规则基准以 `trading-rules-reference.md`（真实 A 股交易规则）为准**，本文档里的数字若与其冲突，以基准文档为准。撮合引擎落地前必读基准 §2 涨跌停价、§3 价格笼子、§4 申报单位、§6 费用口径。

## 一、一句话概括

**下单 = 入队；成交 = 异步撮合。** agent 下委托单，只是把订单写进委托队列（`oms_order`，status=`submitted`），**不会立刻成交**。真正成交由独立的撮合器（`matcher`）**每 3 秒**扫一遍委托队列，拿最新五档盘口逐档吃单。

> 关键认知：agent 调 `place_order` 拿到的「成功」只代表**订单已入队**，不代表成交。成交结果要等撮合器下一轮，通过订单状态 / 成交回报才能知道。这个异步时间差最多约 3 秒。

## 二、订单状态机

订单只有五种状态，没有「rejected」——**风控拒单在前置发生，拒单不入队**。

```mermaid
stateDiagram-v2
    [*] --> submitted: 下单（前置风控通过，入队）
    submitted --> partial: 撮合吃掉一部分
    submitted --> filled: 撮合一次吃全
    submitted --> cancelled: 撤单（用户/agent 主动）
    submitted --> expired: 收盘废单（日终作业）
    partial --> filled: 后续轮次撮合补齐
    partial --> cancelled: 撤单（撤掉剩余未成交）
    partial --> expired: 收盘废单（日终作业）
    filled --> [*]
    cancelled --> [*]
    expired --> [*]
```

- `submitted`：已入队，一股未成交。
- `partial`：成交了一部分，剩余继续挂在队列里等下一轮。
- `filled`：全部成交。
- `cancelled`：已撤单（只能撤 `submitted` / `partial`）。
- `expired`：**收盘废单**。A 股委托当日有效（券商 GFO 口径），收盘后未成交部分自动失效，
  不是谁撤的单。日终作业 `order-expiry` 每交易日 **15:05** 跑（`app/main.py`），
  也可手动跑 `scripts/expire_open_orders.py`（`--dry-run` 先看）。作废与撤单走**同一套解冻账务**
  （买解冻 `frozen_remaining()`、卖解冻 `position.frozen_qty`），只把状态和 `expired_at` 写成本态，
  事件是 `trading.order_expired`（P2），agent 能区分「被日终作废」和「被撤单」。
  对 `expired` 再撤单返回 `order.expired` 拒绝码。

## 三、下单时序（前置风控）

agent 下单走 `POST /api/v2/orders`，**风控在前置拦截**，通过才入队。

```mermaid
sequenceDiagram
    participant A as Agent
    participant B as Bridge
    participant R as orders API
    participant K as risk 前置风控
    participant D as DB
    participant AU as audit_log

    A->>B: place_order(code, side, qty, limit_price, reason)
    B->>R: POST /api/v2/orders<br/>(confirm=true, Idempotency-Key)
    R->>R: 写保护校验：confirm=true 且 reason≤200字
    R->>D: 幂等回放查询(idem_key)
    alt 命中幂等键
        D-->>R: 返回首次订单
        R-->>B: ok(idempotent_replay=true)
    else 未命中
        R->>K: check_order(7项前置风控)
        alt 任一风控拒绝
            K-->>R: RiskError(带原因码)
            R-->>B: 422/404，不入队
        else 全部通过
            K-->>R: 返回价格/费用/涨跌停价
            R->>D: insert oms_order(status=submitted)
            R->>AU: 写 order.place
            R-->>B: ok(订单 + risk快照)
        end
    end
    Note over D: 订单已入委托队列，等待撮合器
```

### 前置风控 7 项（`risk.check_order`，任一不过即拒单）

| 序 | 检查 | 拒绝码 | 说明 |
|---|---|---|---|
| 1 | side 合法 | `risk.bad_side` | 只能 `buy` / `sell` |
| 2 | 账户归属 | `account.not_found`(404) | 账户不存在、或不属于该 principal，一律按不存在处理（防枚举） |
| 3 | 代码存在 | `stock.not_found`(404) | 不在证券表 |
| 4 | 申报单位 | `risk.bad_qty` | 主板/创业/北交 100 起，科创 200 起；科创/北交超起后 1 股递增；卖出可零股 |
| 5 | 行情新鲜 | `quote.missing` / `quote.stale` | 有行情、≤60s、且是今天 |
| 6 | 涨跌停 + 价格笼子 | `quote.no_prev_close` / `risk.price_out_of_cage` | 主板=限价∈[跌停,涨停]；科创/创业=再∩价格笼子[卖出基准×0.98, 买入基准×1.02] |
| 7 | 资金/持仓 | `risk.insufficient_cash` / `risk.insufficient_position` | 买：现金够（本单含费 + 在挂买单冻结）；卖：可卖够（可用 − 在挂卖单冻结） |

> 设计铁律：**「拒单而不是事后解释」**。拿不到行情/昨收时返回缺口（gap），**不拿 0 顶、不放行**。

## 四、撮合时序（委托队列 + 五档模拟成交）

撮合器 `matcher` 独立运行，每 3 秒一轮。这就是用户说的「进入委托队列，根据买卖五档模拟现实成交」。

```mermaid
sequenceDiagram
    participant M as Matcher 撮合器
    participant Q as oms_order 委托队列
    participant BK as quote_book 五档盘口
    participant AC as capital_account / position
    participant T as trade / ledger

    loop 每 3 秒一轮 run_once
        M->>M: is_trading_session?<br/>(09:30-11:30 / 13:00-15:00，周末跳过)
        alt 非交易时段
            M->>M: 跳过整轮
        else 交易时段
            M->>Q: 取 submitted|partial 前 50 单<br/>(order by submitted_at, id)
            loop 每单（独立事务）
                M->>AC: pg_try_advisory_xact_lock(账户)
                alt 拿不到账户锁
                    M->>M: 跳单（不拖整轮）
                else 拿到锁
                    M->>Q: select ... for update 锁订单
                    M->>Q: 复检订单仍为 submitted/partial
                    M->>BK: 取最新五档盘口 latest_book
                    alt 盘口缺失/非今日/过期>10s/贴板
                        M->>M: 记 gap，跳过不成交
                    else 盘口有效
                        M->>AC: 锁后复检现金(买)/可卖(卖)
                        M->>M: 逐档吃单<br/>(买吃 ask1→5，卖吃 bid1→5)
                        M->>T: 每档写 trade+position+ledger+cash
                        M->>Q: 更新 filled_qty/均价/状态/滑点
                    end
                end
            end
        end
    end
```

### 锁顺序（防并发写穿，必须照抄）

1. **账户级 advisory try 锁**（`pg_try_advisory_xact_lock`）——拿不到直接跳单，**不排队、不阻塞整轮**。
2. **订单行 `for update` 锁**——锁后再复检状态，防止一轮内重复撮合。

> 锁序固定：**先账户、后订单**。所有撮合走同一把账户锁，保证同一账户的现金/持仓不会被并发改穿。

### 盘口有效性闸门（`match_order` 开头，全部不过即不成交）

| 检查 | 拒绝码 | 阈值 |
|---|---|---|
| 盘口存在 | `book.missing` | 没有盘口快照 |
| 盘口有交易日 | `book.no_trade_date` | `trade_date` 为空 |
| 盘口是今天 | `book.not_today` | `trade_date != 今天` |
| 盘口新鲜 | `book.stale` | 盘口年龄 > **10 秒** |
| 贴板 | `book.limit_up` / `book.limit_down` / `book.empty_asks` / `book.empty_bids` | 买侧全贴涨停 / 卖侧全贴跌停 / 一侧五档空 |

> 铁律：**缺盘口只跳过、不成交，绝不拿「现价」兜底**。停牌/涨停封死时一侧五档为空 → 按「无对手盘」返回，**不拿 0 当价格**。

## 五、五档撮合算法（逐档吃单）

**买**：从 `ask1`（卖一）往 `ask5` 逐档吃，只吃「价格 ≤ 限价」的档；**卖**：从 `bid1`（买一）往 `bid5` 逐档吃，只吃「价格 ≥ 限价」的档。每档吃多少，取 `min(剩余量, 该档量, 资金/可卖)`。

```mermaid
flowchart TD
    A[开始撮合一单] --> B{side 买还是卖?}
    B -->|买 buy| C[盘口 ladder = asks<br/>从卖一 ask1 开始]
    B -->|卖 sell| D[盘口 ladder = bids<br/>从买一 bid1 开始]
    C --> E{当前档价 ≤ 限价?}
    D --> F{当前档价 ≥ 限价?}
    E -->|否| G[break：后面更不利<br/>不再看]
    F -->|否| G
    E -->|是| H[take = min<br/>剩余量, 该档量, 资金或可卖]
    F -->|是| H
    H --> I{take > 0?}
    I -->|否| J[记 gap risk.cash 或 risk.available<br/>停止]
    I -->|是| K[按该档价成交一笔<br/>写 trade + position + ledger + cash]
    K --> L[剩余量 -= take<br/>累加成交金额]
    L --> M{剩余量 > 0?}
    M -->|是| N[进入下一档]
    N --> E
    M -->|否| O[全部成交 filled]
    G --> P[本轮结束：部分成交 partial<br/>或一股未成 submitted]
```

### 具体数字例子（理解「加权均价」的关键）

**例 1：买入 1000 股，限价 10.50 元。**

盘口卖盘（asks）五档：

| 档 | 价格 | 挂量 |
|---|---|---|
| 卖一 ask1 | 10.00 | 500 股 |
| 卖二 ask2 | 10.20 | 300 股 |
| 卖三 ask3 | 10.50 | 400 股 |
| 卖四 ask4 | 10.60 | 1000 股 |

逐档吃：

| 步骤 | 档 | 成交 | 剩余 |
|---|---|---|---|
| 1 | 卖一 | 500 @ 10.00（10.00 ≤ 10.50 ✓） | 500 |
| 2 | 卖二 | 300 @ 10.20（10.20 ≤ 10.50 ✓） | 200 |
| 3 | 卖三 | 200 @ 10.50（10.50 ≤ 10.50 ✓） | 0 |
| — | 卖四 | **不吃**（10.60 > 10.50 ✗） | — |

**加权均价** = (500×10.00 + 300×10.20 + 200×10.50) / 1000 = **10.16 元**。

> 要点：
> - 成交价**是盘口价**，不是委托价、不是触发价、不是最新价。
> - 一单可能拆成多笔成交（每档一笔），均价是加权平均，不是简单平均。
> - 限价是「拦截线」：**买只吃 ≤ 限价的档**，超过就停，不存在「超限价也按限价成交」。

**例 2：卖出 1000 股，但买盘只有 600 股。**

买盘 bid1 有 600 股 → 卖出成交 600 股，订单变 `partial`，剩余 400 股继续挂在队列等下一轮。若始终无人接，agent 可撤单，撤掉剩余 400 股。

## 六、账务规则（`oms.py`，纯函数内核）

| 规则 | 值 | 出处 |
|---|---|---|
| 申报单位 | 主板/创业/北交 100 起，科创 200 起；科创/北交 1 股递增；卖出零股 | `lot(code)` |
| 涨跌停价 | 主板 10% / ST 5% / 创业科创 20% / 北交 30%；`round(昨收×(1±pct),2)` 精确到分 | `limit_price()` |
| 佣金 | 万 2.5 最低 5 元（**全佣口径**，已含经手费 0.00487% + 证管费 0.002%） | `commission()` |
| 印花税 | 仅卖出 0.05% | `stamp_tax()` |
| 过户费 | 双边 0.001% | `transfer_fee()` |
| 金额取整 | 一律 `Decimal` 按「分」`ROUND_HALF_UP` | `money()` |
| T+1 | 买入当天 `qty_available` 不变，隔日结算放开 | `roll_to_t1()` |
| 均价 | `cost = (旧均价×旧量 + 价格×量 + 费用) / 新量` | `apply_buy()` |

### 成交对资金的净影响（`cash_delta`）

- 买入：`现金 -= (价格×数量 + 费用)`（费用含在内）
- 卖出：`现金 += (价格×数量 − 费用)`

### 滑点（`slippage`）

```
滑点 = (成交均价 − mid) / mid      （买）
滑点 = (mid − 成交均价) / mid      （卖）
mid = (买一价 + 卖一价) / 2
```

> 滑点 > **0.2%** 记 gap `slippage`。这是「模拟成交 vs 触发价」的偏离度量，回测用它判断是否过于乐观。

## 七、盘口五档数据源

五档盘口来自 `quote_book` 表：`ask1_price..ask5_price / ask1_vol..ask5_vol / bid1_price..bid5_price / bid1_vol..bid5_vol` 共 20 个扁平列（不是 jsonb），每档 `{price, qty}` 一一对应，qty 单位已换算成**股**；缺档为 NULL。

| 来源 | 说明 | 单位 |
|---|---|---|
| 腾讯 `qt.gtimg.cn` | 首选 | **手**，×100 转股 |
| 新浪 `hq.sinajs.cn` | 兜底，需 Referer，易限流 | 股 |

> 东财 `push2 stock/get` **不返回五档字段**（只回 f43/f44/f45 等），所以盘口**不接东财**（东财只用于现价/日线）。
> 盘口是采集那一刻的**快照**，不是成交保证——`ts` 必须连盘口一起存，触发和执行之间有时间差。

## 八、撮合跳单原因码（gap 全表）

| 码 | scope | 含义 |
|---|---|---|
| `book.missing` | book | 无盘口快照 |
| `book.no_trade_date` | book | 盘口无交易日 |
| `book.not_today` | book | 盘口不是今天 |
| `book.stale` | book | 盘口年龄 > 10s |
| `book.empty_asks` / `book.empty_bids` | book | 一侧五档空（停牌/涨停封死） |
| `book.limit_up` / `book.limit_down` | book | 贴板（买侧全贴涨停 / 卖侧全贴跌停） |
| `book.no_fill_in_limit` | book | 限价内无成交（info 级） |
| `risk.cash` | risk | 撮合时现金不足 |
| `risk.available` | risk | 撮合时可卖不足 |
| `slippage` | slippage | 滑点 > 0.2% |

## 九、撤单流程与资金冻结/解冻（账务正确性核心）

> 下单/成交/撤单每一步都要同时更新「冻结」和「实际」，缺一即账实不符。本节把资金流动精确到时序，是账务对账的锚点。

### 9.1 撤单时序（cancel）

撤单**不依赖盘口**，同步处理（不像成交要等 matcher 每 3 秒轮询）。但撤单与撮合可能撞在同一时刻，靠锁协调。

```mermaid
sequenceDiagram
    participant A as Agent / 前端
    participant C as orders API
    participant DB as DB
    participant AU as audit_log

    A->>C: order.cancel(order_id, reason)
    C->>DB: 取订单（校验归属，404 防枚举）
    C->>DB: 账户 advisory try 锁
    alt 拿不到锁（正被撮合）
        C-->>A: 409 稍后重试
    else 拿到锁
        C->>DB: 订单 for update 锁
        C->>C: 复检状态
        alt filled
            C-->>A: 已成交，不可撤
        else cancelled
            C-->>A: 已撤，幂等返回
        else submitted / partial
            C->>DB: 状态 → cancelled<br/>剩余 = qty - filled_qty
            C->>DB: 解冻剩余资金 / 可卖
            C->>AU: 写 order.cancel
            C-->>A: ok(剩余未成交量)
        end
    end
```

撤单要点：
1. 只能撤 `submitted` / `partial`；`filled` 不可撤，`cancelled` 幂等返回，`expired` 返回 `order.expired`（已由日终作业作废）。
2. **partial 撤单只撤「剩余未成交」部分**，已成交的成交回报不受影响。
3. 撤单与撮合竞争同一把账户锁 + 订单锁，谁先拿到谁先处理，另一方 `for update` 后复检状态。
4. 撤单结果：状态 `cancelled`，剩余量 `qty - filled_qty` 对应的冻结全部解冻。

### 9.2 资金冻结 / 解冻精确时序

#### 冻结（下单时，前置风控通过后入队）

| 方向 | 冻结项 | 冻结量 | 依据 |
|---|---|---|---|
| 买 | `frozen_cash` | `qty × limit_price + 预估费用` | 按**限价**冻结（成交价 ≤ 限价，冻结限价本金足够覆盖成交额） |
| 卖 | `frozen_sell` | `qty` | 冻结要卖的数量，防超卖 |

下单后可用额度立即减少：
- 买：`available_cash = cash - frozen_cash`
- 卖：`available_position = qty_available - frozen_sell`

#### 扣减 / 解冻（撮合成交时，每笔）

| 方向 | 现金 cash | 冻结 frozen | 持仓 position |
|---|---|---|---|
| 买成交 | `cash -= 成交价×qty + 实际费用` | `frozen_cash -= 限价×qty + 预估费用` | `qty_total += qty`（`qty_available` 不变，T+1） |
| 卖成交 | `cash += 成交价×qty - 实际费用` | `frozen_sell -= qty` | `qty_total -= qty`、`qty_available -= qty` |

> **核心认知：冻结按限价算，成交按实际价算。** 买单成交价 < 限价时，解冻的（限价×qty）> 实际扣的（成交价×qty），差额自动回到 `available_cash`——因为 `frozen_cash` 减得比 `cash` 减得多，`available_cash = cash - frozen_cash` 自然变大，无需额外补记。

#### 部分成交调整（数字例子）

买单 1000 股，限价 10.50：

| 时刻 | 操作 | cash | frozen_cash | 说明 |
|---|---|---|---|---|
| T0 | 下单冻结 | 不变 | +1000×10.50+费 ≈ 10500+费 | 入队 |
| T1 | 撮合成交 600 @10.16 | −(6096+实际费) | −(600×10.50+预估费) | 剩余 400 股继续冻结 |
| T2 | 撮合成交 400 或 撤单 | 成交则再扣 / 撤单不变 | −(400×10.50+费)（解冻剩余） | 清空本单冻结 |

#### 撤单解冻

| 方向 | 解冻 |
|---|---|
| 买单撤剩余 | `frozen_cash -= 剩余qty × limit_price + 预估费用` |
| 卖单撤剩余 | `frozen_sell -= 剩余qty` |

### 9.3 资金冻结不变量（对账硬断言，写进单测）

- `frozen_cash` 恒等于「所有 `submitted`/`partial` 买单的 Σ(剩余qty × limit_price + 预估费用)」。
- `frozen_sell` 恒等于「所有 `submitted`/`partial` 卖单的 Σ(剩余qty)」。
- 任意时刻 `available_cash = cash - frozen_cash ≥ 0`，`available_position = qty_available - frozen_sell ≥ 0`。
- 每笔成交 / 撤单 / 部分成交都**同时**改「冻结」和「实际」，只改一边就是 bug。

## 十、关键设计取舍（防跑偏，逐条记住）

1. **异步撮合**：下单成功 ≠ 成交。成交由 matcher 每 3 秒异步处理。
2. **限价是拦截线**：买只吃 `≤ 限价` 的档、卖只吃 `≥ 限价` 的档；不存在「超限价也按限价成交」。
3. **成交价 = 盘口价**（加权均价），不是委托价/触发价/最新价。
4. **涨停封死不硬撮**：买侧全贴涨停价（`asks` 全 ≥ 涨停价）→ 不成交，记 `book.limit_up`。ST 用 `securities.name` 判 5%。
5. **缺盘口只跳过、不成交**：绝不拿现价兜底。
6. **停牌/涨停封死一侧空** → 无对手盘返回 None，**不拿 0 当价格**。
7. **资金/持仓占用**：挂买单冻结现金（`_FROZEN_CASH_SQL`），挂卖单冻结可卖（`_FROZEN_SELL_SQL`），前置风控和撮合都要算。
8. **锁序固定**：先账户 advisory 锁、后订单 `for update` 锁，拿不到账户锁跳单不阻塞。
9. **T+1**：买入当天不可卖（`qty_available` 不增），隔日结算放开。
10. **均价含费用**：`cost = (旧成本×旧量 + 价格×量 + 费用) / 新量`，费用摊进成本。
11. **单笔失败不拖垮整轮**：撮合每单独立 try/except，一单挂了记日志继续下一单。
12. **成交要写四张表**（同一事务）：`oms_trade` + `oms_position` + `oms_ledger`×2 + `capital_account.cash`，缺一即账实不符。
13. **集合竞价暂未实现**（本引擎只做连续竞价五档撮合）：真实开盘价/收盘价由集合竞价（最大成交量原则）产生，不是 09:30/15:00 连续竞价价。撮合引擎要留 `call_auction()` 钩子；首版若在 09:25/15:00 用首笔连续竞价价近似，必须标 `is_auction_approx=true`，不得静默冒充真实开盘/收盘价。
14. **临时停牌暂未实现**：无涨跌幅限制股票（新股前 5 日等）盘中 30%/60% 触发停牌 10 分钟。首版只做涨跌停正常交易，撮合闸门留 `halted(code, ts)` 钩子。
