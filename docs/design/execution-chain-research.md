---
title: 执行链现状调研（下单 → 风控 → 撮合 → 撤单）
aliases: [Execution Chain Research, 执行链调研, 交易执行链现状]
status: draft
updated: 2026-12-02
tags: [doc/design, domain/trading, domain/risk, doc/research]
code_anchor: [backend/app/trading/application/orders.py, backend/app/trading/application/matching.py, backend/app/trading/application/events.py, backend/app/trading/domain/models.py, backend/app/trading/domain/rejections.py, backend/app/trading/infrastructure/models.py, backend/app/system/domain/pulse_rules.py, backend/app/system/application/pulse.py]
---

# 执行链现状调研

> 调研基线：`develop` 分支 `491fc11d`（2026-12-02）。本文只记录**代码与文档里已经存在的事实**，设计取舍见 [`execution-chain.md`](execution-chain.md)。
>
> 一句话结论：**下单、撮合、成交、撤单、账务这条主链是完整的；缺的是「不依赖 agent 醒着」的执行能力**——原生止损/止盈、条件单、改单/批量撤、结构化拒因、完整熔断枚举、自成交保护。其中原生止损是唯一的「保命级」断点。

## 1. 调研范围与方法

| 范围 | 读的代码 / 文档 | 回答的问题 |
|---|---|---|
| 下单入口 | `backend/app/agent/api/mcp_server.py`、`backend/app/trading/api/routes.py`、`backend/app/trading/application/orders.py` | agent 能传什么、服务端在入队前检查什么 |
| 撮合 | `backend/app/trading/application/matching.py`、`backend/app/trading/domain/matching.py`、`docs/trading-engine.md` | 委托何时成交、贴板排队、盘口缺失怎么办 |
| 账务 | `backend/app/trading/domain/models.py`、`backend/app/trading/domain/account_rules.py`、`docs/account-ledger.md` | 冻结/解冻、T+1、费用 |
| 风控 | `backend/app/trading/domain/{mandate,breaker,anomaly,auto_level}.py`、`backend/app/trading/application/{mandate,breaker,anomaly,autoexec_gate,session_window,contest_gate}.py`、`docs/risk-control.md` | 拒单码、熔断种类、解除路径 |
| 止损提醒 | `backend/app/system/domain/pulse_rules.py`、`backend/app/system/application/pulse.py`、`docs/event-catalog.md` | 现在的「止损」到底是提醒还是下单 |
| 事件 | `backend/app/trading/application/events.py`、`backend/app/shared/events/domain/catalog.py`、`docs/event-catalog.md` | 哪些订单事件已存在、还缺什么 |
| 工具契约 | `docs/mcp-tools.md`、`docs/api-reference.md`、`docs/data-model.md` | 工具参数、返回结构、表结构 |
| 门禁 | `scripts/check_docs.py`、`.github/workflows/ci.yml` | 设计文档怎么写才不把 CI 弄红 |

方法：以「一笔 agent 买单从 `order_place` 到成交事件」为主轴逐段读代码；再用反证检查「文档承诺但代码没有」的项（尤其是 `backend/CLAUDE.md:73` 的全局熔断和 `order_place` 的止损参数）。

## 2. 执行链现状（一笔单的完整路径）

```
agent ──MCP order_place──▶ REST POST /order
                             │
                             ▼
                  PlaceOrderCommand（无条件单字段）
                             │
              ┌──────────────┴──────────────┐
              │  前置闸门（顺序见 §3.3）      │
              │  角色/比赛/kill switch/时段   │
              │  auto_level/行情/涨跌停笼子   │
              │  资金持仓/账户规则/held 笔数  │
              │  anomaly/mandate/日亏熔断     │
              └──────────────┬──────────────┘
                             │ 通过
                             ▼
                  oms_order(status=submitted)
                  + 冻结（买：cash；卖：position.frozen_qty）
                             │
                             ▼
               OrderMatcher 每 3 秒扫 submitted|partial
              ┌──────────────┴──────────────┐
              │ 账户 advisory lock → 订单 FOR UPDATE
              │ 盘口新鲜度（>10s 不撮）
              │ 五档吃单 / 贴板排队
              │ 写 trade + position + ledger + cash
              └──────────────┬──────────────┘
                             │ 同一事务
                             ▼
              order_filled / order_partial 事件
                             │
                             ▼
              agent 被唤醒（订阅 + 受众）
```

关键事实：

1. **下单只是入队，不是成交**。`status=submitted` 只代表已受理；成交由 matcher 异步完成，最长约一个撮合周期（默认 3 秒）。
2. **委托状态只有 5 个**：`submitted / partial / filled / cancelled / expired`（`backend/app/trading/domain/models.py:36`）。没有 `accepted`，也没有 `rejected`——`submitted` 就是已接受；前置拒单不入队，所以没有订单状态，只有事件。
3. **冻结与解冻都在交易域内闭环**：买单按限价×数量+预估费冻结，卖单冻结持仓数量；成交/撤单/收盘废单三种路径都会解冻（`backend/app/trading/application/orders.py:640`、`:756`、`:882`）。
4. **成交事件与成交写在同一事务**：`_settle` 里先写 `trade/position/ledger/cash`，再 `repo.emit(order_event(...))`，所以不会出现「记了成交没发事件」。
5. **拒单是事件，不是状态**：`trading.order_rejected` 的 payload 有 `reason_code/scope/message`，但没有当时的价格区间和额度用量（见 §4.3）。

## 3. 逐项实证

### 3.1 `order_place` 参数全集：没有条件单

MCP 工具签名（`backend/app/agent/api/mcp_server.py:504`）：

```python
order_place(
    code: str, side: str, price: float, qty: int, reason: str,
    confirmed: bool = False,
    account_id: str | None = None,
    idempotency_key: str | None = None,
)
```

REST body（`backend/app/trading/api/routes.py:248` 附近）：

```python
class PlaceOrderBody(BaseModel):
    code: str
    side: str
    price: Decimal
    qty: int
    reason: str
    idempotency_key: str | None
    account_id: UUID | None
    confirmed: bool = False
```

`PlaceOrderCommand`（`backend/app/trading/application/orders.py:80`）字段是 `code/side/price/qty/reason/idempotency_key/agent_id/account_id/confirmed/auto_level/session_access/session_id/held_order_quota`。**没有 `trigger`、`protect`、`stop_loss`、`take_profit`、`time_in_force` 任何一个字段**；`oms_order` 表也没有对应列（`backend/app/trading/infrastructure/models.py:119-161`）。

结论：条件单/原生止损不是「参数没暴露」，而是**整条数据模型和执行路径都不存在**。

### 3.2 止损/止盈：现在是「提醒 → 唤醒 agent → agent 自己下单」

`backend/app/system/domain/pulse_rules.py`：

```python
STOP_LOSS_PCT = -0.07      # 第 15 行
TAKE_PROFIT_PCT = 0.10     # 第 17 行
```

`position_signals`（第 46 行起）遍历持仓 × 行情，`ret <= -7%` 生成 `risk.stop_loss`（severity 0），`ret >= 10%` 生成 `risk.take_profit`（severity 1）；dedupe 是 `pulse:{event_type}:{day}:{code}`，payload 只有 `account_id/principal_id/code/cost_price/price/return_pct/qty_total`。

`backend/app/system/application/pulse.py` 的 `PulseEngine` 在连续竞价 + 交易日运行，先 `scan_daily_loss`，再持仓信号/涨停池/炸板/板块异动；事件 `origin="rule"`，被唤醒的会话是 **held** 权限——按现有规则 held 会话可以限量自主下单，但**不能保证一定下单**（受每日笔数、mandate、时段、autoexec 限制）。

所以「止损」在现状里的完整链路是：

```
持仓浮亏 ≤ -7%
  → watchdog/PulseEngine 生成 risk.stop_loss 事件（P0）
  → 事件中枢投递给仍绑定该账户的 agent
  → agent 被唤醒（held）
  → agent 自己决定要不要 order_place(sell)
  → 若决定卖：再走一遍完整前置闸门
```

这条链有三个断点：

- **agent 没醒/唤醒失败/额度用完** → 不会砍仓；
- **agent 判断「再等等」** → 不会砍仓（这是产品选择，不是 bug）；
- **从触发到下单有秒级到分钟级延迟**，跳空时成交价可能远低于止损价。

`docs/risk-control.md` 和 `backend/CLAUDE.md` 都明确写着「止损止盈是提醒+唤醒，不是自动砍仓；除非 owner 打开 autoexec 且 playbook 声明自动止损」。所以这不是实现遗漏，而是**当前产品边界**；本设计要新增的是「下单时由 owner/agent 显式绑定的服务端原生保护单」，不是把提醒偷改成自动砍仓。

### 3.3 前置闸门顺序（改执行链必须保住的东西）

`place_order`（`backend/app/trading/application/orders.py:270`）的实际顺序：

1. `parse_side` → `risk.bad_side`
2. `resolve_account`（agent 绑定 / 个人默认户；比赛户必须显式 `account_id`，否则 `account.required`）
3. 幂等键命中 → 直接返回原单
4. **角色闸门**（只拦 BUY，`role.trading_disabled`）
5. **比赛闸门**（`contest.*`，只拦 BUY）
6. **kill_switch**（503 `risk.breaker.kill_switch`，买卖都拦，撤单放行）
7. **held autoexec**（`risk.autoexec_disabled`）
8. **held 时段**（集合竞价 `risk.held_auction_forbidden`；非交易时段 `risk.held_session_forbidden`）
9. **auto_level**（L0 读写、L1 需 `confirmed`、L2 放行）
10. qty / price 基础校验
11. 证券存在性
12. 持仓 `FOR UPDATE` + 申报单位
13. 行情新鲜度（`quote.missing` / `quote.no_prev_close` / `quote.stale`，默认 60s）
14. 涨跌停 + 价格笼子（`risk.price_out_of_cage`，detail 带 `price/limit_up/limit_down`）
15. 资金 / 持仓（`risk.insufficient_cash` / `risk.insufficient_position`）
16. 账户规则（板块 / 打法，只拦 BUY）
17. held 每日自主笔数（`risk.held_order_quota_exceeded`，先拿账户 advisory lock）
18. 异常暂停（`risk.breaker.anomaly_pause`）
19. 日亏损熔断（`risk.breaker.daily_loss`，只拦 BUY）
20. mandate 四档（单票 / 总仓 / 日亏 / 每日笔数；只拦 BUY）
21. 入队 + 冻结
22. 审计 + commit

**这是执行链的「宪法」**。任何新能力（保护单、条件单、改单）都必须复用这套闸门或明确说明哪些闸门在什么时点跳过，不能另起一条下单捷径。

### 3.4 撤单：只有单笔，没有改单/批量撤

`cancel_order`（`backend/app/trading/application/orders.py:756`）只接受一个 `order_id`：

- 归属校验（账户不匹配 → 404 `order.not_found`，防枚举）；
- `filled` → `order.already_filled`；`expired` → `order.expired`；`cancelled` → 幂等；
- 账户 advisory lock，拿不到 → `account.busy`；
- 订单 `FOR UPDATE` 后复检；
- 买解冻 `frozen_remaining`，卖减 `position.frozen_qty`；
- 写 `cancelled` + `order_event` + 审计 + commit。

**没有 `replace`（改单）**。要改价/改量，agent 只能「撤单 + 重新下单」，中间存在两个独立事务：撤单成功、重下失败时，仓位会在一个撮合周期内完全失去保护；重下价格也可能已经跑掉。

**没有 `cancel_all`（批量撤）**。但退赛/结算的 `backend/app/trading/application/liquidation.py::_cancel_open_orders` 已经实现了「循环撤掉账户全部在途委托」的原型，可以直接提取为公共用例。

### 3.5 状态机与事件：五态够用，缺一个「触发」事件

现有 `OrderStatus`（`backend/app/trading/domain/models.py:36`）：

```
submitted ──成交──▶ partial ──成交──▶ filled
    │                  │
    ├──撤单────────────┴──▶ cancelled
    └──15:05 日终──────────▶ expired
```

事件映射（`backend/app/trading/application/events.py:20`）：

| 状态 | 事件 | 现状 |
|---|---|---|
| `submitted` | 不发 | 入队不是新事实 |
| `partial` | `trading.order_partial` | 已存在 |
| `filled` | `trading.order_filled` | 已存在 |
| `cancelled` | `trading.order_cancelled` | 已存在 |
| `expired` | `trading.order_expired` | 已存在 |
| 前置拒单 | `trading.order_rejected` | 已存在（无 order_id） |

**没有 `trading.order_triggered`**。也没有 `order_accepted`、`order_replaced`、`trigger_cancelled`、`trigger_expired`。

状态机本身没有明显缺口：`submitted` 就是「已接受」，`rejected` 是事件不是状态，部分成交靠 `filled_qty` 观察。真正缺的是「条件被触发」这个事实——它既不是订单成交，也不是下单，agent 现在完全看不到。

### 3.6 拒因：码是散的，detail 在 MCP 层被丢掉

拒单码分散在多个文件：

| 层 | 码 | 产生位置 |
|---|---|---|
| market | `risk.bad_qty`、`risk.price_out_of_cage` | `orders.py:358`、`:396` |
| broker | `risk.insufficient_cash`、`risk.insufficient_position` | `orders.py:432` |
| platform | `risk.mandate.*`、`risk.breaker.*`、`risk.held_*`、`role.*`、`contest.*` | `mandate.py`、`breaker.py`、`session_window.py`、`contest_gate.py`、`orders.py` |
| 数据 | `quote.missing`、`quote.stale`、`quote.no_prev_close` | `orders.py:377` |

`DomainError` 支持 `detail`（`backend/app/shared/kernel/errors.py`），REST 错误体里也有 `data.detail`。但 MCP 的 `_request`（`backend/app/agent/api/mcp_server.py:308-312`）在 HTTP ≥ 400 时只取：

```python
code = data.get("code")
message = payload.get("message") or response.text
raise ArenaError(f"HTTP {status}: {message}", code=code)
```

**`data.detail` 被整个丢掉**。agent 最终只能看到 `_gap()` 拼的一句话（`code + message + CODE_HINT`），看不到：

- 当时有效的价格区间（涨跌停 ∩ 价格笼子）；
- 已用/上限（mandate 笔数、held 笔数、日亏比例、单票仓位……）；
- 资金 required/available、持仓 required/sellable 的结构化数值。

这就是「拒码散在文档、有时只在 message 里」的根因：不是没有 detail，而是 detail 没有穿过 MCP 边界。

### 3.7 熔断：只有两种落表 + 一种配置，且文档有「未实现承诺」

实际存在：

| 种类 | 存储 | 拦什么 | 解除 |
|---|---|---|---|
| `kill_switch` | `config`（`risk.kill_switch`） | 所有新委托（买卖都拦），撤单放行 | 仅 owner `POST /risk/kill-switch` |
| `daily_loss` | `risk_breaker`（`kind=daily_loss`，账户×日唯一） | 只拦 BUY | 账户 owner / owner / admin 人工解除；跨日自动失效 |
| `anomaly_pause` | `risk_breaker`（`kind=anomaly_pause`） | 只拦 BUY | 同上；跨日自动失效 |

`backend/app/trading/domain/breaker.py` 的 `BreakerKind` 只有 `DAILY_LOSS`、`ANOMALY_PAUSE`。**没有自成交、没有保护失败、没有数据陈旧暂停。**

`backend/CLAUDE.md:73` 写着「熔断：角色级 + 全局级（`freeze_all` / `deleverage` / `flatten`）+ kill_switch」，但全仓库 grep `freeze_all|deleverage|flatten` 只在 `backend/CLAUDE.md:73` 出现一次，代码里没有实现。这是**文档承诺未实现**，设计里必须处理（实现或改文档），不能继续让 agent 以为有这三个开关。

### 3.8 自成交：代码里完全没有

全 `backend/` grep `self_trade|self-trade|自成交`：**零实现**。当前只有「同一 `idempotency_key` 返回原单」的幂等保护，没有：

- 同账户同代码同方向重复委托拦截；
- 同账户同代码反向委托拦截；
- 同一 principal 多账户反向交易的检测/阻断。

需要先澄清一个概念：本平台的撮合**只吃外部盘口**（`plan_fills` 从 `book.bids/asks` 取量），两个平台内订单永远不会互相成交。所以「自成交保护」在本项目不是撮合引擎里的「内部对敲检测」，而是：

1. **执行层**：同账户重复/冲突委托，防止 agent 自己给自己制造对手盘或重复暴露；
2. **合规层**：同一 principal（owner）下多个账户/agent 在时间窗口内反向下单，模拟真实券商的 wash-trade 监控。

### 3.9 撮合引擎的可扩展点

`OrderMatcher._run_once`（`backend/app/trading/application/matching.py:277`）的结构：

```python
if not await self._in_session(now):
    return summary
await self._roll_t1(now)
orders = await repo.list_open_orders(limit=matcher_batch_size)
if not orders:
    return summary          # ← 没有挂单就整轮结束
...
```

这决定了触发引擎的插入点：

- 必须插在 `_roll_t1` 之后、`list_open_orders` 之前；
- 不能只挂在「有挂单」的分支里，否则空仓时止损永远不会被评估；
- 触发引擎触发后通过现有 `place_order` 下子单，子单在本轮或下一轮被 matcher 扫到；
- 触发引擎与 matcher 共用 3 秒节拍和交易时段守卫，不需要第二个调度器/第二把锁。

`_settle`（`:499`）是另一个关键钩子：买入成交后要激活保护单，卖出成交后要缩减/取消保护单。它已经在同一个事务里写 `position` 和发事件，保护单的状态变更也应放在这里（或紧邻的同一事务），避免「成交了但保护没激活」。

### 3.10 现有可复用的资产

| 资产 | 位置 | 复用方式 |
|---|---|---|
| 单笔下单全链路 | `orders.py::place_order` | 保护单/条件单触发后**只走这一条路**下子单 |
| 冻结/解冻 | `Order.frozen_target/frozen_remaining` | 改单按差值调冻结；保护单本身不冻结（见设计） |
| 批量撤单原型 | `liquidation.py::_cancel_open_orders` | 提取为 `cancel_all` 用例 |
| 收盘废单 | `orders.py::expire_open_orders` | 条件单/保护子单复用同一到期语义 |
| 价格笼子 | `domain/matching.py::price_cage/check_price` | 提取 `effective_band()` 作为唯一事实源 |
| 账户 advisory lock | `repo.try_lock_account` | 触发下单/改单/批量撤共用 |
| 事件同事务 | `_settle` + `repo.emit` | 触发事件与子单同事务或紧邻 |
| 事件类型 | `trading.order_*` 五种 | 只新增 `order_triggered`，其余复用 |
| 熔断表 | `risk_breaker` | 新增 kind + `rule` 列，不新建表 |
| 审计 | `shared/audit.record()` | arm/fire/cancel/replace/cancel_all 全落审计 |

## 4. 现状断点清单（按危险程度排序）

| # | 断点 | 证据 | 后果 | 归属 |
|---|---|---|---|---|
| 1 | **没有服务端原生止损** | `order_place` 无 protect 参数；`oms_order` 无触发列；止损只发 `risk.stop_loss` 提醒 | agent 没醒/判断犹豫/额度用完时仓位无保护；跳空时延迟成交 | trading（新能力） |
| 2 | **没有条件单** | 同上；`PulseEngine` 只做提醒，不做用户预设条件 | 无法表达「跌破 X 卖」「封单降到 Y 买」；只能靠 agent 轮询 | trading（新能力） |
| 3 | **没有改单/批量撤** | `cancel_order` 单笔；无 `replace`/`cancel_all` API | 改价必须撤+重下，中间有保护空窗；极端行情撤不过来 | trading（API） |
| 4 | **触发事实不可见** | 无 `trading.order_triggered` 事件 | agent 不知道保护单/条件单何时触发、子单是否成功 | shared/events + trading |
| 5 | **拒因不结构化** | MCP `_request` 丢 `data.detail` | agent 只能猜「为什么被拒」，容易原样重试 | agent MCP + trading |
| 6 | **熔断枚举不全** | `BreakerKind` 只有两种；文档承诺 `freeze_all/deleverage/flatten` 未实现 | 自成交、保护失败无暂停；owner 以为有全局降杠杆 | trading + 文档 |
| 7 | **没有自成交保护** | 全仓库零实现 | 多账户/多 agent 同台时可能对敲、重复暴露 | trading（新能力） |

## 5. 不能动的边界

1. **撮合语义**：限价是拦截线；成交价=盘口价；盘口缺失/过期不成交；贴板排队按封单消耗；不引入「平台内订单互相撮合」。
2. **冻结不变量**：`frozen_cash` = 所有 open 买单剩余冻结之和；`frozen_sell` = 所有 open 卖单剩余之和；`available_cash >= 0`；改单/撤单/成交三条路径都必须维持。
3. **T+1**：当日买入不可卖；保护单可以 arm，但触发时必须检查 `sellable_qty`，不能绕过 T+1。
4. **风控前置**：任何新下单路径都必须经过 `place_order` 的闸门；不能在 trigger engine 里直接写 `oms_order`。
5. **事件单一事实源**：不新增与现有事件同义的类型；新事件必须能说清「为什么现有类型表达不了」。
6. **交易时段**：集合竞价 09:15–09:25 / 14:57–15:00 价格未定，触发引擎不得在这个窗口下单；只允许连续竞价 09:30–11:30、13:00–14:57（以 `docs/time-semantics.md` 为准）。
7. **审计 append-only**：arm/fire/cancel/replace/cancel_all 都要落审计，不能只写日志。

## 6. 调研结论

1. **主链完整，缺「无人值守」能力**。下单→风控→入队→撮合→成交→事件→账务已经闭环；真正危险的是「止损依赖 agent 醒着」。
2. **原生止损可以在不改撮合核心的前提下实现**：新增 trigger 表 + 在 matcher 每轮开头评估 + 触发后走现有 `place_order` 下卖单。撮合规则、冻结公式、T+1 都不动。
3. **条件单和原生止损共用一个触发引擎**，区别只在触发条件 DSL 和有效期；不要为条件单再写一套轮询。
4. **改单/批量撤是 API 层能力**，复用现有冻结/解冻与 `liquidation.py` 的批量撤原型，不需要动撮合。
5. **状态机不需要加状态**；只补 `order_triggered` 事件，`order_rejected`/`order_cancelled`/`order_expired` 已存在。
6. **拒因结构化的最大杠杆在 `place_order` 的单一 `except DomainError` 汇聚点 + MCP `_request`**；不需要在每个拒码处手写一套结构。
7. **熔断要先补「保护失败」和「自成交」两种**，同时处理 `freeze_all/deleverage/flatten` 的文档漂移；否则「执行归风控」在极端情况下没有落点。
8. **自成交在本项目不是撮合内对敲**，而是执行层重复/冲突委托 + principal 级 wash 监控；不要误建内部撮合检测。

## 7. 未验证 / 留待实现确认

- 触发引擎与 matcher 同循环的延迟上限：当前 matcher 单轮 50 单，实测未知；若单轮 > 2 秒，触发评估会被拖慢，需要在 S1 加埋点后再决定是否拆独立任务。
- 保护单触发后的卖单在跌停封板时的成交概率：沿用现有贴板排队逻辑，不额外承诺成交；设计只保证「发出卖单」，不保证「一定卖掉」。
- 多进程部署下的触发引擎单实例：当前 `run.py` 单 worker；若将来多 worker，需要 leader 选举或独立 scheduler，设计里标为风险。
- 前端事件标签/订阅默认值：`trading.order_triggered` 需要前端 `event-catalog.ts`/`labels.ts` 同步，本次只设计不改代码。
