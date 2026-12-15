---
title: 账户资金模型
aliases: [Account Ledger, 资金账务]
status: stable
updated: 2026-12-16
tags: [doc/reference, domain/trading, domain/account]
code_anchor: [backend/app/trading]
---

# 账户与资金模型（Account & Ledger）

> 真实世界 = 资金账户（可用/可取/冻结三态）+ 证券账户（持仓）。本文件定模拟盘的账户/资金/持仓/流水四表 + T+1 交收 + 对账不变量。
> 交收规则以 `trading-rules-reference.md` §5/§8 为准（证券 T+1、资金 T+0 可用/T+1 可取、三态必须拆分）。
> 按 `capital_account` / `oms_position` / `oms_ledger` / `oms_trade` 四表 + 对账 + `maybe_roll_t1` 的语义设计。

## 一、资金三态（真实规则基准 §5，★ 旧实现只有单一 cash）

| 字段 | 含义 | 下单检查用 | 说明 |
|---|---|---|---|
| `cash` | 现金余额（已结算） | — | 含当日卖出所得（卖出 T+0 就入现金） |
| `frozen_cash` | 冻结资金 | — | 挂单买入冻结的金额 |
| `available_cash` | 可用资金 | ✅ 用这个 | `= cash − frozen_cash`，可下单买入的额度 |
| `withdrawable_cash` | 可取资金 | — | 实现上个人账户 `= cash − frozen_cash`（`= available_cash`，由 `sync_withdrawable()` 派生；未扣「当日卖出所得」，T+1 交收仅作规则基准未单独建模），比赛账户恒 0 |

> 早期实现 `capital_account` 只有 `initial_capital` + `cash`，**没区分可用/可取/冻结**。新项目至少拆 `frozen_cash`（挂单冻结），`withdrawable_cash` 字段预留（比赛账户禁提现恒 0，个人账户才有意义）。

**冻结量的精确公式（望远镜法）**：买单在途时

```
frozen_remaining = round(限价 × (qty − filled_qty) + est_fee × (qty − filled_qty) / qty, 2)
```

`filled_qty=0` 时等于「限价×数量 + 预估费」，全部成交时归零；每笔成交按
`target(after) − target(before)` 解冻，改单按「新单 frozen_remaining − 旧单 frozen_remaining」
只调差额（买单改现金冻结、差额单位元；卖单改 `position.frozen_qty` 的剩余股数、差额单位股）。纯函数在
`trading/domain/models.py` 的 `buy_frozen_remaining` / `buy_replace_frozen_delta` /
`sell_replace_frozen_qty_delta`，撮合、撤单、改单共用同一口径。

## 二、四张表

### 1. capital_account（资金账户）

| 列 | 类型 | 说明 |
|---|---|---|
| id | pk | |
| principal_id | fk | 归属主体（owner / agent） |
| currency | text | 固定 CNY |
| initial_capital | numeric | 初始本金 |
| cash | numeric | 现金余额 |
| frozen_cash | numeric | 冻结资金（挂单买入）★ 新增 |
| withdrawable_cash | numeric | 可取资金 ★ 新增（比赛账户恒 0） |
| contest_id | bigint NULL | 非空 = 比赛账户（一场比赛一个 agent 一个账户，部分唯一 `(contest_id, owner_agent_id)`）。本金只能来自报名建户的首次注资，赛内不可追加；赛后归档全额回流 |
| owner_agent_id | bigint NULL | 比赛账户归属 agent |

> **个人账户口径**：`get_account_by_principal` 只取 `contest_id IS NULL` 的未归档账户，
> 个人充值/汇总/默认下单不会误落比赛资金。比赛账户赛后归档（`archived_at`），流水历史保留。
> 详见 `docs/proposal-contest-isolation.md`。

### 2. oms_position（持仓）

| 列 | 说明 |
|---|---|
| account_id / code | 联合唯一 |
| qty_total | 总持仓（含 T+1 未放开） |
| qty_available | 可卖（T+1 放开后的量） |
| avg_cost | 加权成本（含费） |
| last_price | 最新价（算浮盈用） |

### 3. oms_ledger（资金流水，复式记账，append-only）

| 列 | 说明 |
|---|---|
| account_id | |
| type | `init` / `buy` / `sell` / `fee` / `deposit` / `withdraw` / `contest_entry`（历史：报名费曾从比赛账户扣，item 371 起不再写）/ `contest_prize`（奖金）/ `contest_refund`（报名费退款，item 371 起也不再写）/ `capital_in`·`capital_out`（本金池分配 / 归档回流）/ `liquidate`（退赛或结算前按最新价折算持仓，item 373） |
| delta_cash | 现金变动（正负） |
| delta_qty | 数量变动（仅 buy/sell） |
| ref | 关联 trade_id / order_id |
| note | 说明 |
| dedupe_key | 业务幂等键，非空时同键只允许一条流水（比赛报名/发奖重放不会二次入账） |
| trade_date | 交易日 |

> 比赛域的资金进出必须落流水：账户加减钱与流水写入在**同一事务**，
> 且带 `dedupe_key`（如 `contest:1:prize:2`）。重放时先按键查流水，存在即视为已处理。
> **报名费不自 2026-11-30（item 371）起不再经过账户**——它从用户本金池直接进平台奖金池，
> 落的是 `capital_transfer(kind='fee')`，`oms_ledger` 里没有对应行（历史行仍可读）。

### 4. oms_trade（成交回报）

| 列 | 说明 |
|---|---|
| order_id | 关联订单 |
| account_id / code / side / qty / price | 成交明细 |
| fee / tax / transfer_fee | 佣金 / 印花税 / 过户费 |
| trade_date | 交易日 |
| raw_ref | 撮合盘口档位引用 |

## 三、复式记账口径（每笔成交写多行）

- **买入** 1000 股 @10.00，佣金 5 + 过户费 0.1：
  - `buy`：delta_cash = −10000.00，delta_qty = +1000
  - `fee`：delta_cash = −5.10，delta_qty = 0
- **卖出** 1000 股 @11.00，佣金 5 + 印花税 5.5 + 过户费 0.11：
  - `sell`：delta_cash = +11000.00，delta_qty = −1000
  - `fee`：delta_cash = −10.61，delta_qty = 0

> 满足对账式：`delta_cash 合计 = −Σ买入 + Σ卖出 − Σ费用`。

## 四、T+1 交收（`roll_t1`）

- 买入当天：`qty_available` 不增（不可卖），只有 `qty_total` 增。
- 交易日 **09:15**（开盘集合竞价开始、09:25 竞价结算之前）首次执行：`qty_available = qty_total − 当日买入数量`（逐票）。
  - 正常 09:15 解锁时当日还没有成交，等价于「隔夜持仓全部可卖」；
  - 调度漏跑、盘中才补跑时只放隔夜部分——**当日买入（含 09:25 竞价成交）继续锁到下一交易日**，不会把 T+1 买的部分错误放成可卖。
- **幂等**：`oms_roll` 每 (账户, 交易日) 一条；`t1.missed` 只绑定 **09:15 之前的买入成交**（成交时间异常），此时跳过该账户、不冒险中途解锁。
- 执行入口：调度器交易日 09:15 的 `t1-roll` 作业 + matcher 每轮兜底（09:15–09:30 竞价窗口只在当天未解锁时跑，解锁与撮合不再共用同一道时段闸）。
- 解锁走定向列更新（只写 `qty_available`），不整行回写持仓，避免覆盖并发成交改过的 `qty_total`/`cost_price`。

## 五、对账不变量（必须恒成立，违反即账实不符）

```
cash = initial_capital + Σ(delta_cash where type NOT IN ('capital_in','capital_out'))
qty_total(code) = Σ(delta_qty where code)
equity = cash + Σ(qty_total × last_price)
available_cash = cash − frozen_cash
frozen_cash = Σ(在途买单的 frozen_remaining)
position.frozen_qty = Σ(在途卖单的剩余 qty)
```

> **口径修正（2026-12-16，数据一致性 P2-6）**：本金池上线后分配 / 转出 / 归档回流会
> **同时**改 `initial_capital` 并落 `capital_in` / `capital_out` 流水，全量求和 `delta_cash`
> 会把这两类重复计入；上式按现行代码口径排除它们，且只适用于**未归档**账户（归档退款后
> `initial_capital` 清零）。归档账户由「最新一条 `oms_ledger.balance_after = capital_account.cash`」
> 对账（见 `scripts/reconcile_trading_invariants.py` 与 `docs/data-model.md` §12）。

- 改单不重算全量冻结，只按差额调整；差额公式与撤单解冻同源（`frozen_remaining`），
  任何一步失败整笔回滚，不允许出现「旧单已撤、新单没建」的中间态。

- 每日盘后跑 `oms_recon` 对账，任何一条不成立 → 报警 + 冻结该账户。
- 成交写四张表（trade + position + ledger×2 + capital_account）必须同一事务，缺一即账实不符。

### 本金池不变量（用户级）

本金池（`user_capital`）是**用户**的资金池，agent 账户从池里领钱——归属按 `agent.owner_user_id → user_account.principal_id` 解析，不看账户自身的 `principal_id`。因此对每个有归属的用户 principal：

```
Σ capital_account.initial_capital（该用户名下未归档账户）
  = user_capital.total_capital − user_capital.available_capital
  = Σ capital_transfer（allocate 为正，withdraw / refund 为负）
```

三者必须同时成立，任何一条不符 → 自检 `capital_pool` 探针报 `warn`（`detail` 给出 principal_id 与差额），不自动扣款。

**`capital_transfer.kind` 六种**（`CapitalTransferKind`）：

| kind | 方向 | 说明 |
|---|---|---|
| `allocate` | 池 → 账户 | 给账户分配本金（`available −=`，账户 `cash/initial_capital +=`） |
| `withdraw` | 账户 → 池 | 个人户撤回本金（比赛户 `capital.contest_locked` 拒） |
| `refund` | 账户/平台 → 池 | 销户归档回流（金额 = 账户可用现金，见下）；item 371 起也用于**取消报名退报名费** |
| `admin_grant` | 平台 → 池 | 管理员充值（`total` 与 `available` 同增） |
| `deposit` | 平台 → 池 | owner 自助入账 |
| `fee` | 池 → 平台 | **item 371**：报名费从本金池直接进平台奖金池，`total` 与 `available` **同减**（钱真的离开用户），因此上面的不变式仍成立 |


**归档回流怎么算钱（item 373）**：归档（`ArchiveAccount` → `refund_archived_account`）只退**可用现金**，所以「账户里还有什么」必须先收口：

1. **撤在途委托**：买解冻 `frozen_cash`、卖解冻 `frozen_qty`（与 `orders.cancel_order` 同一套账）。不撤单钱退回去后 matcher 仍可能成交，会把 cash 打成负数。
2. **持仓按最新价折算**：`LiquidateAccountAtMarket` 逐票取行情价（拿不到就退回 `position.last_price`，两者都没有直接拒），把 `qty × price` 写进 `cash`，流水类型 `liquidate`（`delta_cash>0 / delta_qty<0`，dedupe `{prefix}:{code}`）。**不计佣金/印花税/过户费**——没有真实成交对手方；也**不是 `sell`**，`sell` 必须对应真实成交回报，否则 agent 读流水会被误导。`liquidate` 不进 `FLOW_LEDGER_TYPES`（`trading/domain/equity_daily.py`），买卖本来就不算出金。
3. **退回池**：`refund` 金额 = 折算后的可用现金（比赛账户 `withdrawable_cash` 恒 0，所以是全部现金）。

盈亏记账：`amount − initial_capital` 记进 `user_capital.total_capital`（`amount` 与 `available` 同增），账户 `initial_capital` 清零。**只加 available 不加 total 会打破上面的本金池不变量**（盈利时 `total − available` 变负），这也是退赛按市值回流必须先修的前提。

**归档前置闸门（item 380 / item 88 P1-5）**：`ArchiveAccount.archive` 在解绑/退款之前先查持仓与在途委托，有任一项 → 409 `account.has_open_exposure`（detail `{positions, open_orders}`），提示先平仓/撤单。**管理员归档与用户自助归档（`ArchivePersonalAccount`）共用这一道闸**，不允许绕过。理由是上面的「先收口」：归档只退可用现金，持仓市值和冻结资金不会自动解冻；不拦的话钱和仓位留在一个用户已看不到的账户里，残留委托还会被 matcher 继续撮合。让调用方先平仓/撤单，退回金额才等于看得懂的可用现金。历史残留（闸门上线前归档的账户）由 matcher 兜底：账户行锁内发现 `archived` → 解冻并转 `cancelled`，不成交；09:25 竞价结算入口做同一检查（PR #292 对抗评审 P2-1）。

**归档与记账串行（PR #292 对抗评审 P2-2）**：闸门通过后并发下单/成交仍可能提交，若归档不拿锁，会按锁前读到的陈旧整行把刚冻结的资金一起退走（净造钱）。所以 `ArchiveAccount.archive` 与 `place_order`/matcher 同序：先 `try_lock_account` 账户咨询锁（拿不到 → 409 `account.busy`），把「闸门检查 + 退款读额 + 归档写」全部放在同一把锁内；账户在锁内用 `get_account_for_update`（列级 `SELECT ... FOR UPDATE`，绕过身份映射）重读，退款额按库里最新的可用现金算。归档写只做定向 `UPDATE ... SET archived_at`（`update_account_archived_at`），不再整行 `save_account`——归档只改归档状态，资金列一概不碰，即使将来某条路径漏锁也不会把并发成交的扣款写回旧值。

用户通道的 `POST /my/accounts/{id}/archive` 直接复用 `ArchiveAccount`（同一套 `refund` 口径，不新造资金规则），只在前面多一道闸：

1. **比赛账户 → 409 `account.contest_locked`**。比赛账户的归档/回流由 `release_contest_account`（先折算再归档）在退赛/赛后结算时统一做，个人自助入口不能绕过赛制。

删除（`DELETE /my/accounts/{id}`）只接受「已归档 + 无流水 + 无持仓」的账户，其余 409：有流水用 `account.has_records`（提示改用归档保留审计），未归档用 `account.not_archived`，归档后仍有未退现金用 `account.has_balance`（找不到归属用户导致退款被跳过时会出现）。归档撤销的绑定行随账户一起物理删除（外键 RESTRICT）。

**历史回填**：本金池 2026-11-22 才上线，之前建的账户没有走过扣池。一次性脚本 `backend/scripts/reconcile_capital_pool.py` 默认 dry-run，`--apply` 才写库：- 只补 `diff > 0`（池少扣）：`available_capital -= diff` + 每个账户一条 `capital_transfer(kind='allocate')`，`note` 标注「历史回填」，`dedupe_key` 为 `reconcile:capital-pool:account:<id>`，重复执行第二次报 0 差异。
- `diff < 0`（池多扣）只报告，不自动加回；差口与「初始资金 − 账户净入金」不一致、或池可用不够补时同样只报告，转人工。
- 无 `user_capital` 行的 principal（agent 自有 principal）只列在「无归属账户」里，**不代为建池**——池是用户级概念，agent principal 的资金来源要 owner 定。

## 六、防跑偏铁律

1. **资金三态必须拆**：下单检查用 `available_cash`（= cash − frozen），不是 `cash`。
2. **比赛账户资金双向锁死**：`withdrawable_cash` 恒 0（不能转出）；`AllocateCapital` 对 `is_contest` 账户一律拒绝追加本金（`contest.topup_forbidden`，detail 带 `contest_id/phase`，item 374）——只有报名建户的首次注资（`initial_funding=True`，仅 `_fund_contest_account` 传）能入金。赛后归档 `refund_archived_account` 全额回流是出金，不受此限。
3. **T+1 是证券约束不是资金约束**：卖出资金 T+0 可用（可再买）、T+1 才可取；别把「当天买当天不能卖」理解成「资金也要 T+1」。
4. **ledger 是 append-only**：只 insert 不改删，改错靠冲正行（负数对冲），不物理删。
5. **四表同事务**：trade + position + ledger + capital_account 缺一即账实不符。
6. **成本含费**：`avg_cost = (旧成本×旧量 + 价格×量 + 费用) / 新量`。

## 十、持仓 mark-to-market（已落地）

- `position.last_price` 的语义是「最近一次估值价」，不再只是「上次成交价」：
  盘中巡检（pulse，默认 300s）每轮用批量行情把有价的持仓写回，缺价保持原值并记 gap，
  **不拿 0 顶**。
- 价格没变化就不写库（避免每轮空转更新），本轮刷新条数记在 `PulseResult.marked`。
- 影响面：净值 `equity = cash + Σ(qty_total × last_price)`、浮盈、日亏损熔断基准、排行榜收益率，
  都以它为输入；因此熔断与排行的时效从「上次成交」提升到「巡检周期」。
- 仍未做：盘后收盘价回写（收盘后应以当日收盘价定格）、停牌/退市的估值规则。
