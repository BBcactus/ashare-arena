---
title: 撮合引擎
aliases: [Trading Engine, 撮合]
status: stable
updated: 2026-12-26
tags: [doc/reference, domain/trading]
code_anchor: [backend/app/trading]
---

# 撮合引擎与委托单生命周期（Trading Engine）

> 这是「执行归风控」的落地。设计参照早期撮合/订单/风控实现（`matcher.py`、`oms.py`、`risk.py`、`ingest/depth.py`、`routers/orders.py`）。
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
  **逐单 commit 的废单路径必须重读持仓**：日终作业同一会话里每单 `commit`，第二张卖单
  若命中上一单留下的旧 `Position` 对象，会按旧 `frozen_qty` 解冻并整行回写，把两单之间
  并发成交已解冻的冻结重新冻回去（roadmap #20②）；卖单解冻走 `get_position_for_update`
  （列读绕过身份映射）。收口撤单在**同一事务**里多张卖单累计解冻，仍用
  `get_position(for_update=True)` 的身份映射语义，二者不可互换。
  对 `expired` 再撤单返回 `order.expired` 拒绝码。
- **不变式**：`auction_pending=true ⇒ status 在途`（`submitted` / `partial`，Orca 跟踪项 107）。
  `auction_pending` 是「09:15–09:30 挂单，等 09:25 按开盘价一次性撮合」的竞价池标记
  （部分索引 `ix_oms_order_auction_pending`、09:30 matcher 兜底都按它选单），终态行留着它
  会让回执自相矛盾（`status=cancelled` 却 `auction_pending=true`）、索引持续吃终态行。
  因此**进终态只有一个入口**：`Order.enter_terminal()` 在同一动作里置状态 + 盖终态时间戳
  （`filled_at`/`cancelled_at`/`expired_at`）+ 清 `auction_pending`，覆盖撤单、日终废单、
  收口撤单、归档作废、成交五条转换；只接受**在途来源**（终态→终态抛
  `order.status_not_open`，不覆盖时间戳、不产出矛盾行；未来新增终态没补时间戳分支抛
  `order.terminal_status_unhandled`），不许再散写 `order.status = OrderStatus.X`
  （守卫用例 `backend/tests/test_trading_auction_pending_terminal.py`）。
  历史污染行由迁移 `20261287_auction_pending_fix` 一次性回填；
  `clear_auction_pending` 只兜底**在途**行，不越界改终态行——那是清理边界，不是靠它补漏。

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

### 账户规则闸门（item 275 S2，接在第 7 项之后）

`place_order` 在「资金/持仓」之后、入队之前按固定顺序过账户规则与额度闸，顺序变了拒单码就会变：

1. **账户规则**（`account_rules.check_account_rules`，只拦 BUY）：板块 `risk.mandate.board` →
   禁买 `risk.mandate.forbidden` → 打法白名单 `risk.mandate.playbook`；
2. **mandate 四档**（`account.rules.mandate`：单票 / 总仓 / 日亏 / 笔数；对 held 与 full 一视同仁）；
3. **熔断**（当日已置位只许平仓）。

> item 480 删除了 held 专属的「每日自主笔数」闸，账务链路只剩账户自己的 mandate 笔数。

规则来源与 fail-closed 口径见 `risk-control.md` §三；卖出永远跳过第 1 步，避免规则收紧把已有仓位
锁成裸仓。脚本单（无 agent / 无打法）在账户配了打法白名单时同样会被拒——白名单对「没有打法」的
订单是 fail-closed，不是放行。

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
            M->>Q: 取 submitted|partial 前 50 单<br/>(order by priority, submitted_at, id)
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

账户级写入的串行化点是 `pg_try_advisory_xact_lock(hashtextextended(account_id))`（事务级、非阻塞；拿不到就跳过本轮，不排队）。**同一账户内**先 advisory，再行锁；禁止先拿行锁再回头取 advisory。这条顺序约束的作用域就是 advisory 的分桶键——`account_id`：advisory 按账户哈希取，跨账户路径不共享同一分桶的那把锁，**就 advisory 分桶键而言**彼此不构成 ABBA，批量扫描（如 `_reconcile_live_legs` 一轮里经过多个账户的腿）按「每条腿各自先 advisory 再行锁」处理即可（A1 第 11 轮 G11-1 口径订正：旧表述未写作用域，读起来像全仓单一顺序）。注意该结论只覆盖 advisory 这把锁本身，推不出「不存在需要全局排序的账户间顺序」：同轮跨账户路径还可能写其它共享对象——持仓行与账户行按账户分行、不构成跨账户共享，但证券主数据行、竞价池等按 `(trade_date, code)` 维度跨账户共享的全局行、事件表写入等不在本节的论证范围内，它们是否构成反向边要另行论证（A1 第 13 轮 A13-7 订正）。

| 路径（函数） | 获取顺序 |
|---|---|
| 撮合 `OrderMatcher._apply` | advisory → 订单行 → 账户行 → 持仓行（仅卖单） |
| 开盘竞价 `SettleOpenAuction._settle_order` | advisory → 订单行 → 账户行 → 持仓行 |
| 撤单 `cancel_order` | advisory → 订单行 → 账户行 → 持仓行（仅卖单） |
| 改单 `replace_order` | advisory → 订单行（旧单）→ 账户行 → 持仓行（仅卖单）→ 保护触发行（re-parent） |
| 批量撤 `cancel_orders` | advisory → 账户行 → 触发单行（`include_triggers`）→ 订单行 → 持仓行（仅卖单） |
| 日终废单 `expire_open_orders` | advisory → 订单行 → 账户行 → 持仓行（仅卖单） |
| 下单 `place_order` · BUY | advisory → 账户行（持仓只读，不加锁；规则输入在 advisory 之后读） |
| 下单 `place_order` · SELL | 持仓行（唯一一把锁） |
| 下单 `place_order` · 保护子单（SELL） | advisory → 持仓行 |
| 保护腿认领 `TriggerEngine._claim` | advisory → 触发单行（本腿 + OCO 兄弟腿） |
| 手动撤触发单 `cancel_trigger` | advisory → 触发单行（OCO 组） |
| 触发拒单回写 `_fire` → `on_child_rejected` | advisory（短重试）→ 触发单行（本腿 + 兄弟腿） |
| 锁竞争退回认领 `_fire` → `release_claim` | advisory（短重试）→ 触发单行（本腿 + 兄弟腿）；拿不到则保持 `firing` 交恢复 |
| 超时恢复 `TriggerEngine._recover_one` | advisory → 触发单行（本腿；死子单与无子单分支均含兄弟腿 `resume_siblings`，后者自 A1 第 21 轮甲）；拿不到本轮跳过、下一轮重来（A1 第 3 轮 P2） |
| child_live 对账 `TriggerEngine._reconcile_live_leg` | advisory → 触发单行（终态分支走 `on_child_terminal`，含兄弟腿 `resume_siblings`；预留超发分支走 `reconcile_position`，写同账户同代码的多条腿）；拿不到本轮跳过、下一轮重来（A1 第 9 轮 G9-1 / 第 11 轮 G11-1） |
| T+1 解锁 `roll_t1` | advisory → 持仓行（UPDATE） |
| 归档作废 `terminate_archived_order` | 调用方已持 advisory/订单行/账户行 → 持仓行（仅卖单） |
| 账户收口 `LiquidateAccountAtMarket.execute` | advisory → 账户行 → 触发单行 → 订单行 → 持仓行 |
| 归档 `ArchiveAccount.archive` | advisory → 本金池行（存在才锁；无池且有现金时按全部未归档账户 Σ ic 补零新增本金池）→ 账户行 |
| 资金分配/提取（`Allocate`/`Withdraw`） | advisory → 本金池行 → 账户行 |
| 自助入账/管理员充值（`Deposit`/`AdminGrant`） | 本金池行（不碰账户行） |

**不变量**（2026-12-14 收紧，roadmap #20④）：

1. 任何会写账户现金/持仓的路径都必须**先 advisory、再行锁**；不存在「持仓/账户 → 再取 advisory」的反向边。清算同样先 `try_lock_account`（拿不到按 `account.busy` 处理），一把 xact 锁覆盖整个清算事务，与撮合/下单/撤单/废单串行化。保护腿的**多行**写（`_claim` + `pause_siblings`、`cancel_trigger` 整组撤、`_fire` 的拒单回写/锁竞争退回/幂等重放回写（A1 第 6 轮 P2-①））也走同一把 advisory；拿不到就跳过/留待恢复，不在行锁上排队。**`account.busy` 是内部锁竞争、不是业务拒单**：`place_order` 不为它投 `trading.order_rejected`、不写拒绝审计；`_fire` 把它退回 `armed`（`release_claim`，不动 `retry_count`、不投事件），下一轮重新认领——否则连续 4 次纯锁竞争就能把止损/止盈腿打成 `rejected`（评审 324F-2R6X，`tests/test_trading_trigger_claim_release_db.py`）。
2. 持仓行锁只在两种事务里出现：作为唯一一把锁（`place_order` SELL / 保护子单在 advisory 之后），或排在账户/订单行之后（撮合/撤单/废单/竞价/清算/T+1）。**BUY 不改持仓行，不得为它加行锁**——买入不冻 `frozen_qty`、`validate_buy_qty` 不看持仓。BUY 给 `check_agent_rules` 的持仓输入必须在**拿到 advisory 之后**读（无锁只读）：锁前快照可能已被并发成交改过，会放过实际超限的加仓单（评审 P2-1）。
3. 资金分配/提取与归档退款统一「池 → 账户」：归档在 advisory 之后、账户行之前先解析 principal 并**只锁已存在**的本金池（不凭空按默认本金建 1M 池，评审 P2-3）；**有可用现金但没有池行**的历史/手工账户，归档在账户行锁内补一行**零新增本金**的池：`total = 该用户 principal 名下全部未归档账户的 Σ initial_capital`（含当前账户与其 agent 名下账户，口径同 `selfcheck.capital_pool`；比赛账户计入，平台账户无归属不走此分支）、`available = 0`，再把当前账户的现金按盈亏退回（评审 324F-2R6X P3-2，复评修正为全部账户播种：只播当前账户会让后续无池账户归档时 `total-available` 与 Σ ic 越差越远）。这一步是「账户 → 池」，只发生在池本来不存在的冷路径，且被同一把 advisory 与资金流串行化。`Allocate`/`Withdraw` 在 `EnsureUserCapital` 之前也取同一把 advisory，避免归档的「池不存在」窗口与建池并发交错。

> **残余（不会成环，但要知道）**：
> - 不取 advisory 的写路径只有**单行叶子写**、构不成 ABBA：`_touch_observation`（观察字段，只锁自己那一行，不与持仓/账户/其他 trigger 行交叉），以及 `_fire` 正常新下单的 child_live 回写（本腿单行 trigger 回写 + 事件 insert，见下）。OCO 兄弟腿的多行互更已由 `_claim` 的 advisory 串行化（`tests/test_trading_trigger_lock_order_db.py`）。`_fire` 成功后的回写分两类：**幂等重放**（`result.extra["duplicate"]`，含 filled 终态与 cancelled/expired 收口）**自 A1 第 6 轮 P2-① 起先取 advisory**——重放走 `place_order` 取账户 advisory 之前的早返回（或 23505 回滚后回读），事务此刻不持锁，而 cancelled/expired 分支经 `on_child_terminal → resume_siblings` 跨兄弟腿写多行，不是叶子锁，必须与认领/拒单回写同序；拿不到保持 `firing`，交给 `_recover_one` 收口。**正常新下单**（非 duplicate）的 child_live 回写是单行叶子写 + 事件 insert，**不取 advisory**：`place_order` 在自己的事务提交时已释放事务级锁（`orders.py` 尾部 `await repo.commit()`）——A1 第 7 轮 A7-1 订正第 6 轮「正常下单路径已持同一事务级锁、重复获取恒真」的假陈述，重取会把「子单已提交、腿待回写」的窗口挂到账户锁竞争上（锁被占时整轮停在 `firing`、无 `child_order_id` 也无事件，等 `_recover_one` 30s 超时补发）。口径用例 `tests/test_trading_trigger_claim_release_db.py::test_fire_replay_filled_child_waits_for_account_advisory` / `::test_fire_replay_cancelled_child_waits_for_account_advisory` / `::test_fire_normal_committed_child_writes_back_despite_advisory_busy`。另记一处**有意的不对称**：同为「子单已撤/废回 armed」，`_recover_one` 保留 `child_order_id` 指向死子单（留痕，下一轮 `_claim` 已清键换新 seq，不会复用旧单），`on_child_terminal` 则置 `child_order_id=None`；两者都清 `child_idempotency_key`、`retry_count+1` 并 resume 兄弟腿。`_recover_one`（崩溃恢复）自 A1 第 3 轮 P2 起**也先取 advisory**——其死子单分支要按 `on_child_terminal` 口径 `resume_siblings` 写兄弟腿行，与认领同序「先 advisory 再行锁」，拿不到本轮跳过、下一轮重来（用例 `tests/test_trading_trigger_claim_release_db.py::test_recover_terminal_child_resumes_oco_sibling`）。
> - ~~**`_recover_one` 与慢 `_fire` 的竞态**：`firing` 超过 30s 被 `_recover` 判死时，原 `_fire` 的 `place_order` 理论上可能还没提交；`_recover_one` 查不到子单就退回 `armed`，下一轮用新 `fire_seq`（新幂等键）重新认领，极端情况下可能下出两张子单。只在单次 `place_order` 超过 `FIRE_CLAIM_TIMEOUT=30s`（网络/DB 极端慢）时成立；彻底消除需要给子单下单单开租约/心跳，未做，已登记 roadmap #20。~~（A1 评审 F2 已修，零迁移：`_recover_one` 查不到子单退回 `armed` 时**保留 `child_idempotency_key`**，下一轮 `_claim` 复用同键同 `fire_seq`——慢尝试迟到落单会被 `place_order` 幂等回放 / `uq_oms_order_idempotency_key` 合并成同一张子单；需要真正「换一次尝试」的回 armed 路径（子单已撤/废、业务拒单）一律先清键，下一轮才递增 `fire_seq` 换新键。`_fire` 的回写带认领令牌 `(fire_seq, key)` 条件更新，迟到的旧尝试不能覆盖新一轮状态；对已终结的重放子单按 recover 同款口径收口（filled 直接终态 / 撤废走 `on_child_terminal`）。用例 `tests/test_trading_trigger_claim_release_db.py::test_recover_keeps_key_late_fire_and_reclaim_place_single_child`。）
> - **锁竞争退回拿不到 advisory 时本轮不 resume 兄弟腿**：`_fire` 的 `account.busy` 退回走 `release_claim` + `resume_siblings`，拿不到 advisory 时保持 `firing`，交给 `_recover_one` 超时退回 `armed`（恢复整体已先取 advisory，advisory 仍拿不到则本轮跳过——兄弟腿这一轮仍停在 `paused`，下一轮恢复重试自愈）。**无子单**分支退回 armed 自 A1 第 21 轮甲起与死子单分支同口径 `resume_siblings`：该分支仍保留 `child_idempotency_key`（租约复用，下一轮 `_claim` 复用同键同 `fire_seq`），resume 只把兄弟腿从 `paused` 放回 `armed`、不为本腿产生第二笔子单——键复用与 `place_order` 幂等回放发生在**本腿**路径，兄弟腿是另一条腿、另有自己的键；「双腿同时挂卖单」由仓位层兜住（任一腿卖单报单即冻结 `frozen_qty`，另一腿的评估被 `t1.unsellable`、下单被 `risk.insufficient_position` 拦住，前提是同组两腿 `qty` 相同、组预留按 max 只占一份）。第 3 轮原把该分支写成「不 resume 兄弟腿以防双覆盖」，其理由经本轮复核不成立（口径沿革见 `docs/changelog.md` 第 21 轮段）。真实撮合/清算事务很短、`_try_lock_with_retry` 通常 100ms 内成功，概率低；已登记 roadmap #20。
> - **清算 `account.busy` 的调用方**：`LiquidateAccountAtMarket` 拿不到 advisory 抛 `account.busy`，比赛收口/退赛调用方（`release_contest_account`）不做自动重试，依赖其两段收口均可重入、由上层整体重试；已登记 roadmap #20。
> - **零现金无池兄弟账户的播种残余**：同一 principal 先归档一个有现金账户（触发补池播种，Σ ic 含仍存活的零现金无池兄弟账户），随后归档那个**零现金**兄弟账户时，`refund_archived_account` 因 `available_cash <= 0` 早退，不按 `pnl = 0 - ic` 冲减池 `total`，也不清零 `initial_capital`——该账户已归档、其 ic 却仍留在 `total - available` 里（评审探针 `used=7000`）。**影响**：恒等式 `total - available = Σ 未归档账户 initial_capital` 在这种形态下不再成立；资金本身不丢（差额只是“占用”标记虚高），自检 `capital_pool` 报 `mismatch` warn，但 `reconcile_capital_pool.py` 按约定不自动改池，不自动修。**触发条件**：同一 principal 有「零现金、无池」兄弟账户，且在池已存在之后才归档。**建议后续方向**：零现金归档在持 advisory 的同一事务里按 `pnl = -initial_capital` 冲减 `pool.total_capital` 并清零账户 `initial_capital`（不产生资金流水），或让自检/对账脚本识别「有池但已无未归档账户」的形态并按差额清理；两种都要先确认亏损记账的产品口径，故本 PR 只登记、不改行为。

### 账户读法：锁不是刷新（roadmap #20①③）

`SELECT ... FOR UPDATE` 只保证**行锁**，不保证**读到库里的新值**：命中 SQLAlchemy
session 身份映射时，`get_account(..., for_update=True)` 返回的是会话里第一次读到的
快照。**锁内重读**要用 `get_account_for_update`（列读 + 行锁），或在 `get_account`
上显式 `refresh=True`（`populate_existing`）。

| 读法 | 行锁 | 读到库值 | 用途 |
|---|---|---|---|
| `get_account(id)` | 否 | 命中身份映射时否 | 只读展示 |
| `get_account(id, refresh=True)` | 否 | 是（刷新 ORM 实例） | 只读但必须看最新值 |
| `get_account(id, for_update=True)` | 是 | **不一定** | 仅当调用方确认同会话没有旧对象 |
| `get_account(id, for_update=True, refresh=True)` | 是 | 是（顺带刷新 ORM 实例） | 需要锁 + 刷新身份映射 |
| `get_account_for_update(id)` | 是 | 是（列读，不碰身份映射） | 先读后写的默认选择 |
| `get_account_for_update(id, refresh=True)` | 是 | 是，且刷新 ORM 实例 | 之后还要走 ORM 读同一行 |

**陈旧回写怎么发生（不是脏列比较的偶然）**：`get_account` 返回的 ORM 实例只被身份
映射**弱引用**，函数返回后通常立刻被引用计数回收；`save_account` 的 `session.get`
于是重新 SELECT 到并发已提交的新行，再把调用方手里的旧领域对象赋回去——旧值相对
新行是脏列，必然 UPDATE。**会话里有未 flush 的 ORM 改动时不要用 `refresh=True`**：
`populate_existing` 会覆盖未 flush 的内存改动（本仓储 `autoflush=False`）。

**必须用列读/刷新的写路径**（先读后 `save_account`）：下单冻结、撤单解冻、日终废单、
竞价结算、账户收口、归档退款、**改名/恢复/账户打法、owner/管理端账户规则更新、
本金分配/转出、比赛资金通道加减钱**。

**不能改动默认行为的调用方**：`refund_archived_account` 用默认
`get_account_for_update`（`refresh=False`）——归档在同一事务里刚写了 `archived_at`，
列读能看见未提交值，且 `save_account(locked)` 按锁内对象回写；不要给它加
`populate_existing`，也不要全局改 `get_account(for_update=True)` 的默认语义。

### 盘口有效性闸门（`match_order` 开头，全部不过即不成交）

| 检查 | 拒绝码 | 阈值 |
|---|---|---|
| 盘口存在 | `book.missing` | 没有盘口快照 |
| 盘口有时间戳 | `book.no_trade_date` | `book.ts` 为空（无法判断新鲜度；历史码名沿用） |
| 盘口是今天 | `book.not_today` | `trade_date != 今天` |
| 盘口新鲜 | `book.stale` | 盘口年龄 > **10 秒** |
| 贴板 | `book.limit_up` / `book.limit_down` / `book.limit_up_queued` / `book.limit_down_queued` / `book.empty_asks` / `book.empty_bids` | 买侧全贴涨停 / 卖侧全贴跌停（在队列中见 §5.1） / 一侧五档空 |
| 拟成交价在板内 | `book.out_of_band` | 任一档成交价落在 `[limit_down, limit_up]` 外 → 跳过该档；整侧都在板外则一笔不成交（宁可漏撮） |
| 竞价窗口同批 | `quote.book_skew` | 09:15–09:30 内 `quote.as_of` 与五档 `ts` 差 > 2s（两次独立请求拼出来的行情） |

> 铁律：**缺盘口只跳过、不成交，绝不拿「现价」兜底**。停牌/涨停封死时一侧五档为空 → 按「无对手盘」返回，**不拿 0 当价格**。

#### 撮合跳过可见性（roadmap #17）

跳过只影响本轮（订单仍是 `submitted`，下一轮再看），但 agent 从 `order_query` 只看得到
「未成交」，分不清「价格没到拦截线」与「撮合根本没数据可用」。matcher 因此把**最近一次
撮合尝试的跳过原因**落到委托行：

| 列 | 含义 |
|---|---|
| `last_match_skip` | 原因码，与 §八 gap 全表**同口径复用**（`quote.missing` / `book.missing` / `book.stale` / `book.no_fill_in_limit` …） |
| `last_match_at` | 该状态最近一次写入/清除的撮合轮时刻（`timestamptz`） |

写入有界：原因变化立即写；同一原因在 `matcher_skip_write_interval_seconds`
（默认 60s，可配置）内不重复 UPDATE——matcher 每 3 秒一轮，不节流会对每张在途委托
每轮写一次库。节流判断同时出现在应用层（省掉明知不会写的往返）与仓储的
`UPDATE ... WHERE`（并发保护：只更新仍在途的委托）。

**状态刷新语义**：任何一轮数据可用、真正执行了撮合（有成交或无成交）都会刷新这两列——
先清掉上一轮的非持久化旧原因；本轮仍有可落库的 gap 就保留/写入它（如
`book.no_fill_in_limit` / `risk.cash`；贴板队列 `book.limit_up_queued` 可以与部分成交
并存，这种 gap **不会**因为「已经成交了一部分」就被清掉）；只有本轮没有任何可落库
gap（典型的纯部分成交，或只有 `slippage` 这类成交质量指标）才最终为 NULL。这样
「`book.stale` → 盘口恢复 → 部分成交」不会继续挂着 `book.stale`，而仍在队列中的订单
仍看得到 `book.limit_up_queued`。可落库码表以
`app/trading/application/matching.py::MATCH_SKIP_CODES` 为唯一真源（§八「落库」列），
`slippage` 与部分成交不落库。白名单外的新 gap 码不静默丢弃：优先让位给同轮已知码，
整轮没有已知码时落 `match.skip_other` 并打一条限流 warning。订单进入终态
（filled / cancelled / expired）时由 `Order.enter_terminal` 清两列为 NULL。

**写入放大边界**：每轮每张订单**最多一次**写（plan 路径随订单行保存，不额外发 UPDATE）；
同原因稳定时 ≤1 次/60s；原因频繁翻转时可能每轮一次，最坏 ≈ 批大小 × 轮次（100 单 ×
6 轮 = 600 次，恒定原因 100 次），由 `matcher_batch_size` 与 3s 轮询天然限住，不另设
全局配额。

两列只做可见性，不参与撮合/价格/冻结判定。**写失败的语义按轮次分开**：

- **跳过轮**（行情/盘口闸门，或锁内的 `account.busy` / `auction.pending` /
  `account.not_found` / `risk.insufficient_position`）：本轮本来就不成交，可见性写失败
  被隔离（限流 warning + 回滚），订单照原原因跳过，**只丢这一轮的可见性更新**；
- **成交轮**（plan 产出了成交）：可见性状态随 `save_order` 与成交**同一事务、同一行**
  提交；该事务失败 = 整轮原子回滚（成交也不会发生），不是「只丢可见性」，下一轮重新
  撮合。可见性不是独立旁路，不能把成交轮的失败说成只影响展示。

系统性写失败不会每轮每单刷 traceback：首次完整记录，之后同类失败按
`_ThrottledWarning` 的 60s 间隔汇总抑制条数（`suppressed_total` 可读），异常本身仍被
隔离。仓储 `UPDATE` 命中 0 行（订单已被并发撤单/成交进入终态）是正常路径：不提交、
不更新内存、不记异常。老订单保持 NULL，读路径返回 `null`（`/portfolio/order`、
`/order/{id}`、`/admin/accounts/{id}/orders` 与 MCP `order_query` 同源序列化）。

**归档账户不撮合**：`_apply` 在账户行锁内发现 `account.archived` → 按撤单同一套账务解冻（买解冻资金、卖解冻数量）并把委托置 `cancelled`（reason「账户已归档，委托作废」），不产生成交。09:25 开盘竞价结算（`SettleOpenAuction._settle_order`）在账户行锁内做同一检查并复用同一段账务（`terminate_archived_order`），归档账户的残留竞价单不会在竞价结算里成交（PR #292 对抗评审 P2-1）。归档前置闸门（有持仓/在途委托拒归档）挡的是新残留，这一层挡的是历史残留与竞态：钱已退回本金池，再成交会把 `cash` 打成负数。

**停用/软删 agent 的在途委托不撮合**（PR #344 评审 F4）：认证层只挡新请求，队列里的旧委托还会在下一轮成交。`_apply` 在账户行锁内用 `repo.agent_access_block_reason(agent_id)` 复查（跨域只读 `identity.agent.status/deleted_at`，`agent_id IS NULL` 的脚本单不查），命中 `agent.disabled` / `agent.deleted` 就按归档同一套账务解冻并置 `cancelled`（reason「agent 已停用/删除，委托作废」）；09:25 竞价结算做同一检查。`agent_id` 查不到行按 `agent.deleted` 处理（fail-closed）。保护 trigger 侧：`TriggerEngine.run_once` 一次性批量查 ARMED 腿的 agent 状态，命中即跳过评估（腿保持 `armed`，不认领、不生成子单）。`paused` 不在其中——暂停只停唤醒，撮合与保护照旧。**作废必须同时收口保护腿（A1 评审 F3）**：`terminate_order_for_reason` 在 `protection_enabled` 时于同一账户锁事务内走既有钩子——被作废的是买单则 `on_parent_terminal` 取消其 `pending_fill` 腿（已 armed 不动，与撤单同口径）；被作废的是保护子单则 `on_child_terminal` 让本腿离开 `child_live`（回 armed 时清 `child_idempotency_key`、加 `retry_count`）并 `resume_siblings` 放 OCO 兄弟腿回 armed——否则父单已终态、腿永远挂着旧 parent/死子单，而引擎只扫 armed，不会自愈。作废同时落一条 `actor_type=system`、`action=cancel_order` 的 append-only 审计（`detail` 带 reason/skip_code/account/code，可定位停用还是软删），归档作废同入口同口径。用例 `tests/test_trading_terminate_protection_db.py`（两种腿形态 + 审计）。

#### 行情身份护栏（2026-12-04 600459 串号事故的治本闸）

竞价时段单只行情曾经把 600459 的委托按 600601 的昨收算板、按 600601 的买一成交。
错价是「自洽」的（落在 600601 的涨跌停内），板内校验拦不住，所以在**取价处**
（`app/trading/infrastructure/quote_identity.py`，`MarketDataMarketAdapter` 调用）加两道外部事实校验：

| 校验 | 拒绝码 | 口径 |
|---|---|---|
| 身份断言 | `quote.identity_mismatch` / `book.identity_mismatch` | 返回行情的 `code` 必须等于请求 `code` |
| 批量不多不少 | `quote.identity_extra` | 批量返回的代码必须都在请求集合内（逐条剔除 + warning） |
| 昨收锚点 | `quote.anchor_missing` / `quote.anchor_deviation` | `prev_close` 与库内 `kline_daily` 该 code 最近一根（`trade_date < 行情交易日`）`close` 的相对偏离 ≤ `quote_identity_max_prev_close_deviation`（默认 20%） |

> 拿不到锚点（新上市、长期停牌复牌、库内缺日线、锚点库故障）**一律拒绝本次行情**：
> 代价是这一轮漏撮，错价的代价是一笔不可撤销的坏单。开关 `quote_identity_enabled`
> 默认开；关掉后退回事故前的裸取价（仅应急）。

竞价窗口的 quote 与五档来自两次独立请求（quote 走 DB 优先 → 上游，book 直连五档源），
做不到同批时以 `auction_quote_book_max_skew_seconds`（默认 2s）卡时间戳一致性：
触发引擎（`quote.book_skew`）和撮合循环（`summary.skipped`）用的是同一个纯函数
`auction_quote_book_skew_gap()`。

### 4.1 触发引擎（服务端保护单，S1）

一轮 `_run_once` 的顺序是：`roll_t1 → in_session → TriggerEngine.run_once(now) → list_open_orders → 逐单 apply`。
T+1 解锁是日初作业，不再与连续竞价共用同一道时段闸：09:15–09:30 不撮合，但解锁必须在 09:25 竞价结算之前完成（否则 09:30 首次 roll 看到竞价买入会整账户跳过，隔夜持仓全天不可卖）。`roll_t1` 自带「09:15 起 / 交易日 / 按日幂等」判断，`_run_once` 每轮无条件调用。
触发引擎只做「评估 + 认领 + 下子单」，不碰撮合；子卖单和普通单一样入队，下一轮（或同一轮排在后面的队列）按五档成交。

- **绑定校验**：`validate_protect` 在 `place_order` 的任何持久化之前完成。`stop_loss_price` / `take_profit_price` 必须是 `0.01` 的整数倍且在 `0.01–1000000` 之间（三位小数、`1e100`、`1e-100` → `trigger.price_invalid`，`detail` 带字段名与原值）；相对比较（止损 < 现价 / 止盈 > 现价）用**量化到分后的值**——现价本身可能是三位小数（`Numeric(10,3)`），比较前同样量化。`stop_loss_pct` / `take_profit_pct` 按绑定现价解析出的绝对价也必须在 `0.01–1000000` 之间；激活时按成本价再解析，仍不足一分或超上限 → 该腿 `rejected`（reason `trigger.price_unresolvable`），不留在 `armed` 里空转。`stop_action` / `take_action` 的 `limit.price` 复用同一套价格规则（极端值同样转领域错误，不再 500），`opposite_best.buffer_bps` 限 `0–10000`；触发期若读到历史超界 `buffer_bps`，`action_price` 返回 `trigger.price_invalid` 阻断并写 `last_block_reason`，不再每轮抛异常。触发单里存的 `value` 因此总是两位小数的价格，`_spec_for` 再次 `round_price` 是幂等的。
- **评估**：只扫 `status=armed` 的触发单，用 `quote.as_of` 判新鲜度（> `risk_quote_max_age_seconds` → `quote.stale`）、`trade_date` 判当日；条件成立才进入认领。
- **认领**（短事务）：先 `try_lock_account`（拿不到 → 本轮跳过，不写状态）→ `SELECT ... FOR UPDATE` 锁触发单 → 复检 `armed` → **认领令牌**：`child_idempotency_key` 为空才 `fire_seq += 1` 并生成 `child_idempotency_key="protect:{id}:{fire_seq}"`；列上仍留有键 = 上一轮「确认无子单落库」的认领（超时恢复/锁竞争退回）→ **复用同键同 `fire_seq`**（A1 评审 F2 的租约口径，慢尝试迟到落单由幂等回放合并）→ `status=firing` → OCO 兄弟腿置 `paused` → commit。
- **下单**（另一事务）：调 `place_order(origin="risk_trigger", priority=10, idempotency_key=child_idempotency_key)`；子单在锁持仓行之前先拿同一把账户 advisory（拿不到 → `account.busy`）。`account.busy` 是内部锁竞争，**不计入重试预算、不投拒单事件**：`_fire` 退回 `armed`（`release_claim`，保留键、兄弟腿 `resume`），下一轮重新认领；拿不到 advisory 时保持 `firing` 交给恢复逻辑。成功 → 回写 `child_live + child_order_id`（仅当仍是 `firing` **且认领令牌 `(fire_seq, key)` 一致**——迟到的旧尝试不能覆盖新一轮，也不复活已被清算取消的腿；重放到已终结子单时按恢复口径收口：filled 直接终态、撤/废走 `on_child_terminal`）；抛其它 `DomainError` → 该腿 `rejected`（持仓不足一类不可自愈拒因）或回到 `armed` 等下一轮（回 armed 时**清键**换新 `fire_seq`，`retry_count ≤ MAX_PROTECTION_RETRY=3`）；拒单回写前重新取 advisory，拿不到则保持 `firing`。
- **崩溃恢复**：`firing` 停留超过 `FIRE_CLAIM_TIMEOUT=30s` 视为上一轮死在半路；恢复先取账户 advisory（拿不到本轮跳过、下一轮重来，A1 第 3 轮 P2），再按 `child_idempotency_key` 查 `oms_order.idempotency_key`——已存在就按子单实况三态接上：**已成交** → 本腿落 `filled` 且 `reserved_qty` 清零；**未成交/部分成交（在途 open）** → `child_live`；**撤/废** → 回 `armed`（回 armed 清键，与 `on_child_terminal` 同口径 `resume_siblings` 收 OCO 兄弟腿，否则认领时 paused 的兄弟腿永远出不去——A1 第 3 轮 P2），重试预算用尽 → `rejected`（同样 resume 兄弟腿）；**查不到也退回 `armed` 但保留键**：旧尝试若只是提交慢，随后落单会被幂等回放/唯一约束与新尝试合并成一张，同腿不会出第二笔子单（A1 评审 F2）；该分支保存本腿后按同口径调 `resume_siblings` 收 OCO 兄弟腿——只把 `paused` 的兄弟腿写回 `armed`、不动本腿键、不为本腿产生第二笔（A1 第 21 轮甲）。
- **child_live 对账**（A1 第 9 轮 G9-1 / 第 11 轮 G11-1、G11-2、G11-3）：`_fire` 正常回写按 `place_order` 的入队快照落库、不重读子单实况，另一会话若赶在 `child_order_id` 回写落库前终结子单（成交/撤/废），其保护联动反查拿不到腿、整条跳过，会留下「腿 `child_live`、子单已终态」的稳态错配。`_recover` 每轮末尾兜底收口（先账户 advisory 再行锁，与恢复同序）：已成交 → `filled` 且预留清零（保留子单引用）；撤/废 → 按 `on_child_terminal` 口径回 `armed`（清键、清子单引用、**预留按余仓校正**，G11-2）或 `rejected`，并 resume 兄弟腿。第二类待收口形态是**预留超发**：部分成交若落在腿仍 `firing` 的窗口里，`reconcile_position` 的状态集合是 `[armed, paused, child_live]`、看不见本腿，预留因此从没被缩；扫描在账户锁内对「子单仍在途但 `reserved_qty > position.qty_total`」的腿调 `reconcile_position` 按余仓重算**整组**预留：候选腿自身只改 `reserved_qty`、不动状态、不提前终结；「不动状态」只对候选腿成立，本轮重算集合内其余腿（含整组并入补取的腿；A1 第 17 轮 Q9 措辞订正：整组并入后重算集合已不等于取数窗口的截断集，旧枚举把 `keep == 0` 落 `cancelled` 的覆盖面写窄了）按 §5.6 一并重算，同组/后组的 `armed`/`paused` 腿在 `keep == 0` 时会落 `cancelled`（`expires_reason=position_closed`），本扫描可以改其它腿的状态（A1 第 13 轮 A13-2 订正）。本腿 id 若落在 `reconcile_position` 的取数窗口（账户活跃腿 id 降序前 200 条，跨代码共享）之外，按 id 定向补取并入重算集合，扫描据覆盖判定计数——未覆盖则记 `trigger:{id}:reconcile.uncovered` gap、不计入 `recovered`，杜绝零写入的假「恢复」（A1 第 13 轮 A13-1）。补取按焦点所在的**整个 OCO 组**并入（A1 第 15 轮 A15-1：随后调 `repo.list_triggers_by_oco_group` 取回同组活跃兄弟腿，该查询按组全取、无 limit），因此 `covered=True` 的口径是「焦点所在组进入了重算集合」，**不等于**「该账户该码全部腿收口」；组预留按 `_group_reserved` 取组内 **max**，同组两腿各 60 时该组占用 60 股而不是 120 股，「组内 `reserved_qty` 之和 ≤ `qty_total`」不是本仓维护的不变式（判据写法见用例 docstring）。**留痕分三种形态**（A1 第 15 轮 A15-3，订正本日志第 13 轮段 A13-11 那句「留痕为每轮 `trigger:child_live.capped` 与 `reconcile.uncovered` gap，不静默」——它把第二种写成了通用留痕）：① 扫描窗口取满上限 → `trigger:child_live.capped`；② 焦点定向补取失败（行取不到，或 code/side/状态不符合口径）→ `trigger:{id}:reconcile.uncovered`；③ 焦点与其整组已收口、但同账户同代码**其它组**的腿被 200 取数窗口挤出 → **不留任何 gap**。A15-1 消除的是「同组兄弟静默超发」这一形（原属 ③ 的一个特例），跨组截断的 ③ 形仍在。③ 与 matcher 路径同源：`matching.py` 调 `reconcile_position` 时不传 focus、不接返回值、不记 gap（A1 第 15 轮 A15-9 登记为本片残余，本片不改该调用点行为），其截断既不进 `reconcile_capped` 也不进 `gaps`。改造口径不变（第 13 轮 A13-11 已估成本）：把取数按 `(account_id, code, side)` 下推并配游标分页、同步补 §5.6 分配完整性断言；改造落地前，③ 形与 matcher 路径一律按「已登记的静默截断」读，**不得把「无 gap」读成「无截断」**。
  候选集由仓储一条 SQL 下推筛出（`list_child_live_legs_to_reconcile`：子单已终态 **或**（持仓行存在且预留 > 余仓），`ORDER BY id ASC` + `LIMIT CHILD_LIVE_RECONCILE_LIMIT=50`），正常稳态腿根本不进结果集——第 9 轮那种「先取 50 条再在 Python 侧丢掉在途的」写法会让 id 小的在途前缀每轮占满窗口，把后面的待收口腿饿死。单轮取满上限即把 id 游标推到批尾、下一轮从其后接着扫，扫到尾（不足上限）复位回绕；同时记 `trigger:child_live.capped` gap 与 `health()["reconcile_capped"]=1`，被截断不静默。**收敛时间因此没有绝对保证**：待收口数在单轮上限内时下一轮即收敛，取满上限时尾部腿要再等若干轮——旧文档与第 9 轮 changelog 段写的「最迟一个恢复周期」不成立，第 11 轮订正（勘误见 `docs/changelog.md` 第 11 轮段）。恢复批次的计数口径同轮订正（G11-3）：`recovered` 先写暂存汇总，`repo.commit()` 成功后才并入整轮，提交失败整批丢弃、只记 `errors`。用例 `tests/test_trading_trigger_claim_release_db.py`（第 51 条腿被扫到 / 锁忙头部不饿死尾部 / 部分成交→撤余量→再评估 / 超发预留被扫描重算 / commit 失败不记 recovered）。
- **与成交同事务**：买单成交在 `_settle` 里直接把 `pending_fill` 改 `armed`（`reserved_qty = min(qty, filled_qty)`，按成本价解析 pct），卖单成交在同一事务里回写子单终态并按剩余持仓重算组预留。这里只改 `oms_order_trigger`，**不调 `place_order`**，所以不会出现「有成交没保护」或跨事务半更新。

保护预留 `reserved_qty` 是**逻辑预留**：不写 `position.frozen_qty`，不走资金/持仓冻结账；人工卖出可以抢占，事后由 `reconcile_position` 把组预留缩到剩余持仓（降到 0 整组 `cancelled`）。动作定价与涨跌停/笼子共用 `price_band.effective_band()`：`far_limit` 取有效下沿（创业板笼子下沿 8.82 ≠ 跌停价 8.00），算不出区间就 `block("price_band.unavailable")`，不报 0 价。

开关键 `settings.protection_enabled`（默认 `true`）：关掉后引擎与 `_settle` 里的保护联动全部 no-op，撮合行为与接入前逐字节一致。

### 4.2 开盘集合竞价结算（`SettleOpenAuction`，研究 S2）

09:25:10 的日任务把 09:15–09:25 竞价池里的委托按**真实开盘价**（auction_daily 优先、live quote 兜底，缺价写 gap 不自算）一次性撮合，账务复用 `settle_fills`（`match_type=open_auction`）。事务形态（A1 评审 F1）：

- **一 code 一事务**：同一只票的本轮成交、台账行与事件在同一事务提交；单与单之间只 `flush()`（让后一单的账户/持仓列读看到前一单的写入），批次末尾一次 commit。异常整批回滚（`execute` 按 code 捕获、记 `auction.settle_failed:batch` 缺口、继续下一 code），库里不会出现「trade 已落、结算台账缺失」的半成品。
- **汇总只报已提交的批次（A1 第 4 轮 P2-C）**：`AuctionSettleSummary` 的 `filled_orders/filled_qty/skipped/gaps/prices` 按 code 先写**批次暂存**，只有该 code 的事务 `commit()` 成功才合并进对外汇总（`_merge_settle_summary`）。回滚的批次零落库，就必须在汇总里也不存在——否则返回给 admin 任务/日志的计数与 `oms_trade` 对不上（台账都没落，汇总却报 2 笔成交），且 `prices`/`gaps` 会替一轮根本没生效的结算说话。该 code 的失败由 `except` 补一条 `auction.settle_failed:batch` 缺口如实反映。用例 `tests/test_trading_auction_settlement_retry_db.py::test_auction_record_failure_reports_no_uncommitted_counts`（注入 `upsert_auction_settlement` 抛错，落在「成交已 flush、批次未 commit」之后）。
- **台账状态机**：`oms_auction_settlement.status` 三态——`settled`（本轮无待重试缺口）/ `partial`（本轮有 `auction.account_busy` / `auction.settle_failed` / `auction.settle_no_fill` 待重试缺口）/ `gap`（拿不到开盘价）。**只有 `settled` 短路重跑**；partial/gap 的 code 重跑（任务补跑 / admin 触发）会继续结剩余委托，`filled_orders/filled_qty` 跨轮累计、与真实 trade 对齐。`auction.settle_terminated`（R1）是**非重试注记**：委托在 `settle_fills` 内被试验预算守卫（item 635）或策略执行守卫（item 641）终止时，`cancel_open_buy_orders` 复用结算手上的同一领域对象走 `enter_terminal(CANCELLED)`，`auction_pending` 已按不变式清零——结算侧**不得回写** pending（终态行不在 `clear_auction_pending` 清理范围，回写即永久污染竞价池索引、回执自相矛盾），该缺口只进台账 `gap` 文案、不阻断 `settled`。
- **重试幂等**：已成交委托 `auction_pending` 只在 `settle_fills` 真产生 fill 时清除（零成交回滚标记、订单留在竞价池），重跑由 pending 列表天然排除 + `oms_trade (order_id) WHERE match_type='open_auction'` 唯一索引兜底，不会二次成交。
- **事件**：`trading.auction_settled` 每轮按账户发，dedupe 带 `status` 与**内容版本** `settle_revision`（`auction_settled:{date}:{code}:{account}:{status}:{revision}`，R2/P3-1）——revision 由回执可观察内容（status、定盘价、**竞价量额与来源**、code 级累计计数、本账户本轮成交、gap 集合）取 sha1 摘要：**累计计数 / gap 集合 / 账户结果 / 量额来源任一真的变化才换版本**（partial→partial 补进账、`auction_daily` 原地重采改量额都再叫醒一次），内容零变化的重跑同 key、被事件中枢 `on_conflict_do_nothing` 幂等吞掉，不刷屏。用内容摘要而非进程内轮次计数：计数器重启归零会破「同内容重放」幂等，持久化列又要迁移。

用例：`tests/test_trading_auction_settlement_retry_db.py`（busy→partial→重试补结、批内异常无半成品、R1 预算守卫终止三变体不回写 pending、R2 换版本再叫醒+零变化去重）、`tests/test_trading_auction.py`（台账状态与零成交口径、dedupe revision 形态）、`tests/test_trading_order_atomicity_db.py`（批内 flush 后行锁探针）。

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

### 5.1 贴板排队（涨停买入 / 跌停卖出，item 209）

五档快照看不到同价位的「时间优先」，但**「贴板就一律不成交」会让打板策略永远买不进、跌停永远跑不掉**。本节是这道题的唯一口径（实现：`backend/app/trading/domain/matching.py` 的 `plan_seal_queue` / `plan_order_fills`，纯函数可单测）。

**判定**（`is_sealed`）：买侧不存在 `ask.price < limit_up` 的档 → 买侧贴板；卖侧不存在 `bid.price > limit_down` 的档 → 卖侧贴板。只有「限价到板」（买 `price ≥ limit_up`、卖 `price ≤ limit_down`）才走排队；限价没到板的委托按普通五档处理（此时仍是不成交）。

**封单量** = 涨停价那一档的买一量（`bid1`，价格必须等于涨停价）/ 跌停价那一档的卖一量（`ask1`）。读不到封单量 → 不入队，保持 `book.limit_up` / `book.limit_down` 不成交（宁可不成交，不算假成交）。

**推进规则**（`MATCH_QUEUE_ENABLED=true` 时）：

1. **入队**：第一次贴板 `queue_ahead = 当前封单量`（我们排在所有封单后面），记 `queued_at`，本轮不推进。
2. **区间成交量**：`V = 累计成交量_now − 累计成交量_prev`（实时行情的当日累计成交量）。拿不到累计量 → 本轮整段保守跳过（不猜 0），下一轮补齐；累计量变小视为换日/数据源重置 → 只重设基准。
3. **撤单让位**：`yield_qty = max(0, 封单量_prev − 封单量_now) × MATCH_LIMIT_UP_LET_RATIO`。封单减少一部分是撤单（让位）、一部分是成交；五档看不到逐笔，只能按比例拆。默认 **0**（只认成交消耗，最保守）。**已知近似**：封单减少本身也含成交造成的消耗，比例 > 0 时可能把同一批成交算两次（宁可排得略快）。
4. **先让位再消耗**：`queue_ahead = max(0, queue_ahead − yield_qty)`；`eaten = min(queue_ahead, V)`，`queue_ahead −= eaten`，`V −= eaten`。
5. **成交**：`queue_ahead == 0` 且 `V > 0` → 先过 §5.2 的成交概率抽样（`MATCH_FILL_PROBABILITY_ENABLED`），放行后成交 `min(剩余量, V, 资金/可卖额度)`，价格固定 = 涨停价（买）/ 跌停价（卖），费用走既有 `fee_delta`（按本单累计成交额，最低佣金只收一次）。排到队首但本轮无新增成交 → 继续等。
6. **开板**：买侧出现 `ask.price < limit_up`（卖侧出现 `bid.price > limit_down`）→ 清空队列状态，回到普通五档吃单，不做任何特殊处理。
7. **持久化**：队列状态与成交同事务写 `oms_order.queue_ahead / queued_at / queue_ref_volume / queue_ref_seal`；每轮撮合都刷新基准（封单量、累计成交量）。

| 参数（`backend/app/core/config.py`） | 默认 | 含义 |
|---|---|---|
| `MATCH_QUEUE_ENABLED` | `true` | 关掉 = 回到「贴板只记 `book.limit_up` / `book.limit_down`，不成交」 |
| `MATCH_LIMIT_UP_LET_RATIO` | `0.0` | 撤单让位率 0~1；0 = 只有真成交能消耗队列 |
| `MATCH_FILL_PROBABILITY_ENABLED` | `true` | 队首放行概率；关掉 = 纯确定性队列（排到就成交） |

### 5.2 成交概率（队首放行，item 209 追加）

确定性队列回答「前面还有多少股」，但同样排到队首，封得死的板和松动的板抢到的概率并不一样。`fill_probability.py` 在**队首可成交那一轮**再加一次抽样：

- **特征**：`seal_ratio`（封单额 / 流通市值，取当日最近的 `seal_snapshot`，没有则退到 `zt_pool`）、已封板时长（`first_limit_time`）、当日开板次数（`break_count`）、当日封单量分位（`quote_book.bid1_vol` 在当日贴板快照里的排位）、距收盘分钟数。
- **映射**：封单强度分档 → 时长/开板/分位/尾盘乘数 → 夹逼到 `[0.02, 0.9]`。档位先验来自 `scripts/calibrate_fill_probability.py` 的实测（2026-11-25，最近 5 天 77 只贴板票、模拟 100 股、`let_ratio=0` 的**结构可成交率**）：≤1% 19 票 42%、1%~3% 30 票 7%、3%~8% 18 票 0%、>8% 10 票 0% → 先验取 0.35 / 0.08 / 0.03 / 0.02，方向单调、数值低于结构上限。**样本量不足以下点估计结论**，调档必须重跑脚本并更新这里的样本量。
- **抽样**：骰子 = `sha256(order_id | 快照时间) → [0,1)`（`bernoulli_uniform`）。同一订单同一快照重放结果一致（重启不翻案、回测可复现），不同快照之间相互独立。
- **挡下时**：本轮不成交，`queue_ahead` 保持 0（位置不丢），本轮区间成交量作废（已经被别人吃掉了，不顺延）；下一轮用新快照重抽。
- **特征缺失**：`seal_ratio` 拿不到 → 概率 `None`，直接走确定性队列，**不给假概率**。
- **局限**：概率只作用于「已排到队首」这一轮，不改变队列位置与成交价；分档是先验不是拟合；`seal_snapshot` 只有 10:00 / 11:00 / 13:30 / 14:30 / 15:00 五个时点，10:00 之前通常还没有当日封单强度 → 那段时间等价于确定性队列。

**数据局限（必须诚实标注）**：
- 五档 30 秒一个快照（`SNAPSHOT_INTERVAL_SECONDS=30`），两轮之间只能靠累计成交量差分推断；队列推进精度到快照级，不是逐笔队列。
- 只有「持仓 ∪ 有在途委托 ∪ 观察池 ∪ 强势股 ∪ 手工配置」内的票才保证有封单量（`docs/collection-schedule.md`）；范围外连封单量都看不到 → 入不了队，保持不成交。
- `let_ratio=0` 偏保守：真实封单里撤单占比往往不低，模型会**低估**成交概率，贴板排队回放（`backtest_limit_queue.py`）的成交率应理解为下界。

**对在途订单的影响**：老订单 `queue_*` 为 NULL，贴板行为不变；新逻辑只在「贴板 + 限价到板 + 拿得到封单量」时生效，其余一律回到原五档/跳单路径；成交账务与冻结规则完全复用 `_settle`，没有新增资金口径。

## 六、账务规则（`oms.py`，纯函数内核）

| 规则 | 值 | 出处 |
|---|---|---|
| 申报单位 | 主板/创业/北交 100 起，科创 200 起；科创/北交 1 股递增；卖出零股 | `lot(code)` |
| 涨跌停价 | 主板 10%（含 ST）/ 创业科创 20% / 北交 30%；`round(昨收×(1±pct),2)` 精确到分 | `limit_price()` |
| 佣金 | 万 2.5 最低 5 元（**全佣口径**，已含经手费 0.00487% + 证管费 0.002%） | `commission()` |
| 印花税 | 仅卖出 0.05% | `stamp_tax()` |
| 过户费 | 双边 0.001% | `transfer_fee()` |
| 金额取整 | 一律 `Decimal` 按「分」`ROUND_HALF_UP` | `money()` |
| T+1 | 买入当天 `qty_available` 不变，隔日结算放开 | `roll_t1()` |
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

> 滑点 > **0.2%** 记 gap `slippage`。这是「模拟成交 vs 触发价」的偏离度量，模拟盘用它判断是否过于乐观；当前两条回测脚本都不消费滑点（策略回测按开盘价成交、排队回放无滑点，见 [backtest-engine](backtest-engine.md) §九）。

## 七、盘口五档数据源

五档盘口来自 `quote_book` 表：`ask1_price..ask5_price / ask1_vol..ask5_vol / bid1_price..bid5_price / bid1_vol..bid5_vol` 共 20 个扁平列（不是 jsonb），每档 `{price, qty}` 一一对应，qty 单位已换算成**股**；缺档为 NULL。

| 来源 | 说明 | 单位 |
|---|---|---|
| 腾讯 `qt.gtimg.cn` | 首选 | **手**，×100 转股 |
| 新浪 `hq.sinajs.cn` | 兜底，需 Referer，易限流 | 股 |

> 东财 `push2 stock/get` **不返回五档字段**（只回 f43/f44/f45 等），所以盘口**不接东财**（东财只用于现价/日线）。
> 盘口是采集那一刻的**快照**，不是成交保证——`ts` 必须连盘口一起存，触发和执行之间有时间差。

## 八、撮合跳单原因码（gap 全表）

| 码 | scope | 含义 | 落 `last_match_skip` |
|---|---|---|---|
| `quote.missing` | quote | 取不到行情快照（含取价身份/锚点校验失败后的降级） | ✅ |
| `quote.no_prev_close` | quote | 昨收 ≤ 0，算不出板价 | ✅ |
| `book.missing` | book | 无盘口快照 | ✅ |
| `book.no_trade_date` | book | 盘口无时间戳 `ts`（无法判断新鲜度；码名为历史沿用） | ✅ |
| `book.no_timestamp` | book | 竞价 skew 检查时五档无时间戳 | ✅ |
| `book.not_today` | book | 盘口不是今天 | ✅ |
| `book.stale` | book | 盘口年龄 > 10s | ✅ |
| `book.empty_asks` / `book.empty_bids` | book | 一侧五档空（停牌/涨停封死） | ✅ |
| `book.limit_up` / `book.limit_down` | book | 贴板但**无法入队**（拿不到封单量 / `MATCH_QUEUE_ENABLED=false`）→ 不成交 | ✅ |
| `book.limit_up_queued` / `book.limit_down_queued` | book | 贴板在队列中（`summary.queue_progress` 带 `queue_ahead`、本轮推进量、封单量、`fill_probability` 与 `fill_gated`） | ✅ |
| `book.no_fill_in_limit` | book | 限价内无成交（info 级） | ✅ |
| `book.out_of_band` | book | 拟成交价落在涨跌停区间外（上游行情或板价算错）→ 该档跳过，整侧都在板外则整笔不成交 | ✅ |
| `risk.cash` | risk | 撮合时现金不足 | ✅ |
| `risk.available` | risk | 撮合时可卖不足 | ✅ |
| `risk.insufficient_position` | risk | 卖单可交付持仓不足 | ✅ |
| `account.busy` | account | 账户咨询锁被占（本轮跳过，非业务拒单） | ✅ |
| `account.not_found` | account | 委托指向的账户不存在（本轮跳过） | ✅ |
| `auction.pending` | auction | 竞价挂单等待 09:25 结算 | ✅ |
| `match.skip_other` | matcher | 白名单外的新 gap 码通用兜底（附限流 warning，不静默） | ✅ |
| `quote.identity_mismatch` / `book.identity_mismatch` | quote | 取价返回的代码与请求不一致（串号）→ 本轮不撮；撮合侧经取价失败归为 `quote.missing` | — |
| `quote.identity_extra` | quote | 批量取价返回了没请求的代码（逐条剔除） | — |
| `quote.anchor_missing` / `quote.anchor_deviation` | quote | 昨收对不上库内收盘（或拿不到库内收盘）→ 拒绝本次行情 | — |
| `quote.book_skew` | quote | 竞价窗口内 quote 与五档时间戳差 > 2s | ✅ |
| `slippage` | slippage | 滑点 > 0.2%（成交质量指标，不是跳过原因） | — |

> 「落库」列由 `app/trading/application/matching.py::MATCH_SKIP_CODES` 维护（唯一真源）；
> 非 ✅ 的码只进本轮 `summary`，不写 `oms_order.last_match_skip`。`slippage` 与部分成交
> 不是跳过原因；数据可用的轮次若没有可落库 gap，会把旧原因清空。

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
5. **卖单解冻的持仓读法**：日终废单是逐单 commit；09:25 竞价结算 A1 评审 F1 后为
   「一 code 一事务、批内逐单 flush」——同批第二单的持仓列读必须看到前单已 flush
   的解冻；归档作废与撤单在调用方事务内累计。这些路径持仓读一律走
   `get_position_for_update`（列读 + 行锁），不得命中身份映射旧对象；只有收口撤单
   在**同一事务**里对同一持仓累计解冻，才用 `get_position(for_update=True)` 的
   身份映射语义。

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

- `frozen_cash` 恒等于「所有 `submitted`/`partial` 买单的 Σ `frozen_remaining()`」，其中
  `frozen_remaining() = round(限价×剩余qty + 预估费×剩余qty/总qty, 2)`（望远镜法，改单差额
  与撮合逐笔解冻共用同一纯函数 `buy_frozen_remaining`，不留 ±0.01 尾巴）。
- `frozen_sell` 恒等于「所有 `submitted`/`partial` 卖单的 Σ(剩余qty)」。
- 任意时刻 `available_cash = cash - frozen_cash ≥ 0`，`available_position = qty_available - frozen_sell ≥ 0`。
- 每笔成交 / 撤单 / 部分成交 / 改单都**同时**改「冻结」和「实际」，只改一边就是 bug。

### 9.4 改单与批量撤（执行链 S3）

**改单 `replace_order` 是单事务「撤旧 + 建新」**，不是两次调用：

1. advisory → 旧订单 `FOR UPDATE` → 账户行；校验旧单在途、非触发子单、`new_qty >= filled_qty`、
   `side/code/account` 不可变、行情新鲜度与涨跌停/价格笼子（与 `place_order` 共用
   `_quote_and_band_check`）。买单随后在锁内重跑 `place_order` 同一套平台/风控闸门
   （`_buy_risk_gates`：mandate、异常暂停、日亏损熔断、账户规则、agent 自设规则、笔数），
   输入按**新增敞口** `price × (new_qty − filled_qty)`，本次改单计 1 笔新委托；
   减量/降价也不豁免。**例外（A1 评审 F4）**：改量到已成交量（`new_remaining=0`）
   等于「只取消剩余敞口」——没有新增买入可被约束，不进入 `_buy_risk_gates`
   （含 `min_order_amount` / `buy_time_window`），按状态机直接 `FILLED` 收口；
   拦它只会逼用户改走撤单。`new_remaining > 0` 仍全量过闸。
   改卖单不经过买入 `_buy_risk_gates`，仅在锁内可卖/申报校验后过
   `min_sell_amount`（按改后剩余量 × 新限价；剩余 0 不判），拒单不持久化新单、旧单不变。
   **策略版本闸门同口径（A1 第 3 轮 P2）**：`_authorize_strategy`（item 641 S3）同样
   只拦「新增买入敞口」——`new_remaining=0` 的零剩余收口跳过版本闸、策略归属三列
   随单透传（版本 paused/retired 也放行；否则 F4 的收口路径被策略闸拦死，与撤单
   语义自相矛盾）；`new_remaining > 0` 仍完整过版本闸（fail-closed 不变）。这是对
   #473 策略闸与 F4 交互回归的必要适配，用例
   `tests/test_trading_replace_strategy_close_db.py`。
   **试验预算闸同口径（A1 第 4 轮 P2-A）**：`_authorize_trial`（item 635）对
   `new_remaining=0` 也走零敞口旁路——不进预算暂停/耗尽/限额判定、不让守卫代撤在途买单
   （收口的撤单与解冻由本函数下方分支自己做），试验归属三列随单透传；否则预算一暂停，
   收口请求先被守卫撤单再抛 Conflict，F4 路径在试验单上直接不可用。
   **旁路只豁免「新增买入敞口」校验，归属完整性闸保留（A1 第 4 轮 P2-B）**：策略归属三列
   `strategy_rule_id/strategy_version_id/strategy_signal_id` 在 `oms_order` 与迁移里都可空、
   仓储直映射也不校验，所以零剩余旁路仍要求**要么全空**（存量/手工无归因单，透传不改变行为）
   **要么全齐**，只缺若干列按 `strategy.guard_unavailable` 拒（与 `_authorize_strategy`
   同码同口径）——旁路不是把脏归属续到下一张单的口子。
   **守卫撤单范围（A1 第 4 轮 P2-A）**：`SqlTrialBudgetGuard.authorize_order` 在
   `budget.status != "active"` 分支只撤「本次请求对应的那条在途买单」（改单经
   `current_order` 传入原单；下单路径尚无订单，一条都不撤），不再按 `trial_budget_id`
   批量撤同预算其它在途买单（此前一次被拒的改单会连带撤掉兄弟单，并把撤销与
   `replace_order rejected` 审计一起提交，属跨单副作用）；预算整体撤单仍由状态迁移入口
   负责（手动 pause/retire、`_stop_budget`、`expire_if_due`、`allow_buy_settlement`，
   见 `docs/trial-budget.md` §3/§8）。用例
   `tests/test_trading_replace_trial_close_db.py`（暂停/耗尽两态参数化 + `>0` 反例）。
2. 新单 `filled_qty/filled_amount` **继承旧单**（累计成交不丢、最低佣金不重复收），
   `origin="replace"`、`replaces_order_id=旧单`、`submitted_at=now`，队列字段全空
   （**失去时间优先**，只改量不改价也一样）。新单不发 `submitted` 事件。
   旧单的 `idempotency_key` 先清空并 flush，新单继承同一个 key，重放命中新单。
3. 冻结只调差额（`frozen_delta` 单位：买=元、卖=股）：
   - 买：`delta = new.frozen_remaining − old.frozen_remaining`，`account.frozen_cash += delta`；
     `delta > 0` 时要求 `available_cash >= delta`（否则 `risk.insufficient_cash`），`delta < 0` 解冻。
   - 卖：`new_remaining = new_qty − filled_qty`，`old_remaining = old_qty − filled_qty`，
     `position.frozen_qty += (new_remaining − old_remaining)`；先要求
     `new_remaining <= sellable_qty + old_remaining`（否则 `risk.insufficient_position`），
     再做申报单位/零股校验（只约束本次新提交的剩余量）。
4. 旧单 `cancelled`、`reason="replace"`、`replaced_by_order_id=新单`，发
   `trading.order_cancelled`（payload 带 `replaced_by_order_id`）。旧买单上所有未终结的保护腿
   （`pending_fill` + `armed/paused/child_live`）re-parent 到新单：新量更小时按新量缩减；
   新量更大且该腿原本覆盖整张买单时放大到新量（显式部分保护不放大），`reserved_qty`
   始终夹在 `qty` 以内。
5. 任一步失败整笔回滚：旧单、账户、持仓、保护单、事件零副作用。闸门拒单会额外落一条
   `replace_order result=rejected` 审计；异常暂停/日亏损熔断的置位与该审计同事务提交。
   成交明细仍挂旧 `order_id`，新单只是累计视图；对账按 `oms_trade` 汇总，不按新单
   `filled_qty` 重复加。

**批量撤 `cancel_orders`**：单事务、账户 advisory 一次；查询窗口只取 `submitted/partial`
（历史终态不占单次 200 名额）。`include_triggers=true` 先撤触发腿（OCO 整组）再撤委托，
避免「撤了子单保护又立刻 re-arm」；默认 false 时保护子单（`parent_trigger_id` 非空）进
`skipped`（`order.trigger_child`），保护腿与 `retry_count` 原样。窗口内并发转终态的行进
`skipped[]` 带原因码。单次最多 `CANCEL_ALL_MAX=200` 笔在途委托（id 升序），超出返回
`partial=true` + `next_cursor`，避免长事务锁账户。逐单发 `order_cancelled`，整批落一条审计
`action="cancel_all"`。

## 十、关键设计取舍（防跑偏，逐条记住）

1. **异步撮合**：下单成功 ≠ 成交。成交由 matcher 每 3 秒异步处理。
2. **限价是拦截线**：买只吃 `≤ 限价` 的档、卖只吃 `≥ 限价` 的档；不存在「超限价也按限价成交」。
3. **成交价 = 盘口价**（加权均价），不是委托价/触发价/最新价。
4. **涨停封板不硬撮，改为排队推进**：买侧全贴涨停价 → 按封单量与区间成交量推进队列（见 §5.1），排到队首才以涨停价成交；封单量拿不到或 `MATCH_QUEUE_ENABLED=false` → 不成交，记 `book.limit_up`。跌停卖出对称。ST 用 `securities.name` 判 10%（2026-07-06 起与普通主板同比例）。
5. **缺盘口只跳过、不成交**：绝不拿现价兜底。
6. **停牌/涨停封死一侧空** → 无对手盘返回 None，**不拿 0 当价格**。
7. **资金/持仓占用**：挂买单冻结现金（`_FROZEN_CASH_SQL`），挂卖单冻结可卖（`_FROZEN_SELL_SQL`），前置风控和撮合都要算。
8. **锁序固定**：先账户 advisory 锁、后订单 `for update` 锁，拿不到账户锁跳单不阻塞。
9. **T+1**：买入当天不可卖（`qty_available` 不增），隔日结算放开。
10. **均价含费用**：`cost = (旧成本×旧量 + 价格×量 + 费用) / 新量`，费用摊进成本。
11. **单笔失败不拖垮整轮**：撮合每单独立 try/except，一单挂了记日志继续下一单。
12. **成交要写四张表**（同一事务）：`oms_trade` + `oms_position` + `oms_ledger`×2 + `capital_account.cash`，缺一即账实不符。
13. **开盘集合竞价已实现，收盘集合竞价未实现**：09:15–09:30 的委托先进竞价池（`auction_pending`），09:25 由 `SettleOpenAuction` 按真实开盘价一次性撮合（`match_type=open_auction`，见 §二与 `docs/design/auction-matching-research.md`）；**收盘集合竞价（14:57–15:00）确实未实现**——该时段只锁撤单、不撮合，也不会拿 15:00 的连续竞价价冒充收盘价。将来实现收盘竞价须按最大成交量原则定价，若用近似价必须标 `is_auction_approx=true`，不得静默冒充真实收盘价。
14. **临时停牌暂未实现**：无涨跌幅限制股票（新股前 5 日等）盘中 30%/60% 触发停牌 10 分钟。首版只做涨跌停正常交易，撮合闸门留 `halted(code, ts)` 钩子。
